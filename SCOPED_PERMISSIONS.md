# Dataset permissions experiment

Run the API scenarios against a dedicated local test database from this worktree.

```sh
UDATA_TEST_DATABASE_SUFFIX=scoped_permissions UDATA_SETTINGS=/dev/null uv run --frozen pytest -q udata/tests/api/test_scoped_permissions.py
```

## What to try

| Scenario | Expected result |
| --- | --- |
| Give Alice `dataset:update` on organization A through her user account | She can list and edit A's drafts without joining A. She cannot publish, archive or delete them. |
| Give a partial editor the editor role on D and a direct update permission on E | Both are editable. Only D makes the member responsible for notifications by default. |
| Grant a partial editor `discussion:speak_as_organization` on D | They can speak for D's organization on D independently of metadata changes. |
| Transfer D to B and back | Dataset grants are removed. A grant on A follows the current catalogue of A. |
| Remove a member who issued two keys | Their personal key loses membership rights. A's own key continues to work. |
| Delete and restore A | Its keys stay revoked. |

Roles live in [grants.py](udata/auth/grants.py). The moderator role adds only
`dataset:update` for this experiment. A person's existing ownership and membership
rights still apply. Direct grants on users and members are provisioned through the
model. For example, with existing local objects `alice` and `organization` in a shell:

```python
from udata.auth.grants import Action, Grant, Scope

alice.grants.append(Grant(
    scope=Scope.ORGANIZATION,
    target=organization.id,
    permissions=[Action.UPDATE],
))
alice.save()
```

## Key management

Use GET to list keys, POST with a fresh session to create one and DELETE with
`<key_id>/` appended to revoke one. The secret appears only in the creation response.
Use it as `X-API-KEY` without a session cookie.

| Collection | Manager |
| --- | --- |
| `/api/1/me/api_tokens/` | Account holder |
| `/api/1/api_tokens/organizations/<org>/` | Organization administrator or sysadmin |
| `/api/1/api_tokens/platform/` | Sysadmin |

Example request body for an organization key, substituting an existing dataset ID.

```json
{
  "name": "Daily upload",
  "grants": [
    {"permission": "resource:replace", "scope": "dataset:661c4d8c128f8bdc21234567"}
  ]
}
```

The other scopes are `organization:<id>` and `platform`. Personal keys intersect
their explicit permissions with the holder's current rights on each request.
Omitting `grants` on the personal endpoint creates a legacy key. Service keys
require explicit permissions. Organization keys cannot write reserved extras.

## What this experiment leaves open

- The dataset PUT can also change resources, publication and archival state. The
  prototype checks the resulting changes before saving. Measure serialization
  overhead on large datasets before adopting this approach.
- The prototype treats most object actions as sufficient to read a draft, including
  for keys. Review whether service keys need this visibility. Reserved extras
  are grouped per object type, so a service can write other services' reserved keys.
- Existing assignment records remain readable. New dataset assignments are
  projected from membership grants. The projection has no durable assignment ID
  or creation timestamp. Other subject types retain their existing storage.
- The scope covers local v1/v2 dataset listings and selected write routes. External
  search, exports and other domains need separate review. Transfer authorization
  remains unchanged. Cleanup after a transfer spans multiple collections.
- No migration, frontend change, mandatory moderator 2FA or administration UI
  for direct grants is included. The frontend must handle service actors with a
  null user before rollout.
