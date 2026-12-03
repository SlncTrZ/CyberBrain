# SPDX-License-Identifier: MPL-2.0

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import mcp.types as types
from mcp.server import Server

from cyberbrain import __version__
from cyberbrain.core.error_model import ErrorType, classify_error, not_found
from cyberbrain.core.errors import ConfigurationError
from cyberbrain.core.runtime import RuntimeServices
from cyberbrain.core.secrets import SecretScanner
from cyberbrain.dreaming.operations import DreamOperations
from cyberbrain.dreaming.reason_task_inbox import DreamReasonTaskInbox
from cyberbrain.mcp.help_reference import render_tool_reference
from cyberbrain.relations.index import INDEX_KEY
from cyberbrain.relations.models import RELATIONS_KEY, RelationStatus, bundle_from_extensions
from cyberbrain.relations.recall import RelationRecallRequest
from cyberbrain.relations.review import RelationProposalRequest, RelationReviewRequest
from cyberbrain.schemas.models import (
    CURRENT_SCHEMA_VERSION,
    EpisodeRole,
    IdentityTrust,
    Origin,
    Verification,
)
from cyberbrain.tenancy import (
    DeploymentMode,
    IdentityDimension,
    IdentityScope,
    OperationClass,
    ScopeAuthorizationPolicy,
    TrustedIdentityEvidence,
    current_authority,
    current_trusted_identity,
    normalize_identifier,
)
from cyberbrain.tenancy.enforcement import TenancyOperation
from cyberbrain.tenancy.quota import QuotaResource
from cyberbrain.tenancy.runtime import enforce_operation, scope_conditions

PROVIDER_NAME = "cyberbrain"
CONTRACT_VERSION = "1"
SCHEMA_VERSION = str(CURRENT_SCHEMA_VERSION)
COMPACT_RECALL_MAX_CHARS = 1_200
_RECALL_VIEWS = {"compact", "full"}
# Prediction read tools each scroll two bounded sources (predictions and
# outcomes). The tuple is (argument, default, advertised maximum); the default
# mirrors the domain-service signature so an omitted argument is still billed
# for the scan it will perform. Maximums mirror the advertised tool schema so an
# out-of-range request fails as validation instead of a retryable quota denial.
_PREDICTION_SCAN_ARGUMENTS: dict[str, tuple[str, int, int]] = {
    "prediction_observe": ("limit", 1_000, 10_000),
    "prediction_pending": ("scan_limit", 10_000, 10_000),
    "calibration_observe": ("limit", 1_000, 10_000),
}
_PREDICTION_SCAN_SOURCES = 2

_LOGGER = logging.getLogger(__name__)
# One scanner for read-path redaction. Detection never echoes values: only
# the literal "[REDACTED]" reaches the client.
_SECRET_SCANNER = SecretScanner()

server = Server(PROVIDER_NAME)
_runtime: RuntimeServices | None = None
_dream_operations: DreamOperations | None = None
_reason_task_inbox: DreamReasonTaskInbox | None = None


def configure_runtime(runtime: RuntimeServices) -> None:
    global _runtime
    _runtime = runtime


def configure_dream_operations(operations: DreamOperations) -> None:
    global _dream_operations
    _dream_operations = operations


def configure_reason_task_inbox(inbox: DreamReasonTaskInbox) -> None:
    global _reason_task_inbox
    _reason_task_inbox = inbox


def _require_runtime() -> RuntimeServices:
    if _runtime is None:
        raise ConfigurationError("CyberBrain runtime services are not configured")
    return _runtime


def _require_dream_operations() -> DreamOperations:
    if _dream_operations is None:
        raise ConfigurationError("CyberBrain Dreaming operations are not configured")
    return _dream_operations


def _require_reason_task_inbox() -> DreamReasonTaskInbox:
    if _reason_task_inbox is None:
        raise ConfigurationError("CyberBrain Dream Reason task inbox is not configured")
    return _reason_task_inbox


def _guide_path() -> Path:
    package_root = Path(__file__).resolve().parents[1]
    packaged_guide = package_root / "TOOL_GUIDE.md"
    if packaged_guide.is_file():
        return packaged_guide
    return package_root.parent / "TOOL_GUIDE.md"


def _legacy_domain(value: str) -> str:
    return value.strip().casefold() or "ops"


def _help_payload() -> str:
    guide = _guide_path().read_text(encoding="utf-8")
    reference = render_tool_reference(_tool_catalog())
    content = f"{guide.rstrip()}\n\n{reference}"
    contract_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
    updated_at = next(
        (
            line.removeprefix("> Contract guide updated: ").strip()
            for line in guide.splitlines()
            if line.startswith("> Contract guide updated: ")
        ),
        "not declared",
    )
    return (
        f"provider_name: {PROVIDER_NAME}\n"
        f"provider_version: {__version__}\n"
        f"protocol_version: mcp-streamable-http\n"
        f"contract_version: {CONTRACT_VERSION}\n"
        f"schema_version: {SCHEMA_VERSION}\n"
        f"contract_hash: {contract_hash}\n"
        f"updated_at: {updated_at}\n"
        f"authentication: Bearer token; optional X-API-Key compatibility\n"
        f"capabilities: knowledge, episodic-memory, cognitive-learning, dreaming\n\n"
        f"{content}"
    )


def _json_text(value) -> list[types.TextContent]:  # noqa: ANN001
    return [types.TextContent(type="text", text=json.dumps(value, ensure_ascii=False, default=str))]


