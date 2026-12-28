from flask import g
from flask_principal import Identity, RoleNeed

from udata.api import api
from udata.auth import current_user_or_none, identity_loaded
from udata.auth.access import Access, authorizes
from udata.auth.grants import (
    CONTENT_ACTIONS,
    CREATE,
    ORGANIZATION_ACTIONS,
    PRODUCER,
    ROLES,
    Action,
    Entitlement,
    Role,
    Scope,
    resolve,
)
from udata.core.organization.models import Organization
from udata.utils import get_by


def membership_actions(role):
    if role == "admin":
        return ORGANIZATION_ACTIONS
    return ROLES[Role.EDITOR] if role == "editor" else CREATE


def check_delegation(org, role, assignments=()):
    # Use the request identity throughout. The member being edited may be the caller.
    if not Access(org).can():
        api.abort(403, "Delegation requires organization membership")
    missing = sorted(action for action in membership_actions(role) if not Access(org, action).can())
    if missing:
        api.abort(
            403,
            f"Managing the {role} role requires these missing permissions: {', '.join(missing)}",
        )
    for subject in assignments:
        scope = Scope.of(subject)
        for action in ROLES[Role.EDITOR]:
            # Not `Access`, which freezes the pages of a deleted organization: its members
            # stay manageable.
            if scope.accepts(action) and not authorizes(
                g.identity, action, org.id, (scope, subject.id)
            ):
                api.abort(403, f"Assignment requires {action} on {scope}:{subject.id}")


def user_rights(user, *, include_direct=True) -> set[Entitlement]:
    rights = resolve(user.grants, user_id=user.id) if include_direct else set()
    rights.add(
        Entitlement(
            CONTENT_ACTIONS | CREATE | PRODUCER | {Action.CREATE_SOURCE},
            owner=user.id,
            producer=True,
        )
    )
    for org in Organization.objects(members__user=user.id).only("members"):
        membership = get_by(org.members, user=user)
        rights.update(resolve(membership.grants, org.id, user_id=user.id))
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
