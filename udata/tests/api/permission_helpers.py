from udata.auth.grants import Grant, Scope
from udata.core.api_token.models import ApiToken
from udata.core.user.factories import UserFactory


def grantee(*actions, scope=Scope.PLATFORM, target=None):
    return UserFactory(grants=[Grant(scope=scope, target=target, permission=a) for a in actions])


def org_key(org, *actions, scope=Scope.ORGANIZATION, target=None):
    token, secret = ApiToken.generate(
        owner_type="organization",
        organization=org,
        grants=[Grant(scope=scope, target=target or org.id, permission=a) for a in actions],
    )
    return token, {"X-API-KEY": secret}
