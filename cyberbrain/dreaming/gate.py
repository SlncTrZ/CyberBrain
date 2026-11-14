# SPDX-License-Identifier: MPL-2.0

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from enum import StrEnum

from cyberbrain.dreaming.reasoner import (
    DreamCandidate,
    DreamReasoningRequest,
    DreamReasoningResult,
    EvidenceItem,
)


class PromotionDecision(StrEnum):
    PROMOTE = "promote"
    REVIEW = "review"
    REJECT = "reject"


# Strong verification levels, strongest first. Shared by the gate score and the
# writeback majority rule so both sides agree on what counts as verified.
STRONG_VERIFICATIONS: tuple[str, ...] = (
    "user_confirmed",
    "tested",
    "observed",
)


@dataclass(frozen=True)
class PromotionPolicy:
    # Calibrated 2026-11-14 from the production audit DB (5,351 decisions):
    # promote 12 (0.22%), review 4,190 (78.3%), reject 1,149 (21.5%).
    # Human review approved only 235/4,015 resolved reviews (5.9%), and the
    # promotion_confidence bucket [0.70, 0.78) was approved 3/434 (0.7%) --
    # so the threshold was NOT simply lowered into that bucket.
    # The old formula capped a 3-episode diverse unverified candidate at
    # 0.35 * 1.0 + 0.65 * 0.60 = 0.74 < 0.78: promotion was unreachable
    # without verified evidence. The new weights/threshold admit exactly
    # that profile, while the eligibility rule in _evaluate_candidate keeps
    # thin evidence (2 items, not all strong-verified) in review:
    #   strength = 0.50*count + 0.30*verification + 0.20*diversity
    #   promotion_confidence = 0.40*reasoner + 0.60*strength
    #   good:   3 diverse unverified, rc 0.90 -> strength 0.70, pc 0.78 PROMOTE
    #   thin:   2 items, 1 strong, rc 0.90 -> strength 0.683, pc 0.77 REVIEW
    #   weak:   2 unverified, rc 0.65 -> strength 0.533, pc 0.58 REVIEW
    #   strong: 3 verified diverse, rc 0.90 -> strength 1.00, pc 0.96 PROMOTE
    promote_threshold: float = 0.75
    review_threshold: float = 0.45
    minimum_evidence_count: int = 2
    near_duplicate_jaccard: float = 0.72
    near_duplicate_min_tokens: int = 5
    strong_verifications: tuple[str, ...] = STRONG_VERIFICATIONS


# Verification levels ranked strongest first. "unverified"/"none"/"" count as
# no verification at all: the literal string "unverified" used to inflate
# verification_score because it is non-empty.
_VERIFICATION_RANK = {"user_confirmed": 3, "tested": 2, "observed": 1}


def _normalized_verification(value: object) -> str:
    text = str(value or "").strip().casefold()
    return "" if text in {"", "unverified", "none"} else text


def verification_score(
    evidence: list[EvidenceItem],
    *,
    strong_verifications: tuple[str, ...] = STRONG_VERIFICATIONS,
) -> float:
    """Proportional verification: (0.7 * strong + 0.3 * verified) / n.

    Strong items count 0.7, merely-verified items 0.3; unverified items dilute
    the score instead of being ignored. Shared by the gate and the writeback
    majority rule so both sides measure verification the same way.
    """
    strong = 0
    verified = 0
    for item in evidence:
        value = _normalized_verification(item.metadata.get("verification"))
        if not value:
            continue
        verified += 1
        if value in strong_verifications:
            strong += 1
    if not evidence:
        return 0.0
    return (0.7 * strong + 0.3 * verified) / len(evidence)


def majority_verification(
    evidence: list[EvidenceItem],
    *,
    strong_verifications: tuple[str, ...] = STRONG_VERIFICATIONS,
) -> str | None:
    """Highest strong verification level attained by a strict majority.

    A single strong item among many no longer upgrades the whole record:
    1-of-5 user_confirmed returns None (the record stays DERIVED), while a
    unanimous or majority-strong set returns its highest level.
    """
    if not evidence:
        return None
    total = len(evidence)
    ranked = sorted(
        strong_verifications,
        key=lambda level: _VERIFICATION_RANK.get(level, 0),
        reverse=True,
    )
    for level in ranked:
        level_rank = _VERIFICATION_RANK.get(level, 0)
        attaining = sum(
            1
            for item in evidence
            if _VERIFICATION_RANK.get(
                _normalized_verification(item.metadata.get("verification")), 0
            )
            >= level_rank
        )
        if attaining * 2 > total:
            return level
    return None


