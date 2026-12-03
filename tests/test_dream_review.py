# SPDX-License-Identifier: MPL-2.0

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import cyberbrain.mcp.server as mcp_server
from cyberbrain.dreaming.audit import DreamRunAuditStore
from cyberbrain.dreaming.gate import CandidateGateResult, DreamGateResult, PromotionDecision
from cyberbrain.dreaming.operations import DreamOperations
from cyberbrain.dreaming.queue import DreamQueue
from cyberbrain.dreaming.reasoner import (
    DreamCandidate,
    DreamReasoningRequest,
    DreamReasoningResult,
    EvidenceItem,
)
from cyberbrain.dreaming.review import DreamReviewResolver
from cyberbrain.tenancy import (
    DeploymentMode,
    IdentityScope,
    OperationClass,
    TrustedIdentityEvidence,
    authority_for_authenticated_scope,
    bind_authority,
    bind_trusted_identity,
)


def _request() -> DreamReasoningRequest:
    now = datetime(2026, 9, 4, 2, 0, tzinfo=UTC)
    return DreamReasoningRequest(
        request_id="req-review",
        session_id="session-review",
        focal_topics=["CyberBrain"],
        session_start=now,
        session_end=now,
        evidence_by_topic={
            "CyberBrain": [
                EvidenceItem(
                    id="11111111-1111-4111-8111-111111111111",
                    record_type="knowledge",
                    content="evidence",
                    score=0.8,
                    event_time=now,
                    metadata={"verification": "unverified"},
                )
            ]
        },
    )


def _result() -> DreamReasoningResult:
    return DreamReasoningResult(
        request_id="req-review",
        candidates=[
            DreamCandidate(
                entity_name="candidate",
                entity_type="lesson",
                summary="summary",
                content="candidate",
                evidence_ids=["11111111-1111-4111-8111-111111111111"],
                confidence=0.7,
                classification="context_dependent",
            )
        ],
    )


def _gate() -> DreamGateResult:
    return DreamGateResult(
        request_id="req-review",
        candidates=[
            CandidateGateResult(
                candidate_index=0,
                decision=PromotionDecision.REVIEW,
                reasoner_confidence=0.7,
                evidence_strength=0.4,
                promotion_confidence=0.5,
                evidence_ids=["11111111-1111-4111-8111-111111111111"],
                reasons=["context_dependent_requires_review"],
            )
        ],
    )


def _prepare_store(tmp_path) -> DreamRunAuditStore:
    store = DreamRunAuditStore(tmp_path / "dreaming.sqlite")
    store.start(dream_run_id="dream-run-review", request=_request())
    store.complete(
        dream_run_id="dream-run-review",
        result=_result(),
        gate=_gate(),
    )
    return store


def test_pending_review_can_be_approved_and_applied(tmp_path) -> None:
    store = _prepare_store(tmp_path)

    pending = store.pending_reviews()
    assert len(pending) == 1
    assert pending[0]["candidate_index"] == 0

    store.resolve_review(
        dream_run_id="dream-run-review",
        candidate_index=0,
        resolution="approved",
        reviewer="human:test",
        reason="evidence inspected",
    )

    assert store.pending_reviews() == []
    resolved = DreamReviewResolver(store).apply(
        dream_run_id="dream-run-review",
        gate=_gate(),
    )
    assert resolved.candidates[0].decision == PromotionDecision.PROMOTE
    assert "human_review_approved" in resolved.candidates[0].reasons


def test_review_rejection_becomes_reject_without_mutating_original_gate(tmp_path) -> None:
    store = _prepare_store(tmp_path)
    original = _gate()

    store.resolve_review(
        dream_run_id="dream-run-review",
        candidate_index=0,
        resolution="rejected",
        reviewer="human:test",
    )
    resolved = DreamReviewResolver(store).apply(
        dream_run_id="dream-run-review",
        gate=original,
    )

    assert original.candidates[0].decision == PromotionDecision.REVIEW
    assert resolved.candidates[0].decision == PromotionDecision.REJECT
    assert "human_review_rejected" in resolved.candidates[0].reasons


_REVIEW_SCOPE = IdentityScope.from_values(
    tenant="tenant-a", user="alice", agent="agent-a",
)
_REVIEW_AUTHORITY = authority_for_authenticated_scope(
    DeploymentMode.MULTI_USER,
    scope=_REVIEW_SCOPE,
    operations=frozenset(OperationClass),
)


def _resolve_via_mcp(monkeypatch, tmp_path, **overrides):
    with bind_authority(_REVIEW_AUTHORITY):
        store = _prepare_store(tmp_path)
    monkeypatch.setattr(mcp_server, "_runtime", SimpleNamespace())
    monkeypatch.setattr(
        mcp_server,
        "_dream_operations",
        DreamOperations(queue=DreamQueue(tmp_path / "queue.sqlite"), audit=store),
    )
    args = {
        "dream_run_id": "dream-run-review",
        "candidate_index": 0,
        "resolution": "rejected",
        "reason": "checked",
        **overrides,
    }
    identity = TrustedIdentityEvidence.from_authentication_boundary(
        scope=_REVIEW_SCOPE,
        authentication_source="unit-test-auth-boundary",
    )
    with bind_authority(_REVIEW_AUTHORITY), bind_trusted_identity(identity):
        result = asyncio.run(mcp_server.call_tool("dream_review_resolve", args))
    return store, json.loads(result[0].text)


def test_mcp_review_rejects_forged_reviewer_without_writing_audit_row(
    tmp_path, monkeypatch,
) -> None:
    store, result = _resolve_via_mcp(monkeypatch, tmp_path, reviewer="mallory")

    assert result["error"]["type"] == "validation_error"
    assert store.review_resolution("dream-run-review", 0) is None
    assert len(store.pending_reviews()) == 1


def test_mcp_review_omitted_reviewer_records_authenticated_principal(
    tmp_path, monkeypatch,
) -> None:
    store, result = _resolve_via_mcp(monkeypatch, tmp_path)

    assert result["reviewer"] == "alice"
    assert store.review_resolution("dream-run-review", 0)["reviewer"] == "alice"
