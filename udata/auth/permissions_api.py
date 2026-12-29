from flask import request

from udata.api import API, api, fields
from udata.auth import fresh_session_required
from udata.auth.access import Access, authorizes, current_rights, effective_permissions
from udata.auth.grant_api import (
    check_organization_grants,
    check_platform_delegation,
    check_platform_grants,
    describe_grant,
    grant_fields,
    load_target,
    new_grant_fields,
    parse_grant,
    parse_scope,
)
from udata.auth.grants import ORGANIZATION_ACTIONS, ROLES, Action, Scope
from udata.core.organization.models import Member, Organization
from udata.core.organization.permissions import user_rights
from udata.core.user.activities import MemberPermissionsChanged, UserPermissionsChanged
from udata.core.user.models import User

ns = api.namespace("permissions", "Permission catalogue and direct grants")
grant_list = api.model(
    "DirectGrants",
    {
        "grants": fields.List(fields.Nested(grant_fields, skip_none=True), required=True),
    },
)


def present(grant):
    # MongoDB stores milliseconds. Return the same timestamp on creation and subsequent reads.
    created_at = grant.created_at.replace(microsecond=grant.created_at.microsecond // 1000 * 1000)
    return {
        "id": str(grant.id),
        "created_at": fields.ISODateTime().format(created_at),
        **describe_grant(grant),
    }


def can_read_member_grants(org, user):
    return Access(user, Action.READ_PROFILE).can() or (
        org is not None and authorizes(current_rights(), Action.ROLES, org.id)
    )


def visible_member_grants(member):
    if can_read_member_grants(member._instance, member.user):
        return [present(grant) for grant in member.grants]


Member.__read_fields__["grants"] = fields.List(
    fields.Nested(grant_fields, skip_none=True),
    readonly=True,
    attribute=visible_member_grants,
    description="Visible to the member and the organization's role managers.",
)


def find_grant(grants, id):
    grant = next((grant for grant in grants if str(grant.id) == id), None)
    if grant is None:
        api.abort(404)
    return grant


def same_grant(grants, grant):
    identity = grant.identity
    return next((held for held in grants if held.identity == identity), None)


role_fields = api.model(
    "PermissionRole",
    {
        "label": fields.String(),
        "description": fields.String(),
        "permissions": fields.List(fields.String, attribute=lambda role: sorted(role.permissions)),
        "scopes": fields.List(fields.String, attribute=lambda role: sorted(role.scopes)),
    },
)
catalogue_roles = api.model("PermissionRoles", {role: fields.Nested(role_fields) for role in ROLES})
catalogue = api.model(
    "PermissionCatalogue",
    {
        "roles": fields.Nested(catalogue_roles),
        "scopes": fields.Raw(),
        "member_permissions": fields.List(fields.String),
    },
)


@ns.route("/", endpoint="permission_catalogue")
class Catalogue(API):
    @api.marshal_with(catalogue)
    def get(self):
        """List actions by scope and the permissions and valid scopes of each role."""
        return {
            "roles": ROLES,
            "scopes": {scope: sorted(a for a in Action if scope.accepts(a)) for scope in Scope},
            "member_permissions": sorted(ORGANIZATION_ACTIONS),
        }


@ns.route("/users/<user:user>/grants/", endpoint="user_grants")
class UserGrants(API):
    @api.require("user", Action.READ_PROFILE, Action.MANAGE_PERMISSIONS)
    @api.marshal_with(grant_list)
    def get(self, user):
        """List direct platform-issued grants for the holder or a permission manager."""
        return {"grants": [present(grant) for grant in user.grants]}

    @api.require(Scope.PLATFORM, Action.MANAGE_PERMISSIONS)
    @fresh_session_required
    @api.expect(new_grant_fields)
    @api.response(200, "Already granted", grant_fields)
    @api.response(201, "Granted", grant_fields)
    def post(self, user):
        """Add one direct grant."""
        if user.deleted:
            api.abort(410)
        grant = parse_grant(api.json_payload())
        if held := same_grant(user.grants, grant):
            return present(held)
        check_platform_grants([grant])
        absent = {"grants": {"$not": {"$elemMatch": grant.identity}}}
        if not User.objects(id=user.id, deleted=None, __raw__=absent).update_one(
            push__grants=grant
        ):
            api.abort(409, "Permissions changed. Reload before editing.")
        UserPermissionsChanged.record(user, added=[grant])
        return present(grant), 201


@ns.route("/users/<user:user>/grants/<string:id>/", endpoint="user_grant")
class UserGrant(API):
    @api.require(Scope.PLATFORM, Action.MANAGE_PERMISSIONS)
    @fresh_session_required
    @api.response(204, "Revoked")
    def delete(self, user, id):
        """Revoke one direct grant."""
        grant = find_grant(user.grants, id)
        check_platform_delegation([grant])
        result = User.objects(id=user.id).update_one(
            __raw__={"$pull": {"grants": {"id": grant.id}}}, full_result=True
        )
        if result.modified_count:
            UserPermissionsChanged.record(user, removed=[grant])
        return "", 204


@ns.route("/users/<user:user>/effective/", endpoint="effective_permissions")
class EffectivePermissions(API):
    @api.require("user", Action.READ_PROFILE, Action.MANAGE_PERMISSIONS)
    @api.doc(params={"scope": "A scope such as platform or dataset:<id>"})
    @api.marshal_with(
        api.model("EffectivePermissions", {"permissions": fields.List(fields.String)})
    )
    def get(self, user):
        """Inspect the user's combined permissions on one scope."""
        scope, target = parse_scope(request.args.get("scope", "platform"))
        obj = load_target(scope, target)
        return {"permissions": effective_permissions(obj, user_rights(user))}


def member_or_404(org, user):
    member = org.member(user)
    if member is None:
        api.abort(404)
    return member


@ns.route("/organizations/<org:org>/members/<user:user>/grants/", endpoint="member_grants")
class MemberGrants(API):
    @api.secure
    @api.marshal_with(grant_list)
    def get(self, org, user):
        """List a member's organization roles, assignments and individual permissions."""
        if not can_read_member_grants(org, user):
            api.abort(403, f"Requires {Action.ROLES} to inspect another member's grants")
        return {"grants": [present(grant) for grant in member_or_404(org, user).grants]}

    @api.require("org", Action.ROLES)
    @fresh_session_required
    @api.expect(new_grant_fields)
    @api.response(200, "Already granted", grant_fields)
    @api.response(201, "Granted", grant_fields)
    def post(self, org, user):
        """Grant a member one permission or role."""
        if org.deleted:
            api.abort(410)
        member = member_or_404(org, user)
        grant = parse_grant(api.json_payload(), organization=org)
        if held := same_grant(member.grants, grant):
            return present(held)
        check_organization_grants([grant], org)
        if not org.add_member_grant(user, grant):
            api.abort(409, "Membership changed. Reload the organization and try again.")
        MemberPermissionsChanged.record(user, org, added=[grant])
        return present(grant), 201


@ns.route(
    "/organizations/<org:org>/members/<user:user>/grants/<string:id>/", endpoint="member_grant"
)
class MemberGrant(API):
    @api.require("org", Action.ROLES)
    @fresh_session_required
    @api.response(204, "Revoked")
    def delete(self, org, user, id):
        """Revoke one permission or assignment."""
        member = member_or_404(org, user)
        grant = find_grant(member.grants, id)
        check_organization_grants([grant], org, removed=True)
        result = Organization.objects(id=org.id, members__user=user).update_one(
            __raw__={"$pull": {"members.$.grants": {"id": grant.id}}}, full_result=True
        )
        if result.modified_count:
            MemberPermissionsChanged.record(user, org, removed=[grant])
        return "", 204
