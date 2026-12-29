from datetime import UTC, datetime, timedelta

import pytest
from bson import ObjectId
from flask import url_for
from flask_security.utils import set_request_attr
from mongoengine.connection import get_db

from udata.auth.access import Access
from udata.auth.grants import Action, Grant, Scope
from udata.core.api_token.models import ApiToken
from udata.core.contact_point.factories import ContactPointFactory
from udata.core.dataservices.factories import DataserviceFactory
from udata.core.dataset.factories import DatasetFactory
from udata.core.organization.assignment import assignments_for
from udata.core.organization.factories import OrganizationFactory
from udata.core.organization.models import Member, MembershipRequest
from udata.core.post.factories import PostFactory
from udata.core.reuse.factories import ReuseFactory
from udata.core.topic.factories import TopicElementFactory, TopicFactory
from udata.core.user.factories import AdminFactory, UserFactory
from udata.db import migrations
from udata.tests.api import PytestOnlyAPITestCase
from udata.tests.helpers import capture_mails

from .permission_helpers import grantee


def org_with(actor, role, *actions, **kwargs):
    org = OrganizationFactory(**{f"{role}s": [actor]}, **kwargs)
    org.member(actor).grants = [
        Grant(scope=Scope.ORGANIZATION, target=org.id, permission=action) for action in actions
    ]
    org.save()
    return org


def ref(dataset):
    return [{"class": "Dataset", "id": str(dataset.id)}]


