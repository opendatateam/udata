from flask import g

from udata.auth import current_user_or_none, identity_loaded
from udata.auth.grants import (
    ADMIN,
    CREATE,
    EDITOR,
    PRODUCER,
    ROLES,
    Entitlement,
    Role,
    resolve,
)
from udata.core.organization.models import Organization
from udata.utils import get_by


def organization_needs(user, *, legacy_key=False) -> set[Entitlement]:
    rights = set() if legacy_key else resolve(user.grants)
    rights.add(Entitlement(EDITOR | CREATE | PRODUCER, owner=user.id, producer=True))
    for org in Organization.objects(members__user=user.id).only("members"):
        membership = get_by(org.members, user=user)
        rights.update(resolve(membership.grants, org.id))
        actions = ROLES[Role.EDITOR] if membership.role in {"admin", "editor"} else CREATE
        if membership.role == "admin":
            actions |= ADMIN
        rights.add(Entitlement(actions, organization=org.id, producer=True))
    return rights


@identity_loaded.connect
def inject_organization_needs(sender, identity, **kwargs):
    if user := current_user_or_none():
        identity.provides.update(
            organization_needs(user, legacy_key=getattr(g, "legacy_key", False))
        )
