"""Evaluate the same grants for request identities and notification recipients."""

from datetime import UTC, datetime

from flask import g, has_request_context
from flask_principal import Permission, RoleNeed
from mongoengine import Q

from udata.auth.grants import CREATE, SUBJECT_ACTIONS, Action, Entitlement, Scope

ARTICLE_ACTIONS = {
    Action.CREATE_POST: Action.CREATE_ARTICLE,
    Action.UPDATE_POST: Action.UPDATE_ARTICLE,
    Action.DELETE_POST: Action.DELETE_ARTICLE,
}


def key_holder(identity):
    """The holder of the restricted personal key behind the request, if `identity` is its own.

    Such a key holds explicit rights only, not the identity of its holder.
    """
    if not has_request_context() or identity is not getattr(g, "identity", None):
        return None
    key = getattr(g, "scoped_key", None)
    return key.user if key else None


def rights(identity):
    return (right for right in identity.provides if isinstance(right, Entitlement))


def authorizes(identity, action, organization=None, subject=None, owner=None):
    if RoleNeed("admin") in identity.provides:
        return True
    return any(
        action in r.actions and r.covers(organization, subject, owner) for r in rights(identity)
    )


def readable(right, scope, deleted):
    if right.producer:
        return True
    if scope is None:
        return False
    if right.subject and right.subject[0] != scope:
        return False
    if deleted:
        return f"{scope}:restore" in right.actions
    return any(scope.accepts(a) for a in right.actions - CREATE - SUBJECT_ACTIONS)


class Access(Permission):
    """Without an action, check object visibility or producer identity.

    For a user this requires acting as that user, for an organization membership.
    Explicit grants alone do not confer either identity.
    A tuple requires every action. Use alternative for an independent way to qualify.
    """

    def __init__(
        self,
        obj,
        action: Action | tuple[Action, ...] | None = None,
        *,
        organization=None,
        alternative=None,
    ):
        super().__init__()
        self.obj = obj
        self.action = Action(action) if isinstance(action, str) else action
        if (
            self.action in ARTICLE_ACTIONS
            and Scope.for_model(type(obj)) == Scope.POST
            and not obj.is_organization_page
        ):
            self.action = ARTICLE_ACTIONS[self.action]
        self.organization = organization
        self.alternative = alternative

    def union(self, other):
        raise TypeError("Access cannot be combined as Flask-Principal needs")

    difference = union

    def reverse(self):
        raise TypeError("Access cannot be inverted as Flask-Principal needs")

    def allows(self, identity):
        if RoleNeed("admin") in identity.provides:
            return True
        if self.alternative is not None and self.alternative.allows(identity):
            return True
        obj = self.obj
        if obj is Scope.PLATFORM:
            return authorizes(identity, self.action)
        if obj is None:
            return False
        kind = type(obj).__name__
        if kind == "User":
            if self.action is None:
                return any(r.producer and r.owner == obj.id for r in rights(identity))
            return authorizes(identity, self.action, owner=obj.id)
        if kind == "Organization":
            if self.action is None:
                return any(r.producer and r.organization == obj.id for r in rights(identity))
            return authorizes(identity, self.action, obj.id)
        org = obj.organization
        if self.action == Action.VALIDATE:
            if Access(org or obj.owner).allows(identity):
                return False
            # A personal key loses membership privileges, but not conflicts of interest.
            holder = key_holder(identity)
            if holder and (org.is_member(holder) if org else obj.owner == holder):
                return False
        scope = Scope.for_model(type(obj))
        subject = (scope, obj.id)
        if self.organization is not None:
            # Speaking for a different organization requires a mandate across all subjects.
            if org != self.organization:
                subject = None
            return authorizes(identity, self.action, self.organization.id, subject)
        organization = org.id if org else None
        owner = obj.owner.id if not org and obj.owner else None
        if scope == Scope.POST:
            if self.action is None and obj.is_visible:
                return True
            if not obj.is_organization_page:
                # Site article ownership alone carries no moderation rights.
                if (
                    self.action is None
                    and obj.owner
                    and (Access(obj.owner).allows(identity) or key_holder(identity) == obj.owner)
                    and authorizes(identity, Action.CREATE_ARTICLE)
                ):
                    return True
                if self.action in SUBJECT_ACTIONS:
                    return authorizes(identity, self.action, subject=subject)
                action = Action.UPDATE_ARTICLE if self.action is None else self.action
                return action in ARTICLE_ACTIONS.values() and authorizes(identity, action)
            if not obj.has_active_organization:
                return False
        if self.action:
            actions = self.action if isinstance(self.action, tuple) else (self.action,)
            if scope and any(not scope.accepts(a) and a != f"{scope}:create" for a in actions):
                return False
            return all(authorizes(identity, a, organization, subject, owner) for a in actions)
        deleted = getattr(obj, "deleted", None) or getattr(obj, "deleted_at", None)
        if scope != Scope.POST and not getattr(obj, "private", False) and not deleted:
            return True
        return any(
            r.covers(organization, subject, owner) and readable(r, scope, deleted)
            for r in rights(identity)
        )


