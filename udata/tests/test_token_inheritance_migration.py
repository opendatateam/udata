from datetime import datetime

from mongoengine.connection import get_db

from udata.auth.grants import Role, Scope
from udata.core.api_token.models import ApiToken
from udata.core.user.factories import AdminFactory
from udata.db import migrations
from udata.tests.api import PytestOnlyDBTestCase


class TokenInheritanceMigrationTest(PytestOnlyDBTestCase):
    def test_only_unrestricted_personal_keys_inherit_permissions(self):
        user = AdminFactory()
        db = get_db()
        issued = datetime(2026, 12, 1)
        old, ordinary, purged, service = db.api_token.insert_many(
            [
                {
                    "token_hash": "old",
                    "user": user.id,
                    "scopes": ["sysadmin"],
                    "created_at": issued,
                },
                {"token_hash": "ordinary", "user": user.id, "scopes": []},
                {"token_hash": "purged", "user": user.id, "restricted": True, "grants": []},
                {"token_hash": "service", "owner_type": "platform", "restricted": True},
            ]
        ).inserted_ids
        migration = migrations.get("2026-12-29-token-inheritance.py")
        migration.migrate(db)
        migration.migrate(db)

        token = ApiToken.objects.get(id=old)
        assert not token.inherit_permissions
        assert [(g.scope, g.role) for g in token.grants] == [(Scope.PLATFORM, Role.SYSADMIN)]
        assert token.grants[0].created_at == issued
        assert ApiToken.objects.get(id=ordinary).inherit_permissions
        assert not ApiToken.objects.get(id=purged).inherit_permissions
        assert not ApiToken.objects.get(id=service).inherit_permissions
