# SPDX-License-Identifier: MPL-2.0

from datetime import UTC, datetime

from cyberbrain.dreaming.gate import DreamEvidenceGate, PromotionDecision
from cyberbrain.dreaming.reasoner import (
    DreamCandidate,
    DreamReasoningRequest,
    DreamReasoningResult,
    EvidenceItem,
)


def _request() -> DreamReasoningRequest:
    now = datetime(2026, 9, 4, 2, 0, tzinfo=UTC)
    return DreamReasoningRequest(
        request_id="req-gate",
        session_id="session-1",
        focal_topics=["topic"],
        session_start=now,
        session_end=now,
        evidence_by_topic={
            "topic": [
                EvidenceItem(
                    id="e1",
                    record_type="knowledge",
                    content="tested evidence one",
                    score=0.9,
                    event_time=now,
                    metadata={"verification": "tested"},
                ),
                EvidenceItem(
                    id="e2",
                    record_type="episode",
                    content="observed evidence two",
                    score=0.9,
                    event_time=now,
                    metadata={"verification": "observed"},
                ),
                EvidenceItem(
                    id="e3",
                    record_type="knowledge",
                    content="confirmed evidence three",
                    score=0.9,
                    event_time=now,
                    metadata={"verification": "user_confirmed"},
                ),
                EvidenceItem(
                    id="weak",
                    record_type="knowledge",
                    content="weak evidence",
                    score=0.7,
                    event_time=now,
                    metadata={"verification": "unverified"},
                ),
            ]
        },
    )


def _candidate(*, evidence_ids: list[str], classification: str = "new_knowledge") -> DreamCandidate:
    return DreamCandidate(
        entity_name="candidate",
        entity_type="lesson",
        summary="summary",
        content="durable claim",
        evidence_ids=evidence_ids,
        confidence=0.9,
        classification=classification,
    )


def test_gate_promotes_strong_grounded_candidate() -> None:
    result = DreamReasoningResult(
        request_id="req-gate",
        candidates=[_candidate(evidence_ids=["e1", "e2", "e3"])],
    )
    gate = DreamEvidenceGate().evaluate(_request(), result)

    decision = gate.candidates[0]
    assert decision.decision == PromotionDecision.PROMOTE
    assert decision.evidence_strength > 0.8
    assert decision.promotion_confidence > 0.8


def test_gate_sends_weak_candidate_to_review() -> None:
    result = DreamReasoningResult(
        request_id="req-gate",
        candidates=[_candidate(evidence_ids=["weak", "e2"])],
    )
    gate = DreamEvidenceGate().evaluate(_request(), result)

    assert gate.candidates[0].decision == PromotionDecision.REVIEW


def test_gate_rejects_single_evidence_candidate() -> None:
    result = DreamReasoningResult(
        request_id="req-gate",
        candidates=[_candidate(evidence_ids=["e1"])],
    )
    gate = DreamEvidenceGate().evaluate(_request(), result)

    assert gate.candidates[0].decision == PromotionDecision.REJECT
    assert "insufficient_evidence_count" in gate.candidates[0].reasons


def _paraphrase_candidate(*, content: str, evidence_ids: list[str]) -> DreamCandidate:
    return DreamCandidate(
        entity_name="candidate",
        entity_type="lesson",
        summary="summary",
        content=content,
        evidence_ids=evidence_ids,
        confidence=0.9,
        classification="new_knowledge",
    )


def test_gate_merges_paraphrase_duplicates() -> None:
    first = _paraphrase_candidate(
        content=(
            "Final integration verdict is LIMITED_PASS "
            "with executable native acceptance outstanding"
        ),
        evidence_ids=["e1", "e2"],
    )
    second = _paraphrase_candidate(
        content=(
            "Final integration verdict LIMITED_PASS; "
            "executable native acceptance remains outstanding"
        ),
        evidence_ids=["e2", "e3"],
    )
    result = DreamReasoningResult(request_id="req-gate", candidates=[first, second])
    gate = DreamEvidenceGate().evaluate(_request(), result)

    assert "evidence_merged_from_near_duplicate" in gate.candidates[0].reasons
    assert set(gate.candidates[0].evidence_ids) == {"e1", "e2", "e3"}
    assert gate.candidates[1].decision == PromotionDecision.REJECT
    assert "duplicate_candidate_in_run" in gate.candidates[1].reasons


def test_gate_keeps_distinct_claims_separate() -> None:
    first = _paraphrase_candidate(
        content="Git fsck discovered many corrupt loose objects during post-push integrity check",
        evidence_ids=["e1", "e2"],
    )
    second = _paraphrase_candidate(
        content="Pandoc self-contained flag deprecated in favor of embed-resources standalone",
        evidence_ids=["e2", "e3"],
    )
    result = DreamReasoningResult(request_id="req-gate", candidates=[first, second])
    gate = DreamEvidenceGate().evaluate(_request(), result)

    assert "duplicate_candidate_in_run" not in gate.candidates[0].reasons
    assert "duplicate_candidate_in_run" not in gate.candidates[1].reasons


