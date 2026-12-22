from flask import request

from udata.api import API, api, fields
from udata.auth import admin_permission, current_user, fresh_session_required
from udata.auth.access import Access
from udata.auth.grant_api import describe_grants, load_target, parse_grants, parse_scope
from udata.auth.grants import (
    DATASET_EXTRAS,
    KEY_ACTIONS,
    KEY_TARGETS,
    ORGANIZATION_ACTIONS,
    RESOURCE_EXTRAS,
    ROLES,
    Action,
    Scope,
)
from udata.core.organization.api import member_save_condition, save_member
from udata.core.organization.permissions import user_identity
from udata.core.user.activities import MemberPermissionsChanged, UserPermissionsChanged
from udata.core.user.models import User

ns = api.namespace("permissions", "Permission catalogue and direct grants")
grant_fields = api.model(
    "DirectGrant",
    {
        "scope": fields.String(required=True, example="platform"),
        "role": fields.String(example="moderator"),
        "permission": fields.String(example="dataset:update"),
    },
)
grant_list = api.model(
    "DirectGrants",
    {
        "grants": fields.List(fields.Nested(grant_fields, skip_none=True), required=True),
    },
)
grant_update = api.inherit(
    "DirectGrantUpdate",
    grant_list,
    {
        "previous_grants": fields.List(
            fields.Nested(grant_fields),
            description="Reject stale edits with 409 when the original list has changed.",
        ),
    },
)


def grant_payload(previous):
    data = api.json_payload()
    if "previous_grants" in data and data["previous_grants"] != describe_grants(previous):
        api.abort(409, "Permissions changed. Reload before editing.")
    return data


catalogue = api.model(
    "PermissionCatalogue",
    {
        "permissions": fields.List(fields.String),
        "roles": fields.Raw(),
        "scopes": fields.Raw(),
        "member_permissions": fields.List(fields.String),
        "key_permissions": fields.List(fields.String),
        "key_scopes": fields.List(fields.String),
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
            "key_permissions": sorted(KEY_ACTIONS),
            "key_scopes": sorted(KEY_TARGETS | {Scope.ORGANIZATION, Scope.PLATFORM}),
            "reserved_extras": {"dataset": DATASET_EXTRAS, "resource": RESOURCE_EXTRAS},
        }


@ns.route("/users/<user:user>/", endpoint="user_grants")
class UserGrants(API):
    @api.secure(admin_permission)
    @api.marshal_with(grant_list)
    def get(self, user):
        """List direct platform-issued grants."""
        return {"grants": describe_grants(user.grants)}

    @api.secure(admin_permission)
    @fresh_session_required
    @api.expect(grant_update)
    @api.marshal_with(grant_list)
    def put(self, user):
        """Replace direct grants, keeping account roles and memberships intact."""
        if user.deleted:
            api.abort(410)
        grants = parse_grants(grant_payload(user.grants))
        if describe_grants(user.grants) != describe_grants(grants):
            snapshot = (
                {"grants": [grant.to_mongo() for grant in user.grants]}
                if user.grants
                else {"grants.0": {"$exists": False}}
            )
            if not User.objects(id=user.id, __raw__=snapshot).update_one(set__grants=grants):
                api.abort(409, "Permissions changed. Reload before editing.")
            UserPermissionsChanged.record(user, user.grants, grants)
        return {"grants": describe_grants(grants)}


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
            admin_permission.test()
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


def managed_member(org, user):
    Access(org, Action.ROLES).test()
    if org.deleted:
        api.abort(410)
    member = org.member(user)
    if member is None:
        api.abort(404)
    return member


@ns.route("/organizations/<org:org>/members/<user:user>/", endpoint="member_grants")
class MemberGrants(API):
    @api.secure
    @api.marshal_with(grant_list)
    def get(self, org, user):
        """List additional permissions, excluding assignments and membership role."""
        member = managed_member(org, user)
        return {"grants": describe_grants(g for g in member.grants if not g.is_assignment)}

    @api.secure
    @fresh_session_required
    @api.expect(grant_update)
    @api.marshal_with(grant_list)
    def put(self, org, user):
        """Replace additional permissions without changing assignments or membership role."""
        member = managed_member(org, user)
        condition = member_save_condition(org, member)
        previous = [g for g in member.grants if not g.is_assignment]
        grants = parse_grants(grant_payload(previous), organization=org, previous=previous)
        if describe_grants(previous) != describe_grants(grants):
            member.grants = [g for g in member.grants if g.is_assignment] + grants
            save_member(org, condition)
            MemberPermissionsChanged.record(user, previous, grants, org)
        return {"grants": describe_grants(grants)}
