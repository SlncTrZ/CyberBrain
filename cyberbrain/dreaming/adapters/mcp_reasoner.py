# SPDX-License-Identifier: MPL-2.0

from __future__ import annotations

from typing import Any, Protocol

from cyberbrain.dreaming.reasoner import (
    DreamCandidate,
    DreamReasoner,
    DreamReasoningRequest,
    DreamReasoningResult,
    EvidenceItem,
)


class ReasonerToolInvoker(Protocol):
    def invoke(self, *, tool: str, arguments: dict[str, Any]) -> dict[str, Any]: ...


class MCPReasoner(DreamReasoner):
    def __init__(self, *, invoker: ReasonerToolInvoker, tool: str) -> None:
        self._invoker = invoker
        self._tool = tool

    def reason(self, request: DreamReasoningRequest) -> DreamReasoningResult:
        raw = self._invoker.invoke(
            tool=self._tool,
            arguments=self._serialize_request(request),
        )
        result = self._parse_result(raw)
        if result.request_id != request.request_id:
            raise ValueError("reasoner result request_id does not match the request")
        return result

    @staticmethod
    def _serialize_request(request: DreamReasoningRequest) -> dict[str, Any]:
        return {
            "request_id": request.request_id,
            "session_id": request.session_id,
            "focal_topics": request.focal_topics,
            "session_start": request.session_start.isoformat(),
            "session_end": request.session_end.isoformat(),
            "instructions_version": request.instructions_version,
            "evidence_by_topic": {
                topic: [MCPReasoner._serialize_evidence(item) for item in items]
                for topic, items in request.evidence_by_topic.items()
            },
        }

    @staticmethod
    def _serialize_evidence(item: EvidenceItem) -> dict[str, Any]:
        return {
            "id": item.id,
            "record_type": item.record_type,
            "content": item.content,
            "score": item.score,
            "event_time": item.event_time.isoformat() if item.event_time else None,
            "metadata": item.metadata,
        }

    @staticmethod
    def _parse_result(raw: dict[str, Any]) -> DreamReasoningResult:
        request_id = str(raw.get("request_id", "")).strip()
        if not request_id:
            raise ValueError("reasoner result is missing request_id")

        candidates_raw = raw.get("candidates")
        if not isinstance(candidates_raw, list):
            raise ValueError("reasoner result candidates must be a list")

        candidates: list[DreamCandidate] = []
        for item in candidates_raw:
            if not isinstance(item, dict):
                raise ValueError("reasoner candidate must be an object")
            # Validate the same way the in-process reasoner validates claims:
            # no silent str()/float() coercion of missing or mistyped fields,
            # confidence bounded to [0, 1], and every candidate must cite
            # evidence. A remote reasoner is untrusted input until checked.
            entity_name = MCPReasoner._require_text(item, "entity_name")
            entity_type = MCPReasoner._require_text(item, "entity_type")
            summary = MCPReasoner._require_text(item, "summary")
            content = MCPReasoner._require_text(item, "content")
            classification = MCPReasoner._require_text(item, "classification")
            evidence_ids = item.get("evidence_ids")
            if not isinstance(evidence_ids, list) or not evidence_ids:
                raise ValueError("reasoner candidate must cite evidence")
            if any(
                not isinstance(value, str) or not value.strip()
                for value in evidence_ids
            ):
                raise ValueError("reasoner candidate evidence_ids must be non-empty strings")
            confidence = item.get("confidence")
            if isinstance(confidence, bool) or not isinstance(confidence, int | float):
                raise ValueError("reasoner candidate confidence must be a number")
            if not 0.0 <= float(confidence) <= 1.0:
                raise ValueError("reasoner candidate confidence must be within [0, 1]")
            context = item.get("context")
            if context is not None and not isinstance(context, dict):
                raise ValueError("reasoner candidate context must be an object")
            candidates.append(
                DreamCandidate(
                    entity_name=entity_name,
                    entity_type=entity_type,
                    summary=summary,
                    content=content,
                    evidence_ids=[value.strip() for value in evidence_ids],
                    confidence=float(confidence),
                    classification=classification,
                    negative_knowledge=bool(item.get("negative_knowledge", False)),
                    context=dict(context or {}),
                )
            )

        notes_raw = raw.get("notes", [])
        if not isinstance(notes_raw, list):
            raise ValueError("reasoner result notes must be a list")

        return DreamReasoningResult(
            request_id=request_id,
            candidates=candidates,
            notes=[str(note) for note in notes_raw],
        )

    @staticmethod
    def _require_text(item: dict[str, Any], field: str) -> str:
        value = item.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"reasoner candidate {field} must be a non-empty string")
        return value.strip()
