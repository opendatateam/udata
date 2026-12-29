from datetime import UTC, datetime

from bson import ObjectId
from flask import url_for
from mongoengine.connection import get_db

from udata.auth.grants import Action, Role, Scope
from udata.core.contact_point.factories import ContactPointFactory
from udata.core.dataservices.factories import DataserviceFactory
from udata.core.dataset.factories import DatasetFactory
from udata.core.organization.factories import OrganizationFactory
from udata.core.organization.models import MembershipRequest
from udata.core.post.factories import PostFactory
from udata.core.reuse.factories import ReuseFactory
from udata.core.user.factories import UserFactory
from udata.db import migrations
from udata.tests.api import PytestOnlyAPITestCase


def migrate_twice(org):
    migration = migrations.get("2026-12-21-member-grants.py")
    migration.migrate(get_db())
    migration.migrate(get_db())
    org.reload()


def assign(org, user, subject, **fields):
    return (
        get_db()
        .assignment.insert_one(
            {
                "user": user.id,
                "organization": org.id,
                "subject": {"_cls": subject._class_name, "_ref": subject.to_dbref()},
                **fields,
            }
        )
        .inserted_id
    )


class MemberGrantsMigrationTest(PytestOnlyAPITestCase):
    def test_invitation_assignments_become_grants_once(self):
        invitation = MembershipRequest(kind="invitation", user=UserFactory())
        org = OrganizationFactory(requests=[invitation])
        dataset = DatasetFactory(organization=org)
        db = get_db()
        ref = {"_cls": "Dataset", "_ref": dataset.to_dbref()}
        db.organization.update_one(
            {"_id": org.id},
            {"$set": {"requests.0.assignments": [ref], "requests.0.role": "partial_editor"}},
        )
        migrate_twice(org)
        contributor, create_post, grant = org.requests[0].grants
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
        old_id = ObjectId.from_datetime(datetime(2025, 6, 12, tzinfo=UTC))
        assign(org, user, dataset, _id=old_id)
        before = datetime.now(UTC).replace(microsecond=0)
        migrations.get("2026-12-21-member-grants.py").migrate(get_db())
        stored = org._get_collection().find_one({"_id": org.id})
        [created_at] = [
            g["created_at"] for g in stored["members"][0]["grants"] if g["id"] == old_id
        ]
        assert before <= created_at.replace(tzinfo=UTC) <= datetime.now(UTC)

    def test_only_current_assignments_are_copied_once(self):
        user, other = UserFactory.create_batch(2)
        org = OrganizationFactory(contributors=[user, other])
        # Existing members predate the embedded field, including those without assignments.
        result = org._get_collection().update_one(
            {"_id": org.id},
            {"$unset": {"members.$[].grants": ""}, "$set": {"members.$[].role": "partial_editor"}},
        )
        assert result.modified_count == 1
        created = datetime(2025, 6, 12)
        subjects = {
            Scope.DATASET: DatasetFactory(organization=org),
            Scope.REUSE: ReuseFactory(organization=org),
            Scope.CONTACT: ContactPointFactory(organization=org),
            Scope.POST: PostFactory(organization_page=True, organization=org),
            Scope.DATASERVICE: DataserviceFactory(organization=org),
        }
        expected = {
            assign(org, user, subject, created_at=created): (scope, subject.id)
            for scope, subject in subjects.items()
        }
        assign(org, user, DatasetFactory(org=True), created_at=created)
        assign(org, UserFactory(), subjects[Scope.DATASET], created_at=created)

        migrate_twice(org)
        assert org.member(user).roles == [Role.CONTRIBUTOR]
        assignments = [g for g in org.member(user).grants if g.is_assignment]
        assert len(assignments) == len(expected)
        assert all(a.created_at == created for a in assignments)
        assert {a.id: (a.scope, a.target) for a in assignments} == expected
        assert not any(g.is_assignment for g in org.member(other).grants)
        assert org.member(other).roles == ["contributor"]
        assert [g.permission for g in org.member(other).grants if g.permission] == [
            Action.CREATE_POST
        ]

    def test_revoking_a_migrated_editor_role_leaves_no_assignments(self):
        editor, admin = UserFactory(), self.login()
        org = OrganizationFactory(editors=[editor], admins=[admin])
        dataset = DatasetFactory(organization=org)
        get_db().organization.update_one(
            {"_id": org.id, "members.user": editor.id},
            {"$set": {"members.$.role": "editor"}, "$unset": {"members.$.grants": ""}},
        )
        assign(org, editor, dataset, created_at=datetime(2025, 6, 12))

        migrate_twice(org)
        [grant] = org.member(editor).grants
        assert (grant.scope, grant.target, grant.role) == (Scope.ORGANIZATION, org.id, Role.EDITOR)
        self.assert204(self.delete(url_for("api.member_grant", org=org, user=editor, id=grant.id)))
        assert org.reload().member(editor).grants == []

    def test_only_legacy_members_default_to_editor(self):
        admin, editor, reader = UserFactory.create_batch(3)
        org = OrganizationFactory(readers=[admin, editor, reader])
        db = get_db()
        db.organization.update_one(
            {"_id": org.id},
            {"$set": {"members.0.role": "admin"}, "$unset": {"members.1.grants": ""}},
        )
        migrate_twice(org)
        assert [m.roles for m in org.members] == [["admin"], ["editor"], []]
