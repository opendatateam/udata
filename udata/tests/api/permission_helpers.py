from udata.auth.grants import Action, Grant, Role, Scope
from udata.core.organization.models import Member, Organization
from udata.core.user.factories import UserFactory

REMOTE = {
    "title": "r",
    "url": "https://example.org/a.csv",
    "filetype": "remote",
    "type": "main",
    "format": "csv",
}


def grant(action: Action | Role, target) -> Grant:
    scope = Scope.of(target)
    if isinstance(action, Role):
        return Grant(scope=scope, target=target.id, role=action)
    return Grant(scope=scope, target=target.id, permission=action)


def grantee(*actions, target):
    user = UserFactory()
    organization = target if isinstance(target, Organization) else target.organization
    grants = [grant(action, target) for action in actions]
    organization.members.append(Member(user=user, grants=grants))
    organization.save()
    return user
