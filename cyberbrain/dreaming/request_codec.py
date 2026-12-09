# SPDX-License-Identifier: MPL-2.0
"""Dream reasoning request codec: one persisted snapshot, one task identity.

A crashed Dream run may only resume safely if it reasons over the *same*
evidence and therefore the *same* task IDs: completed micro-tasks are cached in
the reason-task inbox under `task_id`, and a fresh request would orphan them and
pay for every task again. This module is the single serialization boundary for
that snapshot, so the worker and the inbox cannot drift apart.

The wire shape is unchanged from the original inbox registration; parsing is
strict so a corrupt or incompatible snapshot fails closed instead of quietly
dreaming different evidence.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime
from typing import Any

from cyberbrain.dreaming.reasoner import DreamReasoningRequest, EvidenceItem


def dream_run_id_for_request(request_id: str) -> str:
    """Stable audit run identity for one reasoning request.

    Retrying a crashed run must extend the same audited run, not add a second
    one: the audit store already treats ``request_id`` as unique, so deriving
    the run ID from it keeps both stores in agreement even when the crash lands
    between evaluation and the stage checkpoint write.
    """
    value = request_id.strip()
    if not value:
        raise ValueError("request_id must not be empty")
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"cyberbrain:dream_run:{value}"))


def serialize_evidence(item: EvidenceItem) -> dict[str, Any]:
    return {
        "id": item.id,
        "record_type": item.record_type,
        "content": item.content,
        "score": item.score,
        "event_time": item.event_time.isoformat() if item.event_time else None,
        "metadata": dict(item.metadata),
    }


def serialize_request(request: DreamReasoningRequest) -> dict[str, Any]:
    return {
        "request_id": request.request_id,
        "session_id": request.session_id,
        "focal_topics": list(request.focal_topics),
        "session_start": request.session_start.isoformat(),
        "session_end": request.session_end.isoformat(),
        "instructions_version": request.instructions_version,
        "evidence_by_topic": {
            topic: [serialize_evidence(item) for item in evidence]
            for topic, evidence in request.evidence_by_topic.items()
        },
    }


def request_snapshot_json(request: DreamReasoningRequest) -> str:
    return json.dumps(serialize_request(request), ensure_ascii=False, sort_keys=True)


def parse_request(raw: str | dict[str, Any]) -> DreamReasoningRequest:
    value = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(value, dict):
        raise ValueError("dream request snapshot must be a JSON object")
    request_id = str(value.get("request_id") or "").strip()
    session_id = str(value.get("session_id") or "").strip()
    if not request_id or not session_id:
        raise ValueError("dream request snapshot is missing request_id or session_id")
    topics = value.get("focal_topics")
    if not isinstance(topics, list) or not all(isinstance(topic, str) for topic in topics):
        raise ValueError("dream request snapshot has invalid focal_topics")
    evidence_raw = value.get("evidence_by_topic")
    if not isinstance(evidence_raw, dict):
        raise ValueError("dream request snapshot has invalid evidence_by_topic")
    evidence_by_topic: dict[str, list[EvidenceItem]] = {}
    for topic, items in evidence_raw.items():
        if not isinstance(items, list):
            raise ValueError("dream request snapshot has invalid evidence list")
        evidence_by_topic[str(topic)] = [_parse_evidence(item) for item in items]
    return DreamReasoningRequest(
        request_id=request_id,
        session_id=session_id,
        focal_topics=list(topics),
        session_start=_parse_time(value.get("session_start"), "session_start"),
        session_end=_parse_time(value.get("session_end"), "session_end"),
        evidence_by_topic=evidence_by_topic,
        instructions_version=str(value.get("instructions_version") or "1"),
    )


def evidence_digest(request: DreamReasoningRequest) -> str:
    """Stable identity of the evidence set a run reasons over."""
    payload = {
        "topics": list(request.focal_topics),
        "instructions_version": request.instructions_version,
        "evidence": {
            topic: sorted(item.id for item in items)
            for topic, items in sorted(request.evidence_by_topic.items())
        },
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _parse_evidence(raw: Any) -> EvidenceItem:
    if not isinstance(raw, dict):
        raise ValueError("dream request snapshot has invalid evidence entry")
    evidence_id = str(raw.get("id") or "").strip()
    if not evidence_id:
        raise ValueError("dream request snapshot has evidence without an id")
    metadata = raw.get("metadata") or {}
    if not isinstance(metadata, dict):
        raise ValueError("dream request snapshot has invalid evidence metadata")
    score = raw.get("score")
    return EvidenceItem(
        id=evidence_id,
        record_type=str(raw.get("record_type") or ""),
        content=str(raw.get("content") or ""),
        score=float(score) if score is not None else None,
        event_time=(
            _parse_time(raw.get("event_time"), "event_time")
            if raw.get("event_time")
            else None
        ),
        metadata=dict(metadata),
    )


def _parse_time(raw: Any, field: str) -> datetime:
    if not isinstance(raw, str):
        raise ValueError(f"dream request snapshot has invalid {field}")
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"dream request snapshot has invalid {field}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"dream request snapshot {field} must be timezone-aware")
    return parsed.astimezone(UTC)
