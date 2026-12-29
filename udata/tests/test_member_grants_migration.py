from datetime import UTC, datetime

from bson import DBRef, ObjectId
from mongoengine.connection import get_db

from udata.auth.grants import Action, Role, Scope
from udata.core.contact_point.factories import ContactPointFactory
from udata.core.dataset.factories import DatasetFactory
from udata.core.organization.factories import OrganizationFactory
from udata.core.organization.models import MembershipRequest
from udata.core.reuse.factories import ReuseFactory
from udata.core.user.factories import UserFactory
from udata.db import migrations
from udata.tests.api import PytestOnlyDBTestCase


class MemberGrantsMigrationTest(PytestOnlyDBTestCase):
    def test_invitation_assignments_become_grants_once(self):
        invitation = MembershipRequest(kind="invitation", user=UserFactory())
        org = OrganizationFactory(requests=[invitation])
        dataset = DatasetFactory(organization=org)
        db = get_db()
        ref = {"_cls": "Dataset", "_ref": DBRef("dataset", dataset.id)}
        db.organization.update_one(
            {"_id": org.id},
            {"$set": {"requests.0.assignments": [ref], "requests.0.role": "partial_editor"}},
        )
        migration = migrations.get("2026-12-21-member-grants.py")
        migration.migrate(db)
        migration.migrate(db)
        contributor, create_post, grant = org.reload().requests[0].grants
        assert (contributor.target, contributor.role) == (org.id, Role.CONTRIBUTOR)
        assert create_post.permission == Action.CREATE_POST
        assert (create_post.scope, create_post.target) == (Scope.ORGANIZATION, org.id)
        assert (grant.scope, grant.target, grant.role) == (Scope.DATASET, dataset.id, Role.EDITOR)

    def test_assignment_without_a_date_is_dated_when_migrated(self):
        user = UserFactory()
        org = OrganizationFactory(readers=[user])
        get_db().organization.update_one(
            {"_id": org.id}, {"$set": {"members.0.role": "partial_editor"}}
        )
        dataset = DatasetFactory(organization=org)
        get_db().assignment.insert_one(
            {
                "_id": ObjectId.from_datetime(datetime(2025, 6, 12, tzinfo=UTC)),
                "user": user.id,
                "organization": org.id,
                "subject": {"_cls": "Dataset", "_ref": dataset.to_dbref()},
            }
        )
        before = datetime.now(UTC).replace(microsecond=0)
        migrations.get("2026-12-21-member-grants.py").migrate(get_db())
        stored = org._get_collection().find_one({"_id": org.id})
        created_at = stored["members"][0]["grants"][0]["created_at"]
        assert before <= created_at.replace(tzinfo=UTC) <= datetime.now(UTC)

    def test_only_current_assignments_are_copied_once(self):
        user = UserFactory()
        other = UserFactory()
        org = OrganizationFactory(contributors=[user, other])
        # Existing members predate the embedded field, including those without assignments.
        result = org._get_collection().update_one(
            {"_id": org.id},
            {"$unset": {"members.$[].grants": ""}, "$set": {"members.$[].role": "partial_editor"}},
        )
        assert result.modified_count == 1
        dataset = DatasetFactory(organization=org)
        reuse = ReuseFactory(organization=org)
        contact = ContactPointFactory(organization=org)
        transferred = DatasetFactory(org=True)
        rows = [
            {
                "_id": ObjectId(),
                "created_at": datetime(2025, 6, 12),
                "user": recipient.id,
                "organization": org.id,
                "subject": {"_cls": subject._class_name, "_ref": subject.to_dbref()},
            }
            for subject, recipient in (
                (dataset, user),
                (reuse, user),
                (contact, user),
                (transferred, user),
                (dataset, UserFactory()),
            )
        ]
        get_db().assignment.insert_many(rows)
        migration = migrations.get("2026-12-21-member-grants.py")
        migration.migrate(get_db())
        migration.migrate(get_db())
        assignments = [g for g in org.reload().member(user).grants if g.is_assignment]
        assert len(assignments) == 3
        assert all(a.created_at == datetime(2025, 6, 12) for a in assignments)
        assert {a.id: (a.scope, a.target) for a in assignments} == {
            rows[0]["_id"]: (Scope.DATASET, dataset.id),
            rows[1]["_id"]: (Scope.REUSE, reuse.id),
            rows[2]["_id"]: (Scope.CONTACT, contact.id),
        }
        assert not any(g.is_assignment for g in org.member(other).grants)
        assert org.member(other).roles == ["contributor"]
        assert [g.permission for g in org.member(other).grants if g.permission] == [
            Action.CREATE_POST
        ]

    def test_only_legacy_members_default_to_editor(self):
        admin, editor, reader = UserFactory.create_batch(3)
        org = OrganizationFactory(readers=[admin, editor, reader])
        db = get_db()
        db.organization.update_one(
            {"_id": org.id},
            {"$set": {"members.0.role": "admin"}, "$unset": {"members.1.grants": ""}},
        )
        migration = migrations.get("2026-12-21-member-grants.py")
        migration.migrate(db)
        migration.migrate(db)
        assert [m.roles for m in org.reload().members] == [["admin"], ["editor"], []]