def _recall_view(args: dict) -> str:
    view = str(args.pop("view", "compact")).strip().casefold()
    if view not in _RECALL_VIEWS:
        raise ValueError("view must be one of: compact, full")
    return view


def _project_recall_rows(rows: list[dict], *, view: str) -> list[dict]:
    if view == "full":
        return rows

    projected_rows: list[dict] = []
    for row in rows:
        projected = dict(row)
        extensions = projected.get("extensions")
        if isinstance(extensions, dict):
            projected["extensions"] = {
                key: value
                for key, value in extensions.items()
                if key not in {INDEX_KEY, RELATIONS_KEY}
            }
            if RELATIONS_KEY in extensions:
                bundle = bundle_from_extensions(extensions)
                projected["relation_summary"] = {
                    "total": len(bundle.edges),
                    "accepted": sum(
                        edge.status == RelationStatus.ACCEPTED for edge in bundle.edges
                    ),
                    "kinds": sorted({edge.kind.value for edge in bundle.edges}),
                }
        content = str(projected.pop("content", "") or "")
        summary = str(projected.pop("summary", "") or "").strip()
        if summary:
            # Summaries are not exempt from the compact bound: a long summary
            # used to pass through untruncated.
            recall_text = summary[:COMPACT_RECALL_MAX_CHARS]
            recall_text_source = "summary"
        else:
            recall_text = content[:COMPACT_RECALL_MAX_CHARS]
            recall_text_source = "content_excerpt"
        # A secret that slipped past the ingest gate (legacy rows, or a
        # field the gate does not scan) must not leak through recall.
        recall_text = _SECRET_SCANNER.redact(recall_text)

        projected.update(
            {
                "recall_text": recall_text,
                "recall_text_source": recall_text_source,
                "content_chars": len(content),
                "content_omitted": True,
            }
        )
        projected_rows.append(projected)
    return projected_rows


def _error_text(exc: Exception) -> list[types.TextContent]:
    envelope = classify_error(exc)
    if envelope.type in (ErrorType.UNAVAILABLE, ErrorType.INTERNAL):
        # The client envelope is generic for these types; keep the detail in
        # the server log so the failure stays diagnosable.
        _LOGGER.warning("tool error redacted from client response: %r", exc, exc_info=True)
    return _json_text(envelope.as_dict())


@server.list_tools()
async def list_tools() -> list[types.Tool]:
    return _tool_catalog()


