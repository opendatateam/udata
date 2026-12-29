"""Common wire format for explicit grants and API keys."""

from collections import defaultdict

from bson import ObjectId
from mongoengine import ValidationError

from udata.api import api, fields
from udata.auth import current_user
from udata.auth.access import Access, authorizes, current_rights
from udata.auth.grants import Action, Grant, Role, Scope, resolve
from udata.mongo import db

new_grant_fields = api.model(
    "NewGrant",
    {
        "scope": fields.String(required=True, example="platform"),
        "role": fields.String(example="moderator", description="Provide either role or permission"),
        "permission": fields.String(
            example="dataset:update", description="Provide either role or permission"
        ),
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
    if scope == Scope.PLATFORM and not separator:
        return scope, None
    if scope in {Scope.PLATFORM, Scope.COMMUNITY} or not ObjectId.is_valid(identifier):
        api.abort(400, f"Invalid scope target {value[:100]}")
    return scope, ObjectId(identifier)


def load_target(scope, target):
    if scope == Scope.PLATFORM:
        return scope
    obj = db.resolve_model(scope.model_name).objects(id=target).first()
    if obj is None:
        api.abort(400, f"Invalid target {scope}:{target}")
    return obj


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


def parse_grant(item, *, organization=None, member=False):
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
        resolve([grant], organization.id if organization else None)
    except ValidationError as error:
        api.abort(400, str(error))
    if member and grant.role and not grant.is_assignment:
        api.abort(400, f"Members cannot receive the {grant.role} role on {grant.scope}")
    return grant


def parse_grants(items, *, organization=None, member=False):
    if not isinstance(items, list):
        api.abort(400, "Expected a list of grants")
    grants = []
    seen = set()
    for item in items:
        grant = parse_grant(item, organization=organization, member=member)
        key = (grant.scope, grant.target, grant.permission, grant.role)
        if key in seen:
            api.abort(
                400, f"Duplicate grant {grant.permission or grant.role} on {item['scope'][:100]}"
            )
        seen.add(key)
        grants.append(grant)
    return grants


def parse_key_grants(data, *, owner_type, organization=None):
    grants = parse_grants(data.get("grants"), organization=organization)
    if not grants:
        api.abort(400, "A restricted API key requires at least one grant")
    check_grants_change(grants, organization, personal=owner_type == "user")
    return grants


def check_object_grant(grant, organization):
    # Access freezes pages of a deleted organization, but admins can still remove members.
    for action in grant.actions:
        if not authorizes(current_rights(), action, organization.id, (grant.scope, grant.target)):
            api.abort(403, f"Cannot grant or remove {action} on {grant.scope}:{grant.target}")


def check_grants_change(grants, organization, *, personal=False, removed=False):
    """Check that the caller may add or remove these grants."""
    if organization is None and not personal:
        # A platform grant survives leaving an organization. Membership alone
        # must not be enough to turn its permissions into permanent rights.
        available = resolve(current_user().grants)
        for requested in resolve(grants):
            missing = set(requested.actions)
            for right in available:
                if right.covers(requested.organization, requested.subject, requested.owner):
                    missing.difference_update(right.actions)
            if missing:
                api.abort(403, f"Cannot grant or remove {', '.join(sorted(missing))}")
    targets = grant_targets(grants, organization)
    for grant in grants:
        scope, target = grant.scope, grant.target
        obj = targets.get((scope, target))
        if target and obj is None:
            if removed:
                continue
            api.abort(400, f"Invalid target {scope}:{target}")
        if scope.targeted:
            if organization:
                check_object_grant(grant, organization)
            elif personal:
                if not Access(obj).can():
                    api.abort(400, f"Invalid target {scope}:{target}")
                for action in grant.actions:
                    if not Access(obj, action).can():
                        api.abort(403, f"Cannot grant or remove {action} on {scope}:{target}")
        elif personal or organization is not None:
            owner = target if scope == Scope.USER else None
            if personal and scope == Scope.PLATFORM:
                owner = current_user().id
            org_id = target if scope == Scope.ORGANIZATION else None
            for action in grant.actions:
                if not authorizes(current_rights(), action, organization=org_id, owner=owner):
                    api.abort(403, f"Cannot grant or remove {action} on {scope}")
