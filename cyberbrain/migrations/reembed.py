# SPDX-License-Identifier: MPL-2.0
"""Offline re-embedding: stage a new vector space, verify it, then cut over.

The startup drift guard refuses to serve a collection written by another
embedding model, so changing `embedding_version` needs a controlled migration:

```text
canonical collection (old vectors)
  → stage: re-embed payload content into <name>__reembed_<fingerprint>
  → validate: same point IDs, same payloads, every version updated
  → cutover: write-control window, copy staged vectors into the canonical name
```

Design rules this module keeps:

- vectors are derived only from stored `content`; nothing is invented, and a
  point without content fails the run instead of being dropped;
- point IDs and payloads are preserved exactly, except `embedding_version`;
- staging is resumable through a checkpoint, because re-embedding is the
  expensive part and a crash must not restart it;
- validation is independent of staging bookkeeping: it re-reads both
  collections and compares content digests, so a half-written stage cannot pass;
- cutover copies vectors (no second embedding pass) and only reports success
  after counts and digests agree again.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID

from cyberbrain.core.errors import StorageError

VERSION_FIELD = "embedding_version"
STAGE_SUFFIX = "__reembed_"
DEFAULT_PAGE_SIZE = 128
MAX_PAGE_SIZE = 256


class ReembedRepository(Protocol):
    def collection_info(self, name: str) -> dict[str, Any] | None: ...

    def ensure_collection(
        self, name: str, *, vector_size: int, distance: str = "Cosine"
    ) -> None: ...

    def delete_collection(self, name: str) -> None: ...

    def scroll_page(
        self,
        collection: str,
        *,
        qdrant_filter: dict[str, Any] | None = None,
        limit: int = 256,
        offset: Any = None,
        with_vector: bool = False,
    ) -> tuple[list[dict[str, Any]], Any]: ...

    def upsert_many(
        self,
        collection: str,
        points: list[tuple[UUID, list[float], dict[str, Any]]],
    ) -> None: ...


class ReembedEmbedding(Protocol):
    @property
    def dimension(self) -> int: ...

    @property
    def version(self) -> str: ...

    def embed(self, text: str) -> list[float]: ...


def staging_collection_name(source: str, embedding_version: str) -> str:
    fingerprint = hashlib.sha256(embedding_version.strip().encode("utf-8")).hexdigest()[:8]
    return f"{source}{STAGE_SUFFIX}{fingerprint}"


def payload_digest(payload: dict[str, Any], *, ignore_version: bool = True) -> str:
    body = dict(payload)
    if ignore_version:
        body.pop(VERSION_FIELD, None)
    encoded = json.dumps(body, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def collection_vector_size(info: dict[str, Any]) -> int | None:
    vectors = ((info.get("config") or {}).get("params") or {}).get("vectors")
    if not isinstance(vectors, dict):
        return None
    size = vectors.get("size")
    return int(size) if isinstance(size, int) else None


def _paginate(
    repository: ReembedRepository,
    collection: str,
    *,
    page_size: int,
    with_vector: bool,
) -> Iterable[list[dict[str, Any]]]:
    offset: Any = None
    while True:
        points, next_offset = repository.scroll_page(
            collection, limit=page_size, offset=offset, with_vector=with_vector,
        )
        if not points:
            return
        yield points
        if next_offset is None:
            return
        offset = next_offset


class ReembedCheckpoint:
    """Resumable staging position, keyed to one (source, target, version) run."""

    def __init__(self, path: str | Path | None) -> None:
        self._path = Path(path) if path is not None else None

    def load(self) -> dict[str, Any] | None:
        if self._path is None or not self._path.exists():
            return None
        try:
            value = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise StorageError(f"re-embed checkpoint is unreadable: {exc}") from exc
        if not isinstance(value, dict):
            raise StorageError("re-embed checkpoint must be a JSON object")
        return value

    def save(self, value: dict[str, Any]) -> None:
        if self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._path.with_suffix(".tmp")
        temporary.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")
        temporary.replace(self._path)


@dataclass(frozen=True)
class ReembedReport:
    source: str
    target: str
    embedding_version: str
    dimension: int
    staged: int
    resumed: bool
    dry_run: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "target": self.target,
            "embedding_version": self.embedding_version,
            "dimension": self.dimension,
            "staged": self.staged,
            "resumed": self.resumed,
            "dry_run": self.dry_run,
        }


class ReembedStager:
    def __init__(
        self,
        *,
        repository: ReembedRepository,
        embedding: ReembedEmbedding,
        checkpoint: ReembedCheckpoint | None = None,
        page_size: int = DEFAULT_PAGE_SIZE,
    ) -> None:
        if not 1 <= page_size <= MAX_PAGE_SIZE:
            raise ValueError(f"page_size must be between 1 and {MAX_PAGE_SIZE}")
        self._repository = repository
        self._embedding = embedding
        self._checkpoint = checkpoint or ReembedCheckpoint(None)
        self._page_size = page_size

    def stage(self, source: str, *, dry_run: bool = False) -> ReembedReport:
        version = self._embedding.version.strip()
        if not version:
            raise ValueError("embedding version must not be empty")
        target = staging_collection_name(source, version)
        if target == source:
            raise ValueError("staging collection collides with the source collection")

        state = self._checkpoint.load()
        resumed = state is not None
        offset: Any = None
        staged = 0
        if state is not None:
            if (
                state.get("source") != source
                or state.get("target") != target
                or state.get("embedding_version") != version
            ):
                # Continuing another run's position would skip points.
                raise StorageError(
                    "re-embed checkpoint belongs to a different source/target/version; "
                    "remove it only after confirming the earlier stage is abandoned"
                )
            offset = state.get("offset")
            staged = int(state.get("staged") or 0)

        if not dry_run:
            self._repository.ensure_collection(target, vector_size=self._embedding.dimension)

        while True:
            points, next_offset = self._repository.scroll_page(
                source, limit=self._page_size, offset=offset, with_vector=False,
            )
            if not points:
                break
            batch: list[tuple[UUID, list[float], dict[str, Any]]] = []
            for point in points:
                point_id = str(point.get("id") or "").strip()
                payload = point.get("payload") or {}
                content = str(payload.get("content") or "").strip()
                if not point_id:
                    raise StorageError(f"source collection {source!r} has a point without an id")
                if not content:
                    # Fail closed: skipping would silently lose a record, and
                    # inventing content is not migration.
                    raise StorageError(
                        f"point {point_id} in {source!r} has no stored content to re-embed; "
                        "resolve this point explicitly before staging"
                    )
                vector = self._embedding.embed(content)
                if len(vector) != self._embedding.dimension:
                    raise StorageError(
                        f"embedding runtime returned {len(vector)} dimensions, "
                        f"expected {self._embedding.dimension}"
                    )
                batch.append((UUID(point_id), vector, {**payload, VERSION_FIELD: version}))
            if not dry_run:
                self._repository.upsert_many(target, batch)
            staged += len(batch)
            self._checkpoint.save({
                "source": source,
                "target": target,
                "embedding_version": version,
                "offset": next_offset,
                "staged": staged,
            })
            if next_offset is None:
                break
            offset = next_offset

        return ReembedReport(
            source=source,
            target=target,
            embedding_version=version,
            dimension=self._embedding.dimension,
            staged=staged,
            resumed=resumed,
            dry_run=dry_run,
        )


@dataclass(frozen=True)
class ReembedValidation:
    source: str
    target: str
    expected_version: str
    compared: int
    reasons: tuple[str, ...] = field(default_factory=tuple)

    @property
    def ok(self) -> bool:
        return not self.reasons

    def as_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "target": self.target,
            "expected_version": self.expected_version,
            "compared": self.compared,
            "ok": self.ok,
            "reasons": list(self.reasons),
        }


def validate_staged(
    repository: ReembedRepository,
    *,
    source: str,
    target: str,
    expected_version: str,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> ReembedValidation:
    """Compare source and staged payloads by point ID; staging never trusts itself."""
    version = expected_version.strip()
    if not version:
        raise ValueError("expected_version must not be empty")
    reasons: list[str] = []
    source_info = repository.collection_info(source)
    target_info = repository.collection_info(target)
    if source_info is None:
        reasons.append("source_missing")
    if target_info is None:
        reasons.append("target_missing")
    if reasons:
        return ReembedValidation(source, target, version, 0, tuple(reasons))

    source_ids: dict[str, str] = {}
    for page in _paginate(repository, source, page_size=page_size, with_vector=False):
        for point in page:
            source_ids[str(point["id"])] = payload_digest(point.get("payload") or {})

    compared = 0
    seen: set[str] = set()
    for page in _paginate(repository, target, page_size=page_size, with_vector=False):
        for point in page:
            point_id = str(point["id"])
            payload = point.get("payload") or {}
            seen.add(point_id)
            expected_digest = source_ids.get(point_id)
            if expected_digest is None:
                reasons.append(f"unexpected_id:{point_id}")
                continue
            if payload_digest(payload) != expected_digest:
                reasons.append(f"payload_mismatch:{point_id}")
                continue
            if str(payload.get(VERSION_FIELD) or "").strip() != version:
                reasons.append(f"version_mismatch:{point_id}")
                continue
            compared += 1

    missing = sorted(set(source_ids) - seen)
    for point_id in missing[:20]:
        reasons.append(f"missing_id:{point_id}")
    if len(source_ids) != len(seen):
        reasons.append(f"count_mismatch:{len(source_ids)}!={len(seen)}")
    return ReembedValidation(source, target, version, compared, tuple(reasons))


def copy_collection(
    repository: ReembedRepository,
    *,
    source: str,
    target: str,
    page_size: int = DEFAULT_PAGE_SIZE,
    dry_run: bool = False,
) -> int:
    """Copy points (ID, vector, payload) verbatim into an empty target name."""
    info = repository.collection_info(source)
    if info is None:
        raise StorageError(f"source collection not found: {source}")
    vector_size = collection_vector_size(info)
    if vector_size is None:
        raise StorageError(f"source collection {source!r} has an unsupported vector config")
    if not dry_run:
        if repository.collection_info(target) is not None:
            raise StorageError(
                f"target collection already exists: {target}; cutover needs an empty name"
            )
        repository.ensure_collection(target, vector_size=vector_size)

    copied = 0
    for page in _paginate(repository, source, page_size=page_size, with_vector=True):
        batch: list[tuple[UUID, list[float], dict[str, Any]]] = []
        for point in page:
            vector = point.get("vector")
            if not isinstance(vector, list):
                raise StorageError(
                    f"point {point.get('id')} in {source!r} has no flat vector to copy"
                )
            batch.append(
                (UUID(str(point["id"])), vector, dict(point.get("payload") or {}))
            )
        if not dry_run:
            repository.upsert_many(target, batch)
        copied += len(batch)
    return copied
