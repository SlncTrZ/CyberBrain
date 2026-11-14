# SPDX-License-Identifier: MPL-2.0
"""Bounded Salience advisory seam for already-authorized candidate sets."""

from __future__ import annotations

from dataclasses import dataclass

from .models import SalienceAssessment, SalienceInput
from .policy import REVIEWED_SALIENCE_POLICY, SALIENCE_POLICY_VERSION
from .scorer import SalienceScorer


class SalienceScopeError(ValueError):
    """Raised when candidates cross an authorization/scope boundary."""


def _normalize_scope_values(values: str | tuple[str, ...] | list[str] | None) -> tuple[str, ...]:
    if values is None:
        return ()
    if isinstance(values, str):
        values = (values,)
    cleaned = sorted({value.strip() for value in values if value.strip()})
    return tuple(cleaned)


def build_scope_marker(
    *,
    project: str | tuple[str, ...] | list[str] | None = None,
    tenant: str | tuple[str, ...] | list[str] | None = None,
    user: str | tuple[str, ...] | list[str] | None = None,
    agent: str | tuple[str, ...] | list[str] | None = None,
    session: str | tuple[str, ...] | list[str] | None = None,
) -> str:
    """Build a canonical scope marker from explicit scope dimensions.

    Callers that stamp one call-level marker on every candidate make the
    same-scope check vacuous: the marker is constant within the call, so a
    cross-scope candidate set can never be detected. Build the marker from
    the candidate's own scope dimensions instead (project/tenant/user/
    agent/session) so mismatches are visible to :meth:`SalienceAdvisor.assess`.
    Dimensions are rendered in a fixed order with sorted values, so equal
    scopes always render equal markers. No dimension set means single-owner.
    """
    parts = []
    for key, values in (
        ("tenant", tenant),
        ("user", user),
        ("agent", agent),
        ("project", project),
        ("session", session),
    ):
        normalized = _normalize_scope_values(values)
        if normalized:
            parts.append(f"{key}={','.join(normalized)}")
    return "|".join(parts) if parts else "single_owner"


def _effective_scope(candidate: SalienceCandidate) -> str:
    """Scope identity used for the same-scope check.

    Structured ``scope_dimensions`` win when present (rendered canonically,
    so dimension order and value order cannot hide a mismatch); otherwise
    the opaque ``scope_marker`` string is used, preserving the legacy
    behaviour for callers that do not know the dimensions.
    """
    if candidate.scope_dimensions:
        parts = [
            f"{key}={','.join(_normalize_scope_values(values))}"
            for key, values in sorted(candidate.scope_dimensions)
            if _normalize_scope_values(values)
        ]
        if parts:
            return "|".join(parts)
    return candidate.scope_marker


@dataclass(frozen=True, slots=True)
class SalienceCandidate:
    candidate_id: str
    scope_marker: str
    signals: SalienceInput
    # Explicit per-candidate scope dimensions, as (dimension, values) pairs
    # (e.g. (("project", ("alpha",)), ("agent", ("agent-a",)))). When
    # present they define the candidate's effective scope and take precedence
    # over the opaque ``scope_marker`` string, so a caller that stamps one
    # constant marker on a whole call cannot hide a cross-scope mix. Callers
    # that do not know the dimensions leave this empty and keep the legacy
    # string-marker comparison.
    scope_dimensions: tuple[tuple[str, tuple[str, ...]], ...] = ()

    def __post_init__(self) -> None:
        if not self.candidate_id.strip():
            raise ValueError("salience candidate_id must not be empty")
        if not self.scope_marker.strip():
            raise ValueError("salience scope_marker must not be empty")
        for key, values in self.scope_dimensions:
            if not key.strip():
                raise ValueError("salience scope dimension must not be empty")
            if not values or any(not value.strip() for value in values):
                raise ValueError("salience scope dimension values must not be empty")


@dataclass(frozen=True, slots=True)
class CandidateSalienceAssessment:
    candidate_id: str
    assessment: SalienceAssessment


@dataclass(frozen=True, slots=True)
class SalienceAdvisory:
    policy_version: str
    assessments: tuple[CandidateSalienceAssessment, ...]
    priority_order: tuple[str, ...]


class SalienceAdvisor:
    """Assess same-scope candidates without mutating or authorizing anything."""

    def __init__(
        self,
        *,
        scorer: SalienceScorer | None = None,
        policy_version: str = SALIENCE_POLICY_VERSION,
    ) -> None:
        self._scorer = scorer or SalienceScorer(REVIEWED_SALIENCE_POLICY)
        normalized_version = policy_version.strip()
        if not normalized_version:
            raise ValueError("salience policy_version must not be empty")
        self._policy_version = normalized_version

    def assess(
        self, candidates: tuple[SalienceCandidate, ...] | list[SalienceCandidate]
    ) -> SalienceAdvisory:
        ordered_candidates = tuple(candidates)
        if not ordered_candidates:
            return SalienceAdvisory(self._policy_version, (), ())

        candidate_ids = [candidate.candidate_id for candidate in ordered_candidates]
        if len(candidate_ids) != len(set(candidate_ids)):
            raise ValueError("salience candidate IDs must be unique within one advisory set")

        scopes = {_effective_scope(candidate) for candidate in ordered_candidates}
        if len(scopes) != 1:
            raise SalienceScopeError("salience candidates must share one authorized scope")

        assessments = tuple(
            CandidateSalienceAssessment(
                candidate.candidate_id, self._scorer.assess(candidate.signals)
            )
            for candidate in ordered_candidates
        )
        indexed = list(enumerate(assessments))
        indexed.sort(key=lambda item: (-item[1].assessment.score, item[0]))
        priority_order = tuple(item.candidate_id for _index, item in indexed)
        return SalienceAdvisory(self._policy_version, assessments, priority_order)
