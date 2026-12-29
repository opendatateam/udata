# API Tokens

## Overview

Users, organizations and the platform can own API keys. Send a key in the `X-API-KEY` header. The plaintext is returned only once at creation.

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

### Scoped keys

Scoped personal keys are limited to the intersection of explicit grants and the holder's current rights. A promotion to sysadmin cannot expand a previously issued key. Organization and platform keys have independent grants and survive the departure of their creator. See [Scoped permissions](scoped-permissions.md) for examples.

### The `sysadmin` scope

Unrestricted personal keys have ownership and membership rights. The only direct grant they can inherit is the `sysadmin` role, which requires the `sysadmin` scope. This scope is absent by default.

Only a sysadmin can create a token with the `sysadmin` scope. Anyone else holding it would get the sysadmin rights on a later promotion, rights nobody granted the token then.

The scope is enforced on API keys only: OAuth2 tokens still grant their owner's sysadmin rights.

### Revocation as soft-delete

Deleting a token marks it as revoked (`revoked_at` timestamp) rather than removing the record from the database. This keeps an audit trail (who created what, when it was revoked). No cleanup job for now (see Future work).

## Configuration

| Setting | Default | Description |
|---------|---------|-------------|
| `API_TOKEN_PREFIX` | `udata_` | Prefix for secret scanning tool detection. |
| `API_TOKEN_SECRET` | *(empty — must be set)* | HMAC key for token hashing. The app refuses to start without it. |

## Future work

- **OAuth2 scopes**: enforce the `admin` scope on OAuth2 tokens, as the `sysadmin` scope is on API keys
- **Refresh tokens**: add `refresh` kind for short-lived JWT access tokens in the SPA
- **Bulk revocation**: `DELETE /api/1/me/tokens/` (all my tokens), admin endpoint for revoking a user's tokens
- **Default expiration**: configurable duration applied when no explicit `expires_at` is provided
- **Token cleanup**: background job to purge revoked and/or expired tokens after a retention period (similar to GitLab's daily cleanup)
