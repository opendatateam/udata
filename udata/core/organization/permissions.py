from flask import g
from flask_principal import Identity

from udata.api import api
from udata.auth import current_api_key, current_user_or_none, identity_loaded
from udata.auth.access import Access
from udata.auth.grant_api import check_object_grant
from udata.auth.grants import (
    CONTENT_ACTIONS,
    CREATE,
    ORGANIZATION_ACTIONS,
    PERSONAL_ACTIONS,
    PRODUCER,
    ROLES,
    Action,
    Entitlement,
    Grant,
    Role,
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
    missing = sorted(action for action in membership_actions(role) if not Access(org, action).can())
    if missing:
        api.abort(
            403,
            f"Managing the {role} role requires these missing permissions: {', '.join(missing)}",
        )
    for subject in assignments:
        check_object_grant(Grant.editor(subject), org)


def user_rights(user, *, grants=None) -> set[Entitlement]:
    rights = resolve(user.grants if grants is None else grants)
    rights.add(
        Entitlement(
            PERSONAL_ACTIONS | CONTENT_ACTIONS | CREATE | PRODUCER | {Action.CREATE_SOURCE},
            owner=user.id,
            producer=True,
        )
    )
    for org in Organization.objects(members__user=user.id).only("members"):
        membership = get_by(org.members, user=user)
        rights.update(resolve(membership.grants, org.id))
        actions = membership_actions(membership.role)
        rights.add(Entitlement(actions, organization=org.id, producer=True))
    return rights


def user_identity(user):
    identity = Identity(user.id)
    identity.provides.update(user_rights(user))
    return identity


@identity_loaded.connect
def inject_user_rights(sender, identity, **kwargs):
    if user := current_user_or_none():
        if key := current_api_key():
            identity.provides.update(key.effective_rights())
        else:
            grants = user.grants
            if hasattr(g, "api_credential"):
                # OAuth retains the sysadmin role but excludes other direct grants.
                grants = (grant for grant in grants if grant.role == Role.SYSADMIN)
            identity.provides.update(user_rights(user, grants=grants))
