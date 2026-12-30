from flask import g

from udata.auth import current_user_or_none, identity_loaded
from udata.auth.grants import (
    CONTENT_ACTIONS,
    CREATE,
    PERSONAL_ACTIONS,
    PRODUCER,
    Action,
    Entitlement,
    resolve,
)
from udata.core.api_token.models import ApiToken
from udata.core.organization.models import Organization


def user_rights(user, *, credential=None) -> set[Entitlement]:
    rights = {
        Entitlement(
            PERSONAL_ACTIONS | CONTENT_ACTIONS | CREATE | PRODUCER | {Action.CREATE_SOURCE},
            owner=user.id,
            producer=True,
        )
    }
    if user.sysadmin and (not isinstance(credential, ApiToken) or "sysadmin" in credential.scopes):
        rights.add(Entitlement(frozenset(Action)))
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
    identity.rights = user_rights(user, credential=getattr(g, "api_credential", None))
