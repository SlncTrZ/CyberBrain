# OAuth Connector Guide

Browser-based MCP clients (Claude Desktop custom connectors, Claude.ai, MCP
Inspector) cannot paste a bearer token through a "just add the URL" flow. This
guide turns on the optional OAuth 2.1 + PKCE authorization server so those
clients can connect with a browser sign-in while every request still resolves
to one CyberBrain credential.

The bearer and `X-API-Key` paths are unchanged. OAuth is additive and off by
default.

## What it does and does not do

It does:

- publish authorization-server and protected-resource metadata;
- register clients dynamically (RFC 7591) so a connector needs only the URL;
- require PKCE `S256` on the code flow;
- accept **an existing credential** on a single form page and bind the issued
  token to that credential's authority and identity scope;
- rotate refresh tokens on use and store only digests.

It does not:

- create user accounts, passwords, or a second identity store;
- widen authority: the token carries exactly the authority of the credential
  that authorized it;
- replace the principal registry. Without a registry, the single-owner token is
  the only credential the page accepts.

## Enable it

```bash
CYBERBRAIN_OAUTH_ENABLED=true
CYBERBRAIN_OAUTH_ISSUER_URL=https://cyberbrain.example.com
# Optional: defaults to a key derived from CYBERBRAIN_MCP_AUTH_TOKEN.
# CYBERBRAIN_OAUTH_SIGNING_KEY=<at least 32 characters>
```

The issuer URL must be the public origin that reaches this service, because the
connector discovers the endpoints from it. HTTPS is required except for
loopback development.

Optional knobs:

| Variable | Default | Meaning |
| --- | --- | --- |
| `CYBERBRAIN_OAUTH_DB` | `/data/oauth.sqlite` | Client, code, and token store |
| `CYBERBRAIN_OAUTH_DYNAMIC_CLIENT_REGISTRATION` | `true` | Allow connectors to self-register |
| `CYBERBRAIN_OAUTH_CODE_TTL_SECONDS` | `60` | Authorization code lifetime (30–600) |
| `CYBERBRAIN_OAUTH_ACCESS_TOKEN_TTL_SECONDS` | `3600` | Access token lifetime (60–86400) |
| `CYBERBRAIN_OAUTH_REFRESH_TOKEN_TTL_SECONDS` | `2592000` | Refresh token lifetime (> access TTL) |

Restart the service and confirm the metadata document responds:

```bash
curl -s https://cyberbrain.example.com/.well-known/oauth-authorization-server
```

## Connect a client

1. Add a custom connector with the MCP URL, for example
   `https://cyberbrain.example.com/mcp`.
2. The client discovers the authorization server and opens the sign-in page.
3. Paste the CyberBrain credential the connector should act as:
   - a principal credential when `CYBERBRAIN_PRINCIPAL_REGISTRY_FILE` is set;
   - otherwise the single-owner token.
4. Approve. The client exchanges the code (PKCE `S256`) and starts calling
   `/mcp` with the issued access token.

The credential is used once on that request. Only its digest exists afterwards.

## Endpoints

| Path | Purpose |
| --- | --- |
| `/.well-known/oauth-authorization-server` | Authorization-server metadata |
| `/.well-known/oauth-protected-resource/mcp` | Protected-resource metadata |
| `/register` | Dynamic client registration |
| `/authorize` | Authorization request (SDK handler) |
| `/authorize/login` | Credential hand-off page |
| `/token` | Code and refresh-token grants |
| `/revoke` | Token revocation |

## Security properties

- Codes are single-use, short-lived, and consumed atomically; a replay returns
  `invalid_grant`.
- Codes and tokens are stored as SHA-256 digests only.
- Refresh tokens rotate: the presented token dies with the exchange.
- Redirect URIs must be `https`, except loopback `http`.
- Tokens are bound to the deployment mode they were minted under; a token from
  another profile is refused rather than re-scoped.
- The login page sets `no-store`, `nosniff`, `no-referrer`, and a CSP without
  scripts. `form-action` is deliberately omitted: browsers apply it to the
  redirect that follows a form submission, which would block the callback.

## Operations

- Expired codes and tokens are pruned when the provider is built (service
  start).
- Revoking a token immediately makes `/mcp` answer `401`. The revocation
  endpoint is client-authenticated, so it needs a confidential client
  (`token_endpoint_auth_method` other than `none`); public PKCE clients let
  tokens expire instead.
- If a credential is compromised, rotate it in the principal registry (or the
  static token) **and** delete `oauth.sqlite`. Tokens issued to the old
  credential stay valid until they expire otherwise.
- `oauth.sqlite` is operational state, not canonical data: it is not part of a
  Knowledge/Episodic backup, and losing it only forces connectors to
  re-authorize.