reassign_permission = Access(Scope.PLATFORM, Action.REASSIGN)
legal_notice_permission = Access(Scope.PLATFORM, Action.SEND_NOTICE)


def content_permissions(obj):
    scope = Scope.of(obj)
    permissions = {
        "read": Access(obj),
        "edit": Access(obj, Action(f"{scope}:update")),
        "delete": Access(obj, Action(f"{scope}:delete")),
    }
    if scope in {Scope.REUSE, Scope.DATASERVICE}:
        for verb in ("archive", "change_visibility", "restore"):
            permissions[verb] = Access(obj, Action(f"{scope}:{verb}"))
        permissions["transfer"] = Access(obj, Action.TRANSFER)
    return permissions


def comparable(value):
    """Blank values are all unset, and MongoDB returns UTC dates without a timezone."""
    if isinstance(value, datetime) and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value or None


def changed_fields(before, after):
    return {
        k
        for k in before.keys() | after.keys()
        if comparable(before.get(k)) != comparable(after.get(k))
    }


def check_content_changes(obj, changes):
    """Authorize each operation in a mixed update, ignoring unchanged fields."""
    target = obj
    if changes & {"owner", "organization"}:
        reassign_permission.test()
        # A new owner must not supply the rights used to authorize the same request.
        target = type(obj).objects.only("owner", "organization").get(pk=obj.pk)
    scope = Scope.of(obj)
    verbs = set()
    for name in changes:
        if name == "private":
            verbs.add("change_visibility")
        elif name in {"archived", "archived_at"}:
            verbs.add("archive")
        elif name in {"deleted", "deleted_at"}:
            verbs.add("delete" if getattr(obj, name) else "restore")
        else:
            verbs.add("update")
    for verb in verbs:
        Access(target, Action(f"{scope}:{verb}")).test()
    return target


def visible_query_for(model, public):
    identity = g.identity
    if RoleNeed("admin") in identity.provides:
        return Q()
    scope = Scope.for_model(model)
    deleted = next((name for name in ("deleted", "deleted_at") if name in model._fields), None)
    available = list(rights(identity))
    memberships = {r.organization for r in available if r.producer and r.organization}
    for right in available:
        if right.subject and right.organization in memberships:
            continue
        if not readable(right, scope, False):
            continue
        filters = Q()
        if right.organization:
            filters &= Q(organization=right.organization)
        if right.owner:
            filters &= Q(owner=right.owner, organization=None)
        if right.subject:
            filters &= Q(id=right.subject[1])
        if deleted and not readable(right, scope, True):
            filters &= Q(**{deleted: None})
        if not filters:
            return Q()
        public |= filters
    return public
