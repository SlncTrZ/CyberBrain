# SPDX-License-Identifier: MPL-2.0

from __future__ import annotations

import multiprocessing as mp
import sys
from typing import Any
from uuid import UUID

import pytest

from cyberbrain.core.errors import ConflictError, SensitiveDataError
from cyberbrain.knowledge.evolution import EvolutionOutcome, KnowledgeEvolutionService


class FakeEmbedding:
    dimension = 3
    version = "fake@v1"

    def embed(self, text: str) -> list[float]:
        if not text.strip():
            raise ValueError("empty")
        return [0.1, 0.2, 0.3]


class FakeRepository:
    def __init__(self) -> None:
        self.points: dict[UUID, dict[str, Any]] = {}

    def upsert(
        self,
        collection: str,
        *,
        point_id: UUID,
        vector: list[float],
        payload: dict[str, Any],
    ) -> None:
        self.points[point_id] = {"id": str(point_id), "vector": vector, "payload": payload}

    def set_payload(
        self,
        collection: str,
        *,
        point_id: UUID,
        payload: dict[str, Any],
    ) -> None:
        self.points[point_id]["payload"].update(payload)

    def retrieve(self, collection: str, point_id: UUID) -> dict[str, Any] | None:
        return self.points.get(point_id)

    def search(
        self,
        collection: str,
        *,
        vector: list[float],
        limit: int,
        qdrant_filter: dict[str, Any] | None = None,
        score_threshold: float | None = None,
    ) -> list[dict[str, Any]]:
        result = []
        for point in self.points.values():
            payload = point["payload"]
            if payload.get("status") != "active":
                continue
            if qdrant_filter:
                matches = all(
                    self._matches(payload, condition)
                    for condition in qdrant_filter.get("must", [])
                )
                if not matches:
                    continue
            result.append(point)
        return result[:limit]

    @staticmethod
    def _lookup(payload, key):
        value = payload
        for part in key.split("."):
            value = value.get(part) if isinstance(value, dict) else None
        return value

    @staticmethod
    def _matches(payload, condition):
        if "should" in condition:
            return any(FakeRepository._matches(payload, child) for child in condition["should"])
        if "is_empty" in condition:
            return FakeRepository._lookup(payload, condition["is_empty"]["key"]) is None
        value = FakeRepository._lookup(payload, condition["key"])
        match = condition["match"]
        return value in match["any"] if "any" in match else value == match["value"]

    def scroll(
        self,
        collection: str,
        *,
        qdrant_filter: dict[str, Any] | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        result = []
        for point in self.points.values():
            payload = point["payload"]
            if qdrant_filter:
                matches = all(
                    self._matches(payload, condition)
                    for condition in qdrant_filter.get("must", [])
                )
                if not matches:
                    continue
            result.append(point)
        return result[:limit]


def make_service(repo: FakeRepository) -> KnowledgeEvolutionService:
    return KnowledgeEvolutionService(
        repository=repo,
        embedding=FakeEmbedding(),
        collection="cyberbrain_knowledge",
    )


def _process_lock_worker(lock_file: str, acquired, release) -> None:
    service = KnowledgeEvolutionService(
        repository=FakeRepository(),
        embedding=FakeEmbedding(),
        collection="cyberbrain_knowledge",
        process_lock_file=lock_file,
    )
    with service._process_guard():
        acquired.set()
        if release is not None:
            release.wait(5)


def store(service: KnowledgeEvolutionService, content: str):
    return service.store(
        content=content,
        domain="ops",
        topic="mcp",
        entity_type="decision",
        entity_name="provider_auth",
    )


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl is POSIX-only")
def test_process_lock_serializes_separate_processes(tmp_path) -> None:
    ctx = mp.get_context("fork")
    lock_file = str(tmp_path / "evolution.lock")
    first_acquired = ctx.Event()
    release_first = ctx.Event()
    second_acquired = ctx.Event()

    first = ctx.Process(
        target=_process_lock_worker,
        args=(lock_file, first_acquired, release_first),
    )
    second = ctx.Process(
        target=_process_lock_worker,
        args=(lock_file, second_acquired, None),
    )
    first.start()
    assert first_acquired.wait(2)
    second.start()
    assert not second_acquired.wait(0.25)
    release_first.set()
    assert second_acquired.wait(2)
    first.join(2)
    second.join(2)
    assert first.exitcode == 0
    assert second.exitcode == 0


def test_insert_new_record() -> None:
    repo = FakeRepository()
    result = store(make_service(repo), "Use bearer auth.")

    assert result.outcome == EvolutionOutcome.INSERT_NEW
    assert result.record.version == 1
    assert result.record.status.value == "active"


def test_exact_retry_is_no_change() -> None:
    repo = FakeRepository()
    service = make_service(repo)
    first = store(service, "Use bearer auth.")
    second = store(service, "Use bearer auth.")

    assert second.outcome == EvolutionOutcome.NO_CHANGE
    assert second.record.id == first.record.id
    assert len(repo.points) == 1


def test_evolution_supersedes_previous_version() -> None:
    repo = FakeRepository()
    service = make_service(repo)
    first = store(service, "Use bearer auth.")
    second = store(service, "Use bearer auth and fail closed.")

    assert second.outcome == EvolutionOutcome.EVOLVE
    assert second.record.version == 2
    assert second.record.supersedes_id == first.record.id
    assert repo.points[first.record.id]["payload"]["status"] == "superseded"
    assert repo.points[first.record.id]["payload"]["superseded_by_id"] == str(second.record.id)
    assert repo.points[second.record.id]["payload"]["status"] == "active"


def test_recovers_pending_evolution_after_activation_failure() -> None:
    class ActivationFailRepository(FakeRepository):
        def __init__(self) -> None:
            super().__init__()
            self.fail_next_activation = True

        def set_payload(
            self,
            collection: str,
            *,
            point_id: UUID,
            payload: dict[str, Any],
        ) -> None:
            if (
                self.fail_next_activation
                and payload.get("status") == "active"
                and self.points.get(point_id, {}).get("payload", {}).get("status") == "deprecated"
            ):
                self.fail_next_activation = False
                raise RuntimeError("simulated activation crash")
            super().set_payload(collection, point_id=point_id, payload=payload)

    repo = ActivationFailRepository()
    service = make_service(repo)
    first = store(service, "A")

    with pytest.raises(RuntimeError, match="simulated activation crash"):
        store(service, "B")

    active_after_failure = [
        point for point in repo.points.values() if point["payload"].get("status") == "active"
    ]
    assert active_after_failure == []

    recovered = store(service, "B")

    assert recovered.outcome == EvolutionOutcome.NO_CHANGE
    active = [point for point in repo.points.values() if point["payload"].get("status") == "active"]
    assert len(active) == 1
    assert active[0]["payload"]["content"] == "B"
    assert repo.points[first.record.id]["payload"]["status"] == "superseded"


def test_recovers_pending_evolution_after_predecessor_update_failure() -> None:
    class PredecessorFailRepository(FakeRepository):
        def __init__(self) -> None:
            super().__init__()
            self.fail_next_supersede = True

        def set_payload(
            self,
            collection: str,
            *,
            point_id: UUID,
            payload: dict[str, Any],
        ) -> None:
            if self.fail_next_supersede and payload.get("status") == "superseded":
                self.fail_next_supersede = False
                raise RuntimeError("simulated predecessor crash")
            super().set_payload(collection, point_id=point_id, payload=payload)

    repo = PredecessorFailRepository()
    service = make_service(repo)
    first = store(service, "A")

    with pytest.raises(RuntimeError, match="simulated predecessor crash"):
        store(service, "B")

    assert repo.points[first.record.id]["payload"]["status"] == "active"

    recovered = store(service, "B")

    assert recovered.outcome == EvolutionOutcome.NO_CHANGE
    active = [point for point in repo.points.values() if point["payload"].get("status") == "active"]
    assert len(active) == 1
    assert active[0]["payload"]["content"] == "B"


def test_startup_reconciliation_recovers_pending_after_activation_crash() -> None:
    class ActivationFailRepository(FakeRepository):
        def __init__(self) -> None:
            super().__init__()
            self.fail_next_activation = True

        def set_payload(
            self,
            collection: str,
            *,
            point_id: UUID,
            payload: dict[str, Any],
        ) -> None:
            if (
                self.fail_next_activation
                and payload.get("status") == "active"
                and self.points.get(point_id, {}).get("payload", {}).get("status") == "deprecated"
            ):
                self.fail_next_activation = False
                raise RuntimeError("simulated activation crash")
            super().set_payload(collection, point_id=point_id, payload=payload)

    repo = ActivationFailRepository()
    service = make_service(repo)
    first = store(service, "A")
    with pytest.raises(RuntimeError, match="simulated activation crash"):
        store(service, "B")

    restarted = make_service(repo)
    recovered = restarted.reconcile_pending()

    assert recovered == 1
    active = [point for point in repo.points.values() if point["payload"].get("status") == "active"]
    assert len(active) == 1
    assert active[0]["payload"]["content"] == "B"
    assert repo.points[first.record.id]["payload"]["status"] == "superseded"


def test_startup_reconciliation_fails_on_multiple_pending_same_identity() -> None:
    repo = FakeRepository()
    service = make_service(repo)
    first = store(service, "A")
    previous_payload = repo.points[first.record.id]["payload"]

    for point_id in (
        UUID("11111111-1111-4111-8111-111111111111"),
        UUID("22222222-2222-4222-8222-222222222222"),
    ):
        payload = dict(previous_payload)
        payload.update(
            {
                "id": str(point_id),
                "content": f"pending-{point_id}",
                "content_hash": str(point_id),
                "version": 2,
                "status": "deprecated",
                "supersedes_id": str(first.record.id),
                "extensions": {
                    "_evolution_state": "pending_activation",
                    "_evolution_previous_id": str(first.record.id),
                },
            }
        )
        repo.points[point_id] = {
            "id": str(point_id),
            "vector": [0.1, 0.2, 0.3],
            "payload": payload,
        }

    with pytest.raises(ConflictError, match="multiple pending evolutions"):
        make_service(repo).reconcile_pending()


def test_multiple_active_versions_fail_loud() -> None:
    repo = FakeRepository()
    service = make_service(repo)
    first = store(service, "A")
    duplicate = dict(repo.points[first.record.id]["payload"])
    duplicate["id"] = "99aa2f4d-59d3-4d72-87aa-02ec5966255a"
    duplicate["content"] = "B"
    duplicate["content_hash"] = "other"
    repo.points[UUID(duplicate["id"])] = {
        "id": duplicate["id"],
        "vector": [0.1, 0.2, 0.3],
        "payload": duplicate,
    }

    with pytest.raises(ConflictError, match="multiple active versions"):
        store(service, "C")


def test_force_evolution_revises_metadata_even_when_content_is_unchanged() -> None:
    repository = FakeRepository()
    service = make_service(repository)
    first = service.store(
        content="Stable claim",
        domain="cognition",
        topic="agent_self_model",
        entity_type="self_model_hypothesis",
        entity_name="agent-a:hypothesis-a",
        confidence=0.7,
        extensions={"self_model": {"sample_count": 20}},
    )
    second = service.store(
        content="Stable claim",
        domain="cognition",
        topic="agent_self_model",
        entity_type="self_model_hypothesis",
        entity_name="agent-a:hypothesis-a",
        confidence=0.8,
        extensions={"self_model": {"sample_count": 21}},
        force_evolution=True,
    )

    assert first.outcome is EvolutionOutcome.INSERT_NEW
    assert second.outcome is EvolutionOutcome.EVOLVE
    assert second.record.version == 2
    assert second.record.confidence == 0.8
    active = [
        point
        for point in repository.points.values()
        if point["payload"].get("status") == "active"
        and point["payload"].get("entity_name") == "agent-a:hypothesis-a"
    ]
    assert len(active) == 1
    assert active[0]["payload"]["extensions"]["self_model"]["sample_count"] == 21

class RecordingEmbedding(FakeEmbedding):
    max_text_chars = 8192

    def __init__(self) -> None:
        self.embedded: list[str] = []

    def embed(self, text: str) -> list[float]:
        self.embedded.append(text)
        return super().embed(text)


def test_default_process_lock_file_uses_deployment_data_dir(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CYBERBRAIN_QUOTA_DB", str(tmp_path / "quotas.sqlite"))
    service = make_service(FakeRepository())

    assert service._process_lock_file == str(tmp_path / "knowledge_evolution.lock")
    result = store(service, "Use bearer auth.")
    assert result.outcome == EvolutionOutcome.INSERT_NEW


def test_default_process_lock_file_falls_back_to_temp_dir(monkeypatch) -> None:
    monkeypatch.setenv("CYBERBRAIN_QUOTA_DB", "/proc/definitely-not-a-dir/quotas.sqlite")
    service = make_service(FakeRepository())

    assert service._process_lock_file is not None
    assert service._process_lock_file.endswith("cyberbrain_knowledge_evolution.lock")
    result = store(service, "Use bearer auth.")
    assert result.outcome == EvolutionOutcome.INSERT_NEW


def test_explicit_process_lock_file_still_wins(tmp_path) -> None:
    lock_file = str(tmp_path / "custom.lock")
    service = KnowledgeEvolutionService(
        repository=FakeRepository(),
        embedding=FakeEmbedding(),
        collection="cyberbrain_knowledge",
        process_lock_file=lock_file,
    )

    assert service._process_lock_file == lock_file


def test_identity_lock_cache_is_bounded_and_evicts_oldest() -> None:
    service = make_service(FakeRepository())
    first = service._lock_for("identity-0")
    assert service._lock_for("identity-0") is first

    for index in range(1, 1030):
        service._lock_for(f"identity-{index}")

    assert len(service._locks) <= 1024
    assert "identity-0" not in service._locks
    assert service._lock_for("identity-0") is not first


def test_identity_lock_cache_never_evicts_a_held_lock() -> None:
    service = make_service(FakeRepository())
    held = service._lock_for("identity-held")
    held.acquire()
    try:
        for index in range(1030):
            service._lock_for(f"identity-{index}")
        assert "identity-held" in service._locks
        assert service._locks["identity-held"] is held
    finally:
        held.release()


def test_context_split_labels_different_context_insert() -> None:
    repo = FakeRepository()
    service = make_service(repo)
    first = service.store(
        content="Linux guidance.",
        domain="ops",
        topic="mcp",
        entity_type="decision",
        entity_name="provider_auth",
        context={"os": "linux"},
    )
    second = service.store(
        content="Windows guidance.",
        domain="ops",
        topic="mcp",
        entity_type="decision",
        entity_name="provider_auth",
        context={"os": "windows"},
    )

    assert first.outcome == EvolutionOutcome.INSERT_NEW
    assert second.outcome == EvolutionOutcome.CONTEXT_SPLIT
    assert second.record.version == 1
    active = [
        point for point in repo.points.values() if point["payload"].get("status") == "active"
    ]
    assert len(active) == 2


def _context_store(service: KnowledgeEvolutionService, content: str, context: dict[str, Any]):
    return service.store(
        content=content,
        domain="ops",
        topic="mcp",
        entity_type="decision",
        entity_name="provider_auth",
        context=context,
    )


def _active_for_context(repo: FakeRepository, context: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        point
        for point in repo.points.values()
        if point["payload"].get("status") == "active"
        and point["payload"].get("context") == context
    ]


def test_saturated_active_window_evolves_same_context_version() -> None:
    repo = FakeRepository()
    service = make_service(repo)
    contexts = [{"os": f"platform-{index}"} for index in range(12)]
    for index, context in enumerate(contexts):
        result = _context_store(service, f"Guidance {index}.", context)
        assert result.outcome in {EvolutionOutcome.INSERT_NEW, EvolutionOutcome.CONTEXT_SPLIT}
        assert result.record.version == 1

    target = contexts[-1]
    before = _active_for_context(repo, target)
    assert len(before) == 1
    # The similarity window holds only ten of the twelve active versions, so
    # the target context is outside it. The store must still find its
    # predecessor instead of inserting a second active record for that scope.
    assert len(repo.points) == 12

    evolved = _context_store(service, "Guidance 11 updated.", target)

    assert evolved.outcome == EvolutionOutcome.EVOLVE
    assert evolved.record.version == 2
    assert evolved.previous_id == UUID(before[0]["id"])
    after = _active_for_context(repo, target)
    assert len(after) == 1
    assert after[0]["payload"]["content"] == "Guidance 11 updated."
    assert repo.points[UUID(before[0]["id"])]["payload"]["status"] == "superseded"
    active = [point for point in repo.points.values() if point["payload"].get("status") == "active"]
    assert len(active) == 12

    # The exact-retry path must stay a no-op even while the window is saturated.
    retried = _context_store(service, "Guidance 11 updated.", target)
    assert retried.outcome == EvolutionOutcome.NO_CHANGE
    assert retried.record.id == evolved.record.id
    assert len(repo.points) == 13


def test_unprovable_active_partition_fails_closed(monkeypatch) -> None:
    repo = FakeRepository()
    service = make_service(repo)
    # Structured context values cannot narrow a storage filter, so the
    # uniqueness scan spans every active version of the identity.
    contexts = [{"deployment": {"cell": f"cell-{index}"}} for index in range(12)]
    for index, context in enumerate(contexts):
        result = _context_store(service, f"Guidance {index}.", context)
        assert result.record.version == 1

    monkeypatch.setattr("cyberbrain.knowledge.evolution._UNIQUENESS_SCAN_LIMIT", 4)
    target = contexts[-1]

    with pytest.raises(ConflictError, match="uniqueness is not provable"):
        _context_store(service, "Guidance 11 updated.", target)

    same_context = _active_for_context(repo, target)
    assert len(same_context) == 1
    assert same_context[0]["payload"]["content"] == "Guidance 11."
    assert len(repo.points) == 12


def test_rejected_store_writes_nothing() -> None:
    repo = FakeRepository()
    service = make_service(repo)

    with pytest.raises(SensitiveDataError):
        service.store(
            content="Use bearer auth.",
            domain="ops",
            topic="sk-AAAAAAAAAAAAAAAAAAAA",
            entity_type="decision",
            entity_name="provider_auth",
        )

    assert repo.points == {}


def test_lookup_embedding_includes_content_excerpt() -> None:
    repo = FakeRepository()
    embedding = RecordingEmbedding()
    service = KnowledgeEvolutionService(
        repository=repo,
        embedding=embedding,
        collection="cyberbrain_knowledge",
    )
    content = "Use bearer auth. " + "detail " * 400

    service.store(
        content=content,
        domain="ops",
        topic="mcp",
        entity_type="decision",
        entity_name="provider_auth",
    )

    assert len(embedding.embedded) == 2
    lookup_text, stored_text = embedding.embedded
    assert lookup_text.startswith("mcp provider_auth")
    assert lookup_text != "mcp provider_auth"
    assert len(lookup_text) >= 1000
    assert "detail" in lookup_text
    # The stored vector embeds the full normalized content (truncation only
    # happens inside the provider); normalization strips trailing space.
    assert stored_text == content.strip()


def test_embedding_truncated_flag_set_for_long_content() -> None:
    repo = FakeRepository()
    embedding = RecordingEmbedding()
    service = KnowledgeEvolutionService(
        repository=repo,
        embedding=embedding,
        collection="cyberbrain_knowledge",
    )

    long_result = service.store(
        content="x" * 9000,
        domain="ops",
        topic="mcp",
        entity_type="decision",
        entity_name="provider_auth",
    )
    assert long_result.record.extensions.get("embedding_truncated") is True

    short_result = service.store(
        content="short",
        domain="ops",
        topic="mcp",
        entity_type="decision",
        entity_name="other",
    )
    assert "embedding_truncated" not in short_result.record.extensions

