# Scoped permissions

## Permission examples

| Scenario | Expected result |
| --- | --- |
| Give Alice `dataset:update` on organization A through her user account | She can list and edit A's drafts without joining A. She cannot publish, archive or delete them. |
| Give a reader the editor role on D and a direct update permission on E | Both are editable. Only D makes the member responsible for notifications by default. |
| Grant a reader `discussion:speak_as_organization` on D | They can speak for D's organization on D independently of metadata changes. |
| Transfer D from A to B and back | Platform-issued grants follow D. A's assignments and object-specific grants on members and organization keys are kept but stop applying while D is outside A. They apply again if D returns, like organization-wide rights. |
| Remove a member who issued two keys | Their personal key loses membership rights. A's own key continues to work. |
| Delete and restore A | Keys are suspended while A is deleted. Restoration never revives a revoked or expired key. |

Roles live in `udata/auth/grants.py`. The moderator role covers metadata
on datasets, reuses, dataservices and topics. Moderators can preview saved harvest
sources and validate them, including their own.
Resource metadata and reports require separate grants. The role grants no
membership, role or key management. Existing ownership and membership rights
still apply.

Invitations, membership approvals, role changes, assignments and organization
keys require the issuer to hold the rights they delegate on the same targets.
Membership gives the read permissions on the organization, whatever the roles held:
`dataset:read`, `reuse:read`, `dataservice:read`, `topic:read`, `visualization:read`,
`post:read`, `harvest_source:read`, `organization:read` and
`organization:read_member_contacts`. Direct grants on a user's
account do not make that user a member. For example, `organization:manage_members`
alone allows reviewing membership requests, but invitations, approvals and removals
also require all rights being added or removed. With `organization:manage_roles`,
managers can add or revoke grants they hold while preserving unrelated grants.

Membership requests notify members with `organization:manage_members`. Transfers
to an organization notify its members with `transfer:respond`. Both checks include
direct user grants and grants held through membership.

Drafts are unpublished work. `<type>:read` shows everything hidden from the public,
drafts and deleted objects alike, without allowing any change. Users hold it on their
own content and members on their organization's. It can be granted alone, to a user or
to a key. Without it, most actions on a dataset include access to its draft, including
for keys, and only `<type>:restore` shows a deleted object.
Topic drafts can be shared by link and discussed.
Public organization lists exclude deleted content.
`organization:read_member_contacts` shows members' partially masked email addresses
and last sign-in dates on the organization.

## Permission management

The activity feed records who changed a member's rights and which grants were added
or removed, including assignments accepted by invitation. Changing a member's role
preserves their explicit grants, including assignments. Removing the member clears them.
`organization:read_audit`, part of the administrator role, shows these events and
service key creation and revocation for the organization. `site:read_audit` gives access across organizations, including
direct user grant changes and platform key events. Key events include the key ID, never its secret.
Moderators cannot manage membership through the moderator role.

All paths below are relative to `/api/1/permissions/`.

| Path | Methods | Access |
| --- | --- | --- |
| `/` | GET | Anyone can list roles, actions, scopes and membership restrictions. |
| `users/<user>/grants/` | GET, POST | `user:manage_permissions` manages direct grants. Users can read their own. |
| `users/<user>/grants/<id>/` | DELETE | `user:manage_permissions` revokes a direct grant. |
| `users/<user>/effective/?scope=dataset:<id>` | GET | The user or a permission manager can inspect combined actions for a scope. The default is `platform`. |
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
invitations or membership requests, changing organization or platform roles and
removing members.
Each grant specifies exactly one permission or role. Both `moderator` and
`sysadmin` require platform scope. To promote a user, post
`{"scope": "platform", "role": "sysadmin"}` to `users/<user>/grants/`.
Revoke the returned grant by ID to demote them without removing other grants.
The user and profile APIs no longer expose `roles`. The user creation and update
endpoints reject that field. The permission catalogue replaces `/api/1/users/roles/`
and `/api/1/organizations/roles/`.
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
upload. An organization key defaults to its own organization.

