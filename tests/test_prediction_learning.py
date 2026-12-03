# SPDX-License-Identifier: MPL-2.0

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest

from cyberbrain.cognition.prediction import (
    PredictionAssessment,
    PredictionErrorClass,
    PredictionLearningService,
)
from cyberbrain.dreaming.retriever import QdrantEvidenceRetriever
from cyberbrain.memory.service import MemoryService
from cyberbrain.schemas.models import utc_now


def _recent_start() -> datetime:
    # Predictions must be recorded near real-time (see
    # PredictionLearningService.record_prediction): the base time for these
    # tests is ten minutes ago, so every derived event_time stays inside
    # the accepted window while preserving relative ordering.
    return utc_now() - timedelta(minutes=10)


class FakeEmbedding:
    dimension = 3
    version = "fake@v1"

    def embed(self, text: str) -> list[float]:
        del text
        return [0.1, 0.2, 0.3]


class FakeRepository:
    def __init__(self) -> None:
        self.points: dict[UUID, dict[str, Any]] = {}

    def upsert(
        self,
        collection: str,
        *,
        point_id: UUID,
        vector: list[float],
        payload: dict[str, Any],
    ) -> None:
        del collection
        self.points[point_id] = {
            "id": str(point_id),
            "vector": vector,
            "payload": payload,
        }

    def set_payload(
        self,
        collection: str,
        *,
        point_id: UUID,
        payload: dict[str, Any],
    ) -> None:
        del collection
        self.points[point_id]["payload"].update(payload)

    def retrieve(
        self,
        collection: str,
        point_id: UUID,
    ) -> dict[str, Any] | None:
        del collection
        return self.points.get(point_id)

    def search(
        self,
        collection: str,
        *,
        vector: list[float],
        limit: int,
        qdrant_filter: dict[str, Any] | None = None,
        score_threshold: float | None = None,
    ) -> list[dict[str, Any]]:
        del collection, vector, qdrant_filter, score_threshold
        return [
            {
                "id": point["id"],
                "score": 0.9,
                "payload": point["payload"],
            }
            for point in list(self.points.values())[:limit]
        ]

    def scroll(
        self,
        collection: str,
        *,
        qdrant_filter: dict[str, Any] | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        del collection
        conditions = (qdrant_filter or {}).get("must", [])

        def matches(point: dict[str, Any]) -> bool:
            payload = point["payload"]
            for condition in conditions:
                key = str(condition["key"])
                expected = condition["match"]["value"]
                if payload.get(key) != expected:
                    return False
            return True

        return [
            {"id": point["id"], "payload": point["payload"]}
            for point in self.points.values()
            if matches(point)
        ][:limit]


@pytest.fixture
def learning() -> tuple[PredictionLearningService, MemoryService, FakeRepository]:
    repository = FakeRepository()
    memory = MemoryService(
        repository=repository,
        embedding=FakeEmbedding(),
        collection="cyberbrain_episodic",
    )
    service = PredictionLearningService(
        memory=memory,
        repository=repository,
        episodic_collection="cyberbrain_episodic",
    )
    return service, memory, repository


def test_prediction_is_canonical_episode_with_self_provenance(learning) -> None:
    service, _memory, _repository = learning
    event_time = _recent_start()

    record = service.record_prediction(
        expected_outcome="The validation suite will pass.",
        confidence=0.8,
        action="run release validation",
        rationale="Targeted tests already passed.",
        session_id="session-1",
        event_time=event_time,
        agent="agent-a",
        project="CyberBrain",
        topic="release",
    )

    cognition = record.context["cognition"]
    assert record.source == "cognitive_prediction"
    assert cognition["kind"] == "prediction"
    assert cognition["prediction_id"] == str(record.id)
    assert cognition["expected_outcome"] == "The validation suite will pass."
    assert cognition["confidence"] == 0.8
    assert cognition["action"] == "run release validation"
    assert record.session_id == "session-1"


@pytest.mark.parametrize(
    ("assessment", "error_class", "error_value"),
    [
        (PredictionAssessment.CONFIRMED, PredictionErrorClass.NONE, 0.0),
        (PredictionAssessment.PARTIALLY_CONFIRMED, PredictionErrorClass.PARTIAL, 0.4),
        (PredictionAssessment.CONTRADICTED, PredictionErrorClass.FULL, 0.8),
        (PredictionAssessment.INDETERMINATE, PredictionErrorClass.INDETERMINATE, None),
    ],
)
def test_outcome_derives_confidence_weighted_prediction_error(
    learning,
    assessment: PredictionAssessment,
    error_class: PredictionErrorClass,
    error_value: float | None,
) -> None:
    service, _memory, _repository = learning
    prediction = service.record_prediction(
        expected_outcome="Deployment will start cleanly.",
        confidence=0.8,
        session_id="session-1",
        event_time=_recent_start(),
        agent="agent-a",
        project="CyberBrain",
        topic="deployment",
    )

    outcome = service.record_outcome(
        prediction_id=prediction.id,
        observed_outcome="Observed deployment result.",
        assessment=assessment,
        event_time=_recent_start() + timedelta(minutes=5),
    )

    cognition = outcome.context["cognition"]
    assert cognition["prediction_id"] == str(prediction.id)
    assert cognition["assessment"] == assessment.value
    assert cognition["prediction_error_class"] == error_class.value
    assert cognition["confidence_weighted_error"] == error_value


def test_outcome_required_agent_must_match_prediction_identity(learning) -> None:
    service, _memory, _repository = learning
    prediction = service.record_prediction(
        expected_outcome="The task completes.",
        confidence=0.65,
        session_id="session-trusted-agent",
        event_time=_recent_start(),
        agent="agent-a",
        project="CyberBrain",
        topic="trusted-agent",
    )

    with pytest.raises(ValueError, match="does not match required trusted agent"):
        service.record_outcome(
            prediction_id=prediction.id,
            observed_outcome="The task completed.",
            assessment=PredictionAssessment.CONFIRMED,
            event_time=_recent_start() + timedelta(minutes=5),
            required_agent="agent-b",
        )

    outcome = service.record_outcome(
        prediction_id=prediction.id,
        observed_outcome="The task completed.",
        assessment=PredictionAssessment.CONFIRMED,
        event_time=_recent_start() + timedelta(minutes=5),
        required_agent="agent-a",
    )
    assert outcome.agent == "agent-a"


def test_outcome_inherits_prediction_identity_context(learning) -> None:
    service, _memory, _repository = learning
    prediction = service.record_prediction(
        expected_outcome="The task completes.",
        confidence=0.65,
        session_id="session-origin",
        event_time=_recent_start(),
        channel="mcp",
        agent="agent-origin",
        project="Project A",
        topic="task",
        keywords=["prediction", "task"],
        importance="high",
    )

    outcome = service.record_outcome(
        prediction_id=prediction.id,
        observed_outcome="The task failed.",
        assessment="contradicted",
        event_time=_recent_start() + timedelta(minutes=10),
    )

    assert outcome.session_id == prediction.session_id
    assert outcome.channel == prediction.channel
    assert outcome.agent == prediction.agent
    assert outcome.project == prediction.project
    assert outcome.topic == prediction.topic
    assert outcome.keywords == prediction.keywords
    assert outcome.importance == prediction.importance
    assert outcome.source == "cognitive_outcome"


def test_resolve_rejects_non_prediction_episode(learning) -> None:
    service, memory, _repository = learning
    ordinary = memory.store(
        content="ordinary observation",
        session_id="session-1",
        event_time=_recent_start(),
    )

    with pytest.raises(ValueError, match="not a prediction"):
        service.record_outcome(
            prediction_id=ordinary.id,
            observed_outcome="nothing to resolve",
            assessment="indeterminate",
            event_time=_recent_start() + timedelta(minutes=5),
        )


def test_resolve_rejects_unknown_prediction(learning) -> None:
    service, _memory, _repository = learning

    with pytest.raises(ValueError, match="prediction not found"):
        service.record_outcome(
            prediction_id=uuid4(),
            observed_outcome="unknown",
            assessment="indeterminate",
            event_time=_recent_start() + timedelta(minutes=5),
        )


def test_prediction_confidence_must_be_bounded(learning) -> None:
    service, _memory, _repository = learning

    with pytest.raises(ValueError):
        service.record_prediction(
            expected_outcome="Impossible confidence.",
            confidence=1.1,
            session_id="session-1",
            event_time=_recent_start(),
        )


def test_dreaming_evidence_preserves_cognition_context(learning) -> None:
    service, _memory, repository = learning
    prediction = service.record_prediction(
        expected_outcome="A check will pass.",
        confidence=0.7,
        session_id="session-1",
        event_time=_recent_start(),
        topic="validation",
    )
    outcome = service.record_outcome(
        prediction_id=prediction.id,
        observed_outcome="The check failed.",
        assessment="contradicted",
        event_time=_recent_start() + timedelta(minutes=5),
    )

    point = repository.retrieve("cyberbrain_episodic", outcome.id)
    assert point is not None
    evidence = QdrantEvidenceRetriever._to_evidence(point, record_type="episode")

    assert evidence is not None
    cognition = evidence.metadata["context"]["cognition"]
    assert cognition["kind"] == "outcome"
    assert cognition["prediction_id"] == str(prediction.id)
    assert cognition["prediction_error_class"] == "full"


def test_outcome_cannot_precede_prediction(learning) -> None:
    service, _memory, _repository = learning
    start = _recent_start()
    prediction = service.record_prediction(
        expected_outcome="The action completes.",
        confidence=0.6,
        session_id="session-1",
        event_time=start,
    )

    with pytest.raises(ValueError, match="must not precede"):
        service.record_outcome(
            prediction_id=prediction.id,
            observed_outcome="Impossible earlier result.",
            assessment="indeterminate",
            event_time=start - timedelta(seconds=1),
        )


def test_observe_summarizes_latest_outcome_per_prediction(learning) -> None:
    service, _memory, _repository = learning
    start = _recent_start()

    first = service.record_prediction(
        expected_outcome="First prediction succeeds.",
        confidence=0.8,
        session_id="session-1",
        event_time=start,
        agent="agent-a",
        project="Project A",
        topic="validation",
    )
    second = service.record_prediction(
        expected_outcome="Second prediction succeeds.",
        confidence=0.4,
        session_id="session-1",
        event_time=start + timedelta(minutes=1),
        agent="agent-a",
        project="Project A",
        topic="validation",
    )
    service.record_outcome(
        prediction_id=first.id,
        observed_outcome="First result failed.",
        assessment="contradicted",
        event_time=start + timedelta(minutes=2),
    )
    service.record_outcome(
        prediction_id=first.id,
        observed_outcome="Later evidence partially confirmed the expectation.",
        assessment="partially_confirmed",
        event_time=start + timedelta(minutes=3),
    )

    observation = service.observe(project="Project A")

    assert observation.predictions_total == 2
    assert observation.outcomes_total == 2
    assert observation.resolved_predictions == 1
    assert observation.unresolved_predictions == 1
    assert observation.duplicate_outcomes == 1
    assert observation.mean_prediction_confidence == 0.6
    assert observation.assessment_counts["partially_confirmed"] == 1
    assert observation.assessment_counts["contradicted"] == 0
    assert observation.error_class_counts["partial"] == 1
    assert observation.mean_confidence_weighted_error == 0.4
    assert observation.filters == {"project": "Project A"}
    assert second.id != first.id


def test_observe_filters_prediction_population(learning) -> None:
    service, _memory, _repository = learning
    start = _recent_start()

    service.record_prediction(
        expected_outcome="Project A prediction.",
        confidence=0.7,
        session_id="session-a",
        event_time=start,
        agent="agent-a",
        project="Project A",
        topic="release",
    )
    service.record_prediction(
        expected_outcome="Project B prediction.",
        confidence=0.9,
        session_id="session-b",
        event_time=start,
        agent="agent-b",
        project="Project B",
        topic="release",
    )

    observation = service.observe(
        session_id="session-a",
        agent="agent-a",
        project="Project A",
        topic="release",
    )

    assert observation.predictions_total == 1
    assert observation.unresolved_predictions == 1
    assert observation.mean_prediction_confidence == 0.7
    assert observation.filters == {
        "session_id": "session-a",
        "agent": "agent-a",
        "project": "Project A",
        "topic": "release",
    }


def test_observe_marks_possible_truncation(learning) -> None:
    service, _memory, _repository = learning
    service.record_prediction(
        expected_outcome="One prediction.",
        confidence=0.5,
        session_id="session-1",
        event_time=_recent_start(),
    )

    observation = service.observe(limit=1)

    assert observation.may_be_truncated is True
    assert observation.sample_limit == 1


def test_observe_rejects_invalid_limit(learning) -> None:
    service, _memory, _repository = learning

    with pytest.raises(ValueError, match="between 1 and 10000"):
        service.observe(limit=0)


def test_calibration_samples_use_latest_outcome_and_exclude_indeterminate(
    learning,
) -> None:
    service, _memory, _repository = learning
    start = _recent_start()

    first = service.record_prediction(
        expected_outcome="First prediction.",
        confidence=0.8,
        session_id="session-1",
        event_time=start,
        agent="agent-a",
        project="Project A",
    )
    second = service.record_prediction(
        expected_outcome="Second prediction.",
        confidence=0.4,
        session_id="session-1",
        event_time=start + timedelta(minutes=1),
        agent="agent-a",
        project="Project A",
    )
    service.record_outcome(
        prediction_id=first.id,
        observed_outcome="Initial contradiction.",
        assessment="contradicted",
        event_time=start + timedelta(minutes=2),
    )
    service.record_outcome(
        prediction_id=first.id,
        observed_outcome="Later partial confirmation.",
        assessment="partially_confirmed",
        event_time=start + timedelta(minutes=3),
    )
    service.record_outcome(
        prediction_id=second.id,
        observed_outcome="Not enough evidence.",
        assessment="indeterminate",
        event_time=start + timedelta(minutes=4),
    )

    samples, excluded_indeterminate, may_be_incomplete = (
        service.calibration_samples(project="Project A")
    )

    assert samples == [{"confidence": 0.8, "empirical_score": 0.5}]
    assert excluded_indeterminate == 1
    assert may_be_incomplete is False


def test_pending_lists_only_unresolved_predictions_in_time_order(learning) -> None:
    service, _memory, _repository = learning
    start = _recent_start()

    first = service.record_prediction(
        expected_outcome="First unresolved prediction.",
        confidence=0.6,
        session_id="session-1",
        event_time=start,
        agent="agent-a",
        project="Project A",
        topic="validation",
    )
    resolved = service.record_prediction(
        expected_outcome="Resolved prediction.",
        confidence=0.8,
        session_id="session-1",
        event_time=start + timedelta(minutes=1),
        agent="agent-a",
        project="Project A",
        topic="validation",
    )
    second = service.record_prediction(
        expected_outcome="Second unresolved prediction.",
        confidence=0.7,
        session_id="session-1",
        event_time=start + timedelta(minutes=2),
        agent="agent-a",
        project="Project A",
        topic="validation",
    )
    service.record_outcome(
        prediction_id=resolved.id,
        observed_outcome="Resolved.",
        assessment="confirmed",
        event_time=start + timedelta(minutes=3),
    )

    pending = service.pending(project="Project A")

    assert [item.prediction_id for item in pending.items] == [first.id, second.id]
    assert pending.returned == 2
    assert pending.may_be_incomplete is False
    assert pending.filters == {"project": "Project A"}


def test_pending_respects_filters_and_result_limit(learning) -> None:
    service, _memory, _repository = learning
    start = _recent_start()

    service.record_prediction(
        expected_outcome="Agent A prediction 1.",
        confidence=0.6,
        session_id="session-a",
        event_time=start,
        agent="agent-a",
        project="Project A",
        topic="release",
    )
    service.record_prediction(
        expected_outcome="Agent A prediction 2.",
        confidence=0.7,
        session_id="session-a",
        event_time=start + timedelta(minutes=1),
        agent="agent-a",
        project="Project A",
        topic="release",
    )
    service.record_prediction(
        expected_outcome="Agent B prediction.",
        confidence=0.9,
        session_id="session-b",
        event_time=start,
        agent="agent-b",
        project="Project B",
        topic="release",
    )

    pending = service.pending(
        session_id="session-a",
        agent="agent-a",
        project="Project A",
        topic="release",
        limit=1,
    )

    assert pending.returned == 1
    assert pending.items[0].session_id == "session-a"
    assert pending.items[0].agent == "agent-a"
    assert pending.filters == {
        "session_id": "session-a",
        "agent": "agent-a",
        "project": "Project A",
        "topic": "release",
    }


def test_pending_marks_incomplete_when_scan_limit_is_reached(learning) -> None:
    service, _memory, _repository = learning
    service.record_prediction(
        expected_outcome="One prediction.",
        confidence=0.5,
        session_id="session-1",
        event_time=_recent_start(),
    )

    pending = service.pending(scan_limit=1)

    assert pending.may_be_incomplete is True
    assert pending.scan_limit == 1


def test_pending_rejects_invalid_limits(learning) -> None:
    service, _memory, _repository = learning

    with pytest.raises(ValueError, match="pending limit"):
        service.pending(limit=0)
    with pytest.raises(ValueError, match="scan limit"):
        service.pending(scan_limit=0)


def test_outcome_can_occur_later_than_prediction(learning) -> None:
    service, _memory, _repository = learning
    start = _recent_start()
    prediction = service.record_prediction(
        expected_outcome="The scheduled action will complete.",
        confidence=0.6,
        session_id="session-1",
        event_time=start,
    )

    outcome = service.record_outcome(
        prediction_id=prediction.id,
        observed_outcome="The scheduled action completed.",
        assessment="confirmed",
        event_time=start + timedelta(days=1),
    )

    assert outcome.event_time > prediction.event_time


def test_prediction_rejects_future_event_time(learning) -> None:
    service, _memory, _repository = learning

    with pytest.raises(ValueError, match="must not be in the future"):
        service.record_prediction(
            expected_outcome="Future prediction.",
            confidence=0.5,
            session_id="session-1",
            event_time=utc_now() + timedelta(minutes=30),
        )


def test_prediction_rejects_stale_event_time(learning) -> None:
    service, _memory, _repository = learning

    with pytest.raises(ValueError, match="too old"):
        service.record_prediction(
            expected_outcome="Stale prediction.",
            confidence=0.5,
            session_id="session-1",
            event_time=utc_now() - timedelta(hours=2),
        )


def test_prediction_accepts_near_real_time_event_time(learning) -> None:
    service, _memory, _repository = learning

    record = service.record_prediction(
        expected_outcome="Just-now prediction.",
        confidence=0.5,
        session_id="session-1",
        event_time=utc_now() - timedelta(minutes=30),
    )

    assert record.source == "cognitive_prediction"


def test_prediction_retry_returns_stored_record_even_when_retry_time_is_stale(
    learning,
) -> None:
    service, _memory, repository = learning
    correlation_id = "corr-retry-stale"
    original = service.record_prediction(
        expected_outcome="Retried prediction keeps its prospective evidence.",
        confidence=0.7,
        session_id="session-retry",
        event_time=utc_now() - timedelta(minutes=10),
        agent="agent-a",
        correlation_id=correlation_id,
    )

    # The retry re-sends the same correlation_id with an event_time that is
    # now older than the freshness window. specs/PREDICTION_LEARNING.md says a
    # retry returns the stored Prediction with its original event time.
    retried = service.record_prediction(
        expected_outcome="Retried prediction keeps its prospective evidence.",
        confidence=0.7,
        session_id="session-retry",
        event_time=utc_now() - timedelta(hours=2),
        agent="agent-a",
        correlation_id=correlation_id,
    )

    assert retried.id == original.id
    assert retried.event_time == original.event_time
    assert retried.context["cognition"]["expected_outcome"] == (
        "Retried prediction keeps its prospective evidence."
    )
    assert len(repository.points) == 1


@pytest.mark.parametrize("correlation_id", [None, "corr-new-stale"])
def test_new_stale_prediction_is_still_rejected(learning, correlation_id) -> None:
    service, _memory, repository = learning

    with pytest.raises(ValueError, match="too old"):
        service.record_prediction(
            expected_outcome="Stale prediction without a stored predecessor.",
            confidence=0.5,
            session_id="session-stale",
            event_time=utc_now() - timedelta(hours=2),
            correlation_id=correlation_id,
        )

    assert repository.points == {}
