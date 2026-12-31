"""Validate grants for organization members and invitations."""

from collections import defaultdict

from bson.errors import InvalidId
from mongoengine import ValidationError

from udata.api import api, fields
from udata.auth.access import authorizes, current_rights
from udata.auth.grants import Action, Grant, Role, Scope
from udata.mongo import db

new_grant_fields = api.model(
    "NewGrant",
    {
        "scope": fields.String(required=True, example="organization:507f1f77bcf86cd799439011"),
        "role": fields.String(example="editor", description="Provide either role or permission"),
        "permission": fields.String(
            example="dataset:update", description="Provide either role or permission"
        ),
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


def describe_grant(grant):
    return {
        "scope": f"{grant.scope}:{grant.target}" if grant.target else grant.scope,
        "role" if grant.role else "permission": grant.role or grant.permission,
    }


def describe_grants(grants):
    return [describe_grant(grant) for grant in grants]


def parse_scope(value):
    if not isinstance(value, str):
        api.abort(400, "Expected a scope string")
    kind, separator, identifier = value.partition(":")
    try:
        scope = Scope(kind)
    except ValueError:
        api.abort(400, f"Unknown scope {kind[:80]}")
    if scope == Scope.PLATFORM:
        if separator:
            api.abort(400, "Platform scope takes no target")
        return scope, None
    try:
        return scope, scope.target_type(identifier)
    except (InvalidId, ValueError):
        api.abort(400, f"Invalid scope target {value[:100]}")


def grant_targets(grants, organization):
    """Load each kind of target once, including when removing a member with many grants."""
    ids = defaultdict(set)
    for grant in grants:
        if grant.target:
            ids[grant.scope].add(grant.target)
    targets = {}
    for scope, identifiers in ids.items():
        objects = db.resolve_model(scope.model_name).objects(id__in=identifiers)
        if organization and scope.targeted:
            objects = objects.filter(organization=organization)
        targets.update({(scope, obj.id): obj for obj in objects})
    return targets


def parse_grant(item, *, organization):
    if not isinstance(item, dict):
        api.abort(400, "Expected a grant")
    scope, target = parse_scope(item.get("scope"))
    grant = Grant(scope=scope, target=target)
    try:
        if item.keys() == {"permission", "scope"}:
            grant.permission = Action(item["permission"])
        elif item.keys() == {"role", "scope"}:
            grant.role = Role(item["role"])
        else:
            api.abort(400, "Expected one permission or role and a scope")
    except (TypeError, ValueError):
        value = item.get("permission", item.get("role"))
        api.abort(400, f"Unknown permission or role {str(value)[:80]}")
    try:
        grant.clean(organization.id)
    except ValidationError as error:
        api.abort(400, str(error))
    return grant


def parse_grants(items, *, organization):
    if not isinstance(items, list):
        api.abort(400, "Expected a list of grants")
    grants = []
    seen = set()
    for item in items:
        grant = parse_grant(item, organization=organization)
        key = frozenset(grant.identity.items())
        if key in seen:
            api.abort(
                400, f"Duplicate grant {grant.permission or grant.role} on {item['scope'][:100]}"
            )
        seen.add(key)
        grants.append(grant)
    return grants


def check_organization_grants(grants, organization, *, removed=False):
    targets = grant_targets(grants, organization)
    for grant in grants:
        if (grant.scope, grant.target) not in targets:
            # A member can leave even if an assigned object has moved or been purged.
            if removed:
                continue
            api.abort(400, f"Invalid target {grant.scope}:{grant.target}")
        right = grant.entitlement(organization.id)
        missing = sorted(
            action
            for action in right.actions
            if not authorizes(current_rights(), action, right.organization, right.subject)
        )
        if missing:
            scope = describe_grant(grant)["scope"]
            api.abort(403, f"Missing permissions on {scope}: {', '.join(missing)}")
