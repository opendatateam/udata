from mongoengine.connection import get_db

from udata.auth.grants import Grant, Role, Scope
from udata.core.user.factories import UserFactory
from udata.core.user.models import Role as LegacyRole
from udata.db import migrations
from udata.tests.api import PytestOnlyDBTestCase


class SysadminMigrationTest(PytestOnlyDBTestCase):
    def test_move_admin_role_once_without_affecting_other_grants(self):
        admin = LegacyRole.objects.create(name="admin")
        other = LegacyRole.objects.create(name="other")
        moderator = Grant(scope=Scope.PLATFORM, role=Role.MODERATOR)
        user = UserFactory(roles=[admin, other], grants=[moderator])
        regular = UserFactory(roles=[other])
        migration = migrations.get("2026-12-29-sysadmin-grants.py")
        migration.migrate(get_db())
        migration.migrate(get_db())
        assert user.reload().sysadmin
        assert user.roles == [other]
        assert [grant.role for grant in user.grants] == [Role.MODERATOR, Role.SYSADMIN]
        assert not regular.reload().grants