Invitations and membership approvals accept an optional `grants` list.
For example, invite a member with
`{"user": "<id>", "grants": [{"scope": "dataset:<id>", "permission": "dataset:update"}]}`
to allow metadata edits on one dataset. New requests and invitations default to
read access. Only the approver can select grants for a request. Omitting `grants`
preserves any rights migrated with a pending request, while `[]` clears them.
Grants take effect on acceptance. Objects that have been purged or
transferred outside the organization are skipped.

`GET /api/1/me/` returns `platform_permissions` for the current credential.
This list excludes ownership and membership. A sysadmin has every platform action.
Under `SECURITY_TWO_FACTOR_REQUIRED_FOR_ADMIN`, a grant on the platform triggers
the same second-factor policy at sign-in as super-admin accounts. A grant limited
to an organization or an object does not.

Organizations, datasets, community resources, reuses, dataservices, topics, visualizations,
posts, harvest sources and contact points expose `permissions` as a sorted list of actions allowed on
that object for the current credential. For example, a dataset may return
`["dataset:update", "resource:replace"]`. An empty list means no actions are
granted. Reading a public object requires no action. `dataset:read` in the list
means the credential also reads that dataset as a draft or once deleted.

Organizations do not expose membership as such. A member without any role has the
read permissions listed above in the organization's `permissions`. A restricted
personal key only has the ones it requested.

Example user grant for Alice, substituting the actual organization ID.

```json
{"scope": "organization:507f1f77bcf86cd799439011", "permission": "dataset:update"}
```

For platform moderation, use `{"scope": "platform", "role": "moderator"}`.
To assign a dataset to a member, use `{"scope": "dataset:<id>", "role": "editor"}`.
`discussion:speak_as_organization` grants the right to speak for an organization
without requiring membership. An object grant applies only to its producer.
Discussions and messages expose their own list of actions in `permissions`.
`discussion:update` (title) and `discussion:update_message` (text) are available
only to the author or to anyone authorized to speak for the organization that
signed the contribution. Neither action can be granted independently.
The first message can only be deleted with the entire thread.

## Delegated administration

Platform staff can grant a user `dataset:feature` on one dataset, across an
organization, or on the platform. Organization members cannot issue this right.
Badges, DOI minting, resource analysis and harvest scheduling follow the same rule.
The moderator role does not include these privileges.

Reports, site settings, site posts and user administration
use platform grants. For example, `report:read` allows listing and inspecting
reports while `report:handle` allows updating and dismissing them.
`site:bypass_read_only` allows otherwise authorized operations during read-only mode.
`user:read_private` exposes account preferences, sign-in details and personal key
labels. Email addresses require `user:read_email` separately.
Account management permissions apply to all accounts, including sysadmins.
Support staff can replace an account's email without confirming the new address
with both `user:update` and `user:change_email_without_verification` on the platform.
This does not grant access to the previous address.

Site posts and organization pages share `post:create`, `post:update` and `post:delete`.
Creating site posts requires platform scope. To edit or delete a single post,
use `post:<id>`. Both `post:update` and `post:delete` allow reading drafts
within their scope, including in lists with `with_drafts=true`.
Authorship and `user:<id>` grants do not confer editing rights on site posts.
A platform grant also covers organization pages. Use an organization or page
scope to restrict edits.
Reading a site draft requires `post:read`, `post:update` or `post:delete`, at platform
scope or on that post. `post:create` alone shows no draft, the author's own included.
`post:update` includes publishing and unpublishing. The platform `editor` role includes all
three post permissions.

Deleting an organization hides its pages from the public. Users with the
appropriate permissions can still read or delete them and moderate discussions.
Saving changes to a page requires an active organization.

Updating an account's active status requires
`user:change_status` in addition to the creation or update right. `user:update`
allows changing notification preferences. Null placeholders leave them unchanged.
`user:delete` allows deleting an account with the default email notification or
suppressing it with `no_mail=true`.
The `delete_comments` option requires both
`discussion:delete_message` and `discussion:delete` on the platform because it
removes entire threads when the user was their only participant.

For validated harvest sources, `harvest_source:run` allows manual runs when
`HARVEST_ENABLE_MANUAL_RUN` is enabled. `harvest_source:force_run` alone works
with either setting. The source's `permissions` lists the actions granted to the
caller regardless of this setting or the source's validation status.
Reading error details requires `harvest_error:read_details` on the platform.

