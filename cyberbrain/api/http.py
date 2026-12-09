# SPDX-License-Identifier: MPL-2.0

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from threading import Lock

from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from cyberbrain.api.oauth import (
    CyberBrainOAuthProvider,
    OAuthTokenIdentity,
    build_oauth_provider,
    build_oauth_routes,
)
from cyberbrain.core.error_model import ErrorEnvelope, ErrorType
from cyberbrain.core.errors import ConfigurationError
from cyberbrain.core.metrics import MetricsRegistry
from cyberbrain.core.settings import Settings
from cyberbrain.mcp.server import server as mcp_server
from cyberbrain.tenancy import (
    CallerAuthority,
    IdentityScope,
    OperationClass,
    TrustedIdentityEvidence,
    authority_for_authenticated_scope,
    bind_authority,
    bind_trusted_identity,
)
from cyberbrain.tenancy.durable import restore_authority
from cyberbrain.tenancy.principals import PrincipalRegistry


class StreamableHTTPASGIApp:
    def __init__(self, session_manager: StreamableHTTPSessionManager):
        self._session_manager = session_manager

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self._session_manager.handle_request(scope, receive, send)


# `/ready` is unauthenticated and hits an embedding backend plus storage
# scrolls. The cache bounds that cost to one probe per interval regardless of
# how often an orchestration healthcheck polls it.
READINESS_CACHE_TTL_SECONDS = 5.0


def _header_value(scope: Scope, name: bytes) -> str | None:
    expected = name.lower()
    for key, value in scope.get("headers", []):
        if key.lower() == expected:
            return value.decode("latin-1")
    return None


def _authentication_source(scope: Scope, token: str) -> str | None:
    """Authenticate one request; a wrong X-API-Key falls back to Bearer.

    Either header alone authenticates. A wrong X-API-Key no longer blocks a
    correct Bearer token (previously the first present header decided).
    """
    api_key = _header_value(scope, b"x-api-key")
    if api_key is not None and hmac.compare_digest(api_key.encode(), token.encode()):
        return "mcp_x_api_key"

    auth_header = _header_value(scope, b"authorization")
    if auth_header is not None and auth_header.lower().startswith("bearer "):
        provided = auth_header[7:].strip()
        if hmac.compare_digest(provided.encode(), token.encode()):
            return "mcp_bearer"
    return None


def _authorized(scope: Scope, token: str) -> bool:
    return _authentication_source(scope, token) is not None


@dataclass(frozen=True)
class _ResolvedCaller:
    authentication_source: str
    principal_id: str
    authority: CallerAuthority
    token_digest: str
    identity_scope: IdentityScope | None


class RequireAuthMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        token: str,
        authority: CallerAuthority,
        *,
        trusted_agent_id: str | None = None,
        registry: PrincipalRegistry | None = None,
        oauth_provider: CyberBrainOAuthProvider | None = None,
        deployment_mode: str | None = None,
    ):
        if not token.strip() and registry is None and oauth_provider is None:
            raise ConfigurationError("auth token must not be empty")
        self._app = app
        self._registry = registry
        self._oauth = oauth_provider
        self._token = token
        self._authority = authority
        self._trusted_agent_id = trusted_agent_id.strip() if trusted_agent_id else None
        self._deployment_mode = deployment_mode

    def _oauth_identity(self, bearer_credential: str) -> OAuthTokenIdentity | None:
        if self._oauth is None or not bearer_credential:
            return None
        return self._oauth.resolve_access_token(bearer_credential)

    def _caller_from_oauth(self, identity: OAuthTokenIdentity) -> _ResolvedCaller | None:
        try:
            authority = restore_authority(identity.authority_snapshot)
        except ConfigurationError:
            return None
        if (
            self._deployment_mode is not None
            and authority.deployment_mode.value != self._deployment_mode
        ):
            # A token minted under another deployment profile must not carry
            # that profile's authority into this one.
            return None
        return _ResolvedCaller(
            authentication_source="oauth_access_token",
            principal_id=identity.principal_id,
            authority=authority,
            token_digest=identity.token_digest,
            identity_scope=identity.identity_scope,
        )

    def _resolve(self, scope: Scope) -> _ResolvedCaller | None:
        # Same fallback as before: a wrong X-API-Key must not block a correct
        # Bearer credential.
        api_key = _header_value(scope, b"x-api-key")
        auth_header = _header_value(scope, b"authorization") or ""
        bearer_credential = (
            auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
        )

        if self._registry is None:
            source = _authentication_source(scope, self._token)
            if source is not None:
                return _ResolvedCaller(
                    authentication_source=source,
                    principal_id="single_owner",
                    authority=self._authority,
                    token_digest=hashlib.sha256(self._token.encode()).hexdigest(),
                    identity_scope=(
                        IdentityScope.from_values(agent=self._trusted_agent_id)
                        if self._trusted_agent_id is not None
                        else None
                    ),
                )
            identity = self._oauth_identity(bearer_credential)
            return self._caller_from_oauth(identity) if identity is not None else None

        if api_key is not None:
            principal = self._registry.authenticate(api_key)
            if principal is not None:
                return _ResolvedCaller(
                    authentication_source="mcp_x_api_key",
                    principal_id=principal.principal_id,
                    authority=principal.authority,
                    token_digest=principal.credential_digest.hex(),
                    identity_scope=principal.identity_scope,
                )
        if bearer_credential:
            principal = self._registry.authenticate(bearer_credential)
            if principal is not None:
                return _ResolvedCaller(
                    authentication_source="mcp_bearer",
                    principal_id=principal.principal_id,
                    authority=principal.authority,
                    token_digest=principal.credential_digest.hex(),
                    identity_scope=principal.identity_scope,
                )
            identity = self._oauth_identity(bearer_credential)
            if identity is not None:
                return self._caller_from_oauth(identity)
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        resolved = self._resolve(scope)
        if resolved is None:
            body = json.dumps(
                ErrorEnvelope(
                    ErrorType.AUTHENTICATION,
                    "authentication required",
                    False,
                ).as_dict()
            ).encode("utf-8")
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode("ascii")),
                        (b"www-authenticate", b"Bearer"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return

        scope = {**scope, "user": AuthenticatedUser(AccessToken(
            token=resolved.token_digest, client_id=resolved.principal_id,
            subject=resolved.principal_id,
            scopes=sorted(operation.value for operation in resolved.authority.grant.operations),
        ))}

        with bind_authority(resolved.authority):
            if resolved.identity_scope is None:
                await self._app(scope, receive, send)
                return
            identity = TrustedIdentityEvidence.from_authentication_boundary(
                scope=resolved.identity_scope,
                authentication_source=resolved.authentication_source,
            )
            with bind_trusted_identity(identity):
                await self._app(scope, receive, send)


class BindAuthorityMiddleware:
    def __init__(self, app: ASGIApp, authority: CallerAuthority):
        self._app = app
        self._authority = authority

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        with bind_authority(self._authority):
            await self._app(scope, receive, send)


def create_app(
    settings: Settings,
    *,
    metrics: MetricsRegistry | None = None,
    readiness_probe: Callable[[], None] | None = None,
) -> Starlette:
    settings.validate_runtime()
    session_manager = StreamableHTTPSessionManager(
        mcp_server, json_response=False,
        max_sessions=settings.mcp_max_sessions,
        max_request_body_size=settings.mcp_max_request_bytes,
    )
    raw_mcp = StreamableHTTPASGIApp(session_manager)
    # Single-owner authority is intentionally total: one shared token carries
    # every operation on an empty scope. The token is the whole authority,
    # which is why validate_runtime forbids disabling auth on non-loopback
    # binds (see Settings).
    caller_authority = authority_for_authenticated_scope(
        settings.deployment_mode if not settings.principal_registry_file else 'single_owner',
        scope=IdentityScope(),
        operations=frozenset(OperationClass),
    )
    registry = PrincipalRegistry.load(
        settings.principal_registry_file, mode=settings.deployment_mode,
    ) if settings.principal_registry_file else None
    oauth_provider: CyberBrainOAuthProvider | None = None
    oauth_routes: list = []
    if settings.oauth_enabled:
        issuer_url = (settings.oauth_issuer_url or "").strip().rstrip("/")
        signing_key = settings.oauth_signing_key_material()
        oauth_provider = build_oauth_provider(
            store_path=settings.oauth_db,
            issuer_url=issuer_url,
            signing_key=signing_key,
            code_ttl_seconds=settings.oauth_code_ttl_seconds,
            access_token_ttl_seconds=settings.oauth_access_token_ttl_seconds,
            refresh_token_ttl_seconds=settings.oauth_refresh_token_ttl_seconds,
            registry=registry,
            single_owner_token=settings.mcp_auth_token,
            deployment_mode=settings.deployment_mode,
        )
        oauth_routes = build_oauth_routes(
            oauth_provider,
            issuer_url=issuer_url,
            signing_key=signing_key,
            dynamic_client_registration=settings.oauth_dynamic_client_registration,
        )
    protected_mcp: ASGIApp = (
        RequireAuthMiddleware(
            raw_mcp,
            settings.mcp_auth_token or "",
            caller_authority,
            trusted_agent_id=settings.trusted_agent_id,
            registry=registry,
            oauth_provider=oauth_provider,
            deployment_mode=settings.deployment_mode.value,
        )
        if settings.require_auth
        else BindAuthorityMiddleware(raw_mcp, caller_authority)
    )

    async def health(_request):  # noqa: ANN001, ANN202
        return JSONResponse({"status": "ok", "provider": "cyberbrain"})

    probe_lock = Lock()
    probe_checked_at = 0.0
    probe_ok = False

    def _probe_is_ready() -> bool:
        nonlocal probe_checked_at, probe_ok
        # The lock is held across the probe on purpose: concurrent readiness
        # hits collapse into one backend call instead of a stampede.
        with probe_lock:
            now = time.monotonic()
            if now - probe_checked_at >= READINESS_CACHE_TTL_SECONDS:
                try:
                    readiness_probe()
                except Exception:
                    probe_ok = False
                else:
                    probe_ok = True
                probe_checked_at = now
            return probe_ok

    async def ready(_request):  # noqa: ANN001, ANN202
        if readiness_probe is None:
            # No probe means readiness was never verified: report it instead
            # of claiming ok. The production entrypoint (api/main.py) always
            # passes a real probe, and the Dockerfile healthcheck uses it.
            return JSONResponse(
                {"status": "no_probe", "provider": "cyberbrain"},
                status_code=503,
            )
        if not _probe_is_ready():
            return JSONResponse(
                {"status": "unavailable", "provider": "cyberbrain"},
                status_code=503,
            )
        return JSONResponse({"status": "ok", "provider": "cyberbrain"})

    async def metrics_endpoint(request):  # noqa: ANN001, ANN202
        metrics_scope = None
        metrics_authorized = _authorized(request.scope, settings.mcp_auth_token or "")
        if registry is not None:
            api_key = _header_value(request.scope, b"x-api-key")
            bearer = _header_value(request.scope, b"authorization") or ""
            bearer_credential = (
                bearer[7:].strip() if bearer.lower().startswith("bearer ") else ""
            )
            principal = None
            if api_key is not None:
                principal = registry.authenticate(api_key)
            if principal is None and bearer_credential:
                principal = registry.authenticate(bearer_credential)
            metrics_scope = principal.authority.grant.scope if principal is not None else None
            metrics_authorized = (
                principal is not None
                and OperationClass.ADMIN_REVIEW in principal.authority.grant.operations
            )
        if not metrics_authorized and oauth_provider is not None:
            # An OAuth access token with admin-review authority reads metrics
            # the same way a principal credential does.
            bearer = _header_value(request.scope, b"authorization") or ""
            credential = bearer[7:].strip() if bearer.lower().startswith("bearer ") else ""
            identity = oauth_provider.resolve_access_token(credential) if credential else None
            if identity is not None:
                try:
                    authority = restore_authority(identity.authority_snapshot)
                except ConfigurationError:
                    authority = None
                if authority is not None and OperationClass.ADMIN_REVIEW in (
                    authority.grant.operations
                ):
                    metrics_scope = authority.grant.scope
                    metrics_authorized = True
        if settings.require_auth and not metrics_authorized:
            return JSONResponse(
                ErrorEnvelope(
                    ErrorType.AUTHENTICATION,
                    "authentication required",
                    False,
                ).as_dict(),
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        return JSONResponse((metrics or MetricsRegistry()).snapshot(scope=metrics_scope))

    @asynccontextmanager
    async def lifespan(_app: Starlette):
        async with session_manager.run():
            yield

    return Starlette(
        lifespan=lifespan,
        routes=[
            *oauth_routes,
            Route("/health", endpoint=health, methods=["GET"]),
            Route("/ready", endpoint=ready, methods=["GET"]),
            Route("/metrics", endpoint=metrics_endpoint, methods=["GET"]),
            Route("/mcp", endpoint=protected_mcp, methods=["GET", "POST", "DELETE"]),
        ],
    )