class DelegationTest(PytestOnlyAPITestCase):
    @pytest.mark.options(SECURITY_FRESHNESS_GRACE_PERIOD=timedelta(0))
    def test_changing_platform_roles_requires_a_fresh_session(self):
        self.login(AdminFactory())
        admin, regular = AdminFactory(), UserFactory()
        set_request_attr("fs_paa", 0)
        self.assert200(
            self.put(url_for("api.user", user=regular), {"roles": [], "first_name": "Bob"})
        )
        for user, roles in [(regular, ["admin"]), (admin, [])]:
            response = self.put(url_for("api.user", user=user), {"roles": roles})
            self.assert401(response)
            assert response.json["response"]["reauth_required"]
        assert admin.reload().sysadmin
        assert not regular.reload().sysadmin
        data = {
            "first_name": "Jane",
            "last_name": "Doe",
            "email": "new@example.org",
            "roles": ["admin"],
        }
        self.assert401(self.post(url_for("api.users"), data))

    def test_access_does_not_support_principal_set_operations(self):
        access = Access(Scope.PLATFORM, Action.UPDATE_SITE)
        with pytest.raises(TypeError):
            access.union(access)
        with pytest.raises(TypeError):
            access.difference(access)
        with pytest.raises(TypeError):
            access.reverse()
        with pytest.raises(TypeError):
            access | access
        with pytest.raises(TypeError):
            access & access

    def test_only_organization_admins_and_sysadmins_see_permission_changes(self):
        manager = self.login()
        user = UserFactory()
        org = OrganizationFactory(admins=[manager], partial_editors=[user])
        target = DatasetFactory(organization=org)
        url = url_for("api.member_grants", org=org, user=user)
        data = {"scope": f"dataset:{target.id}", "permission": "dataset:update"}
        self.assert201(self.post(url, data))
        self.assert201(self.post(url, {"scope": f"dataset:{target.id}", "role": "editor"}))
        feed = url_for("api.activity", organization=org.id)
        keys = {"organization:member_permissions", "organization:assignments"}
        items = self.get(feed).json["data"]
        assert keys <= {item["key"] for item in items}
        self.logout()
        public = self.get(feed).json["data"]
        assert not keys.intersection(item["key"] for item in public)
        assert all("grants" not in str(item["changes"]) for item in public)
        self.login(AdminFactory())
        self.assert201(self.post(url_for("api.user_grants", user=user), data))
        assert "user:permissions" in {
            item["key"] for item in self.get(url_for("api.activity")).json["data"]
        }
        self.login(manager)
        assert "user:permissions" not in {
            item["key"] for item in self.get(url_for("api.activity")).json["data"]
        }

    def test_transferred_dataset_no_longer_blocks_member_grants(self):
        admin, user = self.login(), UserFactory()
        org = OrganizationFactory(admins=[admin], partial_editors=[user])
        target = DatasetFactory(organization=org)
        url = url_for("api.member_grants", org=org, user=user)
        data = {"scope": f"dataset:{target.id}", "permission": "dataset:update"}
        self.assert201(self.post(url, data))
        target.organization = OrganizationFactory()
        target.save()
        assert self.get(url).json["grants"] == []
        self.assert400(self.post(url, data))

    def test_role_manager_cannot_promote_themselves(self):
        manager = self.login()
        org = org_with(manager, "partial_editor", Action.ROLES)
        self.assert403(self.put(url_for("api.member", org=org, user=manager), {"role": "admin"}))
        assert org.reload().member(manager).role == "partial_editor"

    @pytest.mark.parametrize("remove", [False, True])
    def test_manager_cannot_demote_or_remove_admin(self, remove):
        manager, admin = self.login(), UserFactory()
        org = org_with(manager, "partial_editor", Action.ROLES, Action.MEMBERS, admins=[admin])
        url = url_for("api.member", org=org, user=admin)
        self.assert403(self.delete(url) if remove else self.put(url, {"role": "partial_editor"}))
        assert org.reload().is_admin(admin)

    def test_role_manager_cannot_assign_objects_they_cannot_edit(self):
        manager, target = UserFactory(), UserFactory()
        org = org_with(manager, "partial_editor", Action.ROLES)
        org.members.append(Member(user=target, role="partial_editor"))
        org.save()
        # Before the login: a partial editor is assigned what they create.
        dataset = DatasetFactory(organization=org)
        self.login(manager)
        url = url_for("api.member_assignments", org=org, user=target)
        response = self.put(url, ref(dataset))
        assert (response.status_code, len(org.reload().member(target).grants)) == (403, 0)

    def test_member_manager_cannot_assign(self):
        manager, target = self.login(), UserFactory()
        org = org_with(manager, "editor", Action.MEMBERS, partial_editors=[target])
        dataset = DatasetFactory(organization=org)
        url = url_for("api.member_assignments", org=org, user=target)
        response = self.put(url, ref(dataset))
        assert (response.status_code, len(org.reload().member(target).grants)) == (403, 0)

    def test_invitation_assignments_are_bounded(self):
        manager = UserFactory()
        org = org_with(manager, "partial_editor", Action.MEMBERS)
        dataset = DatasetFactory(organization=org)
        self.login(manager)
        data = {
            "user": str(UserFactory().id),
            "role": "partial_editor",
            "assignments": ref(dataset),
        }
        response = self.post(url_for("api.invite_member", org=org), data)
        assert (response.status_code, len(org.reload().requests)) == (403, 0)

    def test_approval_is_bounded_by_the_managers_rights(self):
        manager, applicant = self.login(), UserFactory()
        pending = MembershipRequest(user=applicant, comment="Join", role="editor")
        org = org_with(manager, "partial_editor", Action.MEMBERS, requests=[pending])
        response = self.post(url_for("api.accept_membership", org=org, id=pending.id))
        assert (response.status_code, org.reload().is_member(applicant)) == (403, False)

    @pytest.mark.parametrize("role", ["partial_editor", "editor", "admin"])
    @pytest.mark.parametrize("scope", ["platform", "organization"])
    def test_external_manager_cannot_accept_themselves(self, role, scope):
        org = OrganizationFactory()
        manager = (
            grantee(Action.MEMBERS)
            if scope == "platform"
            else grantee(Action.MEMBERS, scope=Scope.ORGANIZATION, target=org.id)
        )
        own = MembershipRequest(user=manager, comment="Me", role=role)
        org.requests = [own]
        org.save()
        self.login(manager)
        response = self.post(url_for("api.accept_membership", org=org, id=own.id))
        assert (response.status_code, org.reload().is_member(manager)) == (403, False)

    def test_member_manager_cannot_accept_an_admin(self):
        manager, applicant = self.login(), UserFactory()
        pending = MembershipRequest(user=applicant, comment="Join", role="admin")
        org = org_with(manager, "editor", Action.MEMBERS, requests=[pending])
        response = self.post(url_for("api.accept_membership", org=org, id=pending.id))
        assert (response.status_code, org.reload().is_member(applicant)) == (403, False)

    def test_member_manager_cannot_remove_an_admin(self):
        manager, admin = self.login(), UserFactory()
        org = org_with(manager, "editor", Action.MEMBERS, admins=[admin])
        response = self.delete(url_for("api.member", org=org, user=admin))
        assert (response.status_code, org.reload().is_member(admin)) == (403, True)

    def test_member_manager_does_not_manage_keys(self):
        statuses = []
        for action in (Action.MEMBERS, Action.MANAGE_KEYS):
            user = UserFactory()
            org = org_with(user, "partial_editor", action)
            self.login(user)
            statuses.append(self.get(url_for("api.organization_tokens", org=org)).status_code)
        assert statuses == [403, 200]

    def test_no_key_on_a_deleted_organization(self):
        admin = self.login()
        org = OrganizationFactory(admins=[admin], deleted=datetime.now(UTC))
        grant = {"scope": f"organization:{org.id}", "permission": "dataset:update"}
        response = self.post(url_for("api.organization_tokens", org=org.id), {"grants": [grant]})
        assert (response.status_code, ApiToken.objects.count()) == (410, 0)

    @pytest.mark.options(
        SECURITY_FRESHNESS=timedelta(hours=24), SECURITY_FRESHNESS_GRACE_PERIOD=timedelta(0)
    )
    @pytest.mark.parametrize("kind", ["user", "member"])
    def test_grants_require_a_fresh_session(self, kind):
        user = UserFactory()
        if kind == "user":
            self.login(AdminFactory())
            url = url_for("api.user_grants", user=user)
            data = {"scope": "platform", "permission": "dataset:update"}
        else:
            org = OrganizationFactory(admins=[self.login()], partial_editors=[user])
            url = url_for("api.member_grants", org=org, user=user)
            data = {"scope": f"organization:{org.id}", "permission": "dataset:update"}
        set_request_attr("fs_paa", 0)
        response = self.post(url, data)
        stored = user.reload().grants if kind == "user" else org.reload().member(user).grants
        assert (response.status_code, len(stored)) == (401, 0)

    def test_platform_key_notifies_its_creator(self):
        admin = self.login(AdminFactory())
        data = {"grants": [{"scope": "platform", "permission": "resource:write_checks"}]}
        with capture_mails() as mails:
            self.assert201(self.post(url_for("api.platform_tokens"), data))
        assert [mail.recipients[0] for mail in mails] == [admin.email]

    def test_restore_and_delete_are_separate(self):
        statuses = []
        for actions in ([Action.RESTORE_DATASET], [Action.DELETE_DATASET, Action.UPDATE_DATASET]):
            dataset = DatasetFactory(organization=OrganizationFactory(), deleted=datetime.now(UTC))
            self.login(grantee(*actions, scope=Scope.DATASET, target=dataset.id))
            url = url_for("api.dataset", dataset=dataset)
            status = self.put(url, {"deleted": None}).status_code
            statuses.append((status, dataset.reload().deleted is None))
        assert statuses[0] == (200, True)
        assert not statuses[1][1], statuses

    def test_organization_update_does_not_delete(self):
        org = OrganizationFactory()
        self.login(grantee(Action.UPDATE_ORGANIZATION))
        response = self.put(
            url_for("api.organization", org=org), {"deleted": "2025-01-01T00:00:00"}
        )
        assert (response.status_code, org.reload().deleted) == (403, None)

    def test_topic_visibility_does_not_replace_elements(self):
        topic = TopicFactory(organization=OrganizationFactory())
        TopicElementFactory(topic=topic)
        before = topic.elements.no_cache().count()
        self.login(grantee(Action.TOPIC_VISIBILITY))
        response = self.put(url_for("apiv2.topic", topic=topic), {"elements": []})
        assert (response.status_code, topic.elements.no_cache().count()) == (403, before)

    @pytest.mark.parametrize("kind", ["dataset", "reuse", "dataservice", "topic", "contact_point"])
    @pytest.mark.parametrize("change", ["to_org", "to_me", "clear"])
    @pytest.mark.parametrize("owned", ["org", "user"])
    def test_producer_cannot_change_without_reassign(self, kind, change, owned):
        user = self.login()
        source = OrganizationFactory(editors=[user])
        destination = OrganizationFactory(editors=[user])
        factory, endpoint, method = {
            "dataset": (DatasetFactory, "api.dataset", self.put),
            "reuse": (ReuseFactory, "api.reuse", self.put),
            "dataservice": (DataserviceFactory, "api.dataservice", self.patch),
            "topic": (TopicFactory, "apiv2.topic", self.put),
            "contact_point": (ContactPointFactory, "api.contact_point", self.put),
        }[kind]
        obj = factory(organization=source) if owned == "org" else factory(owner=user)
        obj.reload()
        before = (obj.owner, obj.organization)
        data = {
            "to_org": {"organization": str(destination.id)},
            "to_me": {"owner": str(user.id), "organization": None},
            "clear": {"owner": None, "organization": None},
        }[change]
        response = method(url_for(endpoint, **{kind: obj}), data)
        # A contact point refuses any write on its producer, even the same one.
        unchanged = owned == "user" and (
            (change == "to_me" and kind != "contact_point")
            or (change == "clear" and kind == "dataset")
        )
        assert response.status_code == (200 if unchanged else 400)
        if not unchanged:
            assert ("transfer" in response.get_data(as_text=True)) == (kind != "contact_point")
        obj.reload()
        assert (obj.owner, obj.organization) == before

    def migrate(self, org, user, *subjects):
        get_db().assignment.insert_many(
            [
                {
                    "_id": ObjectId(),
                    "created_at": datetime(2025, 6, 12),
                    "user": user.id,
                    "organization": org.id,
                    "subject": {"_cls": s._class_name, "_ref": s.to_dbref()},
                }
                for s in subjects
            ]
        )
        migrations.get("2026-12-21-member-grants.py").migrate(get_db())
        return org.reload()

    def test_migration_skips_full_editors(self):
        editor, admin = UserFactory(), self.login()
        org = OrganizationFactory(editors=[editor], admins=[admin])
        dataset = DatasetFactory(organization=org)
        self.migrate(org, editor, dataset)
        copied = len(org.member(editor).grants)
        self.assert200(
            self.put(url_for("api.member", org=org, user=editor), {"role": "partial_editor"})
        )
        assert (copied, len(list(assignments_for(org.reload())))) == (0, 0)

    def test_migration_copies_every_type(self):
        user = UserFactory()
        org = OrganizationFactory(partial_editors=[user])
        subjects = [
            PostFactory(organization_page=True, organization=org),
            DataserviceFactory(organization=org),
            DatasetFactory(organization=org),
            ReuseFactory(organization=org),
        ]
        self.migrate(org, user, *subjects)
        assert {a.subject.id for a in assignments_for(org)} == {s.id for s in subjects}
