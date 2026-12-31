# API Tokens

## Overview

Opaque, randomly generated tokens that authenticate API requests via the `X-API-KEY` header. Each user can have multiple active tokens. The plaintext is returned only once at creation.

Tokens are stored as HMAC-SHA256 hashes in a dedicated `api_token` MongoDB collection. Revoked tokens are kept for audit (soft-delete via `revoked_at`).

## Design decisions

### HMAC-SHA256 instead of plain SHA-256

A plain hash would let an attacker who obtains a database dump verify token candidates offline. HMAC-SHA256 with a server-side secret (`API_TOKEN_SECRET`) means the DB alone is not enough — the attacker also needs the secret.

A slow hash (bcrypt/argon2) is unnecessary here: tokens have 48 bytes of entropy from `secrets.token_urlsafe`, making brute-force infeasible regardless of hash speed.

### Separate `API_TOKEN_SECRET` instead of reusing `SECRET_KEY`

`SECRET_KEY` is used by Flask for session signing and by Flask-Security for password reset tokens. If a token hash secret needs to be rotated (e.g. suspected leak), rotating `SECRET_KEY` would invalidate all sessions and pending password resets. A dedicated secret allows independent rotation.

The OAuth2 access tokens, refresh tokens and client secrets are hashed with the same secret: rotating it also voids them, and every OAuth2 client with a secret has to be created again.

### `API_TOKEN_PREFIX` and display prefix

A configurable prefix (default: `udata_`) is prepended to every generated token. This serves two purposes: secret scanning tools (GitHub, GitLeaks, etc.) can detect leaked tokens via pattern matching, and different prefixes per environment (e.g. `udata_prod_`, `udata_demo_`) let users identify which environment a token belongs to.

Since the plaintext is never stored, we also save a `token_prefix`: the global prefix followed by the first 8 characters of the random part (e.g. `udata_abc123xy`). This lets users match the beginning of their token as they see it with what's displayed in the UI.

### The `sysadmin` scope

A token grants its owner's rights, except the sysadmin ones: those come only with the `sysadmin` scope, held by a sysadmin. Without it, a sysadmin's token does what its owner could do as a plain user, so that a script can be handed a key that cannot act on behalf of the platform. Tokens have no scope by default.

Only a sysadmin can create a token with the `sysadmin` scope. Anyone else holding it would get the sysadmin rights on a later promotion, rights nobody granted the token then.

The scope is enforced on API keys only: OAuth2 tokens still grant their owner's sysadmin rights.

### Revocation as soft-delete

Deleting a token marks it as revoked (`revoked_at` timestamp) rather than removing the record from the database. This keeps an audit trail (who created what, when it was revoked). No cleanup job for now (see Future work).

### Errors kept for the token's owner

Many API clients only log the status of a failed call, not the response explaining it. The errors returned to a token are kept in the `api_token_call` collection and listed on `GET /api/1/me/api_tokens/<id>/calls/`. They are counted by day, method, route and status, with the last response only: a script failing in a loop takes a single document.

These responses can repeat personal data sent by the client (an invalid email address, a URL):

- the body of the request is never stored, nor are the values of the query string
- only the token's owner reads them, not the sysadmins
- they are deleted after `API_TOKEN_CALLS_RETENTION_DAYS` by the `purge-api-token-calls` job. **It must be scheduled every day** (`udata job schedule "0 4 * * *" purge-api-token-calls`), otherwise they are kept forever

The successful calls to a deprecated route are recorded there too, without their response.

An unknown route or method, and the calls of an OAuth2 token, are not recorded.

### Deprecated routes

A route going away is declared on the method of its resource:

```python
@api.deprecated_route(
    replacement="`/api/1/datasets/?organization=<id>`",
    since=date(2026, 12, 30),
    sunset=date(2027, 6, 30),  # once the removal is decided
)
```

It keeps working as before. It is marked as deprecated in the API documentation, and its responses hold the `Deprecation` ([RFC 9745](https://www.rfc-editor.org/rfc/rfc9745)) and `Sunset` ([RFC 8594](https://www.rfc-editor.org/rfc/rfc8594)) headers.

The `notify-deprecated-calls` job mails the owners of the tokens which called one in the last 7 days, with what to use instead. No mail is sent until it is scheduled, once a week: `udata job schedule "0 8 * * 1" notify-deprecated-calls`. Anonymous calls and OAuth2 tokens only get the headers.

## Configuration

| Setting | Default | Description |
|---------|---------|-------------|
| `API_TOKEN_PREFIX` | `udata_` | Prefix for secret scanning tool detection. |
| `API_TOKEN_SECRET` | *(empty — must be set)* | HMAC key for token hashing. The app refuses to start without it. |
| `API_TOKEN_CALLS_RETENTION_DAYS` | `14` | How long the errors and the calls to deprecated routes are kept. Under 8 days, the weekly mail misses some of them. |

## Future work

- **OAuth2 scopes**: enforce the `admin` scope on OAuth2 tokens, as the `sysadmin` scope is on API keys
- **Refresh tokens**: add `refresh` kind for short-lived JWT access tokens in the SPA
- **Bulk revocation**: `DELETE /api/1/me/tokens/` (all my tokens), admin endpoint for revoking a user's tokens
- **Default expiration**: configurable duration applied when no explicit `expires_at` is provided
- **Token cleanup**: background job to purge revoked and/or expired tokens after a retention period (similar to GitLab's daily cleanup)
