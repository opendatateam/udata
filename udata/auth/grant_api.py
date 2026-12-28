"""Common wire format for explicit grants and API keys."""

from bson import ObjectId
from flask import g
from mongoengine import ValidationError

from udata.api import api
from udata.auth import current_user
from udata.auth.access import Access, authorizes
from udata.auth.grants import Action, Grant, Role, Scope, resolve
from udata.mongo import db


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


def load_target(scope, target, *, allow_missing=False):
    if scope == Scope.PLATFORM:
        return scope
    obj = db.resolve_model(scope.model_name).objects(id=target).first()
    if obj is None and not allow_missing:
        api.abort(400, f"Invalid target {scope}:{target}")
    return obj


def parse_grant(item, *, organization=None, key=False):
    if not isinstance(item, dict):
        api.abort(400, "Expected a grant")
    scope, target = parse_scope(item.get("scope"))
    grant = Grant(scope=scope, target=target)
    try:
        if item.keys() == {"permission", "scope"}:
            grant.permission = Action(item["permission"])
            if grant.permission == Action.SPEAK and organization is None:
                api.abort(400, "Speaking for an organization requires membership")
        elif not key and item.keys() == {"role", "scope"}:
            grant.role = Role(item["role"])
            if grant.role == Role.MODERATOR and scope != Scope.PLATFORM:
                api.abort(400, "Moderation is a platform role")
            if organization and not grant.is_assignment:
                api.abort(400, f"Members cannot receive the {grant.role} role on {scope}")
        else:
            api.abort(400, "Expected one permission or role and a scope")
    except (TypeError, ValueError):
        value = item.get("permission", item.get("role"))
        api.abort(400, f"Unknown permission or role {str(value)[:80]}")
    try:
        resolve([grant], organization.id if organization else None)
    except ValidationError as error:
        api.abort(400, str(error))
    return grant


def parse_key_grants(data, *, owner_type, organization=None):
    items = data.get("grants")
    if not isinstance(items, list):
        api.abort(400, "Expected a list of grants")
    if not items:
        api.abort(400, "A restricted API key requires at least one grant")
    if data.get("scopes"):
        api.abort(400, "API key scopes and grants cannot be combined")
    grants = []
    for item in items:
        grant = parse_grant(item, organization=organization, key=True)
        if describe_grant(grant) in describe_grants(grants):
            api.abort(400, f"Duplicate grant {grant.permission} on {item['scope'][:100]}")
        grants.append(grant)
    check_grants_change(grants, organization, personal=owner_type == "user")
    return grants


def check_grants_change(grants, organization, *, personal=False, removed=False):
    """Check that the caller may add or remove these grants.

    The assignments of members are left to `check_delegation`."""
    targets = {}
    for grant in grants:
        if organization and grant.is_assignment:
            continue
        scope, target, action = grant.scope, grant.target, grant.permission
        if target and (scope, target) not in targets:
            targets[scope, target] = load_target(scope, target, allow_missing=True)
        if target and (
            targets[scope, target] is None
            or (
                organization
                and scope.targeted
                and targets[scope, target].organization != organization
            )
        ):
            if removed:
                continue
            api.abort(400, f"Invalid target {scope}:{target}")
        if personal and scope.targeted and not Access(targets[scope, target]).can():
            api.abort(400, f"Invalid target {scope}:{target}")
        if personal or organization is not None:
            # A partial editor receives the assignment when the new dataset is saved.
            if (
                personal
                and scope == Scope.ORGANIZATION
                and action == Action.CREATE_RESOURCE
                and targets[scope, target].is_partial_editor(current_user())
            ):
                continue
            if scope.targeted:
                # As in `check_delegation`, the pages of a deleted organization stay manageable.
                held = (
                    authorizes(g.identity, action, organization.id, (scope, target))
                    if organization
                    else Access(targets[scope, target], action).can()
                )
                if not held:
                    api.abort(403, f"Cannot grant or remove {action} on {scope}:{target}")
            elif not authorizes(
                g.identity,
                action,
                organization=target,
                owner=current_user().id if personal and not target else None,
            ):
                api.abort(403, f"Cannot grant or remove {action} on {scope}")