@dataclass(frozen=True)
class CandidateGateResult:
    candidate_index: int
    decision: PromotionDecision
    reasoner_confidence: float
    evidence_strength: float
    promotion_confidence: float
    evidence_ids: list[str]
    reasons: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class DreamGateResult:
    request_id: str
    candidates: list[CandidateGateResult]


class DreamEvidenceGate:
    def __init__(self, policy: PromotionPolicy | None = None) -> None:
        self._policy = policy or PromotionPolicy()

    def evaluate(
        self,
        request: DreamReasoningRequest,
        result: DreamReasoningResult,
    ) -> DreamGateResult:
        if result.request_id != request.request_id:
            raise ValueError("Dream result request_id does not match request")

        evidence_by_id = {
            item.id: item for items in request.evidence_by_topic.values() for item in items
        }
        # Work on a private copy: the caller's result is never mutated. The
        # merged candidates live on in the gate decisions (evidence_ids and
        # re-evaluated confidences); audit/writeback read the static fields
        # (content/summary/classification) from result.candidates, which a
        # merge leaves unchanged.
        candidates = list(result.candidates)
        seen_fingerprints: dict[str, int] = {}
        kept_signatures: dict[int, tuple[str, str, str, bool, str, str]] = {}
        kept_tokens: dict[int, frozenset[str]] = {}
        decisions: list[CandidateGateResult] = []
        for index, candidate in enumerate(candidates):
            fp = self._candidate_fingerprint(candidate, evidence_by_id)
            if fp in seen_fingerprints:
                first_idx = seen_fingerprints[fp]
                first_candidate = candidates[first_idx]
                merged_ids = list(
                    dict.fromkeys(first_candidate.evidence_ids + list(candidate.evidence_ids))
                )
                merged_candidate = DreamCandidate(
                    entity_name=first_candidate.entity_name,
                    entity_type=first_candidate.entity_type,
                    summary=first_candidate.summary,
                    content=first_candidate.content,
                    evidence_ids=merged_ids,
                    confidence=max(first_candidate.confidence, candidate.confidence),
                    classification=first_candidate.classification,
                    negative_knowledge=first_candidate.negative_knowledge,
                    context=dict(first_candidate.context),
                )
                candidates[first_idx] = merged_candidate

                reevaluated = self._evaluate_candidate(first_idx, merged_candidate, evidence_by_id)
                reasons = list(reevaluated.reasons)
                if "evidence_merged_from_duplicate" not in reasons:
                    reasons.append("evidence_merged_from_duplicate")

                decisions[first_idx] = CandidateGateResult(
                    candidate_index=first_idx,
                    decision=reevaluated.decision,
                    reasoner_confidence=reevaluated.reasoner_confidence,
                    evidence_strength=reevaluated.evidence_strength,
                    promotion_confidence=reevaluated.promotion_confidence,
                    evidence_ids=merged_ids,
                    reasons=reasons,
                )
                decisions.append(
                    self._result(
                        index,
                        candidate,
                        PromotionDecision.REJECT,
                        0.0,
                        0.0,
                        ["duplicate_candidate_in_run", f"merged_into_index_{first_idx}"],
                    )
                )
                continue
            near_idx = self._near_duplicate_index(
                candidate,
                evidence_by_id,
                kept_signatures,
                kept_tokens,
            )
            if near_idx is not None:
                first_candidate = candidates[near_idx]
                merged_ids = list(
                    dict.fromkeys(first_candidate.evidence_ids + list(candidate.evidence_ids))
                )
                merged_candidate = DreamCandidate(
                    entity_name=first_candidate.entity_name,
                    entity_type=first_candidate.entity_type,
                    summary=first_candidate.summary,
                    content=first_candidate.content,
                    evidence_ids=merged_ids,
                    confidence=max(first_candidate.confidence, candidate.confidence),
                    classification=first_candidate.classification,
                    negative_knowledge=first_candidate.negative_knowledge,
                    context=dict(first_candidate.context),
                )
                candidates[near_idx] = merged_candidate

                reevaluated = self._evaluate_candidate(near_idx, merged_candidate, evidence_by_id)
                reasons = list(reevaluated.reasons)
                if "evidence_merged_from_near_duplicate" not in reasons:
                    reasons.append("evidence_merged_from_near_duplicate")

                decisions[near_idx] = CandidateGateResult(
                    candidate_index=near_idx,
                    decision=reevaluated.decision,
                    reasoner_confidence=reevaluated.reasoner_confidence,
                    evidence_strength=reevaluated.evidence_strength,
                    promotion_confidence=reevaluated.promotion_confidence,
                    evidence_ids=merged_ids,
                    reasons=reasons,
                )
                decisions.append(
                    self._result(
                        index,
                        candidate,
                        PromotionDecision.REJECT,
                        0.0,
                        0.0,
                        ["duplicate_candidate_in_run", f"merged_into_index_{near_idx}"],
                    )
                )
                continue
            seen_fingerprints[fp] = index
            kept_signatures[index], kept_tokens[index] = self._near_duplicate_signature(
                candidate, evidence_by_id
            )
            decisions.append(self._evaluate_candidate(index, candidate, evidence_by_id))
        return DreamGateResult(request_id=request.request_id, candidates=decisions)

    @staticmethod
    def _candidate_fingerprint(
        candidate: DreamCandidate,
        evidence_by_id: dict[str, EvidenceItem],
    ) -> str:
        content_norm = re.sub(
            r"\s+", " ", (candidate.content or candidate.summary or "").casefold().strip()
        )
        # Execution labels differ across passes; semantic context and polarity must agree.
        context = {
            key: value
            for key, value in candidate.context.items()
            if key not in {"task_id", "reasoning_section"}
        }
        partitions = set()
        unknown = []
        for evidence_id in candidate.evidence_ids:
            item = evidence_by_id.get(evidence_id)
            if item is None:
                unknown.append(evidence_id)
                continue
            metadata = item.metadata
            evidence_context = metadata.get("context") or {}
            domain = metadata.get("domain")
            if domain is None and isinstance(evidence_context, dict):
                domain = evidence_context.get("legacy_domain") or evidence_context.get("domain")
            partitions.add(
                json.dumps(
                    [metadata.get(key) for key in ("tenant", "user", "agent", "project")]
                    + [domain],
                    sort_keys=True,
                    ensure_ascii=False,
                )
            )
        return json.dumps(
            [
                content_norm,
                candidate.entity_type.casefold().strip(),
                candidate.classification.casefold().strip(),
                candidate.negative_knowledge,
                context,
                sorted(partitions),
                sorted(set(unknown)),
            ],
            sort_keys=True,
            ensure_ascii=False,
        )

    def _near_duplicate_signature(
        self,
        candidate: DreamCandidate,
        evidence_by_id: dict[str, EvidenceItem],
    ) -> tuple[tuple[str, str, str, bool, str, str], frozenset[str]]:
        text = (candidate.content or candidate.summary or "").casefold().strip()
        tokens = frozenset(re.findall(r"[a-z0-9]+", text))
        context = {
            key: value
            for key, value in candidate.context.items()
            if key not in {"task_id", "reasoning_section"}
        }
        partitions: list[str] = []
        unknown: list[str] = []
        for evidence_id in candidate.evidence_ids:
            item = evidence_by_id.get(evidence_id)
            if item is None:
                unknown.append(evidence_id)
                continue
            metadata = item.metadata
            evidence_context = metadata.get("context") or {}
            domain = metadata.get("domain")
            if domain is None and isinstance(evidence_context, dict):
                domain = evidence_context.get("legacy_domain") or evidence_context.get("domain")
            partitions.append(
                json.dumps(
                    [metadata.get(key) for key in ("tenant", "user", "agent", "project")]
                    + [domain],
                    sort_keys=True,
                    ensure_ascii=False,
                )
            )
        signature = (
            candidate.entity_type.casefold().strip(),
            candidate.classification.casefold().strip(),
            json.dumps(context, sort_keys=True, ensure_ascii=False),
            bool(candidate.negative_knowledge),
            json.dumps(sorted(partitions), ensure_ascii=False),
            json.dumps(sorted(set(unknown)), ensure_ascii=False),
        )
        return signature, tokens

    def _near_duplicate_index(
        self,
        candidate: DreamCandidate,
        evidence_by_id: dict[str, EvidenceItem],
        kept_signatures: dict[int, tuple[str, str, str, bool, str, str]],
        kept_tokens: dict[int, frozenset[str]],
    ) -> int | None:
        signature, tokens = self._near_duplicate_signature(candidate, evidence_by_id)
        if len(tokens) < self._policy.near_duplicate_min_tokens:
            return None
        for index, kept_signature in kept_signatures.items():
            if kept_signature != signature:
                continue
            kept = kept_tokens[index]
            if len(kept) < self._policy.near_duplicate_min_tokens:
                continue
            union = tokens | kept
            if not union:
                continue
            jaccard = len(tokens & kept) / len(union)
            if jaccard >= self._policy.near_duplicate_jaccard:
                return index
        return None

    def _evaluate_candidate(
        self,
        index: int,
        candidate: DreamCandidate,
        evidence_by_id: dict[str, EvidenceItem],
    ) -> CandidateGateResult:
        reasons: list[str] = []
        evidence = []
        unknown = []
        for evidence_id in candidate.evidence_ids:
            item = evidence_by_id.get(evidence_id)
            if item is None:
                unknown.append(evidence_id)
            else:
                evidence.append(item)

        if unknown:
            reasons.append("unknown_evidence_ids")
            return self._result(
                index,
                candidate,
                PromotionDecision.REJECT,
                0.0,
                0.0,
                reasons,
            )

        if len(evidence) < self._policy.minimum_evidence_count:
            reasons.append("insufficient_evidence_count")
            return self._result(
                index,
                candidate,
                PromotionDecision.REJECT,
                0.0,
                0.0,
                reasons,
            )

        if candidate.classification == "insufficient_evidence":
            reasons.append("reasoner_classified_insufficient_evidence")
            return self._result(
                index,
                candidate,
                PromotionDecision.REJECT,
                self._evidence_strength(evidence),
                0.0,
                reasons,
            )

        evidence_strength = self._evidence_strength(evidence)
        promotion_confidence = self._promotion_confidence(
            candidate.confidence,
            evidence_strength,
        )

        if candidate.classification in {"contradiction", "true_contradiction"}:
            reasons.append("contradiction_requires_review")
            decision = PromotionDecision.REVIEW
        elif candidate.classification == "context_dependent":
            reasons.append("context_dependent_requires_review")
            decision = PromotionDecision.REVIEW
        elif promotion_confidence >= self._policy.promote_threshold:
            # A high score alone is not enough: promotion needs either breadth
            # (3+ evidence items) or unanimous strong verification (2 items,
            # both strong-verified). Two thin items -- even with one strong --
            # stay in review however confident the reasoner is.
            strong_count = sum(
                1
                for item in evidence
                if _normalized_verification(item.metadata.get("verification"))
                in self._policy.strong_verifications
            )
            if len(evidence) >= 3 or strong_count == len(evidence):
                reasons.append("promotion_threshold_met")
                decision = PromotionDecision.PROMOTE
            else:
                reasons.append("promotion_requires_broader_or_verified_evidence")
                decision = PromotionDecision.REVIEW
        elif promotion_confidence >= self._policy.review_threshold:
            reasons.append("promotion_confidence_requires_review")
            decision = PromotionDecision.REVIEW
        else:
            reasons.append("promotion_confidence_too_low")
            decision = PromotionDecision.REJECT

        return self._result(
            index,
            candidate,
            decision,
            evidence_strength,
            promotion_confidence,
            reasons,
        )

    def _evidence_strength(self, evidence: list[EvidenceItem]) -> float:
        count_score = min(1.0, len({item.id for item in evidence}) / 3.0)
        source_diversity = len({item.record_type for item in evidence})
        diversity_score = min(1.0, source_diversity / 2.0)
        score = (
            0.50 * count_score
            + 0.30
            * verification_score(
                evidence, strong_verifications=self._policy.strong_verifications
            )
            + 0.20 * diversity_score
        )
        return max(0.0, min(1.0, score))

    @staticmethod
    def _promotion_confidence(reasoner_confidence: float, evidence_strength: float) -> float:
        confidence = max(0.0, min(1.0, reasoner_confidence))
        return max(0.0, min(1.0, 0.40 * confidence + 0.60 * evidence_strength))

    @staticmethod
    def _result(
        index: int,
        candidate: DreamCandidate,
        decision: PromotionDecision,
        evidence_strength: float,
        promotion_confidence: float,
        reasons: list[str],
    ) -> CandidateGateResult:
        return CandidateGateResult(
            candidate_index=index,
            decision=decision,
            reasoner_confidence=candidate.confidence,
            evidence_strength=evidence_strength,
            promotion_confidence=promotion_confidence,
            evidence_ids=list(candidate.evidence_ids),
            reasons=list(reasons),
        )
