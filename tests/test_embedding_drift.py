# SPDX-License-Identifier: MPL-2.0

from __future__ import annotations

import pytest

from cyberbrain.core.errors import ConfigurationError, EmbeddingError
from cyberbrain.core.settings import Settings
from cyberbrain.embedding.drift import (
    DEFAULT_DRIFT_SAMPLE,
    assert_embedding_versions,
    inspect_embedding_versions,
)


class _RecordingRepository:
    def __init__(self, points_by_collection: dict[str, list[dict]]) -> None:
        self._points = points_by_collection
        self.calls: list[tuple[str, int]] = []

    def scroll(self, collection: str, *, limit: int = 100) -> list[dict]:
        self.calls.append((collection, limit))
        return self._points.get(collection, [])[:limit]


def _point(version: str | None) -> dict:
    payload = {"content": "x"}
    if version is not None:
        payload["embedding_version"] = version
    return {"id": "00000000-0000-0000-0000-000000000001", "payload": payload}


def test_matching_versions_do_not_raise() -> None:
    repository = _RecordingRepository({"k": [_point("model@v2"), _point("model@v2")]})

    reports = assert_embedding_versions(
        repository, ("k",), expected_version="model@v2",
    )

    assert len(reports) == 1
    assert reports[0].matching == 2
    assert reports[0].unknown == 0
    assert reports[0].drifted is False


def test_same_dimension_model_replacement_fails_closed() -> None:
    repository = _RecordingRepository(
        {"k": [_point("model@v2"), _point("other-model@v1")]},
    )

    with pytest.raises(EmbeddingError) as excinfo:
        assert_embedding_versions(repository, ("k",), expected_version="model@v2")

    message = str(excinfo.value)
    assert "other-model@v1" in message
    assert "model@v2" in message
    assert "docs/REEMBED_RUNBOOK.md" in message


def test_unknown_versions_are_counted_not_trusted() -> None:
    repository = _RecordingRepository({"k": [_point(None), _point(""), _point("model@v2")]})

    report = inspect_embedding_versions(repository, "k", expected_version="model@v2")

    assert report.unknown == 2
    assert report.matching == 1
    assert report.drifted is False


def test_empty_collection_is_not_drift() -> None:
    repository = _RecordingRepository({})

    report = inspect_embedding_versions(repository, "k", expected_version="model@v2")

    assert report.sampled == 0
    assert report.drifted is False


def test_sample_limit_is_forwarded_and_bounded() -> None:
    repository = _RecordingRepository({"k": [_point("model@v2")]})

    inspect_embedding_versions(repository, "k", expected_version="model@v2", sample_limit=7)

    assert repository.calls == [("k", 7)]
    with pytest.raises(ConfigurationError):
        inspect_embedding_versions(repository, "k", expected_version="model@v2", sample_limit=0)


def test_blank_expected_version_is_rejected() -> None:
    repository = _RecordingRepository({"k": []})

    with pytest.raises(ConfigurationError):
        inspect_embedding_versions(repository, "k", expected_version="  ")


def test_only_drifted_collection_is_reported() -> None:
    repository = _RecordingRepository(
        {"k": [_point("model@v2")], "e": [_point("legacy@v0")]},
    )

    with pytest.raises(EmbeddingError) as excinfo:
        assert_embedding_versions(
            repository, ("k", "e"), expected_version="model@v2",
        )

    message = str(excinfo.value)
    assert "e: stored=" in message
    assert "k: stored=" not in message


def test_settings_defaults_guard_on_with_bounded_sample() -> None:
    settings = Settings(
        mcp_auth_token="token-value",
        embedding_drift_guard_sample=DEFAULT_DRIFT_SAMPLE,
    )
    settings.validate_runtime()


def test_settings_reject_unbounded_guard_sample() -> None:
    settings = Settings(mcp_auth_token="token-value", embedding_drift_guard_sample=100_000)

    with pytest.raises(ConfigurationError):
        settings.validate_runtime()
