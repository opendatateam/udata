# Scoped permissions experiment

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
| Transfer D from A to B and back | Platform-issued grants on D follow it. A's members and keys lose their rights on D while B owns it and recover them when D returns, provided their grants still exist. |
| Remove a member who issued two keys | Their personal key loses membership rights. A's own key continues to work. |
| Delete and restore A | Keys are suspended while A is deleted. Restoration never revives a revoked or expired key. |

Roles live in [grants.py](udata/auth/grants.py). The moderator role covers metadata
on datasets, reuses, dataservices and topics, membership management and harvest
validation. It excludes role changes, self-approval, admin invitations, admin
removal and key management. Existing ownership and membership rights still apply.
Direct grants on users and members are provisioned through the model. For example,
with existing local objects `alice` and `organization` in a shell:

```python
from udata.auth.grants import Action, Grant, Scope

alice.grants.append(
    Grant(
        scope=Scope.ORGANIZATION,
        target=organization.id,
        permissions=[Action.UPDATE],
    )
)
alice.save()
```

## Delegated administration

Platform staff can grant a user `dataset:feature` on one dataset, across an
organization, or on the platform. Organization members cannot issue this right.
Badges, DOI minting, resource analysis and harvest scheduling follow the same rule.
These privileges are excluded from scoped API keys and from the moderator role.

Reports, scheduled jobs, site settings, site articles and user administration
use platform grants. For example, `report:read` allows listing and inspecting
reports while `report:handle` allows updating and dismissing them.
`article:update` includes publishing and unpublishing site articles. Organization
pages use `post:update`. Updating an account's active status requires
`user:change_status` in addition to the creation or update right. Assigning
platform roles and creating platform keys still require a super-admin. Delegated
account deletion keeps comments and sends the standard notification. Only
super-admins can suppress the notification or remove all comments on deletion.

The following privileges are opt-in. The moderator role includes none of them.

- `user:read_email` grants platform-wide access to full email addresses without
  granting account management or user listing. Keep it unassigned pending DPO review.
- `discussion:delete_message` removes replies. `discussion:delete` removes the
  whole thread. Both can be limited to a subject or organization, and neither
  allows editing someone else's words.
- `legal:send_notice` allows a formal notice on an authorized deletion. It
  replaces the standard notification when deleting a user account.
- `ownership:reassign` allows changing the producer outside the transfer workflow.
  The caller must also be able to edit the original object.

The v1 full-object routes require the usual editing rights. They preserve reserved
extras unless the caller also holds `dataset:write_reserved_extras`,
`resource:write_reserved_extras` or `communityresource:write_reserved_extras`
for the relevant object. A service writing only reserved extras should use v2.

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

Keys can target a dataset, reuse, dataservice, visualization, topic or organization
page by type and ID, or use `organization:<id>` or `platform`. Personal keys intersect
their explicit permissions with the holder's current rights on each request.
Omitting `grants` on the personal endpoint creates a legacy key. Service keys
require explicit permissions. Organization keys cannot write reserved extras.

## Existing assignments

The [migration](udata/migrations/2026-12-21-member-grants.py) copies the editor
role onto the matching partial editor for each dataset, reuse, dataservice and
organization page that still belongs to the issuing organization. It preserves
IDs and creation times. Repeating the copy skips roles already present.

### Deployment and rollback

Use a coordinated maintenance window. The previous version cannot read a
member containing `grants`. Even a request to `/api/1/me/` from another member
of that organization can fail with `FieldDoesNotExist`. New processes only
read member grants, so starting them before the copy loses assignment visibility.

1. Prepare the compatible frontend. It must handle service actors without a user
   and preserve non-dataset assignments when editing the dataset selection.
   The assignment PUT replaces all assigned subjects across types.
2. Stop traffic and scheduled jobs, drain workers, then stop all old web,
   worker and command processes that read or write this database. Prevent
   automatic restarts. Take a restorable database snapshot including migration
   records while writes are stopped.
3. Run `udata db migrate` with the new release. Check `udata db status` and the
   copied and skipped counts. If interrupted, keep the application stopped
   and rerun the migration before accepting writes.
4. Start only the new release with external traffic and background work still
   paused. Check an existing administrator's profile, a partial editor's
   assignments and the organization lists against the pre-migration state.
   Reopen traffic and resume workers and scheduled jobs after verification.

If verification fails, stop the new processes and restore the complete snapshot
before restarting the old release. The legacy assignment collection alone
cannot undo the new fields. Once writes resume, the legacy collection is stale
and restoring the snapshot would discard newer writes. Roll forward or
reconcile those writes before considering a rollback.

## What this experiment leaves open

- The dataset PUT can also change resources, publication and archival state. The
  prototype checks the resulting changes before saving. Measure serialization
  overhead on large datasets before adopting this approach.
- The prototype treats most object actions as sufficient to read a draft, including
  for keys. Review whether service keys need this visibility. Reserved extras
  are grouped per object type, so a service can write other services' reserved keys.
- External search and exports need separate review. Transfers require no grant
  cleanup. Permanent purges remove targeted grants from all former producers,
  users and keys across multiple collections.
- Community resources use UUIDs. Their rights are granted at producer or platform
  level. Individual targets currently use ObjectIds.
- Mandatory moderator 2FA and an administration UI for direct grants remain open.
