from flask import g

from udata.auth import current_api_key, current_user_or_none, identity_loaded
from udata.auth.access import Access, current_rights
from udata.auth.grant_api import check_grant, require_delegable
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


def membership_actions(role):
    if role == "admin":
        return ORGANIZATION_ACTIONS
    return ROLES[Role.EDITOR] if role == "editor" else CREATE


def check_delegation(org, role, assignments=()):
    # Use the request identity throughout. The member being edited may be the caller.
    require_delegable(
        membership_actions(role),
        f"organization:{org.id} ({role})",
        lambda action: Access(org, action).can(),
    )
    for subject in assignments:
        check_grant(Grant.editor(subject), current_rights(), organization=org.id)


def user_rights(user, *, grants=None) -> set[Entitlement]:
    rights = resolve(user.grants if grants is None else grants)
    rights.add(
        Entitlement(
            PERSONAL_ACTIONS | CONTENT_ACTIONS | CREATE | PRODUCER | {Action.CREATE_SOURCE},
            owner=user.id,
            producer=True,
        )
    )
    organizations = Organization.objects(members__user=user.id).fields(
        elemMatch__members={"user": user.id}
    )
    for org in organizations:
        membership = org.members[0]
        rights.update(resolve(membership.grants, org.id))
        actions = membership_actions(membership.role)
        rights.add(Entitlement(actions, organization=org.id, producer=True))
    return rights


@identity_loaded.connect
def inject_user_rights(sender, identity, **kwargs):
    # Flask-Security switches to an anonymous identity before clearing the logged-in user.
    if identity.id is None or not (user := current_user_or_none()):
        return
    if key := current_api_key():
        identity.rights = key.effective_rights()
        return
    grants = user.grants
    if hasattr(g, "api_credential"):
        # OAuth retains the sysadmin role but excludes other direct grants.
        grants = (grant for grant in grants if grant.role == Role.SYSADMIN)
    identity.rights = user_rights(user, grants=grants)
