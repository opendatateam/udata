"""Common wire format for explicit grants and API keys."""

from collections import defaultdict

from bson.errors import InvalidId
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


def parse_grant(item, *, organization=None):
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
        grant.clean(organization.id if organization else None)
    except ValidationError as error:
        api.abort(400, str(error))
    return grant


def parse_grants(items, *, organization=None):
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


def parse_key_grants(data, owner):
    from udata.core.organization.models import Organization

    organization = owner if isinstance(owner, Organization) else None
    grants = parse_grants(data.get("grants"), organization=organization)
    if not grants:
        api.abort(400, "A restricted API key requires at least one grant")
    if owner is Scope.PLATFORM:
        check_platform_grants(grants)
    elif organization:
        check_organization_grants(grants, organization)
    else:
        check_personal_key_grants(grants)
    return grants


def require_delegable(actions, scope, allows):
    missing = sorted(action for action in actions if not allows(action))
    if missing:
        api.abort(403, f"Missing permissions on {scope}: {', '.join(missing)}")


def check_grant(grant, rights, *, organization=None, owner=None):
    # Compare scopes directly: Access freezes pages of a deleted organization,
    # but admins can still remove their members.
    requested = grant.entitlement(organization)

    def allows(action):
        return authorizes(
            rights, action, requested.organization, requested.subject, requested.owner or owner
        )

    require_delegable(requested.actions, describe_grant(grant)["scope"], allows)


def check_platform_delegation(grants):
    # Platform grants survive leaving an organization, so membership cannot authorize them.
    available = resolve(current_user().grants)
    for grant in grants:
        check_grant(grant, available)


def check_platform_grants(grants):
    check_platform_delegation(grants)
    targets = grant_targets(grants, None)
    for grant in grants:
        if grant.target and (grant.scope, grant.target) not in targets:
            api.abort(400, f"Invalid target {grant.scope}:{grant.target}")


def check_organization_grants(grants, organization, *, removed=False):
    targets = grant_targets(grants, organization)
    for grant in grants:
        if (grant.scope, grant.target) not in targets:
            # A member can leave even if an assigned object has moved or been purged.
            if removed:
                continue
            api.abort(400, f"Invalid target {grant.scope}:{grant.target}")
        check_grant(grant, current_rights(), organization=organization.id)


def check_personal_key_grants(grants):
    targets = grant_targets(grants, None)
    for grant in grants:
        scope, target = grant.scope, grant.target
        obj = targets.get((scope, target))
        if target and (obj is None or (scope.targeted and not Access(obj).can())):
            api.abort(400, f"Invalid target {scope}:{target}")
        if scope.targeted:
            require_delegable(
                grant.actions,
                f"{scope}:{target}",
                lambda action, obj=obj: Access(obj, action).can(),
            )
        else:
            owner = current_user().id if scope == Scope.PLATFORM else None
            check_grant(grant, current_rights(), owner=owner)
