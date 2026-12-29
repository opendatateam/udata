from flask import request

from udata.api import API, api, fields
from udata.auth import (
    current_user,
    current_user_or_none,
    fresh_session_required,
)
from udata.auth.access import Access
from udata.auth.grant_api import (
    check_grants_change,
    describe_grant,
    load_target,
    parse_grant,
    parse_scope,
)
from udata.auth.grants import (
    DATASET_EXTRAS,
    ORGANIZATION_ACTIONS,
    RESOURCE_EXTRAS,
    ROLES,
    Action,
    Scope,
)
from udata.core.organization.models import Organization
from udata.core.organization.permissions import user_identity
from udata.core.user.activities import MemberPermissionsChanged, UserPermissionsChanged
from udata.core.user.models import User

ns = api.namespace("permissions", "Permission catalogue and direct grants")
new_grant_fields = api.model(
    "NewDirectGrant",
    {
        "scope": fields.String(required=True, example="platform"),
        "role": fields.String(example="moderator"),
        "permission": fields.String(example="dataset:update"),
    },
)
grant_fields = api.inherit(
    "DirectGrant",
    new_grant_fields,
    {
        "id": fields.String(required=True, readonly=True),
        "created_at": fields.ISODateTime(required=True, readonly=True),
    },
)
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


def find_grant(grants, id):
    grant = next((grant for grant in grants if str(grant.id) == id), None)
    if grant is None:
        api.abort(404)
    return grant


def value_of(grant):
    """Concurrent requests for the same right differ only in their ID and timestamp."""
    return {
        key: value for key, value in grant.to_mongo().items() if key not in {"id", "created_at"}
    }


def same_grant(grants, grant):
    return next((held for held in grants if describe_grant(held) == describe_grant(grant)), None)


catalogue = api.model(
    "PermissionCatalogue",
    {
        "permissions": fields.List(fields.String),
        "roles": fields.Raw(),
        "scopes": fields.Raw(),
        "member_permissions": fields.List(fields.String),
        "reserved_extras": fields.Raw(),
    },
)


@ns.route("/", endpoint="permission_catalogue")
class Catalogue(API):
    @api.secure
    @api.marshal_with(catalogue)
    def get(self):
        """List actions by scope and the permissions included in each role."""
        return {
            "permissions": sorted(Action),
            "roles": {role: sorted(actions) for role, actions in ROLES.items()},
            "scopes": {
                scope: sorted(a for a in Action if scope.accepts(a))
                for scope in Scope
                if scope != Scope.COMMUNITY
            },
            "member_permissions": sorted(ORGANIZATION_ACTIONS),
            "reserved_extras": {"dataset": DATASET_EXTRAS, "resource": RESOURCE_EXTRAS},
        }


@ns.route("/users/<user:user>/grants/", endpoint="user_grants")
class UserGrants(API):
    @api.secure
    @api.marshal_with(grant_list)
    def get(self, user):
        """List direct platform-issued grants for the holder or a permission manager."""
        if current_user() != user:
            Access(Scope.PLATFORM, Action.MANAGE_PERMISSIONS).test()
        return {"grants": [present(grant) for grant in user.grants]}

    @api.require(None, Action.MANAGE_PERMISSIONS)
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
        check_grants_change([grant], None)
        absent = {"grants": {"$not": {"$elemMatch": value_of(grant)}}}
        if not User.objects(id=user.id, deleted=None, __raw__=absent).update_one(
            push__grants=grant
        ):
            api.abort(409, "Permissions changed. Reload before editing.")
        UserPermissionsChanged.record(user, [], [grant])
        return present(grant), 201


@ns.route("/users/<user:user>/grants/<string:id>/", endpoint="user_grant")
class UserGrant(API):
    @api.require(None, Action.MANAGE_PERMISSIONS)
    @fresh_session_required
    @api.response(204, "Revoked")
    def delete(self, user, id):
        """Revoke one direct grant."""
        grant = find_grant(user.grants, id)
        check_grants_change([grant], None, removed=True)
        result = User.objects(id=user.id).update_one(
            __raw__={"$pull": {"grants": {"id": grant.id}}}, full_result=True
        )
        if result.modified_count:
            UserPermissionsChanged.record(user, [grant], [])
        return "", 204


@ns.route("/users/<user:user>/effective/", endpoint="effective_permissions")
class EffectivePermissions(API):
    @api.secure
    @api.doc(params={"scope": "A scope such as platform or dataset:<id>"})
    @api.marshal_with(
        api.model("EffectivePermissions", {"permissions": fields.List(fields.String)})
    )
    def get(self, user):
        """Inspect the user's combined permissions on one scope."""
        if current_user() != user:
            Access(Scope.PLATFORM, Action.MANAGE_PERMISSIONS).test()
        scope, target = parse_scope(request.args.get("scope", "platform"))
        obj = load_target(scope, target)
        identity = user_identity(user)
        return {
            "permissions": sorted(
                action
                for action in Action
                if scope.accepts(action) and Access(obj, action).allows(identity)
            )
        }


def member_or_404(org, user):
    member = org.member(user)
    if member is None:
        api.abort(404)
    return member


def update_member_grants(org, operator, value, member_filter):
    """Change the grants of one member atomically. False when no member matches anymore."""
    result = Organization.objects(id=org.id).update_one(
        __raw__={operator: {"members.$[member].grants": value}},
        array_filters=[{f"member.{key}": value for key, value in member_filter.items()}],
        full_result=True,
    )
    return bool(result.modified_count)


@ns.route("/organizations/<org:org>/members/<user:user>/grants/", endpoint="member_grants")
class MemberGrants(API):
    @api.authenticated_or_scoped
    @api.marshal_with(grant_list)
    def get(self, org, user):
        """List the assignments and additional permissions of a member, without their role."""
        if current_user_or_none() != user:
            Access(org, Action.ROLES).test()
        return {"grants": [present(grant) for grant in member_or_404(org, user).grants]}

    @api.secure
    @fresh_session_required
    @api.expect(new_grant_fields)
    @api.response(200, "Already granted", grant_fields)
    @api.response(201, "Granted", grant_fields)
    def post(self, org, user):
        """Grant a member one permission or an editor role on one object."""
        Access(org, Action.ROLES).test()
        if org.deleted:
            api.abort(410)
        member = member_or_404(org, user)
        grant = parse_grant(api.json_payload(), organization=org)
        if held := same_grant(member.grants, grant):
            return present(held)
        check_grants_change([grant], org)
        recipient = {"user": user.id, "grants": {"$not": {"$elemMatch": value_of(grant)}}}
        if not update_member_grants(org, "$push", grant.to_mongo(), recipient):
            api.abort(409, "Membership changed. Reload the organization and try again.")
        MemberPermissionsChanged.record(user, [], [grant], org)
        return present(grant), 201


@ns.route(
    "/organizations/<org:org>/members/<user:user>/grants/<string:id>/", endpoint="member_grant"
)
class MemberGrant(API):
    @api.secure
    @fresh_session_required
    @api.response(204, "Revoked")
    def delete(self, org, user, id):
        """Revoke one permission or assignment."""
        Access(org, Action.ROLES).test()
        member = member_or_404(org, user)
        grant = find_grant(member.grants, id)
        check_grants_change([grant], org, removed=True)
        if update_member_grants(org, "$pull", {"id": grant.id}, {"user": user.id}):
            MemberPermissionsChanged.record(user, [grant], [], org)
        return "", 204
