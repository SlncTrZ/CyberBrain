# SPDX-License-Identifier: MPL-2.0
"""Embedding-version drift guard: one collection, one vector space.

A collection written by one embedding model cannot be searched with another:
similarity scores stop being comparable while every query still succeeds.
``ensure_collection`` catches a replacement model with a different vector size,
but a same-dimension replacement passes silently and degrades recall without a
single error. This guard samples stored payloads and fails closed when a
sampled point carries a non-null version other than the configured one.

Points with no recorded version (legacy or non-record payloads) are counted as
unknown, not trusted: the guard never fabricates agreement it cannot prove.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from cyberbrain.core.errors import ConfigurationError, EmbeddingError

DEFAULT_DRIFT_SAMPLE = 256
MAX_DRIFT_SAMPLE = 10_000


class PayloadScrollSource(Protocol):
    def scroll(self, collection: str, *, limit: int = 100) -> list[dict[str, Any]]: ...


@dataclass(frozen=True)
class EmbeddingDriftReport:
    collection: str
    expected_version: str
    sampled: int
    matching: int
    unknown: int
    mismatched_versions: tuple[str, ...]

    @property
    def drifted(self) -> bool:
        return bool(self.mismatched_versions)

    def as_dict(self) -> dict[str, Any]:
        return {
            "collection": self.collection,
            "expected_version": self.expected_version,
            "sampled": self.sampled,
            "matching": self.matching,
            "unknown": self.unknown,
            "mismatched_versions": list(self.mismatched_versions),
        }


def inspect_embedding_versions(
    repository: PayloadScrollSource,
    collection: str,
    *,
    expected_version: str,
    sample_limit: int = DEFAULT_DRIFT_SAMPLE,
) -> EmbeddingDriftReport:
    """Inspect one bounded sample of ``collection`` for version drift."""
    expected = expected_version.strip()
    if not expected:
        raise ConfigurationError("expected embedding version must not be empty")
    if not 1 <= sample_limit <= MAX_DRIFT_SAMPLE:
        raise ConfigurationError(
            f"embedding drift sample must be between 1 and {MAX_DRIFT_SAMPLE}"
        )

    points = repository.scroll(collection, limit=sample_limit)
    matching = 0
    unknown = 0
    mismatched: set[str] = set()
    for point in points:
        payload = point.get("payload") or {}
        stored = str(payload.get("embedding_version") or "").strip()
        if not stored:
            unknown += 1
        elif stored == expected:
            matching += 1
        else:
            mismatched.add(stored)

    return EmbeddingDriftReport(
        collection=collection,
        expected_version=expected,
        sampled=len(points),
        matching=matching,
        unknown=unknown,
        mismatched_versions=tuple(sorted(mismatched)),
    )


def assert_embedding_versions(
    repository: PayloadScrollSource,
    collections: tuple[str, ...],
    *,
    expected_version: str,
    sample_limit: int = DEFAULT_DRIFT_SAMPLE,
) -> tuple[EmbeddingDriftReport, ...]:
    """Fail closed when a canonical collection holds another model's vectors."""
    reports = tuple(
        inspect_embedding_versions(
            repository,
            collection,
            expected_version=expected_version,
            sample_limit=sample_limit,
        )
        for collection in collections
    )
    drifted = [report for report in reports if report.drifted]
    if drifted:
        details = "; ".join(
            f"{report.collection}: stored={list(report.mismatched_versions)} "
            f"expected={report.expected_version} "
            f"(matching={report.matching}, unknown={report.unknown}, "
            f"sampled={report.sampled})"
            for report in drifted
        )
        raise EmbeddingError(
            "embedding version drift detected; stored vectors were produced by a "
            f"different model than the configured one: {details}. "
            "Re-embed the affected collections before serving (see docs/REEMBED_RUNBOOK.md)."
        )
    return reports