def _tool_catalog() -> list[types.Tool]:
    return [
        types.Tool(
            name="help",
            description="Return the current CyberBrain provider contract and usage guide.",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        types.Tool(
            name="knowledge_search",
            description="Search active canonical CyberBrain knowledge using configured retrieval.",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "domain": {"type": "string"},
                    "wing": {"type": "string"},
                    "topic": {"type": "string"},
                    "entity_type": {"type": "string"},
                    "entity_name": {"type": "string"},
                    "project": {"type": "string"},
                    "context_session_id": {"type": "string"},
                    "task_id": {"type": "string"},
                    "status": {"type": "string"},
                    "verification": {"type": "string"},
                    "origin": {"type": "string"},
                    "negative_knowledge": {"type": "boolean"},
                    "view": {"type": "string", "enum": ["compact", "full"]},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="knowledge_relations",
            description=(
                "Explicit scoped typed relation paths and evidence from known seed IDs; "
                "requires enabled relation recall and reports budgets/truncation."
            ),
            inputSchema=RelationRecallRequest.model_json_schema(),
        ),
        types.Tool(
            name="knowledge_relation_propose",
            description=(
                "Merge proposed assertions through Knowledge Evolution; no auto-acceptance. "
                "source_id must be the active version."
            ),
            inputSchema=RelationProposalRequest.model_json_schema(),
        ),
        types.Tool(
            name="knowledge_relation_review",
            description="Accept/reject one explicit assertion with reviewed evidence and a note; "
            "requires admin_review, read/write and active source version.",
            inputSchema=RelationReviewRequest.model_json_schema(),
        ),
        types.Tool(
            name="knowledge_get",
            description="Fetch one canonical Knowledge record by exact ID within caller scope.",
            inputSchema={
                "type": "object",
                "properties": {"id": {"type": "string", "format": "uuid"}},
                "required": ["id"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="knowledge_store",
            description="Store or evolve canonical CyberBrain knowledge.",
            inputSchema={
                "type": "object",
                "properties": {
                    "content": {"type": "string"},
                    "domain": {"type": "string"},
                    "wing": {"type": "string"},
                    "topic": {"type": "string"},
                    "entity_type": {"type": "string"},
                    "entity_name": {"type": "string"},
                    "summary": {"type": "string"},
                    "project": {"type": "string"},
                    "change_reason": {"type": "string"},
                    "importance": {"type": "string"},
                    "verification": {"type": "string"},
                    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    "provenance_type": {"type": "string"},
                    "source": {"type": "string"},
                    "origin": {"type": "string"},
                    "negative_knowledge": {"type": "boolean"},
                    "context": {"type": "object"},
                    "extensions": {"type": "object"},
                },
                "anyOf": [
                    {"required": ["content", "domain", "topic", "entity_type", "entity_name"]},
                    {"required": ["content", "wing", "topic"]},
                ],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="knowledge_timeline",
            description="Return version history for one canonical knowledge entity.",
            inputSchema={
                "type": "object",
                "properties": {
                    "domain": {"type": "string"},
                    "wing": {"type": "string"},
                    "topic": {"type": "string"},
                    "entity_type": {"type": "string"},
                    "entity_name": {"type": "string"},
                    "source_file": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                },
                "anyOf": [
                    {"required": ["domain", "topic", "entity_type", "entity_name"]},
                    {"required": ["wing"]},
                ],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="memory_search",
            description="Semantic search over canonical episodic memory with applied filters.",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "session_id": {"type": "string"},
                    "channel": {"type": "string"},
                    "role": {"type": "string"},
                    "agent": {"type": "string"},
                    "project": {"type": "string"},
                    "topic": {"type": "string"},
                    "dream_status": {"type": "string"},
                    "context_session_id": {"type": "string"},
                    "task_id": {"type": "string"},
                    "view": {"type": "string", "enum": ["compact", "full"]},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="memory_get",
            description="Fetch one canonical Episodic record by exact ID within caller scope.",
            inputSchema={
                "type": "object",
                "properties": {"id": {"type": "string", "format": "uuid"}},
                "required": ["id"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="memory_store",
            description=(
                "Store one canonical episodic memory record; ordinary episodes enter the "
                "server-owned pending Dream lifecycle automatically."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "content": {"type": "string"},
                    "session_id": {"type": "string"},
                    "event_time": {"type": "string", "format": "date-time"},
                    "channel": {"type": "string"},
                    "role": {"type": "string"},
                    "agent": {"type": "string"},
                    "project": {"type": "string"},
                    "topic": {"type": "string"},
                    "keywords": {"type": "array", "items": {"type": "string"}},
                    "importance": {"type": "string"},
                    "source": {"type": "string"},
                    "context": {"type": "object"},
                    "extensions": {"type": "object"},
                },
                "required": ["content", "session_id", "event_time"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="prediction_record",
            description="Record an evidence-neutral prediction as canonical episodic memory.",
            inputSchema={
                "type": "object",
                "properties": {
                    "expected_outcome": {"type": "string"},
                    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    "session_id": {"type": "string"},
                    "event_time": {"type": "string", "format": "date-time"},
                    "action": {"type": "string"},
                    "rationale": {"type": "string"},
                    "channel": {"type": "string"},
                    "agent": {"type": "string"},
                    "project": {"type": "string"},
                    "topic": {"type": "string"},
                    "strategy_tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "maxItems": 16,
                    },
                    "keywords": {"type": "array", "items": {"type": "string"}},
                    "importance": {"type": "string"},
                    "correlation_id": {"type": "string"},
                },
                "required": [
                    "expected_outcome",
                    "confidence",
                    "session_id",
                    "event_time",
                ],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="prediction_resolve",
            description=(
                "Record an observed outcome linked to a prior prediction "
                "and derive prediction error."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "prediction_id": {"type": "string", "format": "uuid"},
                    "observed_outcome": {"type": "string"},
                    "assessment": {
                        "type": "string",
                        "enum": [
                            "confirmed",
                            "partially_confirmed",
                            "contradicted",
                            "indeterminate",
                        ],
                    },
                    "event_time": {"type": "string", "format": "date-time"},
                },
                "required": [
                    "prediction_id",
                    "observed_outcome",
                    "assessment",
                    "event_time",
                ],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="prediction_observe",
            description="Summarize Prediction Learning observation evidence without mutation.",
            inputSchema={
                "type": "object",
                "properties": {
                    "session_id": {"type": "string"},
                    "agent": {"type": "string"},
                    "project": {"type": "string"},
                    "topic": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 10000},
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="prediction_pending",
            description=(
                "List unresolved causal Predictions for explicit learning integrations; "
                "not required for ordinary memory read/write usage."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "session_id": {"type": "string"},
                    "agent": {"type": "string"},
                    "project": {"type": "string"},
                    "topic": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
                    "scan_limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 10000,
                    },
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="calibration_observe",
            description=(
                "Analyze confidence calibration from resolved Predictions "
                "without mutating Memory or Knowledge."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "session_id": {"type": "string"},
                    "agent": {"type": "string"},
                    "project": {"type": "string"},
                    "topic": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 10000},
                    "minimum_samples": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 10000,
                    },
                    "bias_threshold": {
                        "type": "number",
                        "minimum": 0,
                        "maximum": 1,
                    },
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="tech_store",
            description="Legacy compatibility alias for storing technical knowledge.",
            inputSchema={
                "type": "object",
                "properties": {
                    "content": {"type": "string"},
                    "action": {"type": "string"},
                    "subject": {"type": "string"},
                    "importance": {"type": "string"},
                },
                "required": ["content", "action", "subject"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="tech_find",
            description="Legacy compatibility alias for semantic knowledge search.",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "wing": {"type": "string"},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="ai_memory_read",
            description="Legacy compatibility alias for combined Knowledge and Episodic recall.",
            inputSchema={
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="conversation_save",
            description="Legacy compatibility alias for storing one conversation memory.",
            inputSchema={
                "type": "object",
                "properties": {
                    "content": {"type": "string"},
                    "channel": {"type": "string"},
                    "session_id": {"type": "string"},
                    "role": {"type": "string"},
                    "importance": {"type": "string"},
                },
                "required": ["content", "channel"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="conversation_recall",
            description="Legacy compatibility alias for episodic semantic recall.",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "channel": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="dream_enqueue",
            description=(
                "Explicitly/manual-queue one completed session for evidence-gated Dreaming; "
                "ordinary pending episodes are scheduled server-side."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "session_id": {"type": "string"},
                    "topics": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["session_id"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="dream_status",
            description="Return queue status for one Dreaming session.",
            inputSchema={
                "type": "object",
                "properties": {"session_id": {"type": "string"}},
                "required": ["session_id"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="dream_reason_claim",
            description=(
                "Claim the next pending Dream micro-reasoning task for an external MCP reasoner. "
                "Return null when no task is waiting."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "claimed_by": {"type": "string"},
                    "lease_seconds": {
                        "type": "integer",
                        "minimum": 30,
                        "maximum": 3600,
                    },
                },
                "required": ["claimed_by"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="dream_reason_submit",
            description=(
                "Submit evidence-grounded claims for one claimed Dream micro-reasoning task. "
                "The task_id and claim token must match the active lease."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                    "claim_token": {"type": "string"},
                    "claims": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "claim": {"type": "string"},
                                "evidence_ids": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                },
                                "confidence": {
                                    "type": "number",
                                    "minimum": 0,
                                    "maximum": 1,
                                },
                            },
                            "required": ["claim", "evidence_ids", "confidence"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["task_id", "claim_token", "claims"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="dream_reviews",
            description="List unresolved Dreaming candidates requiring manual review.",
            inputSchema={
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "minimum": 1, "maximum": 500},
                    "cursor": {"type": "string", "maxLength": 1024},
                    "project": {"type": "string"},
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="dream_review_resolve",
            description=(
                "Approve or reject one already-gated Dreaming review candidate. Reviewer "
                "provenance is bound to the authenticated caller identity."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "dream_run_id": {"type": "string"},
                    "candidate_index": {"type": "integer", "minimum": 0},
                    "resolution": {"type": "string", "enum": ["approved", "rejected"]},
                    "reviewer": {
                        "type": "string",
                        "minLength": 1,
                        "description": (
                            "Optional reviewer label. When the caller is bound to a trusted "
                            "identity it must match that identity; omit it to record the "
                            "authenticated identity."
                        ),
                    },
                    "reason": {"type": "string"},
                    "domain": {"type": "string"},
                },
                "required": ["dream_run_id", "candidate_index", "resolution"],
                "additionalProperties": False,
            },
        ),
    ]


@server.call_tool()
async def call_tool(name: str, arguments: dict | None) -> list[types.TextContent]:
    if name == "help":
        return [types.TextContent(type="text", text=_help_payload())]
    try:
        _authorize_tool(name)
        args = dict(arguments or {})
        if name == "dream_review_resolve":
            _bind_authenticated_reviewer(args)
            if args.get("resolution") == "approved":
                authority = current_authority()
                if authority is None or OperationClass.WRITE not in authority.grant.operations:
                    raise ConfigurationError("approval requires canonical write authority")
        if name in {"knowledge_store", "memory_store", "prediction_record"}:
            # Synchronous trust-override rejections run before any quota
            # reservation, so a call that is always rejected never consumes
            # budget. (The same check still runs inside dispatch as defense
            # in depth.) Dispatch-time failures after reservation stay
            # charged: they are attempted work, not rejections.
            _reject_identity_trust_override(args)
        _reserve_tool_quota(name, args)
        return _dispatch_tool(name, args)
    except Exception as exc:
        return _error_text(exc)


def _reserve_tool_quota(name: str, args: dict) -> None:
    limiter = getattr(_runtime, "quota_limiter", None)
    authority = current_authority()
    if limiter is None or authority is None:
        return
    charges = {QuotaResource.REQUESTS: 1}
    if name in {
        "knowledge_store",
        "memory_store",
        "tech_store",
        "conversation_save",
        "prediction_record",
        "prediction_resolve",
        "dream_review_resolve",
        "knowledge_relation_propose",
        "knowledge_relation_review",
    }:
        charges[QuotaResource.WRITES] = 1
    if name in {
        "knowledge_search",
        "memory_search",
        "tech_find",
        "ai_memory_read",
        "conversation_recall",
        "knowledge_timeline",
    }:
        default_limit = 100 if name == "knowledge_timeline" else 5
        limit = args.get("limit", default_limit)
        if type(limit) is not int or limit < 1:
            raise ValueError("recall limit must be a positive integer")
        # Charge what dispatch actually fetches: the cognition path
        # prefetches up to 3x the requested limit (capped at 50), and
        # charging only the requested limit let prefetch run unbilled.
        # knowledge_timeline has no prefetch and keeps the plain limit.
        charge = limit
        path = _cognition_path(_runtime) if _runtime is not None else None
        if path is not None:
            if name == "tech_find":
                charge = path.prefetch_limit(5)
            elif name == "ai_memory_read":
                charge = path.prefetch_limit(5) + path.prefetch_limit(3)
            elif name != "knowledge_timeline":
                charge = path.prefetch_limit(limit)
        charges[QuotaResource.RECALL_LIMIT] = charge
    if name == "knowledge_relations":
        request = RelationRecallRequest.model_validate(args)
        charges[QuotaResource.RECALL_LIMIT] = request.policy.max_nodes
    scan_tool = _PREDICTION_SCAN_ARGUMENTS.get(name)
    if scan_tool is not None:
        field, default, maximum = scan_tool
        scan_limit = _bounded_scan_limit(args.get(field, default), field=field, maximum=maximum)
        # Charge the whole scan, not one REQUEST: without this a principal
        # could buy two 10 000-point scrolls for the price of a single request.
        charges[QuotaResource.RECALL_LIMIT] = _PREDICTION_SCAN_SOURCES * scan_limit
    if name == "dream_enqueue":
        charges[QuotaResource.DREAM_ENQUEUE] = 1
    if name == "dream_reason_claim":
        charges[QuotaResource.BACKGROUND_REASONING] = 1
    try:
        limiter.reserve(authority, charges)
    except Exception:
        if _runtime is not None:
            _runtime.metrics.increment("quota_rejections_total")
        raise


def _bounded_scan_limit(value: object, *, field: str, maximum: int) -> int:
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(f"{field} must be an integer between 1 and {maximum}")
    return value


def _reject_identity_trust_override(args: dict) -> None:
    trust = args.get("identity_trust")
    if trust in (IdentityTrust.AUTHENTICATED, IdentityTrust.SYSTEM_DERIVED):
        raise ConfigurationError("identity trust is assigned by the server")


def _authorize_tool(name: str) -> None:
    reads = {
        "knowledge_relations",
        "knowledge_search",
        "memory_search",
        "knowledge_get",
        "memory_get",
        "knowledge_timeline",
        "tech_find",
        "ai_memory_read",
        "conversation_recall",
        "prediction_observe",
        "prediction_pending",
        "calibration_observe",
        "dream_status",
    }
    writes = {
        "knowledge_relation_propose",
        "knowledge_store",
        "memory_store",
        "tech_store",
        "conversation_save",
        "prediction_record",
        "prediction_resolve",
        "dream_enqueue",
        "dream_reason_submit",
    }
    reviews = {"dream_reviews", "dream_review_resolve", "knowledge_relation_review"}
    background = {"dream_reason_claim"}
    operation = (
        OperationClass.READ
        if name in reads
        else OperationClass.WRITE
        if name in writes
        else OperationClass.ADMIN_REVIEW
        if name in reviews
        else OperationClass.BACKGROUND_REASONING
        if name in background
        else None
    )
    if operation is None:
        return
    authority = current_authority()
    if authority is None:
        raise ConfigurationError("caller authority is not bound")
    decision = ScopeAuthorizationPolicy.decide(
        authority.grant,
        requested_scope=IdentityScope(),
        operation=operation,
    )
    if not decision.allow:
        raise ConfigurationError("caller authority does not allow this operation")


def _current_trusted_prediction_agent() -> str | None:
    identity = current_trusted_identity()
    if identity is None:
        return None
    if len(identity.scope.agent) != 1:
        raise ConfigurationError("trusted caller identity must resolve exactly one agent")
    return next(iter(identity.scope.agent))


def _apply_trusted_prediction_agent(args: dict) -> str | None:
    trusted_agent = _current_trusted_prediction_agent()
    if trusted_agent is None:
        return None
    requested_agent = args.get("agent")
    if requested_agent is not None and normalize_identifier(str(requested_agent)) != trusted_agent:
        raise ConfigurationError("prediction agent does not match trusted caller identity")
    args["agent"] = trusted_agent
    return trusted_agent


def _authenticated_reviewer_labels(identity: TrustedIdentityEvidence) -> tuple[str, ...]:
    """Reviewer labels the trusted authentication boundary vouches for.

    The first label is the identity recorded when the caller omits a reviewer:
    the authenticated user under a principal-registry/multi-user deployment,
    otherwise the single trusted agent. Scope values are already normalized by
    ``IdentityScope``; only dimensions resolving exactly one value count.
    """
    singles: dict[IdentityDimension, str] = {}
    for dimension in (
        IdentityDimension.AGENT,
        IdentityDimension.USER,
        IdentityDimension.TENANT,
    ):
        values = identity.scope.values(dimension)
        if len(values) == 1:
            singles[dimension] = next(iter(values))
    authority = current_authority()
    user_first = (
        authority is not None and authority.deployment_mode is DeploymentMode.MULTI_USER
    )
    order = (
        (IdentityDimension.USER, IdentityDimension.AGENT, IdentityDimension.TENANT)
        if user_first
        else (IdentityDimension.AGENT, IdentityDimension.USER, IdentityDimension.TENANT)
    )
    return tuple(singles[dimension] for dimension in order if dimension in singles)


def _bind_authenticated_reviewer(args: dict) -> None:
    """Bind Dream review provenance to the authenticated caller identity.

    A supplied reviewer naming another identity fails closed instead of being
    silently overwritten, so an ``admin_review`` grant cannot write an approval
    attributed to someone else. An omitted reviewer records the authenticated
    identity. A single-owner runtime that binds no trusted identity has no
    identity to compare against and keeps the supplied label unchanged.
    """
    requested = args.get("reviewer")
    if isinstance(requested, str):
        requested = requested.strip()
    if not requested:
        requested = None
    identity = current_trusted_identity()
    if identity is None:
        if requested is None:
            raise ValueError("reviewer is required when no trusted identity is bound")
        args["reviewer"] = requested
        return
    labels = _authenticated_reviewer_labels(identity)
    if not labels:
        raise ConfigurationError("trusted caller identity does not resolve one reviewer identity")
    if requested is None:
        args["reviewer"] = labels[0]
        return
    normalized = normalize_identifier(str(requested))
    if normalized not in labels:
        raise ValueError("reviewer does not match the authenticated caller identity")
    args["reviewer"] = normalized


def _cognition_path(runtime):  # noqa: ANN001, ANN202
    return getattr(runtime, "cognition_path", None)


def _cognitive_recall(
    runtime,  # noqa: ANN001
    rows: list[dict],
    *,
    query: str,
    kind: str,
    requested_limit: int,
    session_id: str | None = None,
    project: str | None = None,
    task_id: str | None = None,
) -> list[dict]:
    path = _cognition_path(runtime)
    if path is None:
        return rows[:requested_limit]
    return path.process_recall(
        rows,
        query=query,
        kind=kind,
        requested_limit=requested_limit,
        trusted_identity=current_trusted_identity(),
        session_id=session_id,
        project=project,
        task_id=task_id,
    )


def _observe_cognitive_store(runtime, row: dict, *, kind: str) -> None:  # noqa: ANN001
    path = _cognition_path(runtime)
    if path is not None:
        path.observe_store(row, kind=kind, trusted_identity=current_trusted_identity())


def _dispatch_tool(name: str, args: dict) -> list[types.TextContent]:
    runtime = _require_runtime()

    if name == "knowledge_relations":
        request = RelationRecallRequest.model_validate(args)
        service = getattr(runtime, "relation_recall", None)
        if service is None:
            raise ConfigurationError("typed relation recall is not enabled")
        return _json_text(service.recall(request))

    if name in {"knowledge_relation_propose", "knowledge_relation_review"}:
        service = getattr(runtime, "relation_review", None)
        if service is None:
            raise ConfigurationError("typed relation review is unavailable")
        if name == "knowledge_relation_propose":
            request = RelationProposalRequest.model_validate(args)
            result = service.propose(request.source_id, request.bundle)
        else:
            request = RelationReviewRequest.model_validate(args)
            result = service.review(
                request.source_id, request.relation_id, RelationStatus(request.status), request.note
            )
        return _json_text(
            {
                "outcome": result.outcome.value,
                "record": result.record.model_dump(mode="json"),
                "previous_id": result.previous_id,
            }
        )

    if name == "knowledge_search":
        limit = int(args.pop("limit", 5))
        query = str(args.pop("query"))
        view = _recall_view(args)
        task_id = args.pop("task_id", None)
        context_session_id = args.pop("context_session_id", None)
        wing = args.pop("wing", None)
        path = _cognition_path(runtime)
        fetch_limit = path.prefetch_limit(limit) if path is not None else limit
        project = args.get("project")
        if wing is not None:
            if str(wing).strip().casefold() == "conversation":
                rows = runtime.memory.search(
                    query=query,
                    limit=fetch_limit,
                    topic=args.pop("topic", None),
                    project=args.get("project"),
                    agent=args.get("agent"),
                    tenant=args.get("tenant"),
                    user=args.get("user"),
                    session_id=args.get("session_id"),
                )
                rows = _cognitive_recall(
                    runtime,
                    rows,
                    query=query,
                    kind="episode",
                    requested_limit=limit,
                    session_id=context_session_id,
                    project=project,
                    task_id=task_id,
                )
                return _json_text(_project_recall_rows(rows, view=view))
            args.setdefault("domain", _legacy_domain(str(wing)))
        rows = runtime.knowledge_search.search(query=query, limit=fetch_limit, **args)
        rows = _cognitive_recall(
            runtime,
            rows,
            query=query,
            kind="knowledge",
            requested_limit=limit,
            session_id=context_session_id,
            project=project,
            task_id=task_id,
        )
        return _json_text(_project_recall_rows(rows, view=view))

    if name == "knowledge_get":
        authority = current_authority()
        if authority is None:
            raise ConfigurationError("caller authority is not bound")
        row = runtime.knowledge_search.get(
            point_id=UUID(str(args.pop("id"))),
            authority=authority,
        )
        if row is None:
            return _json_text(not_found("Knowledge record not found").as_dict())
        path = _cognition_path(runtime)
        if path is not None:
            row = path.process_exact_recall(row, kind="knowledge")
        return _json_text(row)

    if name == "knowledge_store":
        _reject_identity_trust_override(args)
        verification = Verification(args.pop("verification", Verification.UNVERIFIED.value))
        origin = Origin(args.pop("origin", Origin.INGESTION.value))
        wing = args.pop("wing", None)
        if wing is not None and "domain" not in args:
            args["domain"] = _legacy_domain(str(wing))
            args.setdefault("entity_type", "concept")
            if not args.get("entity_name"):
                digest = hashlib.sha256(str(args.get("content") or "").encode("utf-8")).hexdigest()[
                    :12
                ]
                args["entity_name"] = f"legacy:{args.get('topic', 'general')}:{digest}"
        result = runtime.knowledge_evolution.store(
            verification=verification,
            origin=origin,
            **args,
        )
        record_payload = result.record.model_dump(mode="json")
        record_payload = {"id": str(result.record.id), **record_payload}
        _observe_cognitive_store(runtime, record_payload, kind="knowledge")
        return _json_text(
            {
                "outcome": result.outcome.value,
                "record": result.record.model_dump(mode="json"),
                "previous_id": result.previous_id,
            }
        )

    if name == "knowledge_timeline":
        wing = args.pop("wing", None)
        source_file = args.pop("source_file", None)
        view = _recall_view(args)
        if wing is None:
            rows = runtime.knowledge_search.timeline(**args)
            return _json_text(_project_recall_rows(rows, view=view))
        plan = enforce_operation(TenancyOperation.KNOWLEDGE_TIMELINE, args)
        conditions = [{"key": "domain", "match": {"value": _legacy_domain(str(wing))}}]
        conditions.extend(scope_conditions(plan))
        if args.get("entity_name"):
            conditions.append({"key": "entity_name", "match": {"value": args["entity_name"]}})
        if source_file:
            conditions.append({"key": "source", "match": {"value": source_file}})
        points = runtime.repository.scroll(
            runtime.knowledge_search.collection,
            qdrant_filter={"must": conditions},
            limit=int(args.get("limit", 100)),
        )
        rows = [{"id": point["id"], **(point.get("payload") or {})} for point in points]
        rows.sort(key=lambda item: int(item.get("version", 0)), reverse=True)
        return _json_text(_project_recall_rows(rows, view=view))

    if name == "memory_search":
        limit = int(args.pop("limit", 5))
        query = str(args.pop("query"))
        view = _recall_view(args)
        task_id = args.pop("task_id", None)
        context_session_id = args.pop("context_session_id", None)
        path = _cognition_path(runtime)
        fetch_limit = path.prefetch_limit(limit) if path is not None else limit
        session_id = args.get("session_id")
        project = args.get("project")
        rows = runtime.memory.search(query=query, limit=fetch_limit, **args)
        rows = _cognitive_recall(
            runtime,
            rows,
            query=query,
            kind="episode",
            requested_limit=limit,
            session_id=context_session_id or session_id,
            project=project,
            task_id=task_id,
        )
        return _json_text(_project_recall_rows(rows, view=view))

    if name == "memory_get":
        authority = current_authority()
        if authority is None:
            raise ConfigurationError("caller authority is not bound")
        row = runtime.memory.get(
            point_id=UUID(str(args.pop("id"))),
            authority=authority,
        )
        if row is None:
            return _json_text(not_found("Memory record not found").as_dict())
        path = _cognition_path(runtime)
        if path is not None:
            row = path.process_exact_recall(row, kind="episode")
        return _json_text(row)

    if name == "memory_store":
        _reject_identity_trust_override(args)
        event_time = datetime.fromisoformat(str(args.pop("event_time")).replace("Z", "+00:00"))
        role_value = args.pop("role", None)
        role = EpisodeRole(role_value) if role_value is not None else None
        record = runtime.memory.store(event_time=event_time, role=role, **args)
        _observe_cognitive_store(
            runtime,
            {"id": str(record.id), **record.model_dump(mode="json")},
            kind="episode",
        )
        return _json_text(record.model_dump(mode="json"))

    if name == "prediction_record":
        _reject_identity_trust_override(args)
        event_time = datetime.fromisoformat(str(args.pop("event_time")).replace("Z", "+00:00"))
        trusted_agent = _apply_trusted_prediction_agent(args)
        if trusted_agent is not None:
            args["identity_trust"] = IdentityTrust.AUTHENTICATED
        record = runtime.prediction_learning.record_prediction(
            event_time=event_time,
            **args,
        )
        _observe_cognitive_store(
            runtime,
            {"id": str(record.id), **record.model_dump(mode="json")},
            kind="episode",
        )
        return _json_text(record.model_dump(mode="json"))

    if name == "prediction_resolve":
        event_time = datetime.fromisoformat(str(args.pop("event_time")).replace("Z", "+00:00"))
        prediction_id = UUID(str(args.pop("prediction_id")))
        trusted_agent = _current_trusted_prediction_agent()
        record = runtime.prediction_learning.record_outcome(
            prediction_id=prediction_id,
            event_time=event_time,
            required_agent=trusted_agent,
            **args,
        )
        _observe_cognitive_store(
            runtime,
            {"id": str(record.id), **record.model_dump(mode="json")},
            kind="episode",
        )
        payload = record.model_dump(mode="json")
        path = _cognition_path(runtime)
        if path is not None:
            payload["_cognition"] = {
                "m6": path.run_self_model(
                    trusted_identity=current_trusted_identity(),
                    generated_at=event_time,
                )
            }
        return _json_text(payload)

    if name == "prediction_observe":
        _apply_trusted_prediction_agent(args)
        observation = runtime.prediction_learning.observe(**args)
        return _json_text(observation.model_dump(mode="json"))

    if name == "prediction_pending":
        _apply_trusted_prediction_agent(args)
        pending = runtime.prediction_learning.pending(**args)
        return _json_text(pending.model_dump(mode="json"))

    if name == "calibration_observe":
        _apply_trusted_prediction_agent(args)
        report = runtime.metacognition_calibration.observe(**args)
        return _json_text(report.model_dump(mode="json"))

    if name == "tech_store":
        content = str(args.pop("content"))
        action = str(args.pop("action"))
        subject = str(args.pop("subject"))
        importance = args.pop("importance", "medium")
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:12]
        result = runtime.knowledge_evolution.store(
            content=content,
            domain="ops",
            topic=action or "technical_note",
            entity_type="technical_note",
            entity_name=f"legacy:{action}:{subject}:{digest}",
            project=subject or None,
            importance=importance,
            change_reason=f"Stored via legacy tech_store: {action}",
            verification=Verification.UNVERIFIED,
            origin=Origin.INGESTION,
        )
        _observe_cognitive_store(
            runtime,
            {"id": str(result.record.id), **result.record.model_dump(mode="json")},
            kind="knowledge",
        )
        return _json_text(
            {
                "outcome": result.outcome.value,
                "record": result.record.model_dump(mode="json"),
                "previous_id": result.previous_id,
            }
        )

    if name == "tech_find":
        query = str(args.pop("query"))
        wing = args.pop("wing", None)
        filters = {"domain": _legacy_domain(str(wing))} if wing else {}
        path = _cognition_path(runtime)
        fetch_limit = path.prefetch_limit(5) if path is not None else 5
        rows = runtime.knowledge_search.search(query=query, limit=fetch_limit, **filters)
        rows = _cognitive_recall(
            runtime,
            rows,
            query=query,
            kind="knowledge",
            requested_limit=5,
        )
        # Legacy alias, same compact-first projection as canonical search.
        return _json_text(_project_recall_rows(rows, view=_recall_view(args)))

    if name == "ai_memory_read":
        query = str(args.pop("query"))
        path = _cognition_path(runtime)
        knowledge_fetch = path.prefetch_limit(5) if path is not None else 5
        memory_fetch = path.prefetch_limit(3) if path is not None else 3
        knowledge_rows = runtime.knowledge_search.search(query=query, limit=knowledge_fetch)
        memory_rows = runtime.memory.search(query=query, limit=memory_fetch)
        # Legacy alias, same compact-first projection as canonical search.
        view = _recall_view(args)
        return _json_text(
            {
                "knowledge": _project_recall_rows(
                    _cognitive_recall(
                        runtime,
                        knowledge_rows,
                        query=query,
                        kind="knowledge",
                        requested_limit=5,
                    ),
                    view=view,
                ),
                "memory": _project_recall_rows(
                    _cognitive_recall(
                        runtime,
                        memory_rows,
                        query=query,
                        kind="episode",
                        requested_limit=3,
                    ),
                    view=view,
                ),
            }
        )

    if name == "conversation_save":
        content = str(args.pop("content"))
        channel = str(args.pop("channel"))
        session_id = str(args.pop("session_id", "")).strip()
        if not session_id:
            session_id = f"legacy-mcp:{channel}:{int(datetime.now().timestamp() * 1000)}"
        role_value = args.pop("role", None)
        role = (
            EpisodeRole(role_value) if role_value in {item.value for item in EpisodeRole} else None
        )
        record = runtime.memory.store(
            content=content,
            session_id=session_id,
            event_time=datetime.now().astimezone(),
            channel=channel,
            role=role,
            importance=args.pop("importance", None),
            source="legacy_mcp_compat",
        )
        _observe_cognitive_store(
            runtime,
            {"id": str(record.id), **record.model_dump(mode="json")},
            kind="episode",
        )
        return _json_text(record.model_dump(mode="json"))

    if name == "conversation_recall":
        query = str(args.pop("query"))
        limit = int(args.pop("limit", 5))
        channel = args.pop("channel", None)
        path = _cognition_path(runtime)
        fetch_limit = path.prefetch_limit(limit) if path is not None else limit
        rows = runtime.memory.search(query=query, limit=fetch_limit, channel=channel)
        rows = _cognitive_recall(
            runtime,
            rows,
            query=query,
            kind="episode",
            requested_limit=limit,
        )
        # Legacy alias, same compact-first projection as canonical search.
        return _json_text(_project_recall_rows(rows, view=_recall_view(args)))

    if name == "dream_enqueue":
        operations = _require_dream_operations()
        return _json_text(
            operations.enqueue(
                session_id=str(args.pop("session_id")),
                topics=list(args.pop("topics", [])),
            )
        )

    if name == "dream_status":
        operations = _require_dream_operations()
        return _json_text(operations.status(session_id=str(args.pop("session_id"))))

    if name == "dream_reason_claim":
        inbox = _require_reason_task_inbox()
        lease = inbox.claim_next(
            claimed_by=str(args.pop("claimed_by")),
            lease_seconds=int(args.pop("lease_seconds", 300)),
        )
        if lease is None:
            return _json_text({"task": None})
        return _json_text(
            {
                "task": lease.task,
                "claim_token": lease.claim_token,
                "claimed_by": lease.claimed_by,
                "lease_until": lease.lease_until,
                "deadline_at": lease.deadline_at,
            }
        )

    if name == "dream_reason_submit":
        inbox = _require_reason_task_inbox()
        return _json_text(
            inbox.submit(
                task_id=str(args.pop("task_id")),
                claim_token=str(args.pop("claim_token")),
                claims=list(args.pop("claims")),
            )
        )

    if name == "dream_reviews":
        operations = _require_dream_operations()
        review_args: dict[str, Any] = {"limit": int(args.pop("limit", 100))}
        if "cursor" in args:
            review_args["cursor"] = args.pop("cursor")
        if "project" in args:
            review_args["project"] = args.pop("project")
        return _json_text(operations.pending_reviews(**review_args))

    if name == "dream_review_resolve":
        operations = _require_dream_operations()
        return _json_text(
            operations.review(
                dream_run_id=str(args.pop("dream_run_id")),
                candidate_index=int(args.pop("candidate_index")),
                resolution=str(args.pop("resolution")),
                reviewer=str(args.pop("reviewer")),
                reason=args.pop("reason", None),
                domain=args.pop("domain", None),
            )
        )

    return _json_text(not_found(f"Unknown tool: {name}").as_dict())


@server.list_prompts()
async def list_prompts() -> list[types.Prompt]:
    return []


@server.list_resources()
async def list_resources() -> list[types.Resource]:
    return []
