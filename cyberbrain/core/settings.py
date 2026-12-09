# SPDX-License-Identifier: MPL-2.0

import hashlib
import hmac
import re
from typing import cast
from urllib.parse import urlparse

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from cyberbrain.core.errors import ConfigurationError
from cyberbrain.tenancy import DeploymentMode, IdentityScope

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
# ``HH:MM`` in 00:00-23:59; anchored by ``fullmatch`` at the call site.
_SCHEDULE_UTC_PATTERN = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")


def _is_loopback_host(host: str) -> bool:
    """True when ``host`` binds loopback only (unauthenticated local use)."""
    return host.strip().casefold() in _LOOPBACK_HOSTS


class Settings(BaseSettings):
    """Deployment configuration.

    Single-owner mode is deliberately permissive about *who* may call: one
    shared token carries every operation on an empty scope. That is the
    design of single-owner deployments, not a bug -- the token is the whole
    authority, so it must be long, random, and kept secret. What single-owner
    mode must never do is listen on a network interface without that token:
    ``validate_runtime`` rejects ``require_auth=False`` on any non-loopback
    bind address (see the check at the end of ``validate_runtime``).
    """
    model_config = SettingsConfigDict(
        env_prefix="CYBERBRAIN_",
        extra="ignore",
        env_ignore_empty=True,
    )

    host: str = "0.0.0.0"
    port: int = 8767

    qdrant_url: str = "http://qdrant:6333"
    qdrant_api_key: str | None = None
    knowledge_collection: str = "cyberbrain_knowledge"
    episodic_collection: str = "cyberbrain_episodic"

    embedding_url: str = "http://embedding:11434"
    embedding_model: str = "nomic-embed-text"
    embedding_dimension: int = 768
    embedding_version: str = "nomic-embed-text@v1"
    # Startup guard: a same-dimension model replacement leaves stored vectors
    # in a different vector space while every query still succeeds. The guard
    # samples both canonical collections and fails closed on a mismatch.
    embedding_drift_guard_enabled: bool = True
    embedding_drift_guard_sample: int = 256
    knowledge_search_score_threshold: float | None = 0.55
    memory_search_score_threshold: float | None = 0.55
    knowledge_retrieval_mode: str = "vector"
    knowledge_retrieval_max_records: int = 10_000
    knowledge_retrieval_candidate_multiplier: int = 3
    relation_retrieval_enabled: bool = False
    dream_relation_enabled: bool = False
    retrieval_literal_shadow_enabled: bool = False
    retrieval_literal_shadow_cache_ttl_seconds: float = 300.0
    retrieval_literal_shadow_max_records: int = 5_000
    knowledge_evolution_lock_file: str | None = None

    cognition_m3_m7_enabled: bool = True
    # Default off: self-model hypotheses need human review before they are
    # persisted as Knowledge. The readiness gate (>=20 resolved outcomes,
    # >=3 sessions, >=3 topics) still applies when an operator opts in.
    cognition_m6_auto_accept_enabled: bool = False
    cognition_m7_actuation_enabled: bool = True
    cognition_prefetch_multiplier: int = 3
    cognition_concept_evidence_limit: int = 256

    mcp_auth_token: str | None = Field(default=None, repr=False)
    require_auth: bool = True
    principal_registry_file: str | None = None
    mcp_max_sessions: int = 256
    mcp_max_request_bytes: int = 2_097_152
    deployment_mode: DeploymentMode = DeploymentMode.SINGLE_OWNER
    trusted_agent_id: str | None = None

    # OAuth 2.1 + PKCE authorization server for browser-based MCP connectors.
    # Off by default: enabling it adds routes and a token store, but nothing in
    # the existing bearer path changes. Identity is not invented here -- the
    # login page accepts an existing principal credential (or the single-owner
    # token), so one authority model still governs every caller.
    oauth_enabled: bool = False
    oauth_issuer_url: str | None = None
    oauth_db: str = "/data/oauth.sqlite"
    oauth_signing_key: str | None = Field(default=None, repr=False)
    oauth_dynamic_client_registration: bool = True
    oauth_code_ttl_seconds: int = 60
    oauth_access_token_ttl_seconds: int = 3600
    oauth_refresh_token_ttl_seconds: int = 2_592_000

    quota_db: str = "/data/quotas.sqlite"
    # Minimal single-owner defaults. Deliberately generous for one operator
    # (an agent loop rarely exceeds 1-2 tool calls/second), but they turn
    # quota enforcement on: previously every limit defaulted to None and no
    # limiter was ever built. Override via env for more headroom; set a
    # limit to null to disable that resource.
    #   requests/min 600       = 10 tool calls/second sustained
    #   writes/min 120         = 2 stores/second (embedding + upsert each)
    #   recall records/min 30000 = 200 max-size searches (limit 50, 3x prefetch)
    #                            or one default prediction_pending scan
    #                            (2 sources x 10000) with headroom
    #   dream enqueues/hour 24  = manual control path only
    #   background runs/hour 60 = a few Dream reasoner claims per run
    quota_requests_per_minute: int | None = 600
    quota_writes_per_minute: int | None = 120
    quota_recall_limit: int | None = 30_000
    quota_dream_enqueues_per_hour: int | None = 24
    quota_background_runs_per_hour: int | None = 60

    dream_queue_db: str = "/data/dream_queue.sqlite"
    dream_audit_db: str = "/data/dream_audit.sqlite"
    dream_reason_task_db: str = "/data/dream_reason_tasks.sqlite"
    dream_mcp_wait_seconds: float = 30.0
    dream_mcp_poll_seconds: float = 0.5
    dream_worker_poll_seconds: float = 2.0
    dream_worker_max_attempts: int = 3
    dream_reasoner_url: str | None = None
    dream_reasoner_tool: str = "reason_task"
    dream_reasoner_bearer_token: str | None = Field(default=None, repr=False)
    dream_reasoner_api_key: str | None = Field(default=None, repr=False)
    dream_reasoner_timeout_seconds: float = 60.0
    dream_association_depth: int = 2
    dream_association_per_query_limit: int = 3
    dream_association_total_limit: int = 12
    dream_per_bucket_limit: int = 5
    dream_retrieval_score_threshold: float | None = 0.55
    dream_default_domain: str | None = "engineering"

    # Nightly Dream enqueue scheduler. Owned here (not read ad hoc from
    # ``os.environ`` inside the scheduler) so the knobs are typed, bounded
    # and validated before the run starts instead of at 23:50.
    dream_scheduler_page_size: int = 512
    dream_scheduler_max_points: int = 20_000
    dream_scheduler_quiet_minutes: int = 60
    dream_scheduler_topic_limit: int = 3
    dream_scheduler_max_jobs: int = 5
    dream_scheduler_utc: str = "23:50"
    dream_scheduler_heartbeat: str | None = None

    def quota_policy(self):
        from cyberbrain.tenancy.quota import QuotaLimit, QuotaPolicy, QuotaResource

        values = (
            (QuotaResource.REQUESTS, self.quota_requests_per_minute, 60),
            (QuotaResource.WRITES, self.quota_writes_per_minute, 60),
            # Windowed: RECALL_LIMIT is a cumulative per-minute record
            # budget, so usage rows accumulate instead of a per-call check.
            (QuotaResource.RECALL_LIMIT, self.quota_recall_limit, 60),
            (QuotaResource.DREAM_ENQUEUE, self.quota_dream_enqueues_per_hour, 3600),
            (QuotaResource.BACKGROUND_REASONING, self.quota_background_runs_per_hour, 3600),
        )
        return QuotaPolicy(
            tuple(
                QuotaLimit(resource, amount, window)
                for resource, amount, window in values
                if amount is not None
            )
        )

    def validate_runtime(self) -> None:
        if (
            self.relation_retrieval_enabled or self.dream_relation_enabled
        ) and not self.require_auth:
            raise ConfigurationError("typed relation recall requires authenticated transport")
        if not 1 <= self.mcp_max_sessions <= 10_000:
            raise ConfigurationError("mcp_max_sessions must be between 1 and 10000")
        if not 1024 <= self.mcp_max_request_bytes <= 16_777_216:
            raise ConfigurationError("mcp_max_request_bytes must be between 1024 and 16777216")
        try:
            self.quota_policy()
        except (TypeError, ValueError) as exc:
            raise ConfigurationError("invalid runtime quota policy") from exc
        if self.principal_registry_file and not self.require_auth:
            raise ConfigurationError("principal registry requires authenticated MCP transport")
        if self.require_auth and not (
            (self.mcp_auth_token or "").strip() or self.principal_registry_file
        ):
            raise ConfigurationError("CYBERBRAIN_MCP_AUTH_TOKEN is required when auth is enabled")
        if self.trusted_agent_id is not None:
            if not self.require_auth:
                raise ConfigurationError(
                    "CYBERBRAIN_TRUSTED_AGENT_ID requires authenticated MCP transport"
                )
            try:
                trusted_scope = IdentityScope.from_values(agent=self.trusted_agent_id)
            except (TypeError, ValueError) as exc:
                raise ConfigurationError("CYBERBRAIN_TRUSTED_AGENT_ID is invalid") from exc
            if len(trusted_scope.agent) != 1:
                raise ConfigurationError("CYBERBRAIN_TRUSTED_AGENT_ID must identify one agent")
        if self.deployment_mode is not DeploymentMode.SINGLE_OWNER:
            if not self.require_auth or not self.principal_registry_file:
                raise ConfigurationError(
                    "deployment mode remains disabled without an authenticated principal registry"
                )
            from cyberbrain.tenancy.quota import QuotaResource

            if {limit.resource for limit in self.quota_policy().limits} != set(QuotaResource):
                raise ConfigurationError(
                    "deployment mode remains disabled without all runtime quota limits"
                )
        if self.principal_registry_file:
            from cyberbrain.tenancy.principals import PrincipalRegistry

            PrincipalRegistry.load(self.principal_registry_file, mode=self.deployment_mode)
        if self.oauth_enabled:
            self._validate_oauth()
        if self.embedding_dimension <= 0:
            raise ConfigurationError("embedding_dimension must be > 0")
        from cyberbrain.embedding.drift import MAX_DRIFT_SAMPLE

        if not 1 <= self.embedding_drift_guard_sample <= MAX_DRIFT_SAMPLE:
            raise ConfigurationError(
                f"embedding_drift_guard_sample must be between 1 and {MAX_DRIFT_SAMPLE}"
            )
        if not self.embedding_version.strip():
            raise ConfigurationError("embedding_version must not be empty")
        for name, value in (
            ("knowledge_search_score_threshold", self.knowledge_search_score_threshold),
            ("memory_search_score_threshold", self.memory_search_score_threshold),
        ):
            if value is not None and not 0 <= value <= 1:
                raise ConfigurationError(f"{name} must be between 0 and 1 or null")
        from cyberbrain.retrieval.runtime import KnowledgeRetrievalPolicy, RetrievalMode

        try:
            KnowledgeRetrievalPolicy(
                mode=cast(RetrievalMode, self.knowledge_retrieval_mode),
                max_records=self.knowledge_retrieval_max_records,
                candidate_multiplier=self.knowledge_retrieval_candidate_multiplier,
            )
        except ValueError as exc:
            raise ConfigurationError(str(exc)) from exc
        if self.retrieval_literal_shadow_cache_ttl_seconds <= 0:
            raise ConfigurationError("retrieval_literal_shadow_cache_ttl_seconds must be > 0")
        if self.retrieval_literal_shadow_max_records < 1:
            raise ConfigurationError("retrieval_literal_shadow_max_records must be > 0")
        if self.cognition_prefetch_multiplier < 1 or self.cognition_prefetch_multiplier > 10:
            raise ConfigurationError("cognition_prefetch_multiplier must be between 1 and 10")
        if self.cognition_concept_evidence_limit < 8:
            raise ConfigurationError("cognition_concept_evidence_limit must be >= 8")
        if (
            self.retrieval_literal_shadow_enabled
            and self.deployment_mode is not DeploymentMode.SINGLE_OWNER
        ):
            raise ConfigurationError(
                "retrieval literal shadow is currently supported only in single_owner mode"
            )
        if self.dream_mcp_wait_seconds < 0:
            raise ConfigurationError("dream_mcp_wait_seconds must be >= 0")
        if self.dream_mcp_poll_seconds <= 0:
            raise ConfigurationError("dream_mcp_poll_seconds must be > 0")
        if self.dream_worker_poll_seconds <= 0:
            raise ConfigurationError("dream_worker_poll_seconds must be > 0")
        if self.dream_worker_max_attempts < 1:
            raise ConfigurationError("dream_worker_max_attempts must be >= 1")
        if self.dream_reasoner_timeout_seconds <= 0:
            raise ConfigurationError("dream_reasoner_timeout_seconds must be > 0")
        if not 0 <= self.dream_association_depth <= 2:
            raise ConfigurationError("dream_association_depth must be between 0 and 2")
        if self.dream_association_per_query_limit < 1:
            raise ConfigurationError("dream_association_per_query_limit must be >= 1")
        if self.dream_association_total_limit < 1:
            raise ConfigurationError("dream_association_total_limit must be >= 1")
        if self.dream_per_bucket_limit < 1:
            raise ConfigurationError("dream_per_bucket_limit must be >= 1")
        if (
            self.dream_retrieval_score_threshold is not None
            and not 0 <= self.dream_retrieval_score_threshold <= 1
        ):
            raise ConfigurationError(
                "dream_retrieval_score_threshold must be between 0 and 1 or null"
            )
        # Deployment-safety gate, checked last so field-level validation
        # errors still surface first: unauthenticated mode is only ever
        # safe on loopback. A non-loopback bind without auth would expose
        # the single-owner authority (every operation, empty scope) to the
        # whole network.
        if not self.require_auth and not _is_loopback_host(self.host):
            raise ConfigurationError(
                "authentication must not be disabled when the server binds a "
                "non-loopback address; set CYBERBRAIN_HOST to 127.0.0.1 (or ::1) "
                "for unauthenticated local use"
            )

    def _validate_oauth(self) -> None:
        if not self.require_auth:
            raise ConfigurationError("oauth requires authenticated MCP transport")
        issuer = (self.oauth_issuer_url or "").strip().rstrip("/")
        if not issuer:
            raise ConfigurationError(
                "CYBERBRAIN_OAUTH_ISSUER_URL is required when oauth is enabled"
            )
        parsed = urlparse(issuer)
        if not parsed.hostname or parsed.query or parsed.fragment:
            raise ConfigurationError(
                "oauth issuer URL must be an absolute URL without query or fragment"
            )
        if parsed.scheme != "https" and parsed.hostname not in _LOOPBACK_HOSTS:
            raise ConfigurationError(
                "oauth issuer URL must use https (http is allowed for loopback only)"
            )
        if not 30 <= self.oauth_code_ttl_seconds <= 600:
            raise ConfigurationError("oauth_code_ttl_seconds must be between 30 and 600")
        if not 60 <= self.oauth_access_token_ttl_seconds <= 86_400:
            raise ConfigurationError("oauth_access_token_ttl_seconds must be between 60 and 86400")
        if not self.oauth_access_token_ttl_seconds < self.oauth_refresh_token_ttl_seconds:
            raise ConfigurationError("oauth_refresh_token_ttl_seconds must exceed the access TTL")
        if self.oauth_refresh_token_ttl_seconds > 31_536_000:
            raise ConfigurationError("oauth_refresh_token_ttl_seconds must be at most 31536000")
        explicit = (self.oauth_signing_key or "").strip()
        if explicit and len(explicit) < 32:
            raise ConfigurationError("CYBERBRAIN_OAUTH_SIGNING_KEY must be at least 32 characters")
        if not explicit and not (self.mcp_auth_token or "").strip():
            raise ConfigurationError(
                "oauth requires CYBERBRAIN_OAUTH_SIGNING_KEY or CYBERBRAIN_MCP_AUTH_TOKEN"
            )

    def oauth_signing_key_material(self) -> bytes:
        """HMAC key for the login hand-off blob.

        An explicit key wins. Otherwise the key is derived from the static token
        with domain separation, so enabling OAuth never requires storing a
        second secret in the same file.
        """
        explicit = (self.oauth_signing_key or "").strip()
        if explicit:
            if len(explicit) < 32:
                raise ConfigurationError(
                    "CYBERBRAIN_OAUTH_SIGNING_KEY must be at least 32 characters"
                )
            return explicit.encode("utf-8")
        token = (self.mcp_auth_token or "").strip()
        if not token:
            raise ConfigurationError(
                "oauth requires CYBERBRAIN_OAUTH_SIGNING_KEY or CYBERBRAIN_MCP_AUTH_TOKEN"
            )
        return hmac.new(b"cyberbrain:oauth-signing", token.encode("utf-8"), hashlib.sha256).digest()

    def validate_dream_scheduler(self) -> None:
        """Validate the nightly Dream scheduler knobs.

        Deliberately independent of ``validate_runtime``: the scheduler
        container carries no MCP auth token or quota policy, so requiring the
        full runtime contract would fail closed for the wrong reason. Bounds
        are what the scheduler itself needs to trust before it scans.
        """
        if self.dream_scheduler_page_size < 1:
            raise ConfigurationError("CYBERBRAIN_DREAM_SCHEDULER_PAGE_SIZE must be >= 1")
        if self.dream_scheduler_max_points < 1:
            raise ConfigurationError("CYBERBRAIN_DREAM_SCHEDULER_MAX_POINTS must be >= 1")
        if self.dream_scheduler_quiet_minutes < 0:
            raise ConfigurationError("CYBERBRAIN_DREAM_SCHEDULER_QUIET_MINUTES must be >= 0")
        if self.dream_scheduler_topic_limit < 0:
            raise ConfigurationError("CYBERBRAIN_DREAM_SCHEDULER_TOPIC_LIMIT must be >= 0")
        if self.dream_scheduler_max_jobs < 1:
            raise ConfigurationError("CYBERBRAIN_DREAM_SCHEDULER_MAX_JOBS must be >= 1")
        if not _SCHEDULE_UTC_PATTERN.fullmatch(self.dream_scheduler_utc.strip()):
            raise ConfigurationError(
                "CYBERBRAIN_DREAM_SCHEDULER_UTC must be HH:MM between 00:00 and 23:59"
            )

    def validate_dream_worker(self) -> None:
        self.validate_runtime()
        if not (self.dream_reasoner_url or "").strip():
            raise ConfigurationError("CYBERBRAIN_DREAM_REASONER_URL is required for dream worker")
        if not self.dream_reasoner_tool.strip():
            raise ConfigurationError("dream_reasoner_tool must not be empty")
