# SPDX-License-Identifier: MPL-2.0
"""Server-side compact-first projection, quota charging, and error redaction."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import cyberbrain.mcp.server as mcp_server
from cyberbrain.core.error_model import ErrorType, classify_error
from cyberbrain.core.errors import (
    EmbeddingError,
    ProviderResponseError,
    StorageError,
)
from cyberbrain.knowledge.evolution import EvolutionOutcome, EvolutionResult
from cyberbrain.mcp.server import call_tool
from cyberbrain.schemas.models import EpisodeRecord, KnowledgeRecord
from cyberbrain.tenancy import (
    DeploymentMode,
    IdentityScope,
    OperationClass,
    TrustedIdentityEvidence,
    authority_for_authenticated_scope,
    bind_authority,
    bind_trusted_identity,
)
from cyberbrain.tenancy.limiter import SQLiteQuotaLimiter
from cyberbrain.tenancy.quota import QuotaLimit, QuotaPolicy, QuotaResource

SECRET = "sk-abcdefghijklmnopqrstuvwxyz1234567890"
CALLER_AUTHORITY = authority_for_authenticated_scope(
    DeploymentMode.SINGLE_OWNER,
    scope=IdentityScope(),
    operations=frozenset(OperationClass),
)


class FakeMetrics:
    def __init__(self) -> None:
        self.counters: dict[str, int] = {}

    def increment(self, name: str, value: int = 1) -> None:
        self.counters[name] = self.counters.get(name, 0) + value


class FakeKnowledgeSearch:
    def __init__(self, rows) -> None:
        self._rows = rows

    def search(self, **kwargs):
        return [dict(row) for row in self._rows]

    def timeline(self, **kwargs):
        return [dict(row) for row in self._rows]

    def get(self, **kwargs):
        return dict(self._rows[0])


class FakeMemory:
    def __init__(self, rows) -> None:
        self._rows = rows

    def search(self, **kwargs):
        return [dict(row) for row in self._rows]

    def get(self, **kwargs):
        return dict(self._rows[0])

    def store(self, **kwargs):
        return EpisodeRecord(
            id=uuid4(),
            content=kwargs["content"],
            session_id=kwargs["session_id"],
            event_time=kwargs["event_time"],
            content_hash="1" * 64,
        )


class FakeKnowledgeEvolution:
    def store(self, **kwargs):
        record = KnowledgeRecord(
            content=kwargs["content"],
            domain=kwargs["domain"],
            topic=kwargs["topic"],
            entity_type=kwargs["entity_type"],
            entity_name=kwargs["entity_name"],
            content_hash="0" * 64,
        )
        return EvolutionResult(EvolutionOutcome.INSERT_NEW, record)


class StubCognitionPath:
    def prefetch_limit(self, requested: int) -> int:
        return min(50, max(requested, requested * 3))

    def process_recall(self, rows, **kwargs):
        return rows[: kwargs["requested_limit"]]


class FakePredictionLearning:
    """Records read calls so a quota denial can prove dispatch never ran."""

    def __init__(self) -> None:
        self.observe_calls: list[dict] = []
        self.pending_calls: list[dict] = []

    def observe(self, **kwargs):
        self.observe_calls.append(dict(kwargs))
        return SimpleNamespace(model_dump=lambda mode="json": {"predictions_total": 0})

    def pending(self, **kwargs):
        self.pending_calls.append(dict(kwargs))
        return SimpleNamespace(model_dump=lambda mode="json": {"returned": 0, "items": []})


class FakeCalibration:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def observe(self, **kwargs):
        self.calls.append(dict(kwargs))
        return SimpleNamespace(model_dump=lambda mode="json": {"usable_samples": 0})


def _runtime(rows, *, quota_limiter=None, cognition_path=None):
    return SimpleNamespace(
        metrics=FakeMetrics(),
        quota_limiter=quota_limiter,
        cognition_path=cognition_path,
        knowledge_search=FakeKnowledgeSearch(rows),
        knowledge_evolution=FakeKnowledgeEvolution(),
        memory=FakeMemory(rows),
        prediction_learning=None,
        metacognition_calibration=None,
    )


def _call(monkeypatch, runtime, name, args):
    monkeypatch.setattr(mcp_server, "_runtime", runtime)
    with bind_authority(CALLER_AUTHORITY):
        result = asyncio.run(call_tool(name, args))
    return json.loads(result[0].text)


def _row(summary="short summary", content="full content"):
    return {"id": "k1", "score": 0.9, "content": content, "summary": summary}


def test_tech_find_uses_compact_projection(monkeypatch) -> None:
    result = _call(monkeypatch, _runtime([_row()]), "tech_find", {"query": "x"})
    assert result[0]["recall_text"] == "short summary"
    assert result[0]["recall_text_source"] == "summary"
    assert result[0]["content_omitted"] is True
    assert "content" not in result[0] and "summary" not in result[0]


def test_ai_memory_read_projects_both_kinds(monkeypatch) -> None:
    result = _call(monkeypatch, _runtime([_row()]), "ai_memory_read", {"query": "x"})
    assert result["knowledge"][0]["recall_text"] == "short summary"
    assert result["memory"][0]["recall_text"] == "short summary"
    assert "content" not in result["knowledge"][0]
    assert "content" not in result["memory"][0]


def test_conversation_recall_uses_compact_projection(monkeypatch) -> None:
    result = _call(
        monkeypatch, _runtime([_row()]), "conversation_recall", {"query": "x"},
    )
    assert result[0]["recall_text"] == "short summary"
    assert result[0]["content_omitted"] is True
    assert "content" not in result[0]


def test_knowledge_timeline_uses_compact_projection(monkeypatch) -> None:
    rows = [{"id": "k1", "version": 2, "content": "full content", "summary": "timeline summary"}]
    result = _call(monkeypatch, _runtime(rows), "knowledge_timeline", {
        "domain": "ops", "topic": "t", "entity_type": "decision", "entity_name": "e",
    })
    assert result[0]["recall_text"] == "timeline summary"
    assert result[0]["content_omitted"] is True
    assert "content" not in result[0] and "summary" not in result[0]


def test_summary_recall_text_is_truncated_at_compact_limit(monkeypatch) -> None:
    rows = [_row(summary="s" * 2000, content="short")]
    result = _call(monkeypatch, _runtime(rows), "knowledge_search", {"query": "x"})
    assert len(result[0]["recall_text"]) == 1200
    assert result[0]["content_chars"] == len("short")


def test_recall_text_redacts_detected_secrets(monkeypatch) -> None:
    rows = [_row(summary=None, content=f"leaked api_key={SECRET} end")]
    result = _call(monkeypatch, _runtime(rows), "memory_search", {"query": "x"})
    assert "[REDACTED]" in result[0]["recall_text"]
    assert SECRET not in result[0]["recall_text"]


def _store_args(**overrides):
    args = {
        "content": "Use authenticated MCP.",
        "domain": "ops",
        "topic": "mcp",
        "entity_type": "decision",
        "entity_name": "auth",
    }
    args.update(overrides)
    return args


def test_trust_override_rejection_does_not_consume_quota(monkeypatch, tmp_path) -> None:
    policy = QuotaPolicy((QuotaLimit(QuotaResource.REQUESTS, 1, 60),))
    limiter = SQLiteQuotaLimiter(tmp_path / "quota.sqlite", policy)
    runtime = _runtime([], quota_limiter=limiter)
    rejected = _call(
        monkeypatch, runtime, "knowledge_store",
        _store_args(identity_trust="authenticated"),
    )
    assert rejected["error"]["type"] == "configuration_error"
    # The rejected call consumed no budget: a legitimate store still fits.
    allowed = _call(monkeypatch, runtime, "knowledge_store", _store_args())
    assert allowed["outcome"] == "insert_new"
    # ...and the one-request budget is now spent.
    denied = _call(monkeypatch, runtime, "knowledge_store", _store_args())
    assert "error" in denied


def test_prefetch_is_charged_to_recall_quota(monkeypatch, tmp_path) -> None:
    policy = QuotaPolicy((QuotaLimit(QuotaResource.RECALL_LIMIT, 20, 60),))
    limiter = SQLiteQuotaLimiter(tmp_path / "quota.sqlite", policy)
    runtime = _runtime([_row()], quota_limiter=limiter, cognition_path=StubCognitionPath())
    first = _call(monkeypatch, runtime, "knowledge_search", {"query": "x", "limit": 5})
    assert first[0]["recall_text"] == "short summary"
    # 5 requested x 3 prefetch = 15 charged; a second identical search would
    # need 30 total, over the 20-record budget.
    denied = _call(monkeypatch, runtime, "knowledge_search", {"query": "x", "limit": 5})
    assert "error" in denied


def _prediction_runtime(rows, *, quota_limiter):
    runtime = _runtime(rows, quota_limiter=quota_limiter)
    runtime.prediction_learning = FakePredictionLearning()
    runtime.metacognition_calibration = FakeCalibration()
    return runtime


def test_prediction_read_tools_are_charged_their_two_source_scan(monkeypatch, tmp_path) -> None:
    policy = QuotaPolicy((QuotaLimit(QuotaResource.RECALL_LIMIT, 12, 60),))
    limiter = SQLiteQuotaLimiter(tmp_path / "quota.sqlite", policy)
    runtime = _prediction_runtime([], quota_limiter=limiter)

    # A small legitimate observation fits: 2 rows x 2 sources = 4 charged.
    allowed = _call(monkeypatch, runtime, "prediction_observe", {"limit": 2})
    assert allowed == {"predictions_total": 0}
    assert runtime.prediction_learning.observe_calls == [{"limit": 2}]

    # 10 scanned rows x 2 sources = 20 more, over the 12-record budget.
    denied = _call(monkeypatch, runtime, "prediction_pending", {"scan_limit": 10})
    assert denied["error"]["type"] == "rate_limited"
    assert denied["error"]["retryable"] is True
    assert runtime.prediction_learning.pending_calls == []

    # 4 already used + 3 rows x 2 sources = 10, still within budget.
    calibration = _call(monkeypatch, runtime, "calibration_observe", {"limit": 3})
    assert calibration == {"usable_samples": 0}

    # 10 used + the default 1 000-row scan x 2 = over budget again.
    denied_default = _call(monkeypatch, runtime, "calibration_observe", {})
    assert denied_default["error"]["type"] == "rate_limited"


def test_prediction_read_limits_reject_bool_and_float(monkeypatch, tmp_path) -> None:
    limiter = SQLiteQuotaLimiter(
        tmp_path / "quota.sqlite",
        QuotaPolicy((QuotaLimit(QuotaResource.RECALL_LIMIT, 5000, 60),)),
    )
    runtime = _prediction_runtime([], quota_limiter=limiter)

    for args in ({"limit": True}, {"limit": 2.5}, {"limit": 0}, {"limit": 20_000}):
        result = _call(monkeypatch, runtime, "prediction_observe", args)
        assert result["error"]["type"] == "validation_error"
    assert runtime.prediction_learning.observe_calls == []

    pending = _call(monkeypatch, runtime, "prediction_pending", {"scan_limit": False})
    assert pending["error"]["type"] == "validation_error"
    assert runtime.prediction_learning.pending_calls == []


class RecordingDreamOperations:
    def __init__(self) -> None:
        self.review_calls: list[dict] = []

    def review(self, **kwargs):
        self.review_calls.append(dict(kwargs))
        return dict(kwargs)


_MULTI_USER_SCOPE = IdentityScope.from_values(
    tenant="tenant-a", user="alice", agent="agent-a",
)
MULTI_USER_AUTHORITY = authority_for_authenticated_scope(
    DeploymentMode.MULTI_USER,
    scope=_MULTI_USER_SCOPE,
    operations=frozenset(OperationClass),
)
AGENT_SCOPE = IdentityScope.from_values(agent="agent-a")
AGENT_AUTHORITY = authority_for_authenticated_scope(
    DeploymentMode.AGENT_READY,
    scope=AGENT_SCOPE,
    operations=frozenset(OperationClass),
)


def _identity(scope: IdentityScope) -> TrustedIdentityEvidence:
    return TrustedIdentityEvidence.from_authentication_boundary(
        scope=scope,
        authentication_source="unit-test-auth-boundary",
    )


def _call_dream_review(monkeypatch, *, authority, identity, args):
    operations = RecordingDreamOperations()
    monkeypatch.setattr(mcp_server, "_runtime", _runtime([]))
    monkeypatch.setattr(mcp_server, "_dream_operations", operations)
    with bind_authority(authority):
        if identity is None:
            result = asyncio.run(call_tool("dream_review_resolve", args))
        else:
            with bind_trusted_identity(identity):
                result = asyncio.run(call_tool("dream_review_resolve", args))
    return json.loads(result[0].text), operations


def _review_args(**overrides):
    args = {
        "dream_run_id": "run-1",
        "candidate_index": 0,
        "resolution": "rejected",
        "reason": "checked",
    }
    args.update(overrides)
    return args


def test_dream_review_rejects_reviewer_of_another_identity(monkeypatch) -> None:
    result, operations = _call_dream_review(
        monkeypatch,
        authority=MULTI_USER_AUTHORITY,
        identity=_identity(_MULTI_USER_SCOPE),
        args=_review_args(reviewer="mallory"),
    )
    assert result["error"]["type"] == "validation_error"
    assert "reviewer" in result["error"]["message"]
    # The forged attribution never reaches the audit write path.
    assert operations.review_calls == []


def test_dream_review_omitted_reviewer_records_authenticated_principal(monkeypatch) -> None:
    result, operations = _call_dream_review(
        monkeypatch,
        authority=MULTI_USER_AUTHORITY,
        identity=_identity(_MULTI_USER_SCOPE),
        args=_review_args(),
    )
    assert result["reviewer"] == "alice"
    assert operations.review_calls[0]["reviewer"] == "alice"


def test_dream_review_single_agent_binding_checks_trusted_agent(monkeypatch) -> None:
    rejected, denied = _call_dream_review(
        monkeypatch,
        authority=AGENT_AUTHORITY,
        identity=_identity(AGENT_SCOPE),
        args=_review_args(reviewer="agent-b"),
    )
    assert rejected["error"]["type"] == "validation_error"
    assert denied.review_calls == []

    accepted, allowed = _call_dream_review(
        monkeypatch,
        authority=AGENT_AUTHORITY,
        identity=_identity(AGENT_SCOPE),
        args=_review_args(reviewer="agent-a"),
    )
    assert accepted["reviewer"] == "agent-a"
    assert allowed.review_calls[0]["reviewer"] == "agent-a"


def test_dream_review_single_owner_keeps_supplied_label(monkeypatch) -> None:
    result, operations = _call_dream_review(
        monkeypatch,
        authority=CALLER_AUTHORITY,
        identity=None,
        args=_review_args(reviewer="human:test"),
    )
    assert result["reviewer"] == "human:test"
    assert operations.review_calls[0]["reviewer"] == "human:test"


def test_classify_error_hides_storage_and_embedding_details() -> None:
    storage = classify_error(StorageError("qdrant down: host 10.0.0.4:6333 refused"))
    assert storage.type is ErrorType.UNAVAILABLE
    assert storage.message == "service temporarily unavailable"
    assert storage.retryable is True
    assert "10.0.0.4" not in storage.message

    embedding = classify_error(EmbeddingError("ollama /api/embeddings 500: model exploded"))
    assert embedding.message == "service temporarily unavailable"
    assert "exploded" not in embedding.message

    provider = classify_error(ProviderResponseError("upstream 502 bad gateway"))
    assert provider.type is ErrorType.INTERNAL
    assert provider.message == "provider response error"
    assert provider.retryable is False
    assert "bad gateway" not in provider.message
