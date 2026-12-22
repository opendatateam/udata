from flask import g
from flask_principal import Identity, RoleNeed

from udata.auth import admin_permission, current_user_or_none, identity_loaded
from udata.auth.access import Access
from udata.auth.grants import (
    ADMIN,
    CREATE,
    EDITOR,
    PRODUCER,
    ROLES,
    Entitlement,
    Role,
    Scope,
    resolve,
)
from udata.core.organization.models import Organization
from udata.utils import get_by


def membership_actions(role):
    if role == "admin":
        return ROLES[Role.EDITOR] | ADMIN
    return ROLES[Role.EDITOR] if role == "editor" else CREATE


def check_delegation(org, role, assignments=()):
    if admin_permission.can() or org.is_admin(current_user_or_none()):
        return
    # Membership also grants access to all organization drafts.
    Access(org).test()
    for action in membership_actions(role):
        Access(org, action).test()
    for subject in assignments:
        scope = Scope.of(subject)
        for action in ROLES[Role.EDITOR]:
            if scope.accepts(action):
                Access(subject, action).test()


def user_rights(user, *, include_direct=True) -> set[Entitlement]:
    rights = resolve(user.grants) if include_direct else set()
    rights.add(Entitlement(EDITOR | CREATE | PRODUCER, owner=user.id, producer=True))
    for org in Organization.objects(members__user=user.id).only("members"):
        membership = get_by(org.members, user=user)
        rights.update(resolve(membership.grants, org.id))
        actions = membership_actions(membership.role)
        rights.add(Entitlement(actions, organization=org.id, producer=True))
    return rights


def user_identity(user):
    identity = Identity(user.id)
    identity.provides.update(RoleNeed(role.name) for role in user.roles)
    identity.provides.update(user_rights(user))
    return identity


@identity_loaded.connect
def inject_user_rights(sender, identity, **kwargs):
    if user := current_user_or_none():
        identity.provides.update(
            user_rights(user, include_direct=not getattr(g, "external_credential", False))
        )
