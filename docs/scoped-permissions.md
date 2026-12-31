# Scoped permissions

## Permission examples

| Scenario | Expected result |
| --- | --- |
| Give Alice `dataset:update` as a member of A | She can edit metadata on A’s datasets without being able to publish, archive or delete them. |
| Give a reader the editor role on D and a direct update permission on E | Both are editable. Only D makes the member responsible for notifications by default. |
| Grant a reader `discussion:speak_as_organization` on D | They can speak for D's organization on D independently of metadata changes. |
| Transfer D from A to B and back | D's member assignments are removed when D leaves A. Organization-wide rights apply again if D returns. |

Roles live in `udata/auth/grants.py`. Granting or revoking a role or
permission requires the same rights on the target. Members can see drafts.
Membership requests notify members with `organization:manage_members`.
Transfer requests notify members with `transfer:respond`.

Drafts are unpublished work. Most actions on a dataset include access to its
draft, including for keys. Topic drafts can be shared by link and discussed.
Public organization lists exclude deleted content.

## Permission management

The activity feed records who changed a member's rights and which grants were added
or removed, including assignments accepted by invitation. Changing a member's role
preserves their explicit grants, including assignments. Removing the member clears them.
Organization administrators can see these events for their organization.

All paths below are relative to `/api/1/permissions/`.

| Path | Methods | Access |
| --- | --- | --- |
| `/` | GET | Anyone can list roles, actions, scopes and membership restrictions. |
| `organizations/<org>/members/<user>/grants/` | GET, POST | Callers with `organization:manage_roles` manage roles, assignments and individual permissions within this organization. Members can read their own. |
| `organizations/<org>/members/<user>/grants/<id>/` | DELETE | Callers with `organization:manage_roles` revoke one grant. |

The public catalogue lists actions by scope under `scopes`. Use `scopes.platform`
for the complete list and `member_permissions` for actions assignable to members.
Role definitions appear under `roles`, keyed by role name.
Each definition includes a localized `label` and `description`, the `permissions`
it grants and the `scopes` on which it can be assigned. For example,
`roles.contributor.scopes` is `["organization", "user"]`. The catalogue contains
no account or membership data.

On the grant endpoints, GET and POST return each grant with its read-only `id`
and `created_at` timestamp in UTC.
POST adds one and DELETE revokes one, so
concurrent edits never overwrite each other. Adding a grant already held returns
it with a 200 instead of a 201. A 409 means the member changed in the meantime and
the client must reload before retrying. Adding or removing any grant, including an
assignment, requires a fresh session. The same applies to inviting members, accepting
invitations or membership requests, changing organization roles and removing members.
Each grant specifies exactly one permission or role.
Membership alone gives read access. Grant `contributor` on the organization to
allow creating catalogue content, or just `dataset:create` for datasets.
Organization pages are editorial content. Creating one requires `editor`,
`admin` or an explicit `post:create` grant. Keep `post:update` and `post:delete`
in `editor` so it can also be granted on a single page.
The organization-wide `editor` role includes creation and editing across the
organization. The `admin` role is specific to organizations and adds organization
management. The `editor` role is available on every grant scope. An `editor` grant
on an individual object is an assignment. Members without an organization-wide
`editor` or `admin` role receive it automatically on objects they create.
The public `members[].roles` list shows organization-wide roles. Each member can
read their own `members[].grants` on the organization. Callers with
`organization:manage_roles` can read all members' grants, including assignments
and individual permissions. Other callers receive `null` for that field.
Use the grant endpoints instead of the former member PUT to change a role.
To target a single community resource, use `community_resource:<uuid>` with
the resource's own UUID. Other individual scopes use ObjectIds.
Publishing a community resource for an organization requires `community_resource:create`
on that organization, including when the uploader sets it by PUT after a personal
upload.

Invitations and membership approvals accept an optional `grants` list.
For example, invite a member with
`{"user": "<id>", "grants": [{"scope": "dataset:<id>", "permission": "dataset:update"}]}`
to allow metadata edits on one dataset. New requests and invitations default to
read access. Only the approver can select grants for a request. Omitting `grants`
preserves any rights migrated with a pending request, while `[]` clears them.
Grants take effect on acceptance. Objects that have been purged or
transferred outside the organization are skipped.

Organizations, datasets, community resources, reuses, dataservices, topics, visualizations,
posts, harvest sources and contact points expose `permissions` as a sorted list of actions allowed on
that object for the current credential. For example, a dataset may return
`["dataset:update", "resource:replace"]`. An empty list means no actions are
granted. Reading the object itself does not require a separate named action.

Organizations expose `is_member` separately. A member can have no permissions.

Example grant for an organization member.

```json
{"scope": "organization:507f1f77bcf86cd799439011", "permission": "dataset:update"}
```

To assign a dataset to a member, use `{"scope": "dataset:<id>", "role": "editor"}`.
`discussion:speak_as_organization` grants the right to speak for an organization
on a specific object. The grant applies only to its producer.
Discussions and messages expose their own list of actions in `permissions`.
`discussion:update` (title) and `discussion:update_message` (text) are available
only to the author or to anyone authorized to speak for the organization that
signed the contribution. Neither action can be granted independently.
The first message can only be deleted with the entire thread.

## Existing assignments

The migration `2026-12-21-member-grants.py` converts membership and request
roles to organization grants, mapping `partial_editor` to `contributor` plus `post:create` and
preserving the historical `editor` default. It converts invitation assignments
and copies current assignments on objects still owned by the organization,
preserving their IDs and creation times.

### Deployment and rollback

Use a coordinated maintenance window. The previous version cannot read members
containing `grants`. New processes only read member grants, so starting them
before the copy loses assignment visibility.

1. Prepare the compatible frontend. It must handle permission lists and add or
   revoke grants one by one.
2. Stop traffic and scheduled jobs, drain workers, then stop all old web,
   worker and command processes that read or write this database. Prevent
   automatic restarts. Take a restorable database snapshot including migration
   records while writes are stopped.
3. Run `udata db migrate` with the new release. Check `udata db status` and the
   copied, already present and stale counts. If interrupted, keep the application stopped
   and rerun the migration before accepting writes. Never replay the copy after
   writes resume, as it could restore revoked assignments.
4. Start only the new release with external traffic and background work still
   paused. Check an existing administrator's profile, a contributor's
   assignments and the organization lists against the pre-migration state.
   Reopen traffic and resume workers and scheduled jobs after verification.

If verification fails, stop the new processes and restore the complete snapshot
before restarting the old release. The legacy assignment collection alone
cannot undo the new fields. Once writes resume, the legacy collection is stale
and restoring the snapshot would discard newer writes. Roll forward or
reconcile those writes before considering a rollback.
Keep the old `assignment` collection until migration checks and the rollback
window are complete. Remove it in a separate cleanup migration.

## Maintenance

- The dataset PUT checks resource and lifecycle changes before saving. A contributor
  can create resources with a new dataset because creation assigns it
  to them.
- Renaming or removing stored roles, scopes or permissions requires migrating
  grants on organization members and pending invitations in the same release.
