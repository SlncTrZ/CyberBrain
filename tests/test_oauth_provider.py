# SPDX-License-Identifier: MPL-2.0

"""OAuth 2.1 + PKCE connector flow.

These tests exercise the real protocol handlers from the MCP SDK over HTTP, so
what is verified is the wire behavior a browser connector sees: dynamic
registration, the PKCE hand-off page, code exchange, refresh rotation, and
revocation. Identity is still a CyberBrain credential -- OAuth must not become a
second authorization path.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.testclient import TestClient

from cyberbrain.api import oauth as oauth_module
from cyberbrain.api.http import create_app
from cyberbrain.core.errors import ConfigurationError
from cyberbrain.core.settings import Settings

_OWNER_TOKEN = "owner-token-" + "a" * 40
_REDIRECT_URI = "https://claude.ai/api/mcp/auth_callback"


def _settings(tmp_path, **overrides) -> Settings:
    values = {
        "mcp_auth_token": _OWNER_TOKEN,
        "oauth_enabled": True,
        "oauth_issuer_url": "http://localhost:8767",
        "oauth_db": str(tmp_path / "oauth.sqlite"),
        "oauth_access_token_ttl_seconds": 600,
        "oauth_refresh_token_ttl_seconds": 3600,
    }
    values.update(overrides)
    return Settings(**values)


@pytest.fixture()
def client(tmp_path):
    # The context manager runs the app lifespan, which starts the MCP session
    # manager task group; without it /mcp cannot answer at all.
    with TestClient(create_app(_settings(tmp_path))) as value:
        yield value


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    return verifier, challenge


def _authorize(client: TestClient, client_id: str, challenge: str, state: str = "s1"):
    return client.get(
        "/authorize",
        params={
            "client_id": client_id,
            "redirect_uri": _REDIRECT_URI,
            "response_type": "code",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
        },
        follow_redirects=False,
    )


def _register(client: TestClient) -> str:
    response = client.post(
        "/register",
        json={
            "redirect_uris": [_REDIRECT_URI],
            "token_endpoint_auth_method": "none",
            "client_name": "oauth-test-client",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["client_id"]


def _login(client: TestClient, location: str, credential: str):
    auth_blob = parse_qs(urlparse(location).query)["auth"][0]
    page = client.get(location, follow_redirects=False)
    assert page.status_code == 200
    assert "Authorize connector" in page.text
    return client.post(
        oauth_module.LOGIN_PATH,
        data={"auth": auth_blob, "credential": credential},
        follow_redirects=False,
    )


def _callback_code(login_response) -> str:
    assert login_response.status_code == 302, login_response.text
    location = login_response.headers["location"]
    assert location.startswith(_REDIRECT_URI)
    return parse_qs(urlparse(location).query)["code"][0]


def _exchange(client: TestClient, client_id: str, verifier: str, code: str, **overrides):
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": client_id,
        "code_verifier": verifier,
        "redirect_uri": _REDIRECT_URI,
    }
    data.update(overrides)
    return client.post("/token", data=data)


def _issue_tokens(client: TestClient) -> tuple[str, dict]:
    client_id = _register(client)
    verifier, challenge = _pkce()
    location = _authorize(client, client_id, challenge).headers["location"]
    login = _login(client, location, _OWNER_TOKEN)
    response = _exchange(client, client_id, verifier, _callback_code(login))
    assert response.status_code == 200, response.text
    return client_id, response.json()


def _mcp_status(client: TestClient, token: str) -> int:
    return client.post(
        "/mcp",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": "2025-06-18",
        },
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    ).status_code


def test_full_pkce_flow_issues_working_access_token(client: TestClient) -> None:
    client_id, tokens = _issue_tokens(client)

    assert tokens["token_type"] == "Bearer"
    assert tokens["refresh_token"]
    assert tokens["expires_in"] == 600
    assert client_id

    assert _mcp_status(client, tokens["access_token"]) != 401


def test_static_bearer_keeps_working_when_oauth_is_enabled(client: TestClient) -> None:
    assert _mcp_status(client, _OWNER_TOKEN) != 401
    assert _mcp_status(client, "not-a-token") == 401


def test_pkce_verifier_mismatch_is_rejected(client: TestClient) -> None:
    client_id = _register(client)
    _verifier, challenge = _pkce()
    location = _authorize(client, client_id, challenge).headers["location"]
    login = _login(client, location, _OWNER_TOKEN)
    wrong_verifier, _ = _pkce()

    exchange = _exchange(client, client_id, wrong_verifier, _callback_code(login))

    assert exchange.status_code == 400
    assert exchange.json()["error"] == "invalid_grant"


def test_code_is_single_use(client: TestClient) -> None:
    client_id = _register(client)
    verifier, challenge = _pkce()
    location = _authorize(client, client_id, challenge).headers["location"]
    login = _login(client, location, _OWNER_TOKEN)
    code = _callback_code(login)

    assert _exchange(client, client_id, verifier, code).status_code == 200
    replay = _exchange(client, client_id, verifier, code)

    assert replay.status_code == 400
    assert replay.json()["error"] == "invalid_grant"


def test_refresh_rotation_invalidates_the_presented_token(client: TestClient) -> None:
    client_id, tokens = _issue_tokens(client)

    refreshed = client.post(
        "/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": tokens["refresh_token"],
            "client_id": client_id,
        },
    )

    assert refreshed.status_code == 200, refreshed.text
    rotated = refreshed.json()
    assert rotated["refresh_token"] != tokens["refresh_token"]
    assert _mcp_status(client, rotated["access_token"]) != 401

    replay = client.post(
        "/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": tokens["refresh_token"],
            "client_id": client_id,
        },
    )
    assert replay.status_code == 400


def test_login_rejects_a_wrong_credential_without_issuing_a_code(client: TestClient) -> None:
    client_id = _register(client)
    _verifier, challenge = _pkce()

    response = _login(
        client, _authorize(client, client_id, challenge).headers["location"], "wrong-token",
    )

    assert response.status_code == 401
    assert "location" not in response.headers


def test_expired_access_token_is_refused(client: TestClient, monkeypatch) -> None:
    _client_id, tokens = _issue_tokens(client)
    assert _mcp_status(client, tokens["access_token"]) != 401

    real_now = oauth_module._now
    monkeypatch.setattr(oauth_module, "_now", lambda: real_now() + 10_000)
    assert _mcp_status(client, tokens["access_token"]) == 401


def test_revocation_disables_the_access_token(client: TestClient) -> None:
    # Revocation is client-authenticated in the SDK handler, so this uses a
    # confidential client. Public PKCE clients let tokens expire instead.
    registration = client.post(
        "/register",
        json={"redirect_uris": [_REDIRECT_URI], "client_name": "revoking-client"},
    )
    assert registration.status_code == 201, registration.text
    client_id = registration.json()["client_id"]
    client_secret = registration.json()["client_secret"]
    assert client_secret

    verifier, challenge = _pkce()
    location = _authorize(client, client_id, challenge).headers["location"]
    login = _login(client, location, _OWNER_TOKEN)
    tokens = _exchange(
        client, client_id, verifier, _callback_code(login), client_secret=client_secret,
    ).json()

    revoke = client.post(
        "/revoke",
        data={
            "token": tokens["access_token"],
            "client_id": client_id,
            "client_secret": client_secret,
        },
    )

    assert revoke.status_code == 200, revoke.text
    assert _mcp_status(client, tokens["access_token"]) == 401


def test_registration_rejects_non_https_redirect_uri(client: TestClient) -> None:
    response = client.post(
        "/register",
        json={
            "redirect_uris": ["http://evil.example/callback"],
            "token_endpoint_auth_method": "none",
        },
    )

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_redirect_uri"


def test_metadata_documents_are_published(client: TestClient) -> None:
    server = client.get("/.well-known/oauth-authorization-server")
    resource = client.get("/.well-known/oauth-protected-resource/mcp")

    assert server.status_code == 200
    assert server.json()["token_endpoint"].endswith("/token")
    assert resource.status_code == 200
    assert resource.json()["resource"].endswith("/mcp")


def test_oauth_is_off_by_default_and_needs_an_issuer(tmp_path) -> None:
    assert Settings(mcp_auth_token=_OWNER_TOKEN).oauth_enabled is False

    with pytest.raises(ConfigurationError):
        _settings(tmp_path, oauth_issuer_url=None).validate_runtime()
    with pytest.raises(ConfigurationError):
        _settings(tmp_path, oauth_issuer_url="http://cyberbrain.example.com").validate_runtime()
    with pytest.raises(ConfigurationError):
        _settings(tmp_path, oauth_signing_key="too-short").validate_runtime()


def test_signing_key_is_derived_from_the_static_token(tmp_path) -> None:
    derived = _settings(tmp_path).oauth_signing_key_material()
    explicit = _settings(tmp_path, oauth_signing_key="k" * 32).oauth_signing_key_material()

    assert len(derived) == 32
    assert derived != _OWNER_TOKEN.encode()
    assert explicit == b"k" * 32


def test_credential_gate_binds_a_registry_principal_not_a_new_identity(
    tmp_path, monkeypatch,
) -> None:
    monkeypatch.setenv("OAUTH_TEST_AGENT_CREDENTIAL", "agent-a-credential-" + "b" * 32)
    registry_file = tmp_path / "principals.json"
    registry_file.write_text(
        """
        {
          "schema": 1,
          "principals": [
            {
              "principal_id": "agent_a",
              "credential_env": "OAUTH_TEST_AGENT_CREDENTIAL",
              "scope": {"agent": "agent_a"},
              "operations": ["read", "write"]
            }
          ]
        }
        """,
        encoding="utf-8",
    )
    from cyberbrain.tenancy.auth import DeploymentMode
    from cyberbrain.tenancy.principals import PrincipalRegistry

    registry = PrincipalRegistry.load(registry_file, mode=DeploymentMode.AGENT_READY)
    gate = oauth_module.OAuthCredentialGate(
        registry=registry,
        single_owner_token=_OWNER_TOKEN,
        single_owner_authority=None,
    )

    resolved = gate.resolve("agent-a-credential-" + "b" * 32)

    assert resolved is not None
    principal_id, authority_json, identity_scope = resolved
    assert principal_id == "agent_a"
    assert identity_scope.agent == frozenset({"agent_a"})
    assert '"mode":"agent_ready"' in authority_json
    # The static single-owner token is not a registry credential.
    assert gate.resolve(_OWNER_TOKEN) is None

def test_registry_deployment_builds_provider_without_a_single_owner_authority(
    tmp_path, monkeypatch,
) -> None:
    """agent_ready/multi_user must not need the single-owner fallback.

    Building that fallback unconditionally raised at startup for every
    registry-backed deployment, because those profiles require identity scope.
    """
    monkeypatch.setenv("OAUTH_TEST_AGENT_CREDENTIAL", "agent-a-credential-" + "b" * 32)
    registry_file = tmp_path / "principals.json"
    registry_file.write_text(
        """
        {
          "schema": 1,
          "principals": [
            {
              "principal_id": "agent_a",
              "credential_env": "OAUTH_TEST_AGENT_CREDENTIAL",
              "scope": {"agent": "agent_a"},
              "operations": ["read", "write"]
            }
          ]
        }
        """,
        encoding="utf-8",
    )
    from cyberbrain.tenancy.auth import DeploymentMode
    from cyberbrain.tenancy.principals import PrincipalRegistry

    registry = PrincipalRegistry.load(registry_file, mode=DeploymentMode.AGENT_READY)
    provider = oauth_module.build_oauth_provider(
        store_path=str(tmp_path / "oauth.sqlite"),
        issuer_url="http://localhost:8767",
        signing_key=b"k" * 32,
        code_ttl_seconds=60,
        access_token_ttl_seconds=600,
        refresh_token_ttl_seconds=3600,
        registry=registry,
        single_owner_token=None,
    )

    resolved = provider.resolve_credential("agent-a-credential-" + "b" * 32)
    assert resolved is not None
    assert resolved[0] == "agent_a"
    assert provider.resolve_credential(_OWNER_TOKEN) is None
