# SPDX-License-Identifier: MPL-2.0

"""Re-embedding migration contract.

The failure that matters is not a crash during staging (that is resumable) but a
cutover that mixes two vector spaces or drops a point on the floor. These tests
pin the properties the runbook relies on: identical IDs, identical payloads
except `embedding_version`, resumable staging, and an independent validation
that fails closed.
"""

from __future__ import annotations

import hashlib
from typing import Any
from uuid import UUID, uuid4

import pytest

from cyberbrain.core.errors import StorageError
from cyberbrain.migrations.reembed import (
    VERSION_FIELD,
    ReembedCheckpoint,
    ReembedStager,
    copy_collection,
    payload_digest,
    staging_collection_name,
    validate_staged,
)
from cyberbrain.storage.qdrant import QdrantRepository


class _FakeEmbedding:
    dimension = 4
    version = "test-model@v2"

    def __init__(self) -> None:
        self.calls: list[str] = []

    def embed(self, text: str) -> list[float]:
        self.calls.append(text)
        seed = hashlib.sha256(text.encode()).digest()
        return [byte / 255.0 for byte in seed[: self.dimension]]


class _FakeRepository:
    def __init__(self, collections: dict[str, dict[str, dict[str, Any]]] | None = None) -> None:
        self.collections: dict[str, dict[str, dict[str, Any]]] = collections or {}
        self.sizes: dict[str, int] = {}
        self.upserts = 0
        self.fail_after_upserts: int | None = None

    # --- test helpers -----------------------------------------------------
    def add(self, collection: str, payload: dict[str, Any], *, size: int = 8) -> str:
        point_id = str(uuid4())
        self.collections.setdefault(collection, {})[point_id] = {
            "id": point_id,
            "payload": dict(payload),
            "vector": [0.1] * size,
        }
        self.sizes[collection] = size
        return point_id

    # --- repository surface ----------------------------------------------
    def _size(self, name: str) -> int | None:
        if name in self.sizes:
            return self.sizes[name]
        for point in (self.collections.get(name) or {}).values():
            return len(point["vector"])
        return None

    def collection_info(self, name: str) -> dict[str, Any] | None:
        if name not in self.collections:
            return None
        return {
            "config": {
                "params": {"vectors": {"size": self._size(name), "distance": "Cosine"}}
            }
        }

    def ensure_collection(self, name: str, *, vector_size: int, distance: str = "Cosine") -> None:
        if name in self.collections:
            if self._size(name) != vector_size:
                raise StorageError("vector size mismatch")
            return
        self.collections[name] = {}
        self.sizes[name] = vector_size

    def delete_collection(self, name: str) -> None:
        self.collections.pop(name, None)
        self.sizes.pop(name, None)

    def scroll_page(
        self,
        collection: str,
        *,
        qdrant_filter: dict[str, Any] | None = None,
        limit: int = 256,
        offset: Any = None,
        with_vector: bool = False,
    ) -> tuple[list[dict[str, Any]], Any]:
        del qdrant_filter
        points = sorted(self.collections.get(collection, {}).values(), key=lambda p: p["id"])
        start = 0 if offset is None else int(offset)
        page = points[start : start + limit]
        next_offset = start + limit if start + limit < len(points) else None
        result = []
        for point in page:
            item = {"id": point["id"], "payload": dict(point["payload"])}
            if with_vector:
                item["vector"] = list(point["vector"])
            result.append(item)
        return result, next_offset

    def upsert_many(
        self,
        collection: str,
        points: list[tuple[UUID, list[float], dict[str, Any]]],
    ) -> None:
        self.upserts += 1
        if (
            self.fail_after_upserts is not None
            and self.upserts > self.fail_after_upserts
        ):
            raise RuntimeError("simulated worker crash")
        for point_id, vector, payload in points:
            self.collections.setdefault(collection, {})[str(point_id)] = {
                "id": str(point_id),
                "payload": dict(payload),
                "vector": list(vector),
            }


@pytest.fixture()
def repository() -> _FakeRepository:
    repo = _FakeRepository()
    for index in range(5):
        repo.add(
            "cyberbrain_knowledge",
            {
                "content": f"knowledge content {index}",
                "entity_name": f"entity_{index}",
                "embedding_version": "test-model@v1",
                "nested": {"keep": True},
            },
        )
    return repo


def test_stage_preserves_ids_and_payloads_and_updates_version(
    repository: _FakeRepository,
) -> None:
    embedding = _FakeEmbedding()
    stager = ReembedStager(repository=repository, embedding=embedding, page_size=2)

    report = stager.stage("cyberbrain_knowledge")

    staged = repository.collections[report.target]
    assert report.staged == 5
    assert set(staged) == set(repository.collections["cyberbrain_knowledge"])
    for point_id, point in staged.items():
        original = repository.collections["cyberbrain_knowledge"][point_id]
        assert payload_digest(point["payload"]) == payload_digest(original["payload"])
        assert point["payload"][VERSION_FIELD] == embedding.version
        assert len(point["vector"]) == embedding.dimension
    assert repository.sizes[report.target] == embedding.dimension


