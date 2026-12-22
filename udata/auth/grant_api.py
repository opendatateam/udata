"""Common wire format for explicit grants and API keys."""

from bson import ObjectId
from flask import g
from mongoengine import ValidationError

from udata.api import api
from udata.auth import current_user
from udata.auth.access import Access, authorizes
from udata.auth.grants import KEY_ACTIONS, KEY_TARGETS, Action, Grant, Role, Scope, resolve
from udata.mongo import db


def describe_grants(grants):
    return [
        {
            "scope": f"{grant.scope}:{grant.target}" if grant.target else grant.scope,
            kind: value,
        }
        for grant in grants
        if not grant.has_retired_values
        for kind, values in (("role", grant.roles), ("permission", grant.permissions))
        for value in values
    ]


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


def parse_grants(data, *, organization=None, key_owner=None, previous=()):
    key = key_owner is not None
    personal = key_owner == "user"
    items = data.get("grants")
    if not isinstance(items, list):
        api.abort(400, "Expected a list of grants")
    if key and not items:
        api.abort(400, "A restricted API key requires at least one grant")
    if key and data.get("scopes"):
        api.abort(400, "API key scopes and grants cannot be combined")
    grants = []
    seen = set()
    for item in items:
        if not isinstance(item, dict):
            api.abort(400, "Expected a grant")
        scope, target = parse_scope(item.get("scope"))
        if key and scope.targeted and scope not in KEY_TARGETS:
            api.abort(400, f"Unsupported API key target {scope}")
        grant = Grant(scope=scope, target=target)
        try:
            if item.keys() == {"permission", "scope"}:
                value = Action(item["permission"])
                if key and value not in KEY_ACTIONS:
                    api.abort(400, f"API keys cannot grant {value}")
                if value == Action.SPEAK and organization is None:
                    api.abort(400, "Speaking for an organization requires membership")
                grant.permissions = [value]
            elif not key and organization is None and item.keys() == {"role", "scope"}:
                value = Role(item["role"])
                if value == Role.MODERATOR and scope != Scope.PLATFORM:
                    api.abort(400, "Moderation is a platform role")
                grant.roles = [value]
            else:
                api.abort(400, "Expected one permission or role and a scope")
        except (TypeError, ValueError):
            value = item.get("permission", item.get("role"))
            api.abort(400, f"Unknown permission or role {str(value)[:80]}")
        if (scope, target, value) in seen:
            api.abort(400, f"Duplicate grant {value} on {item['scope'][:100]}")
        seen.add((scope, target, value))
        grants.append(grant)
    try:
        resolve(grants, organization.id if organization else None)
    except ValidationError as error:
        api.abort(400, str(error))
    check_grant_changes(previous, seen, organization, personal=personal)
    return grants


def check_grant_changes(previous, requested, organization, *, personal=False):
    """Check only the rights being added or removed, including on member removal."""
    targets = {}
    existing = {
        (g.scope, g.target, action)
        for g in previous
        if not g.has_retired_values
        for action in g.permissions
    }
    for scope, target, action in requested ^ existing:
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
            if (scope, target, action) in existing:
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
                if not Access(targets[scope, target], action).can():
                    api.abort(403, f"Cannot delegate {action} on {scope}:{target}")
            elif not authorizes(
                g.identity,
                action,
                organization=target,
                owner=current_user().id if personal and not target else None,
            ):
                api.abort(403, f"Cannot delegate {action} on {scope}")
