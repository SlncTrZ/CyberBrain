# SPDX-License-Identifier: MPL-2.0

"""Crash-resume contract for the Dream worker.

The failure these tests encode is a killed worker, not a handled exception: the
job row survives, and the next attempt must continue the *same* reasoning run
instead of rebuilding it from live retrieval, which would mint new task IDs and
re-spend every completed LLM task.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

import pytest

from cyberbrain.dreaming.audit import DreamRunAuditStore
from cyberbrain.dreaming.engine import DreamDryRunResult
from cyberbrain.dreaming.gate import DreamEvidenceGate
from cyberbrain.dreaming.planner import EpisodeSnippet
from cyberbrain.dreaming.promotion import DreamPromotionCoordinator
from cyberbrain.dreaming.queue import DREAM_STAGE_EVALUATED, DREAM_STAGE_PLANNED, DreamQueue
from cyberbrain.dreaming.reasoner import (
    DreamCandidate,
    DreamReasoningRequest,
    DreamReasoningResult,
    EvidenceItem,
)
from cyberbrain.dreaming.request_codec import (
    dream_run_id_for_request,
    evidence_digest,
    parse_request,
    request_snapshot_json,
)
from cyberbrain.dreaming.worker import DreamWorker

_NOW = datetime(2026, 12, 9, 1, 0, tzinfo=UTC)


def _episode(evidence_id: str, content: str = "episode") -> EpisodeSnippet:
    return EpisodeSnippet(content=content, event_time=_NOW, evidence_id=evidence_id)


class _Loader:
    def __init__(self, episodes: list[EpisodeSnippet]) -> None:
        self.episodes = list(episodes)
        self.last_pending_ids: set[str] = set()
        self.status_updates: list[dict] = []

    def load(self, session_id: str) -> list[EpisodeSnippet]:
        self.last_pending_ids = {
            episode.evidence_id for episode in self.episodes if episode.evidence_id
        }
        return list(self.episodes)

    def update_status(self, session_id: str, **kwargs) -> int:  # noqa: ANN003
        self.status_updates.append(kwargs)
        return len(kwargs.get("evidence_ids") or ())


class _Engine:
    def __init__(self) -> None:
        self.prepares = 0
        self.reasoned_request_ids: list[str] = []
        self.fail_reason = False

    def prepare_request(
        self,
        episodes: list[EpisodeSnippet],
        *,
        session_id: str,
        topic_limit: int = 3,
        focal_topics: list[str] | None = None,
    ) -> DreamReasoningRequest:
        self.prepares += 1
        evidence = [
            EvidenceItem(
                id=episode.evidence_id or "",
                record_type="episode",
                content=episode.content,
                score=1.0,
                event_time=episode.event_time,
                metadata={"source": "session_episode", "session_id": session_id},
            )
            for episode in episodes
            if episode.evidence_id
        ]
        return DreamReasoningRequest(
            request_id=f"req-attempt-{self.prepares}",
            session_id=session_id,
            focal_topics=focal_topics or ["CyberBrain"],
            session_start=_NOW,
            session_end=_NOW,
            evidence_by_topic={"CyberBrain": evidence},
        )

    def reason_prepared(self, request: DreamReasoningRequest) -> DreamDryRunResult:
        self.reasoned_request_ids.append(request.request_id)
        if self.fail_reason:
            raise RuntimeError("reasoning crashed")
        evidence_ids = [
            item.id for items in request.evidence_by_topic.values() for item in items
        ]
        result = DreamReasoningResult(
            request_id=request.request_id,
            candidates=[
                DreamCandidate(
                    entity_name="resume_lesson",
                    entity_type="lesson",
                    summary="summary",
                    content="candidate",
                    evidence_ids=evidence_ids,
                    confidence=0.7,
                    classification="new_knowledge",
                )
            ],
        )
        return DreamDryRunResult(request=request, result=result)


class _Writeback:
    def __init__(self, *, fail_times: int = 0) -> None:
        self.calls = 0
        self.fail_times = fail_times
        self.dream_run_ids: list[str] = []
        self.requests: list[DreamReasoningRequest] = []

    def write_and_audit(self, *, request, result, gate, dream_run_id):  # noqa: ANN001, ANN201
        self.calls += 1
        self.dream_run_ids.append(dream_run_id)
        self.requests.append(request)
        if self.calls <= self.fail_times:
            raise RuntimeError("writeback crashed")
        return []


def _build_worker(
    tmp_path,
    *,
    queue: DreamQueue,
    engine: _Engine,
    loader: _Loader,
    writeback: _Writeback,
) -> tuple[DreamWorker, DreamRunAuditStore]:
    audit = DreamRunAuditStore(tmp_path / "audit.sqlite")
    worker = DreamWorker(
        queue=queue,
        session_loader=loader,
        engine=engine,
        promotion=DreamPromotionCoordinator(gate=DreamEvidenceGate(), audit_store=audit),
        writeback=writeback,
    )
    return worker, audit


def test_resume_reuses_the_planned_snapshot_instead_of_replanning(tmp_path) -> None:
    queue = DreamQueue(tmp_path / "queue.sqlite")
    job = queue.enqueue("session-1", ["CyberBrain"])
    engine = _Engine()
    engine.fail_reason = True
    loader = _Loader([_episode("e1"), _episode("e2")])
    worker, _audit = _build_worker(
        tmp_path, queue=queue, engine=engine, loader=loader, writeback=_Writeback(),
    )

    first = worker.process_next()

    assert first is not None and first.status == "failed"
    stage = queue.get_stage(job.id)
    assert stage is not None
    assert stage.stage == DREAM_STAGE_PLANNED
    assert stage.request_id == "req-attempt-1"
    assert stage.evidence_digest == evidence_digest(parse_request(stage.request_json))

    engine.fail_reason = False
    queue.retry(job.id)
    second = worker.process_next()

    assert second is not None and second.status == "processed"
    assert engine.prepares == 1, "resume must not rebuild the reasoning request"
    assert engine.reasoned_request_ids == ["req-attempt-1", "req-attempt-1"]
    assert queue.get_stage(job.id) is None


def test_resume_keeps_one_audit_run_and_one_run_identity(tmp_path) -> None:
    queue = DreamQueue(tmp_path / "queue.sqlite")
    job = queue.enqueue("session-1", ["CyberBrain"])
    engine = _Engine()
    loader = _Loader([_episode("e1")])
    writeback = _Writeback(fail_times=1)
    worker, audit = _build_worker(
        tmp_path, queue=queue, engine=engine, loader=loader, writeback=writeback,
    )

    first = worker.process_next()

    assert first is not None and first.status == "failed"
    assert first.dream_run_id == dream_run_id_for_request("req-attempt-1")
    stage = queue.get_stage(job.id)
    assert stage is not None
    assert stage.stage == DREAM_STAGE_EVALUATED
    assert stage.dream_run_id == first.dream_run_id

    queue.retry(job.id)
    second = worker.process_next()

    assert second is not None and second.status == "processed"
    assert second.dream_run_id == first.dream_run_id
    assert writeback.dream_run_ids == [first.dream_run_id, first.dream_run_id]
    assert audit.get_by_request("req-attempt-1").id == first.dream_run_id
    with sqlite3.connect(tmp_path / "audit.sqlite") as connection:
        runs = connection.execute("SELECT COUNT(*) FROM dream_runs").fetchone()[0]
    assert runs == 1


def test_episode_stored_after_the_snapshot_stays_pending(tmp_path) -> None:
    queue = DreamQueue(tmp_path / "queue.sqlite")
    job = queue.enqueue("session-1", ["CyberBrain"])
    engine = _Engine()
    loader = _Loader([_episode("e1")])
    worker, _audit = _build_worker(
        tmp_path, queue=queue, engine=engine, loader=loader,
        writeback=_Writeback(fail_times=1),
    )

    worker.process_next()
    # A later Episode arrives while the job is failed and awaiting retry.
    loader.episodes.append(_episode("e2", "stored after snapshot"))

    queue.retry(job.id)
    result = worker.process_next()

    assert result is not None and result.status == "processed"
    processed = [
        update for update in loader.status_updates if update["status"].value == "processed"
    ]
    assert len(processed) == 1
    assert processed[0]["evidence_ids"] == {"e1"}


def test_failed_attempt_does_not_fail_evidence_outside_the_snapshot(tmp_path) -> None:
    queue = DreamQueue(tmp_path / "queue.sqlite")
    job = queue.enqueue("session-1", ["CyberBrain"])
    engine = _Engine()
    engine.fail_reason = True
    loader = _Loader([_episode("e1")])
    worker, _audit = _build_worker(
        tmp_path, queue=queue, engine=engine, loader=loader, writeback=_Writeback(),
    )

    worker.process_next()
    loader.episodes.append(_episode("e2", "stored after snapshot"))
    queue.retry(job.id)
    worker.process_next()

    failed = [u for u in loader.status_updates if u["status"].value == "failed"]
    assert len(failed) == 2
    assert failed[-1]["evidence_ids"] == {"e1"}


def test_prune_stages_drops_terminal_checkpoints_only(tmp_path) -> None:
    queue = DreamQueue(tmp_path / "queue.sqlite")
    failed_job = queue.enqueue("session-failed", ["CyberBrain"])
    engine = _Engine()
    engine.fail_reason = True
    loader = _Loader([_episode("e1")])
    worker, _audit = _build_worker(
        tmp_path, queue=queue, engine=engine, loader=loader, writeback=_Writeback(),
    )

    worker.process_next()
    assert queue.get_stage(failed_job.id) is not None

    assert queue.prune_stages() == 1
    assert queue.get_stage(failed_job.id) is None


def test_snapshot_codec_round_trip_and_identity(tmp_path) -> None:
    request = DreamReasoningRequest(
        request_id="req-codec",
        session_id="session-1",
        focal_topics=["CyberBrain", "Dreaming"],
        session_start=_NOW,
        session_end=_NOW,
        evidence_by_topic={
            "CyberBrain": [
                EvidenceItem(
                    id="e1",
                    record_type="episode",
                    content="evidence one",
                    score=0.75,
                    event_time=_NOW,
                    metadata={"project": "CyberBrain", "nested": {"a": 1}},
                ),
                EvidenceItem(
                    id="e2",
                    record_type="knowledge",
                    content="evidence two",
                    score=None,
                    event_time=None,
                ),
            ]
        },
    )

    parsed = parse_request(request_snapshot_json(request))

    assert parsed == request
    assert evidence_digest(parsed) == evidence_digest(request)
    assert dream_run_id_for_request("req-codec") == dream_run_id_for_request("req-codec")
    assert dream_run_id_for_request("req-codec") != dream_run_id_for_request("req-other")


def test_evidence_digest_is_order_insensitive_but_id_sensitive() -> None:
    def build(ids: list[str]) -> DreamReasoningRequest:
        return DreamReasoningRequest(
            request_id="req-digest",
            session_id="session-1",
            focal_topics=["CyberBrain"],
            session_start=_NOW,
            session_end=_NOW,
            evidence_by_topic={
                "CyberBrain": [
                    EvidenceItem(
                        id=value, record_type="episode", content="c", score=1.0,
                        event_time=_NOW,
                    )
                    for value in ids
                ]
            },
        )

    assert evidence_digest(build(["a", "b"])) == evidence_digest(build(["b", "a"]))
    assert evidence_digest(build(["a", "b"])) != evidence_digest(build(["a", "c"]))


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda raw: raw.pop("request_id"), "request_id"),
        (lambda raw: raw.pop("focal_topics"), "focal_topics"),
        (lambda raw: raw["evidence_by_topic"].__setitem__("CyberBrain", [{"id": ""}]), "evidence"),
        (
            lambda raw: raw["evidence_by_topic"]["CyberBrain"][0].__setitem__(
                "event_time", "2026-12-09T01:00:00",
            ),
            "timezone-aware",
        ),
    ],
)
def test_snapshot_parse_fails_closed_on_corruption(mutate, message) -> None:
    request = DreamReasoningRequest(
        request_id="req-corrupt",
        session_id="session-1",
        focal_topics=["CyberBrain"],
        session_start=_NOW,
        session_end=_NOW,
        evidence_by_topic={
            "CyberBrain": [
                EvidenceItem(
                    id="e1", record_type="episode", content="c", score=1.0, event_time=_NOW,
                )
            ]
        },
    )
    raw = request_snapshot_json(request)
    import json

    value = json.loads(raw)
    mutate(value)

    with pytest.raises(ValueError) as excinfo:
        parse_request(value)

    assert message in str(excinfo.value)