def test_staging_resumes_from_checkpoint_after_a_crash(
    repository: _FakeRepository, tmp_path,
) -> None:
    checkpoint_path = tmp_path / "checkpoint.json"
    embedding = _FakeEmbedding()
    crashing = _FakeRepository(repository.collections)
    crashing.sizes = dict(repository.sizes)
    crashing.fail_after_upserts = 1
    stager = ReembedStager(
        repository=crashing,
        embedding=embedding,
        checkpoint=ReembedCheckpoint(checkpoint_path),
        page_size=2,
    )

    with pytest.raises(RuntimeError):
        stager.stage("cyberbrain_knowledge")
    assert checkpoint_path.exists()

    resumed = ReembedStager(
        repository=repository,
        embedding=embedding,
        checkpoint=ReembedCheckpoint(checkpoint_path),
        page_size=2,
    )
    report = resumed.stage("cyberbrain_knowledge")

    assert report.resumed is True
    assert report.staged == 5
    assert validate_staged(
        repository,
        source="cyberbrain_knowledge",
        target=report.target,
        expected_version=embedding.version,
    ).ok


def test_checkpoint_from_another_run_is_refused(repository: _FakeRepository, tmp_path) -> None:
    checkpoint = ReembedCheckpoint(tmp_path / "checkpoint.json")
    checkpoint.save(
        {
            "source": "cyberbrain_episodic",
            "target": "cyberbrain_episodic__reembed_deadbeef",
            "embedding_version": "other@v1",
            "offset": 4,
            "staged": 4,
        }
    )
    stager = ReembedStager(
        repository=repository, embedding=_FakeEmbedding(), checkpoint=checkpoint,
    )

    with pytest.raises(StorageError):
        stager.stage("cyberbrain_knowledge")


def test_point_without_content_fails_closed(repository: _FakeRepository) -> None:
    point_id = repository.add("cyberbrain_episodic", {"session_id": "s1", "content": ""})
    stager = ReembedStager(repository=repository, embedding=_FakeEmbedding())

    with pytest.raises(StorageError) as excinfo:
        stager.stage("cyberbrain_episodic")

    assert point_id in str(excinfo.value)
    assert "resolve this point explicitly" in str(excinfo.value)


def test_validation_detects_payload_drift_and_version_mismatch(
    repository: _FakeRepository,
) -> None:
    embedding = _FakeEmbedding()
    report = ReembedStager(repository=repository, embedding=embedding).stage(
        "cyberbrain_knowledge",
    )
    good = validate_staged(
        repository,
        source="cyberbrain_knowledge",
        target=report.target,
        expected_version=embedding.version,
    )
    assert good.ok
    assert good.compared == 5

    tampered_id = next(iter(repository.collections[report.target]))
    repository.collections[report.target][tampered_id]["payload"]["content"] = "rewritten"
    drifted = validate_staged(
        repository,
        source="cyberbrain_knowledge",
        target=report.target,
        expected_version=embedding.version,
    )
    assert not drifted.ok
    assert f"payload_mismatch:{tampered_id}" in drifted.reasons


def test_validation_detects_missing_points(repository: _FakeRepository) -> None:
    embedding = _FakeEmbedding()
    report = ReembedStager(repository=repository, embedding=embedding).stage(
        "cyberbrain_knowledge",
    )
    victim = next(iter(repository.collections[report.target]))
    del repository.collections[report.target][victim]

    result = validate_staged(
        repository,
        source="cyberbrain_knowledge",
        target=report.target,
        expected_version=embedding.version,
    )

    assert not result.ok
    assert any(reason.startswith("count_mismatch") for reason in result.reasons)
    assert f"missing_id:{victim}" in result.reasons


def test_copy_collection_preserves_vectors_and_refuses_a_live_target(
    repository: _FakeRepository,
) -> None:
    embedding = _FakeEmbedding()
    report = ReembedStager(repository=repository, embedding=embedding).stage(
        "cyberbrain_knowledge",
    )

    copied = copy_collection(
        repository, source=report.target, target="cyberbrain_knowledge_cutover",
    )

    assert copied == 5
    target = repository.collections["cyberbrain_knowledge_cutover"]
    source = repository.collections[report.target]
    for point_id, point in source.items():
        assert target[point_id]["vector"] == point["vector"]
        assert target[point_id]["payload"] == point["payload"]

    with pytest.raises(StorageError):
        copy_collection(repository, source=report.target, target=report.target)


def test_staging_name_is_stable_and_version_specific() -> None:
    first = staging_collection_name("cyberbrain_knowledge", "model@v2")
    assert first == staging_collection_name("cyberbrain_knowledge", "model@v2")
    assert first != staging_collection_name("cyberbrain_knowledge", "model@v3")
    assert first.startswith("cyberbrain_knowledge__reembed_")


def test_batch_write_is_bounded() -> None:
    repository = QdrantRepository(base_url="http://localhost:6333")

    with pytest.raises(ValueError):
        repository.upsert_many("any", [(uuid4(), [0.0], {})] * 257)