def test_gate_ignores_tiny_strings_for_near_duplicates() -> None:
    first = _paraphrase_candidate(content="all done", evidence_ids=["e1", "e2"])
    second = _paraphrase_candidate(content="all done now", evidence_ids=["e2", "e3"])
    result = DreamReasoningResult(request_id="req-gate", candidates=[first, second])
    gate = DreamEvidenceGate().evaluate(_request(), result)

    assert "duplicate_candidate_in_run" not in gate.candidates[0].reasons
    assert "duplicate_candidate_in_run" not in gate.candidates[1].reasons


def test_gate_rejects_unknown_evidence() -> None:
    result = DreamReasoningResult(
        request_id="req-gate",
        candidates=[_candidate(evidence_ids=["fabricated"])],
    )
    gate = DreamEvidenceGate().evaluate(_request(), result)

    assert gate.candidates[0].decision == PromotionDecision.REJECT
    assert "unknown_evidence_ids" in gate.candidates[0].reasons


def test_gate_forces_context_dependent_to_review() -> None:
    result = DreamReasoningResult(
        request_id="req-gate",
        candidates=[
            _candidate(
                evidence_ids=["e1", "e2", "e3"],
                classification="context_dependent",
            )
        ],
    )
    gate = DreamEvidenceGate().evaluate(_request(), result)

    assert gate.candidates[0].decision == PromotionDecision.REVIEW


def _unverified_request() -> DreamReasoningRequest:
    now = datetime(2026, 9, 4, 2, 0, tzinfo=UTC)
    return DreamReasoningRequest(
        request_id="req-gate",
        session_id="session-1",
        focal_topics=["topic"],
        session_start=now,
        session_end=now,
        evidence_by_topic={
            "topic": [
                EvidenceItem(
                    id="u1", record_type="knowledge", content="one",
                    score=0.9, event_time=now, metadata={},
                ),
                EvidenceItem(
                    id="u2", record_type="episode", content="two",
                    score=0.9, event_time=now, metadata={},
                ),
                EvidenceItem(
                    id="u3", record_type="knowledge", content="three",
                    score=0.9, event_time=now, metadata={},
                ),
            ]
        },
    )


def test_gate_promotes_good_unverified_diverse_candidate() -> None:
    # 3 diverse episodes, no verification, high reasoner confidence: the
    # profile the old formula could never promote (max pc 0.74 < 0.78).
    result = DreamReasoningResult(
        request_id="req-gate",
        candidates=[_candidate(evidence_ids=["u1", "u2", "u3"])],
    )
    gate = DreamEvidenceGate().evaluate(_unverified_request(), result)

    decision = gate.candidates[0]
    assert decision.decision == PromotionDecision.PROMOTE
    assert abs(decision.evidence_strength - 0.70) < 1e-9
    assert abs(decision.promotion_confidence - 0.78) < 1e-9


def test_gate_keeps_thin_high_score_candidate_in_review() -> None:
    # 2 items, one strong: the score clears the threshold (pc 0.77) but the
    # evidence is too thin to promote without review.
    result = DreamReasoningResult(
        request_id="req-gate",
        candidates=[_candidate(evidence_ids=["weak", "e2"])],
    )
    gate = DreamEvidenceGate().evaluate(_request(), result)

    decision = gate.candidates[0]
    assert decision.decision == PromotionDecision.REVIEW
    assert "promotion_requires_broader_or_verified_evidence" in decision.reasons


def test_gate_promotes_two_item_unanimous_strong_candidate() -> None:
    result = DreamReasoningResult(
        request_id="req-gate",
        candidates=[_candidate(evidence_ids=["e1", "e2"])],
    )
    gate = DreamEvidenceGate().evaluate(_request(), result)

    assert gate.candidates[0].decision == PromotionDecision.PROMOTE


def test_gate_keeps_two_unverified_low_confidence_in_review() -> None:
    candidate = DreamCandidate(
        entity_name="candidate",
        entity_type="lesson",
        summary="summary",
        content="durable claim",
        evidence_ids=["u1", "u2"],
        confidence=0.65,
        classification="new_knowledge",
    )
    result = DreamReasoningResult(request_id="req-gate", candidates=[candidate])
    gate = DreamEvidenceGate().evaluate(_unverified_request(), result)

    decision = gate.candidates[0]
    assert decision.decision == PromotionDecision.REVIEW
    assert "promotion_confidence_requires_review" in decision.reasons


def test_gate_unverified_literal_does_not_count_as_verified() -> None:
    # The literal metadata value "unverified" used to inflate the score
    # because it is a non-empty string.
    result = DreamReasoningResult(
        request_id="req-gate",
        candidates=[_candidate(evidence_ids=["weak", "e2"])],
    )
    gate = DreamEvidenceGate().evaluate(_request(), result)

    assert abs(gate.candidates[0].evidence_strength - 0.6833333333333333) < 1e-9


def test_gate_does_not_mutate_input_result() -> None:
    first = _paraphrase_candidate(
        content=(
            "Final integration verdict is LIMITED_PASS "
            "with executable native acceptance outstanding"
        ),
        evidence_ids=["e1", "e2"],
    )
    second = _paraphrase_candidate(
        content=(
            "Final integration verdict LIMITED_PASS; "
            "executable native acceptance remains outstanding"
        ),
        evidence_ids=["e2", "e3"],
    )
    result = DreamReasoningResult(request_id="req-gate", candidates=[first, second])
    DreamEvidenceGate().evaluate(_request(), result)

    assert result.candidates[0].evidence_ids == ["e1", "e2"]
    assert len(result.candidates) == 2
