from mongoengine.connection import get_db

from udata.core.user.factories import UserFactory
from udata.core.user.models import Role
from udata.db import migrations
from udata.tests.api import PytestOnlyDBTestCase

MIGRATION = "2026-11-19-rename-api-token-admin-scope.py"


def migrate():
    migrations.get(MIGRATION).migrate(get_db())


def legacy_admin():
    return UserFactory(roles=[Role.objects.create(name="admin")])


def legacy_token(user, *, admin=True):
    return (
        get_db()
        .api_token.insert_one(
            {"user": user.id, "token_hash": str(user.id), "scopes": ["admin"] if admin else []}
        )
        .inserted_id
    )


class RenameApiTokenAdminScopeMigrationTest(PytestOnlyDBTestCase):
    def test_a_sysadmin_token_keeps_its_rights_as_sysadmin(self):
        token = legacy_token(legacy_admin())

        migrate()

        assert get_db().api_token.find_one(token)["scopes"] == ["sysadmin"]

    def test_another_user_token_loses_the_scope(self):
        sysadmin_token = legacy_token(legacy_admin())
        user_token = legacy_token(UserFactory())

        migrate()

        assert get_db().api_token.find_one(sysadmin_token)["scopes"] == ["sysadmin"]
        assert get_db().api_token.find_one(user_token)["scopes"] == []

    def test_without_any_sysadmin_every_token_loses_the_scope(self):
        token = legacy_token(UserFactory())

        migrate()

        assert get_db().api_token.find_one(token)["scopes"] == []

    def test_a_token_without_scope_is_left_alone(self):
        token = legacy_token(legacy_admin(), admin=False)

        migrate()

        assert get_db().api_token.find_one(token)["scopes"] == []
