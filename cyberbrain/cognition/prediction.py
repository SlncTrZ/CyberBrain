# SPDX-License-Identifier: MPL-2.0
"""Prediction/outcome learning primitives backed by canonical Episodic Memory."""

from __future__ import annotations

import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from pydantic import BaseModel, ConfigDict, Field, field_validator

from cyberbrain.cognition.coordination import prediction_write_guard
from cyberbrain.memory.service import MemoryService
from cyberbrain.schemas.models import EpisodeRecord, IdentityTrust, utc_now
from cyberbrain.storage.base import PointRepository
from cyberbrain.tenancy import current_authority, normalize_identifier
from cyberbrain.tenancy.enforcement import TenancyOperation
from cyberbrain.tenancy.runtime import enforce_operation, scope_conditions, scoped_values

# A prediction must be recorded near real-time: its event_time is evidence
# that the prediction preceded the outcome. A future timestamp (beyond a
# small clock-skew allowance) or a stale one is a retrospective
# reconstruction, not a prediction, and must be rejected.
_PREDICTION_FUTURE_SKEW = timedelta(minutes=5)
_PREDICTION_MAX_AGE = timedelta(hours=1)


class PredictionAssessment(StrEnum):
    CONFIRMED = "confirmed"
    PARTIALLY_CONFIRMED = "partially_confirmed"
    CONTRADICTED = "contradicted"
    INDETERMINATE = "indeterminate"


class PredictionErrorClass(StrEnum):
    NONE = "none"
    PARTIAL = "partial"
    FULL = "full"
    INDETERMINATE = "indeterminate"


class PredictionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_outcome: str = Field(min_length=1, max_length=2000)
    confidence: float = Field(ge=0.0, le=1.0)
    action: str | None = Field(default=None, max_length=1000)
    rationale: str | None = Field(default=None, max_length=2000)
    strategy_tags: list[str] = Field(default_factory=list, max_length=16)
    correlation_id: str | None = Field(default=None, max_length=256)

    @field_validator("expected_outcome", "action", "rationale", "correlation_id")
    @classmethod
    def _strip_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            return None
        return normalized

    @field_validator("strategy_tags")
    @classmethod
    def _normalize_strategy_tags(cls, values: list[str]) -> list[str]:
        cleaned = [value.strip() for value in values if value.strip()]
        return list(dict.fromkeys(cleaned))


class OutcomeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    observed_outcome: str = Field(min_length=1, max_length=4000)
    assessment: PredictionAssessment

    @field_validator("observed_outcome")
    @classmethod
    def _strip_observed_outcome(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("observed_outcome must not be empty")
        return normalized


class PredictionObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    predictions_total: int
    outcomes_total: int
    resolved_predictions: int
    unresolved_predictions: int
    duplicate_outcomes: int
    mean_prediction_confidence: float | None
    mean_confidence_weighted_error: float | None
    assessment_counts: dict[str, int]
    error_class_counts: dict[str, int]
    may_be_truncated: bool
    sample_limit: int
    filters: dict[str, str]


class PendingPrediction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prediction_id: UUID
    event_time: datetime
    expected_outcome: str
    confidence: float
    action: str | None
    session_id: str
    channel: str | None
    agent: str | None
    project: str | None
    topic: str | None
    strategy_tags: list[str] = Field(default_factory=list)
    correlation_id: str | None = None


class PendingPredictionList(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[PendingPrediction]
    returned: int
    may_be_incomplete: bool
    scan_limit: int
    filters: dict[str, str]


class PredictionLearningService:
    """Record predictions and later outcomes without granting either truth authority."""

    def __init__(
        self,
        *,
        memory: MemoryService,
        repository: PointRepository,
        episodic_collection: str,
        process_lock_file: str | None = None,
    ) -> None:
        self._memory = memory
        self._repository = repository
        self._episodic_collection = episodic_collection
        self._process_lock_file = process_lock_file

    def record_prediction(
        self,
        *,
        expected_outcome: str,
        confidence: float,
        session_id: str,
        event_time: datetime,
        action: str | None = None,
        rationale: str | None = None,
        channel: str | None = None,
        agent: str | None = None,
        project: str | None = None,
        topic: str | None = None,
        identity_trust: IdentityTrust = IdentityTrust.UNSPECIFIED,
        strategy_tags: list[str] | None = None,
        keywords: list[str] | None = None,
        importance: str | None = None,
        correlation_id: str | None = None,
    ) -> EpisodeRecord:
        data = PredictionInput(
            expected_outcome=expected_outcome,
            confidence=confidence,
            action=action,
            rationale=rationale,
            strategy_tags=strategy_tags or [],
            correlation_id=correlation_id,
        )
        attribution = scoped_values(
            dict(tenant=None, user=None, agent=agent, project=project, session_id=session_id),
            operation=TenancyOperation.MEMORY_WRITE,
        )
        attribution["session_id"] = EpisodeRecord.validate_session_id(attribution["session_id"])
        EpisodeRecord.normalize_episode_time(event_time)
        now = utc_now()
        event_time_utc = event_time.astimezone(UTC)
        if event_time_utc > now + _PREDICTION_FUTURE_SKEW:
            raise ValueError("prediction event_time must not be in the future")
        if data.correlation_id:
            scope_key = json.dumps(
                [
                    attribution[field]
                    for field in ("tenant", "user", "agent", "project", "session_id")
                ]
                + [data.correlation_id],
                ensure_ascii=False,
                separators=(",", ":"),
            )
            prediction_id = uuid5(NAMESPACE_URL, f"cyberbrain:prediction:v2:{scope_key}")
        else:
            prediction_id = uuid4()
        guard = (
            prediction_write_guard(prediction_id, self._process_lock_file)
            if data.correlation_id
            else nullcontext()
        )
        with guard:
            if data.correlation_id:
                if current_authority() is None:
                    point = self._repository.retrieve(
                        self._episodic_collection,
                        point_id=prediction_id,
                    )
                else:
                    # This exact retry lookup is part of the already-authorized write,
                    # including for write-only callers; it never exposes another scope.
                    conditions = [
                        {"key": field, "match": {"value": value}}
                        for field, value in attribution.items()
                        if value is not None
                    ]
                    point = self._repository.retrieve(
                        self._episodic_collection,
                        point_id=prediction_id,
                        qdrant_filter={"must": conditions},
                    )
                if point is not None:
                    record = EpisodeRecord.model_validate(point.get("payload") or {})
                    cognition = self._prediction_cognition(record)
                    if (
                        any(getattr(record, field) != value for field, value in attribution.items())
                        or cognition.get("correlation_id") != data.correlation_id
                        or record.id != prediction_id
                        or record.source != "cognitive_prediction"
                    ):
                        raise ValueError("prediction retry identity or provenance mismatch")
                    return record
            # Only a call that is about to write must be near real-time. An
            # idempotent retry of an already-stored Prediction returns the
            # original record above (specs/PREDICTION_LEARNING.md), even when
            # the retried event_time is now older than the freshness window.
            if event_time_utc < now - _PREDICTION_MAX_AGE:
                raise ValueError(
                    "prediction event_time is too old; "
                    "predictions must be recorded near real-time"
                )
            cognition: dict[str, Any] = {
                "kind": "prediction",
                "prediction_id": str(prediction_id),
                "expected_outcome": data.expected_outcome,
                "confidence": data.confidence,
            }
            if data.action is not None:
                cognition["action"] = data.action
            if data.rationale is not None:
                cognition["rationale"] = data.rationale
            if data.strategy_tags:
                cognition["strategy_tags"] = list(data.strategy_tags)
            if data.correlation_id is not None:
                cognition["correlation_id"] = data.correlation_id

            content = (
                f"Prediction for {data.action}: {data.expected_outcome}"
                if data.action
                else f"Prediction: {data.expected_outcome}"
            )
            return self._memory.store(
                content=content,
                **attribution,
                event_time=event_time,
                channel=channel,
                topic=topic,
                identity_trust=identity_trust,
                keywords=keywords,
                importance=importance,
                source="cognitive_prediction",
                context={"cognition": cognition},
                point_id=prediction_id,
            )

    def record_outcome(
        self,
        *,
        prediction_id: UUID,
        observed_outcome: str,
        assessment: PredictionAssessment | str,
        event_time: datetime,
        required_agent: str | None = None,
    ) -> EpisodeRecord:
        data = OutcomeInput(
            observed_outcome=observed_outcome,
            assessment=PredictionAssessment(assessment),
        )
        prediction = self._load_prediction(prediction_id)
        prediction_cognition = self._prediction_cognition(prediction)
        if required_agent is not None:
            expected_agent = normalize_identifier(required_agent)
            if prediction.agent is None or normalize_identifier(prediction.agent) != expected_agent:
                raise ValueError("prediction agent does not match required trusted agent")
        if event_time.tzinfo is None or event_time.utcoffset() is None:
            raise ValueError("outcome event_time must include a timezone")
        if event_time < prediction.event_time:
            raise ValueError("outcome event_time must not precede prediction event_time")

        confidence = float(prediction_cognition["confidence"])
        error_class, error_value = self._derive_error(
            data.assessment,
            confidence=confidence,
        )
        cognition: dict[str, Any] = {
            "kind": "outcome",
            "prediction_id": str(prediction_id),
            "expected_outcome": str(prediction_cognition["expected_outcome"]),
            "prediction_confidence": confidence,
            "observed_outcome": data.observed_outcome,
            "assessment": data.assessment.value,
            "prediction_error_class": error_class.value,
            "confidence_weighted_error": error_value,
        }
        if prediction_cognition.get("action"):
            cognition["action"] = prediction_cognition["action"]

        return self._memory.store(
            content=f"Outcome: {data.observed_outcome}",
            session_id=prediction.session_id,
            event_time=event_time,
            channel=prediction.channel,
            agent=prediction.agent,
            tenant=prediction.tenant,
            user=prediction.user,
            project=prediction.project,
            topic=prediction.topic,
            identity_trust=prediction.identity_trust,
            keywords=list(prediction.keywords),
            importance=prediction.importance,
            source="cognitive_outcome",
            context={"cognition": cognition},
        )

    def observe(
        self,
        *,
        limit: int = 1000,
        session_id: str | None = None,
        agent: str | None = None,
        project: str | None = None,
        topic: str | None = None,
    ) -> PredictionObservation:
        if not 1 <= limit <= 10000:
            raise ValueError("prediction observation limit must be between 1 and 10000")

        filters = {
            key: value
            for key, value in {
                "session_id": session_id,
                "agent": agent,
                "project": project,
                "topic": topic,
            }.items()
            if value is not None
        }
        predictions = self._scroll_cognition(
            source="cognitive_prediction",
            limit=limit,
            filters=filters,
        )
        outcomes = self._scroll_cognition(
            source="cognitive_outcome",
            limit=limit,
            filters=filters,
        )

        prediction_rows: dict[str, tuple[EpisodeRecord, dict[str, Any]]] = {}
        for record, cognition in predictions:
            prediction_rows[str(record.id)] = (record, cognition)

        latest_outcomes: dict[str, tuple[EpisodeRecord, dict[str, Any]]] = {}
        outcome_counts: dict[str, int] = {}
        for record, cognition in outcomes:
            prediction_id = str(cognition.get("prediction_id") or "")
            if prediction_id not in prediction_rows:
                continue
            outcome_counts[prediction_id] = outcome_counts.get(prediction_id, 0) + 1
            current = latest_outcomes.get(prediction_id)
            if current is None or record.event_time > current[0].event_time:
                latest_outcomes[prediction_id] = (record, cognition)

        confidences = [
            float(cognition["confidence"])
            for _record, cognition in prediction_rows.values()
            if isinstance(cognition.get("confidence"), int | float)
        ]
        weighted_errors: list[float] = []
        assessment_counts = {item.value: 0 for item in PredictionAssessment}
        error_class_counts = {item.value: 0 for item in PredictionErrorClass}

        for _record, cognition in latest_outcomes.values():
            assessment = str(cognition.get("assessment") or "")
            if assessment in assessment_counts:
                assessment_counts[assessment] += 1
            error_class = str(cognition.get("prediction_error_class") or "")
            if error_class in error_class_counts:
                error_class_counts[error_class] += 1
            weighted_error = cognition.get("confidence_weighted_error")
            if isinstance(weighted_error, int | float):
                weighted_errors.append(float(weighted_error))

        resolved = len(latest_outcomes)
        duplicate_outcomes = sum(max(0, count - 1) for count in outcome_counts.values())
        return PredictionObservation(
            predictions_total=len(prediction_rows),
            outcomes_total=len(outcomes),
            resolved_predictions=resolved,
            unresolved_predictions=max(0, len(prediction_rows) - resolved),
            duplicate_outcomes=duplicate_outcomes,
            mean_prediction_confidence=self._mean(confidences),
            mean_confidence_weighted_error=self._mean(weighted_errors),
            assessment_counts=assessment_counts,
            error_class_counts=error_class_counts,
            may_be_truncated=len(predictions) >= limit or len(outcomes) >= limit,
            sample_limit=limit,
            filters=dict(filters),
        )

    def calibration_samples(
        self,
        *,
        limit: int = 1000,
        session_id: str | None = None,
        agent: str | None = None,
        project: str | None = None,
        topic: str | None = None,
    ) -> tuple[list[dict[str, float]], int, bool]:
        if not 1 <= limit <= 10000:
            raise ValueError("calibration sample limit must be between 1 and 10000")

        filters = {
            key: value
            for key, value in {
                "session_id": session_id,
                "agent": agent,
                "project": project,
                "topic": topic,
            }.items()
            if value is not None
        }
        predictions = self._scroll_cognition(
            source="cognitive_prediction",
            limit=limit,
            filters=filters,
        )
        outcomes = self._scroll_cognition(
            source="cognitive_outcome",
            limit=limit,
            filters=filters,
        )

        prediction_confidence = {
            str(record.id): float(cognition["confidence"])
            for record, cognition in predictions
            if isinstance(cognition.get("confidence"), int | float)
        }
        latest_outcomes: dict[str, tuple[EpisodeRecord, dict[str, Any]]] = {}
        for record, cognition in outcomes:
            prediction_id = str(cognition.get("prediction_id") or "")
            if prediction_id not in prediction_confidence:
                continue
            current = latest_outcomes.get(prediction_id)
            if current is None or record.event_time > current[0].event_time:
                latest_outcomes[prediction_id] = (record, cognition)

        empirical_scores = {
            PredictionAssessment.CONFIRMED.value: 1.0,
            PredictionAssessment.PARTIALLY_CONFIRMED.value: 0.5,
            PredictionAssessment.CONTRADICTED.value: 0.0,
        }
        samples: list[dict[str, float]] = []
        excluded_indeterminate = 0
        for _record, cognition in latest_outcomes.values():
            assessment = str(cognition.get("assessment") or "")
            if assessment == PredictionAssessment.INDETERMINATE.value:
                excluded_indeterminate += 1
                continue
            empirical_score = empirical_scores.get(assessment)
            if empirical_score is None:
                continue
            prediction_id = str(cognition.get("prediction_id") or "")
            samples.append(
                {
                    "confidence": prediction_confidence[prediction_id],
                    "empirical_score": empirical_score,
                }
            )

        return (
            samples,
            excluded_indeterminate,
            len(predictions) >= limit or len(outcomes) >= limit,
        )

    def pending(
        self,
        *,
        limit: int = 100,
        session_id: str | None = None,
        agent: str | None = None,
        project: str | None = None,
        topic: str | None = None,
        scan_limit: int = 10000,
    ) -> PendingPredictionList:
        if not 1 <= limit <= 1000:
            raise ValueError("prediction pending limit must be between 1 and 1000")
        if not 1 <= scan_limit <= 10000:
            raise ValueError("prediction pending scan limit must be between 1 and 10000")

        filters = {
            key: value
            for key, value in {
                "session_id": session_id,
                "agent": agent,
                "project": project,
                "topic": topic,
            }.items()
            if value is not None
        }
        predictions = self._scroll_cognition(
            source="cognitive_prediction",
            limit=scan_limit,
            filters=filters,
        )
        outcomes = self._scroll_cognition(
            source="cognitive_outcome",
            limit=scan_limit,
            filters=filters,
        )
        resolved_ids = {
            str(cognition.get("prediction_id") or "")
            for _record, cognition in outcomes
            if cognition.get("prediction_id")
        }

        pending_items: list[PendingPrediction] = []
        for record, cognition in predictions:
            prediction_id = str(record.id)
            if prediction_id in resolved_ids:
                continue
            pending_items.append(
                PendingPrediction(
                    prediction_id=record.id,
                    event_time=record.event_time,
                    expected_outcome=str(cognition["expected_outcome"]),
                    confidence=float(cognition["confidence"]),
                    action=(
                        str(cognition["action"]) if cognition.get("action") is not None else None
                    ),
                    session_id=record.session_id,
                    channel=record.channel,
                    agent=record.agent,
                    project=record.project,
                    topic=record.topic,
                    strategy_tags=list(cognition.get("strategy_tags") or []),
                    correlation_id=(
                        str(cognition["correlation_id"])
                        if cognition.get("correlation_id") is not None
                        else None
                    ),
                )
            )

        pending_items.sort(
            key=lambda item: (item.event_time, str(item.prediction_id)),
        )
        selected = pending_items[:limit]
        return PendingPredictionList(
            items=selected,
            returned=len(selected),
            may_be_incomplete=(
                len(pending_items) > limit
                or len(predictions) >= scan_limit
                or len(outcomes) >= scan_limit
            ),
            scan_limit=scan_limit,
            filters=dict(filters),
        )

    def _scroll_cognition(
        self,
        *,
        source: str,
        limit: int,
        filters: dict[str, str],
    ) -> list[tuple[EpisodeRecord, dict[str, Any]]]:
        plan = enforce_operation(TenancyOperation.MEMORY_SEARCH, filters)
        conditions = [{"key": "source", "match": {"value": source}}, *scope_conditions(plan)]
        conditions.extend({"key": key, "match": {"value": value}} for key, value in filters.items())
        points = self._repository.scroll(
            self._episodic_collection,
            qdrant_filter={"must": conditions},
            limit=limit,
        )
        result: list[tuple[EpisodeRecord, dict[str, Any]]] = []
        expected_kind = "prediction" if source == "cognitive_prediction" else "outcome"
        for point in points:
            payload = point.get("payload") or {}
            try:
                record = EpisodeRecord.model_validate(payload)
            except Exception:
                continue
            cognition = record.context.get("cognition")
            if not isinstance(cognition, dict) or cognition.get("kind") != expected_kind:
                continue
            result.append((record, cognition))
        return result

    @staticmethod
    def _mean(values: list[float]) -> float | None:
        if not values:
            return None
        return round(sum(values) / len(values), 6)

    def _load_prediction(self, prediction_id: UUID) -> EpisodeRecord:
        authority = current_authority()
        if authority is None:
            point = self._repository.retrieve(
                self._episodic_collection,
                point_id=prediction_id,
            )
        else:
            plan = enforce_operation(TenancyOperation.MEMORY_GET)
            point = self._repository.retrieve(
                self._episodic_collection,
                point_id=prediction_id,
                qdrant_filter={"must": scope_conditions(plan)},
            )
        if point is None:
            raise ValueError(f"prediction not found: {prediction_id}")
        payload = point.get("payload") or {}
        try:
            record = EpisodeRecord.model_validate(payload)
        except Exception as exc:
            raise ValueError("prediction record is not a valid canonical episode") from exc
        self._prediction_cognition(record)
        return record

    @staticmethod
    def _prediction_cognition(record: EpisodeRecord) -> dict[str, Any]:
        cognition = record.context.get("cognition")
        if not isinstance(cognition, dict) or cognition.get("kind") != "prediction":
            raise ValueError(f"episode is not a prediction: {record.id}")
        if str(cognition.get("prediction_id") or "") != str(record.id):
            raise ValueError("prediction provenance id does not match episode id")
        expected = str(cognition.get("expected_outcome") or "").strip()
        confidence = cognition.get("confidence")
        if not expected:
            raise ValueError("prediction is missing expected_outcome")
        if not isinstance(confidence, int | float) or not 0 <= float(confidence) <= 1:
            raise ValueError("prediction confidence is invalid")
        return cognition

    @staticmethod
    def _derive_error(
        assessment: PredictionAssessment,
        *,
        confidence: float,
    ) -> tuple[PredictionErrorClass, float | None]:
        if assessment is PredictionAssessment.CONFIRMED:
            return PredictionErrorClass.NONE, 0.0
        if assessment is PredictionAssessment.PARTIALLY_CONFIRMED:
            return PredictionErrorClass.PARTIAL, round(confidence * 0.5, 6)
        if assessment is PredictionAssessment.CONTRADICTED:
            return PredictionErrorClass.FULL, round(confidence, 6)
        return PredictionErrorClass.INDETERMINATE, None
