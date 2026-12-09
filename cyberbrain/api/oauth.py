# SPDX-License-Identifier: MPL-2.0
"""OAuth 2.1 authorization server for the MCP endpoint.

Browser-based connectors (Claude Desktop, Claude.ai, MCP Inspector) register a
client dynamically, run PKCE S256, and then send the issued bearer token. This
module implements only the provider side of that flow; the protocol handlers,
metadata document, and PKCE verification come from the MCP SDK, so the wire
behavior is the one clients already test against.

Identity is deliberately not invented here. The one thing the login page asks
for is an existing CyberBrain credential (a principal credential when a
principal registry is configured, otherwise the single-owner token). That
keeps one authority model: OAuth wraps a credential the operator already
issued, it never creates a second user database or a second authority path.

Every stored artifact is a digest. Authorization codes are single-use and
short-lived; refresh tokens rotate on use, so a stolen refresh token is worth
at most one exchange.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import secrets
import sqlite3
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    OAuthClientInformationFull,
    OAuthToken,
    RefreshToken,
    RegistrationError,
    TokenError,
)
from mcp.server.auth.routes import create_auth_routes, create_protected_resource_routes
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from pydantic import AnyHttpUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.routing import Route

from cyberbrain.core.errors import ConfigurationError
from cyberbrain.tenancy.auth import DeploymentMode, authority_for_authenticated_scope
from cyberbrain.tenancy.durable import authority_snapshot, restore_authority
from cyberbrain.tenancy.models import IdentityScope, OperationClass
from cyberbrain.tenancy.principals import PrincipalRegistry

LOGIN_PATH = "/authorize/login"
ACCESS_TOKEN_KIND = "access"
REFRESH_TOKEN_KIND = "refresh"
DEFAULT_SCOPE = "mcp"
_MAX_CLIENTS = 1000
_KIND_VALUES = (ACCESS_TOKEN_KIND, REFRESH_TOKEN_KIND)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _now() -> float:
    return time.time()


@dataclass(frozen=True)
class OAuthTokenIdentity:
    """Resolved caller for one presented OAuth access token."""

    principal_id: str
    client_id: str
    authority_snapshot: str
    identity_scope: IdentityScope
    scopes: tuple[str, ...]
    token_digest: str


class OAuthStore:
    """SQLite-backed client, code, and token registry (digests only)."""

    def __init__(self, path: str | Path) -> None:
        self._path = str(path)
        parent = Path(self._path).expanduser().resolve().parent
        parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._path)
        connection.row_factory = sqlite3.Row
        return connection

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS oauth_clients (
                    client_id TEXT PRIMARY KEY,
                    client_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS oauth_codes (
                    code_hash TEXT PRIMARY KEY,
                    code_json TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    authority_json TEXT NOT NULL,
                    scope_json TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    used_at TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS oauth_tokens (
                    token_hash TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    client_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    authority_json TEXT NOT NULL,
                    scope_json TEXT NOT NULL,
                    scopes_json TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    revoked_at TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )

    def save_client(self, client: OAuthClientInformationFull) -> None:
        if not client.client_id:
            raise ValueError("registered client must carry a client_id")
        with self._connect() as connection:
            existing = connection.execute(
                "SELECT client_id FROM oauth_clients WHERE client_id=?", (client.client_id,),
            ).fetchone()
            if existing is None:
                count = connection.execute(
                    "SELECT COUNT(*) FROM oauth_clients"
                ).fetchone()[0]
                if count >= _MAX_CLIENTS:
                    raise RegistrationError(
                        error="invalid_client_metadata",
                        error_description="client registration limit reached",
                    )
            connection.execute(
                """
                INSERT INTO oauth_clients (client_id, client_json, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(client_id) DO UPDATE SET client_json=excluded.client_json
                """,
                (
                    client.client_id,
                    client.model_dump_json(),
                    datetime.now(UTC).isoformat(),
                ),
            )

    def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT client_json FROM oauth_clients WHERE client_id=?", (client_id,),
            ).fetchone()
        if row is None:
            return None
        return OAuthClientInformationFull.model_validate_json(row["client_json"])

    def save_code(
        self,
        code: AuthorizationCode,
        *,
        principal_id: str,
        authority_json: str,
        identity_scope: IdentityScope,
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO oauth_codes (
                    code_hash, code_json, principal_id, authority_json,
                    scope_json, expires_at, used_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?)
                """,
                (
                    _digest(code.code),
                    code.model_dump_json(),
                    principal_id,
                    authority_json,
                    json.dumps(identity_scope.as_dict(), sort_keys=True),
                    float(code.expires_at),
                    datetime.now(UTC).isoformat(),
                ),
            )

    def get_code(self, code_value: str) -> dict[str, Any] | None:
        """Load a live code without consuming it (PKCE verification step)."""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM oauth_codes WHERE code_hash=?", (_digest(code_value),),
            ).fetchone()
        if row is None or row["used_at"] is not None:
            return None
        if float(row["expires_at"]) <= _now():
            return None
        return dict(row)

    def consume_code(self, code_value: str) -> dict[str, Any] | None:
        """Atomically mark a code used; a replayed code returns ``None``."""
        code_hash = _digest(code_value)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM oauth_codes WHERE code_hash=?", (code_hash,),
            ).fetchone()
            if row is None or row["used_at"] is not None:
                return None
            if float(row["expires_at"]) <= _now():
                return None
            updated = connection.execute(
                "UPDATE oauth_codes SET used_at=? WHERE code_hash=? AND used_at IS NULL",
                (datetime.now(UTC).isoformat(), code_hash),
            )
            if updated.rowcount != 1:
                return None
        return dict(row)

    def save_token(
        self,
        token_value: str,
        *,
        kind: str,
        client_id: str,
        principal_id: str,
        authority_json: str,
        identity_scope: IdentityScope,
        scopes: list[str],
        expires_at: float,
    ) -> None:
        if kind not in _KIND_VALUES:
            raise ValueError(f"unknown token kind: {kind!r}")
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO oauth_tokens (
                    token_hash, kind, client_id, principal_id, authority_json,
                    scope_json, scopes_json, expires_at, revoked_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                """,
                (
                    _digest(token_value),
                    kind,
                    client_id,
                    principal_id,
                    authority_json,
                    json.dumps(identity_scope.as_dict(), sort_keys=True),
                    json.dumps(list(scopes)),
                    float(expires_at),
                    datetime.now(UTC).isoformat(),
                ),
            )

    def get_token(self, token_value: str, *, kind: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM oauth_tokens WHERE token_hash=? AND kind=?",
                (_digest(token_value), kind),
            ).fetchone()
        if row is None or row["revoked_at"] is not None:
            return None
        if float(row["expires_at"]) <= _now():
            return None
        return dict(row)

    def revoke(self, token_value: str) -> bool:
        with self._connect() as connection:
            updated = connection.execute(
                """
                UPDATE oauth_tokens SET revoked_at=?
                WHERE token_hash=? AND revoked_at IS NULL
                """,
                (datetime.now(UTC).isoformat(), _digest(token_value)),
            )
        return updated.rowcount == 1

    def prune(self) -> int:
        now = _now()
        with self._connect() as connection:
            codes = connection.execute(
                "DELETE FROM oauth_codes WHERE expires_at <= ?", (now,),
            ).rowcount
            tokens = connection.execute(
                "DELETE FROM oauth_tokens WHERE expires_at <= ?", (now,),
            ).rowcount
        return int(codes or 0) + int(tokens or 0)


class OAuthCredentialGate:
    """Resolves the credential typed on the login page to one authority."""

    def __init__(
        self,
        *,
        registry: PrincipalRegistry | None,
        single_owner_token: str | None,
        single_owner_authority: Any,
    ) -> None:
        if registry is None and not (single_owner_token or "").strip():
            raise ConfigurationError("oauth requires a principal registry or a static token")
        self._registry = registry
        self._single_owner_token = single_owner_token or ""
        self._single_owner_authority = single_owner_authority

    def resolve(self, credential: str) -> tuple[str, str, IdentityScope] | None:
        """Return ``(principal_id, authority_json, identity_scope)`` or ``None``."""
        value = credential.strip()
        if not value:
            return None
        if self._registry is not None:
            principal = self._registry.authenticate(value)
            if principal is None:
                return None
            return (
                principal.principal_id,
                authority_snapshot(principal.authority),
                principal.identity_scope,
            )
        if not self._single_owner_token or not hmac.compare_digest(
            value.encode(), self._single_owner_token.encode(),
        ):
            return None
        authority = self._single_owner_authority
        return (
            "single_owner",
            authority_snapshot(authority),
            authority.grant.scope,
        )


class CyberBrainOAuthProvider:
    """MCP SDK authorization-server provider backed by ``OAuthStore``."""

    def __init__(
        self,
        *,
        store: OAuthStore,
        gate: OAuthCredentialGate,
        issuer_url: str,
        signing_key: bytes,
        code_ttl_seconds: int,
        access_token_ttl_seconds: int,
        refresh_token_ttl_seconds: int,
    ) -> None:
        self._store = store
        self._gate = gate
        self._issuer_url = issuer_url.rstrip("/")
        self._signing_key = signing_key
        self._code_ttl = code_ttl_seconds
        self._access_ttl = access_token_ttl_seconds
        self._refresh_ttl = refresh_token_ttl_seconds

    # ---- client registration -------------------------------------------------
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self._store.get_client(client_id.strip())

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        redirect_uris = client_info.redirect_uris or []
        if not redirect_uris:
            raise RegistrationError(
                error="invalid_redirect_uri",
                error_description="at least one redirect URI is required",
            )
        for uri in redirect_uris:
            parsed = urlparse(str(uri))
            if parsed.scheme == "https":
                continue
            if parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}:
                continue
            raise RegistrationError(
                error="invalid_redirect_uri",
                error_description=(
                    "redirect URIs must use https (http is allowed for loopback only)"
                ),
            )
        self._store.save_client(client_info)

    # ---- authorization -------------------------------------------------------
    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams,
    ) -> str:
        blob = _sign(
            {
                "v": 1,
                "exp": int(_now()) + max(self._code_ttl, 60) * 10,
                "client_id": client.client_id,
                "redirect_uri": str(params.redirect_uri),
                "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
                "code_challenge": params.code_challenge,
                "state": params.state,
                "scopes": list(params.scopes or []),
                "resource": params.resource,
            },
            self._signing_key,
        )
        return f"{self._issuer_url}{LOGIN_PATH}?{urlencode({'auth': blob})}"

    def resolve_credential(self, credential: str) -> tuple[str, str, IdentityScope] | None:
        return self._gate.resolve(credential)

    def create_authorization_code(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        redirect_uri_provided_explicitly: bool,
        code_challenge: str,
        scopes: list[str],
        resource: str | None,
        principal_id: str,
        authority_json: str,
        identity_scope: IdentityScope,
    ) -> str:
        code_value = secrets.token_urlsafe(32)
        self._store.save_code(
            AuthorizationCode(
                code=code_value,
                scopes=scopes,
                expires_at=_now() + self._code_ttl,
                client_id=client_id,
                code_challenge=code_challenge,
                redirect_uri=redirect_uri,
                redirect_uri_provided_explicitly=redirect_uri_provided_explicitly,
                resource=resource,
                subject=principal_id,
            ),
            principal_id=principal_id,
            authority_json=authority_json,
            identity_scope=identity_scope,
        )
        return code_value

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str,
    ) -> AuthorizationCode | None:
        row = self._store.get_code(authorization_code)
        if row is None:
            return None
        code = AuthorizationCode.model_validate_json(row["code_json"])
        if code.client_id != client.client_id:
            return None
        return code

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode,
    ) -> OAuthToken:
        if authorization_code.client_id != client.client_id:
            raise TokenError(
                error="invalid_grant",
                error_description="code was not issued to this client",
            )
        row = self._store.consume_code(authorization_code.code)
        if row is None:
            raise TokenError(
                error="invalid_grant",
                error_description="authorization code is no longer valid",
            )
        return self._issue(
            client_id=client.client_id,
            principal_id=str(row["principal_id"]),
            authority_json=str(row["authority_json"]),
            scope_json=str(row["scope_json"]),
            scopes=list(authorization_code.scopes) or [DEFAULT_SCOPE],
            resource=authorization_code.resource,
        )

    # ---- tokens --------------------------------------------------------------
    async def load_access_token(self, token: str) -> AccessToken | None:
        identity = self.resolve_access_token(token)
        if identity is None:
            return None
        # The SDK hands this value back to revoke_token(), so it must be the
        # presented token, not the digest. Nothing persists it.
        return AccessToken(
            token=token,
            client_id=identity.client_id,
            scopes=list(identity.scopes),
            subject=identity.principal_id,
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str,
    ) -> RefreshToken | None:
        row = self._store.get_token(refresh_token, kind=REFRESH_TOKEN_KIND)
        if row is None or str(row["client_id"]) != client.client_id:
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=client.client_id,
            scopes=[str(scope) for scope in json.loads(row["scopes_json"] or "[]")],
            expires_at=int(float(row["expires_at"])),
            subject=str(row["principal_id"]),
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        row = self._store.get_token(refresh_token.token, kind=REFRESH_TOKEN_KIND)
        if row is None or str(row["client_id"]) != client.client_id:
            raise TokenError(
                error="invalid_grant",
                error_description="refresh token is no longer valid",
            )
        granted = [str(scope) for scope in json.loads(row["scopes_json"] or "[]")]
        if scopes and not set(scopes).issubset(set(granted)):
            raise TokenError(error="invalid_scope", error_description="refresh cannot widen scopes")
        # Rotation: the presented refresh token dies with this exchange.
        self._store.revoke(refresh_token.token)
        return self._issue(
            client_id=client.client_id,
            principal_id=str(row["principal_id"]),
            authority_json=str(row["authority_json"]),
            scope_json=str(row["scope_json"]),
            scopes=granted,
            resource=refresh_token.resource,
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        self._store.revoke(token.token)

    # ---- CyberBrain-specific seam -------------------------------------------
    def resolve_access_token(self, token_value: str) -> OAuthTokenIdentity | None:
        row = self._store.get_token(token_value, kind=ACCESS_TOKEN_KIND)
        if row is None:
            return None
        needed = {
            "token_hash", "client_id", "principal_id",
            "authority_json", "scope_json", "scopes_json",
        }
        if not needed.issubset(row):
            return None
        try:
            scope_values = json.loads(row["scope_json"] or "{}")
            identity_scope = (
                IdentityScope.from_values(**scope_values) if scope_values else IdentityScope()
            )
            # Prove the stored snapshot is still restorable before trusting it.
            restore_authority(str(row["authority_json"]))
        except (TypeError, ValueError, KeyError):
            return None
        return OAuthTokenIdentity(
            principal_id=str(row["principal_id"]),
            client_id=str(row["client_id"]),
            authority_snapshot=str(row["authority_json"]),
            identity_scope=identity_scope,
            scopes=tuple(str(scope) for scope in json.loads(row["scopes_json"] or "[]")),
            token_digest=row["token_hash"],
        )

    def _issue(
        self,
        *,
        client_id: str,
        principal_id: str,
        authority_json: str,
        scope_json: str,
        scopes: list[str],
        resource: str | None,
    ) -> OAuthToken:
        # The resource indicator is recorded on the code/token request path but
        # is not used for routing here: one deployment serves one resource.
        del resource
        identity_scope = (
            IdentityScope.from_values(**json.loads(scope_json)) if scope_json else IdentityScope()
        )
        access_token = secrets.token_urlsafe(32)
        refresh_token = secrets.token_urlsafe(32)
        self._store.save_token(
            access_token,
            kind=ACCESS_TOKEN_KIND,
            client_id=client_id,
            principal_id=principal_id,
            authority_json=authority_json,
            identity_scope=identity_scope,
            scopes=scopes,
            expires_at=_now() + self._access_ttl,
        )
        self._store.save_token(
            refresh_token,
            kind=REFRESH_TOKEN_KIND,
            client_id=client_id,
            principal_id=principal_id,
            authority_json=authority_json,
            identity_scope=identity_scope,
            scopes=scopes,
            expires_at=_now() + self._refresh_ttl,
        )
        return OAuthToken(
            access_token=access_token,
            expires_in=self._access_ttl,
            scope=" ".join(scopes) if scopes else None,
            refresh_token=refresh_token,
        )


# ---- signed login hand-off ---------------------------------------------------


def _sign(payload: dict[str, Any], key: bytes) -> str:
    body = base64.urlsafe_b64encode(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).rstrip(b"=")
    signature = hmac.new(key, body, hashlib.sha256).digest()
    return f"{body.decode()}.{base64.urlsafe_b64encode(signature).rstrip(b'=').decode()}"


def _verify(blob: str, key: bytes) -> dict[str, Any] | None:
    try:
        body, signature = blob.split(".", 1)
        expected = hmac.new(key, body.encode("utf-8"), hashlib.sha256).digest()
        provided = base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4))
    except (ValueError, TypeError):
        return None
    if not hmac.compare_digest(expected, provided):
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    try:
        if float(payload.get("exp", 0)) <= _now():
            return None
    except (TypeError, ValueError):
        return None
    return payload


_LOGIN_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>CyberBrain — authorize connector</title>
<style>
body{{font-family:system-ui,sans-serif;max-width:28rem;margin:4rem auto;
padding:0 1.5rem;color:#1b1b1b}}
h1{{font-size:1.25rem}}p{{font-size:.9rem;line-height:1.5;color:#444}}
input{{width:100%;padding:.6rem;font-size:1rem;box-sizing:border-box}}
button{{margin-top:1rem;width:100%;padding:.65rem;font-size:1rem;cursor:pointer}}
.error{{color:#a11;font-size:.9rem}}
</style></head><body>
<h1>Authorize connector</h1>
<p>Paste the CyberBrain credential this connector should use. It is sent once
to this server over this request and stored only as a digest.</p>
{error}
<form method="post" action="{action}">
<input type="hidden" name="auth" value="{blob}">
<label for="credential">Credential</label>
<input id="credential" name="credential" type="password" autocomplete="off"
       autocapitalize="off" spellcheck="false" required>
<button type="submit">Authorize</button>
</form>
</body></html>
"""


def _login_page(blob: str, *, error: str | None = None) -> HTMLResponse:
    body = _LOGIN_PAGE.format(
        action=html.escape(LOGIN_PATH, quote=True),
        blob=html.escape(blob, quote=True),
        error=f'<p class="error">{html.escape(error)}</p>' if error else "",
    )
    return HTMLResponse(
        body,
        status_code=401 if error else 200,
        headers={
            "Cache-Control": "no-store",
            # No form-action directive on purpose: browsers enforce it on the
            # redirect that follows a form submission, which would block the
            # 302 back to the connector's redirect URI.
            "Content-Security-Policy": (
                "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
                "frame-ancestors 'none'"
            ),
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        },
    )


def _redirect_with_code(payload: dict[str, Any], code: str) -> RedirectResponse:
    query: dict[str, str] = {"code": code}
    state = payload.get("state")
    if isinstance(state, str) and state:
        query["state"] = state
    separator = "&" if "?" in str(payload["redirect_uri"]) else "?"
    return RedirectResponse(
        url=f"{payload['redirect_uri']}{separator}{urlencode(query)}",
        status_code=302,
        headers={"Cache-Control": "no-store"},
    )


def build_oauth_routes(
    provider: CyberBrainOAuthProvider,
    *,
    issuer_url: str,
    signing_key: bytes,
    dynamic_client_registration: bool = True,
) -> list[Route]:
    """Authorization-server routes plus the credential hand-off page."""

    async def login(request: Request) -> JSONResponse | HTMLResponse | RedirectResponse:
        if request.method == "GET":
            blob = request.query_params.get("auth", "")
            payload = _verify(blob, signing_key)
            if payload is None:
                return JSONResponse(
                    {
                        "error": "invalid_request",
                        "error_description": "authorization request expired",
                    },
                    status_code=400,
                    headers={"Cache-Control": "no-store"},
                )
            return _login_page(blob)

        form = await request.form()
        blob = str(form.get("auth") or "")
        payload = _verify(blob, signing_key)
        if payload is None:
            return JSONResponse(
                {"error": "invalid_request", "error_description": "authorization request expired"},
                status_code=400,
                headers={"Cache-Control": "no-store"},
            )
        resolved = provider.resolve_credential(str(form.get("credential") or ""))
        if resolved is None:
            return _login_page(blob, error="Credential was not accepted.")
        principal_id, authority_json, identity_scope = resolved
        scopes = [str(scope) for scope in payload.get("scopes") or []] or [DEFAULT_SCOPE]
        code_value = provider.create_authorization_code(
            client_id=str(payload["client_id"]),
            redirect_uri=str(payload["redirect_uri"]),
            redirect_uri_provided_explicitly=bool(
                payload.get("redirect_uri_provided_explicitly", True)
            ),
            code_challenge=str(payload["code_challenge"]),
            scopes=scopes,
            resource=payload.get("resource"),
            principal_id=principal_id,
            authority_json=authority_json,
            identity_scope=identity_scope,
        )
        return _redirect_with_code(payload, code_value)

    return [
        Route(LOGIN_PATH, endpoint=login, methods=["GET", "POST"]),
        *create_auth_routes(
            provider,
            issuer_url=AnyHttpUrl(issuer_url),
            client_registration_options=ClientRegistrationOptions(
                enabled=dynamic_client_registration,
                valid_scopes=[DEFAULT_SCOPE],
                default_scopes=[DEFAULT_SCOPE],
            ),
            revocation_options=RevocationOptions(enabled=True),
        ),
        *create_protected_resource_routes(
            resource_url=AnyHttpUrl(f"{issuer_url.rstrip('/')}/mcp"),
            authorization_servers=[AnyHttpUrl(issuer_url)],
            scopes_supported=[DEFAULT_SCOPE],
            resource_name="CyberBrain",
        ),
    ]


def build_oauth_provider(
    *,
    store_path: str,
    issuer_url: str,
    signing_key: bytes,
    code_ttl_seconds: int,
    access_token_ttl_seconds: int,
    refresh_token_ttl_seconds: int,
    registry: PrincipalRegistry | None,
    single_owner_token: str | None,
) -> CyberBrainOAuthProvider:
    # The single-owner authority is only a fallback for deployments without a
    # principal registry. Building it under another deployment mode would raise
    # at startup even though the registry path would never use it.
    single_owner_authority = (
        authority_for_authenticated_scope(
            DeploymentMode.SINGLE_OWNER,
            scope=IdentityScope(),
            operations=frozenset(OperationClass),
        )
        if registry is None
        else None
    )
    gate = OAuthCredentialGate(
        registry=registry,
        single_owner_token=single_owner_token,
        single_owner_authority=single_owner_authority,
    )
    store = OAuthStore(store_path)
    store.prune()
    return CyberBrainOAuthProvider(
        store=store,
        gate=gate,
        issuer_url=issuer_url,
        signing_key=signing_key,
        code_ttl_seconds=code_ttl_seconds,
        access_token_ttl_seconds=access_token_ttl_seconds,
        refresh_token_ttl_seconds=refresh_token_ttl_seconds,
    )
