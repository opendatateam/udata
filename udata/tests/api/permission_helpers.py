from udata.auth.grants import Action, Grant, Role, Scope
from udata.core.api_token.models import ApiToken
from udata.core.organization.models import Organization
from udata.core.user.factories import UserFactory

REMOTE = {
    "title": "r",
    "url": "https://example.org/a.csv",
    "filetype": "remote",
    "type": "main",
    "format": "csv",
}


def grant(action: Action | Role, target=None) -> Grant:
    scope = Scope.of(target) if target is not None else Scope.PLATFORM
    target_id = target.id if target is not None else None
    if isinstance(action, Role):
        return Grant(scope=scope, target=target_id, role=action)
    return Grant(scope=scope, target=target_id, permission=action)


def grantee(*actions, target=None):
    return UserFactory(grants=[grant(action, target) for action in actions])


def token_key(owner, *actions, target=None, created_by=None):
    if target is None and isinstance(owner, Organization):
        target = owner
    grants = [grant(action, target) for action in actions]
    token, secret = ApiToken.generate(owner, grants=grants, created_by=created_by)
    return token, {"X-API-KEY": secret}


def key_headers(owner, *actions, target=None, created_by=None):
    _, headers = token_key(owner, *actions, target=target, created_by=created_by)
    return headers
