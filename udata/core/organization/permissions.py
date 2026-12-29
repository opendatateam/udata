from flask import g

from udata.auth import current_api_key, current_user_or_none, identity_loaded
from udata.auth.grants import (
    CONTENT_ACTIONS,
    CREATE,
    PERSONAL_ACTIONS,
    PRODUCER,
    Action,
    Entitlement,
    Role,
    resolve,
)
from udata.core.organization.models import Organization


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
        rights.add(Entitlement(frozenset(), organization=org.id, producer=True))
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
