from mongoengine.connection import get_db

from udata.core.api_token.models import ApiToken
from udata.core.user.factories import AdminFactory
from udata.db import migrations
from udata.tests.api import PytestOnlyDBTestCase


class TokenInheritanceMigrationTest(PytestOnlyDBTestCase):
    def test_only_unrestricted_personal_keys_inherit_permissions(self):
        user = AdminFactory()
        db = get_db()
        old, purged, service = db.api_token.insert_many(
            [
                {"token_hash": "old", "user": user.id, "scopes": ["sysadmin"]},
                {"token_hash": "purged", "user": user.id, "restricted": True, "grants": []},
                {"token_hash": "service", "owner_type": "platform", "restricted": True},
            ]
        ).inserted_ids
        migration = migrations.get("2026-12-29-token-inheritance.py")
        migration.migrate(db)
        migration.migrate(db)

        token = ApiToken.objects.get(id=old)
        assert token.inherit_permissions and token.scopes == ["sysadmin"]
        assert not ApiToken.objects.get(id=purged).inherit_permissions
        assert not ApiToken.objects.get(id=service).inherit_permissions