The following privileges are opt-in. The moderator role includes none of them.

- `user:read_email` grants platform-wide access to full email addresses without
  granting account management or user listing.
- `discussion:delete_message` removes replies. `discussion:delete` removes the
  whole thread. Both can be limited to a subject or organization, and neither
  allows editing someone else's words.
- `legal:send_notice` allows a formal notice on an authorized deletion. It
  replaces the standard notification when deleting a user account.
- Restoring an organization requires `organization:restore`. Send only
  `{"deleted": null}` to restore without editing the profile.
- A transfer gives the receiving organization the opportunity to accept or
  decline ownership. The owner of a personal dataset can request its transfer but
  cannot bypass that approval by setting `organization` via PUT.
  An administrator can accept for the organization. Reassignment outside the
  transfer workflow requires `ownership:reassign` and access to the original object.

The v1 full-object routes require the usual editing rights. They preserve reserved
extras outside the caller's permitted families. The v2 extras endpoints reject
the entire PUT or DELETE if any key is unauthorized, including null values.
Community resources retain their separate `community_resource:write_reserved_extras`
permission.

To create a platform key for Hydra, send this body to `POST /api/1/api_tokens/`.
The key can write and remove `check:*` and `analysis:*` on dataset resources.
CSV exports, validation reports, DCAT, dataset extras and ordinary edits
remain out of scope.

```json
{
  "platform": true,
  "name": "Hydra",
  "grants": [
    {"scope": "platform", "permission": "resource:write_checks"},
    {"scope": "platform", "permission": "resource:write_analysis"}
  ]
}
```

Switch Hydra to the new key and verify its callbacks before revoking the previous
key. Existing sysadmin keys retain platform-wide access while the holder remains a sysadmin.

## Key management

| Operation | Request |
| --- | --- |
| List keys | `GET /api/1/api_tokens/` with one query parameter from the table below |
| Create a key | `POST /api/1/api_tokens/` with the corresponding field in the JSON body |
| Revoke a key | `DELETE /api/1/api_tokens/<key_id>/` |

Listing and creating keys require exactly one owner field. Revocation uses the
owner stored on the key. Both creation and revocation require a fresh session.
The secret appears only in the creation response. Use it as `X-API-KEY`
without a session cookie.

| GET parameter | POST field | Manager |
| --- | --- | --- |
| `owner=<user_id>` | `"owner": "<user_id>"` | Account holder (your own user ID) |
| `organization=<org_id>` | `"organization": "<org_id>"` | `api_token:manage` on this organization or the platform |
| `platform=true` | `"platform": true` | `api_token:manage` on the platform |

Key managers can revoke any service key in their scope, even when they cannot
issue it. While an organization is deleted, managers can still list and revoke
its keys. Creating or using keys for that organization requires restoring it first.

To create a platform key or change a user's direct grants, you must
hold all the affected actions through direct grants covering the same scope.
Ownership and membership rights cannot be delegated this way because the
result would outlive the membership or follow a transferred object.

To let an organization replace files in one of its datasets, use the
organization's ID in `organization` and the dataset's ID in the grant's `scope`.

```json
{
  "organization": "661c4d8c128f8bdc21234568",
  "name": "Daily upload",
  "grants": [
    {"permission": "resource:replace", "scope": "dataset:661c4d8c128f8bdc21234567"}
  ]
}
```

Both kinds of personal key authenticate their holder for one request. A restricted
key receives the intersection of its explicit permissions and the holder's current
rights. A service key acts without a user. No key provides a fresh session.

Use `{"scope": "user:<id>", "permission": "dataset:update"}` to limit a key
to datasets owned personally by that user. This excludes every organization
they belong to. A platform grant with the same permission also covers datasets
the holder can edit through their organizations. The `user:<id>` scope can
also delegate edits to another person. It never grants account management rights.

A key can be read-only. `{"scope": "user:<id>", "permission": "dataset:read"}` lets a
personal key list and read its holder's private and deleted datasets, for a backup
for example, and nothing else. The same grant with an `organization:<id>` scope does
it for an organization key.

