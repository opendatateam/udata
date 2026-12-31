from udata.auth.grants import Grant, Role, Scope
from udata.core.user.factories import UserFactory
from udata.core.user.models import User
from udata.tests.api import PytestOnlyDBTestCase


class UserCommandsTest(PytestOnlyDBTestCase):
    def test_set_admin_preserves_existing_grants(self):
        user = UserFactory(grants=[Grant(scope=Scope.PLATFORM, role=Role.MODERATOR)])
        self.cli("user", "set-admin", user.email)
        self.cli("user", "set-admin", user.email)
        assert [grant.role for grant in user.reload().grants] == [Role.MODERATOR, Role.SYSADMIN]

    def test_create_admin(self):
        self.cli(
            "user create --admin --first-name Alice --last-name Martin "
            "--email alice@example.org --password A-long-test-password-35"
        )
        assert User.objects.get(email="alice@example.org").sysadmin
