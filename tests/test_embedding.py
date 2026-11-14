# SPDX-License-Identifier: MPL-2.0

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
import pytest

from cyberbrain.embedding.ollama import OllamaEmbeddingProvider
from cyberbrain.memory.service import MemoryService


class FakeEmbedding:
    dimension = 3
    version = "fake@v1"
    max_text_chars = 8192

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


class FakeResponse:
    def __init__(self, embedding: list[float]) -> None:
        self._embedding = embedding

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return {"embedding": self._embedding}


@pytest.fixture
def captured_post(monkeypatch):
    captured: dict[str, Any] = {}

    def fake_post(url: str, **kwargs: Any) -> FakeResponse:
        captured["url"] = url
        captured["payload"] = kwargs.get("json")
        return FakeResponse([0.1, 0.2, 0.3])

    monkeypatch.setattr(httpx, "post", fake_post)
    return captured


def _provider() -> OllamaEmbeddingProvider:
    return OllamaEmbeddingProvider(
        base_url="http://embedding:11434",
        model="nomic-embed-text",
        dimension=3,
        version="nomic-embed-text@v1",
    )


def test_ollama_provider_declares_max_text_chars() -> None:
    assert OllamaEmbeddingProvider.max_text_chars == 8192
    assert _provider().max_text_chars == 8192


def test_ollama_embed_truncates_prompt_at_max_text_chars(captured_post) -> None:
    provider = _provider()

    vector = provider.embed("x" * 9000)

    assert vector == [0.1, 0.2, 0.3]
    assert len(captured_post["payload"]["prompt"]) == 8192
    assert captured_post["payload"]["prompt"] == "x" * 8192


def test_ollama_embed_keeps_short_text_whole(captured_post) -> None:
    provider = _provider()

    provider.embed("short text")

    assert captured_post["payload"]["prompt"] == "short text"


def test_ollama_embed_rejects_empty_text() -> None:
    provider = _provider()

    with pytest.raises(Exception, match="empty"):
        provider.embed("   ")


def test_memory_store_flags_truncated_embedding() -> None:
    repo = FakeRepository()
    memory = MemoryService(
        repository=repo,
        embedding=FakeEmbedding(),
        collection="cyberbrain_episodic",
    )

    long_record = memory.store(
        content="y" * 9000,
        session_id="session-1",
        event_time=datetime.now(UTC),
    )
    assert long_record.extensions.get("embedding_truncated") is True

    short_record = memory.store(
        content="short",
        session_id="session-1",
        event_time=datetime.now(UTC),
    )
    assert "embedding_truncated" not in short_record.extensions

def test_memory_store_rejects_secret_in_identity_fields() -> None:
    repo = FakeRepository()
    memory = MemoryService(
        repository=repo,
        embedding=FakeEmbedding(),
        collection="cyberbrain_episodic",
    )

    with pytest.raises(Exception, match="sensitive data rejected"):
        memory.store(
            content="ordinary observation",
            session_id="session-1",
            event_time=datetime.now(UTC),
            topic="sk-AAAAAAAAAAAAAAAAAAAA",
        )

    assert repo.points == {}