Users have the following permissions on their own account by default. A restricted
personal key must request them explicitly with `"scope": "platform"`. For example,
`{"scope": "platform", "permission": "me:read"}` allows reading the holder's
profile through `GET /me/`. It grants no access to another user's private profile.

| Action | Use |
| --- | --- |
| `me:read` | Read the profile, personal lists, invitations and own grants |
| `me:update`, `me:delete` | Edit the profile and avatar, or delete the account, respectively |
| `me:read_tokens` | List the holder's API keys without their secrets |
| `me:manage_memberships` | Apply to join an organization or decline an invitation. Acceptance requires a fresh session. |
| `organization:create` | Create an organization |
| `follow:manage` | Follow and unfollow subjects |
| `discussion:participate` | Start discussions, reply and manage personal contributions. Speaking for an organization also requires its mandate. |
| `notification:read`, `notification:manage` | Read notifications and settings, or change settings and mark notifications as read |
| `image:upload`, `assistant:use`, `geopf:use` | Upload content images, use the assistant or use the holder's Géoplateforme connection |

Omitting `grants` with `"owner": "<user_id>"` creates an unrestricted personal key
(`inherit_permissions: true`). All other keys keep `inherit_permissions: false`
even if their last grant is removed when its target is purged. An empty
list or an unknown field such as `permissions` returns 400. Service keys require
explicit grants. Organization keys cannot write reserved extras.

Each grant specifies a scope and either a permission or a role. For example, use
`{"owner": "<user_id>", "grants": [{"scope": "organization:<id>", "role": "editor"}]}`
for a personal editor key or
`{"owner": "<user_id>", "grants": [{"scope": "platform", "role": "sysadmin"}]}`
for a personal sysadmin key.
Issuers must hold all the actions granted by a role on the requested scope.
With only `{"scope": "user:<id>", "role": "contributor"}`, a personal key can
create a dataset for its owner. It cannot edit it later or create a dataset
for one of the owner's organizations.
Personal keys follow promotions and demotions within their requested grants.

Unrestricted keys exclude all direct user grants. OAuth clients retain only the
`sysadmin` role among direct grants. A moderator can correct the catalogue in a
data.gouv.fr session. A vertical using OAuth
cannot use that role to edit another producer's topics. Check this workflow
before replacing a vertical's sysadmin access with moderator access. An invalid,
expired or revoked key returns 401 even with an active session. A scoped key
combined with a session returns 400.

Key managers can see who issued a key. Creating a service key notifies the
issuer and, for organization keys, the organization's administrators.

## Existing assignments

The migration `2026-12-21-member-grants.py` converts membership and request
roles to organization grants, mapping `partial_editor` to `contributor` plus `post:create` and
preserving the historical `editor` default. It converts invitation assignments
and copies current assignments on objects still owned by the organization,
preserving their IDs and creation times.

### Deployment and rollback

The migration `2026-12-29-sysadmin-grants.py` moves the old `admin` role to
a platform grant, dated at migration time. It preserves other grants.
The migration `2026-12-29-token-inheritance.py` converts `scopes: ["sysadmin"]`
to a platform role grant on existing keys. Ordinary personal keys inherit
ownership and membership rights. The API rejects the old `scopes` field.
Use a coordinated maintenance window. The previous
version cannot read a migrated key or a
member or user containing `grants`. New accounts and members can carry
`grants: []` even without assignments. A request to `/api/1/me/` from another member
of that organization can fail with `FieldDoesNotExist`. New processes only
read member grants, so starting them before the copy loses assignment visibility.

1. Prepare the compatible frontend. It must handle service actors without a user
   and add or revoke assignments and platform roles one by one through the grants endpoints.
   The key creation emails link to the organization profile and the platform
   key management page at `/admin/site/api-tokens`. Deploy both screens before issuing keys.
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
  to them. A scoped key must explicitly include both creation permissions.
- Renaming or removing stored roles, scopes or permissions requires migrating
  grants on users, organization members and keys in the same release.
- External search and exports need separate review. Permanent purges remove targeted grants from all former producers,
  users and keys across multiple collections.
