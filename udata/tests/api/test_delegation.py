from datetime import UTC, datetime, timedelta

import pytest
from flask import url_for
from flask_security.utils import set_request_attr

from udata.auth.grants import Action, Grant, Role, Scope
from udata.core.contact_point.factories import ContactPointFactory
from udata.core.dataservices.factories import DataserviceFactory
from udata.core.dataset.factories import DatasetFactory
from udata.core.organization.factories import OrganizationFactory
from udata.core.organization.models import MembershipRequest
from udata.core.reuse.factories import ReuseFactory
from udata.core.topic.factories import TopicElementFactory, TopicFactory
from udata.core.user.factories import AdminFactory, UserFactory
from udata.tests.api import PytestOnlyAPITestCase

from .permission_helpers import grant, grantee


def org_with(actor, role, *actions, **kwargs):
    org = OrganizationFactory.build(**{f"{role}s": [actor]}, **kwargs)
    org.member(actor).grants.extend(grant(action, org) for action in actions)
    return org.save()


def organization_dataset_with_reader(admin):
    reader = UserFactory()
    org = OrganizationFactory(admins=[admin], readers=[reader])
    return DatasetFactory(organization=org), reader


class DelegationTest(PytestOnlyAPITestCase):
    @pytest.mark.options(SECURITY_FRESHNESS_GRACE_PERIOD=timedelta(0))
    def test_changing_platform_roles_requires_a_fresh_session(self):
        self.login(AdminFactory())
        admin, regular = AdminFactory(), UserFactory()
        set_request_attr("fs_paa", 0)
        data = {"scope": "platform", "role": "sysadmin"}
        self.assert401(self.post(url_for("api.user_grants", user=regular), data))
        self.assert401(self.delete(url_for("api.user_grant", user=admin, id=admin.grants[0].id)))
        assert admin.reload().sysadmin
        assert not regular.reload().sysadmin

    def test_member_permission_changes_are_visible_to_org_admins_and_platform_auditors(self):
        target, user = organization_dataset_with_reader(self.login())
        org = target.organization
        url = url_for("api.member_grants", org=org, user=user)
        data = {"scope": f"dataset:{target.id}", "permission": "dataset:update"}
        self.assert201(self.post(url, data))
        self.assert201(self.post(url, {"scope": f"dataset:{target.id}", "role": "editor"}))
        feed = url_for("api.activity", organization=org.id)
        key = "organization:member_permissions"
        items = self.get(feed).json["data"]
        assert [item["key"] for item in items].count(key) == 2
        self.logout()
        public = self.get(feed).json["data"]
        assert key not in {item["key"] for item in public}
        assert all("grants" not in str(item["changes"]) for item in public)
        self.login(grantee(Action.READ_AUDIT))
        assert key in {item["key"] for item in self.get(feed).json["data"]}

    def test_personal_permission_changes_are_visible_only_to_platform_auditors(self):
        manager = UserFactory()
        target, user = organization_dataset_with_reader(manager)
        self.login(AdminFactory())
        data = {"scope": f"dataset:{target.id}", "permission": "dataset:update"}
        self.assert201(self.post(url_for("api.user_grants", user=user), data))
        feed = url_for("api.activity")
        self.login(grantee(Action.READ_AUDIT))
        assert "user:permissions" in {item["key"] for item in self.get(feed).json["data"]}
        self.login(manager)
        assert "user:permissions" not in {item["key"] for item in self.get(feed).json["data"]}

    def test_transferred_dataset_cannot_be_granted_by_previous_organization(self):
        target, user = organization_dataset_with_reader(self.login())
        url = url_for("api.member_grants", org=target.organization, user=user)
        data = {"scope": f"dataset:{target.id}", "permission": "dataset:update"}
        self.assert201(self.post(url, data))
        target.organization = OrganizationFactory()
        target.save()
        [kept] = self.get(url).json["grants"]
        assert kept["permission"] == "dataset:update"
        self.assert400(self.post(url, {**data, "permission": "dataset:delete"}))

    def test_role_manager_cannot_promote_themselves(self):
        manager = self.login()
        org = org_with(manager, "contributor", Action.ROLES)
        url = url_for("api.member_grants", org=org, user=manager)
        self.assert403(self.post(url, {"role": "admin", "scope": f"organization:{org.id}"}))
        assert not org.reload().is_admin(manager)

    @pytest.mark.parametrize(
        "role, actions",
        [("contributor", [Action.ROLES, Action.MEMBERS]), ("editor", [Action.MEMBERS])],
    )
    @pytest.mark.parametrize("remove", [False, True], ids=["demote", "remove"])
    def test_manager_cannot_demote_or_remove_admin(self, role, actions, remove):
        manager, admin = self.login(), UserFactory()
        org = org_with(manager, role, *actions, admins=[admin])
        [admin_role] = org.member(admin).grants
        url = (
            url_for("api.member", org=org, user=admin)
            if remove
            else url_for("api.member_grant", org=org, user=admin, id=admin_role.id)
        )
        self.assert403(self.delete(url))
        assert org.reload().is_admin(admin)

    @pytest.mark.parametrize(
        "role, action",
        [("contributor", Action.ROLES), ("editor", Action.MEMBERS)],
        ids=["cannot-edit-dataset", "cannot-grant-roles"],
    )
    def test_assignment_requires_both_edit_and_role_management(self, role, action):
        manager, target = UserFactory(), UserFactory()
        org = org_with(manager, role, action, readers=[target])
        # A contributor is automatically assigned what they create.
        dataset = DatasetFactory(organization=org)
        self.login(manager)
        url = url_for("api.member_grants", org=org, user=target)
        response = self.post(url, {"scope": f"dataset:{dataset.id}", "role": "editor"})
        self.assert403(response)
        assert org.reload().member(target).grants == []

    def test_invitation_assignments_are_bounded(self):
        manager = UserFactory()
        org = org_with(manager, "contributor", Action.MEMBERS)
        dataset = DatasetFactory(organization=org)
        self.login(manager)
        data = {
            "user": str(UserFactory().id),
            "grants": [{"scope": f"dataset:{dataset.id}", "role": "editor"}],
        }
        response = self.post(url_for("api.invite_member", org=org), data)
        self.assert403(response)
        assert org.reload().requests == []

    def test_approval_is_bounded_by_the_managers_rights(self):
        manager, applicant = self.login(), UserFactory()
        pending = MembershipRequest(user=applicant, comment="Join")
        org = org_with(manager, "contributor", Action.MEMBERS, requests=[pending])
        data = {"grants": [{"scope": f"organization:{org.id}", "role": "editor"}]}
        response = self.post(url_for("api.accept_membership", org=org, id=pending.id), data)
        self.assert403(response)
        assert not org.reload().is_member(applicant)

    @pytest.mark.parametrize("role", ["contributor", "editor", "admin"])
    @pytest.mark.parametrize("scope", [Scope.PLATFORM, Scope.ORGANIZATION])
    def test_external_manager_cannot_grant_themselves_missing_rights_on_approval(self, role, scope):
        org = OrganizationFactory()
        manager = grantee(Action.MEMBERS, target=org if scope == Scope.ORGANIZATION else None)
        own = MembershipRequest(user=manager, comment="Me")
        org.requests = [own]
        org.save()
        self.login(manager)
        grants = [{"scope": f"organization:{org.id}", "role": role}]
        response = self.post(
            url_for("api.accept_membership", org=org, id=own.id), {"grants": grants}
        )
        self.assert403(response)
        assert not org.reload().is_member(manager)

    def test_member_manager_cannot_accept_an_admin(self):
        manager, applicant = self.login(), UserFactory()
        org = org_with(manager, "editor", Action.MEMBERS)
        pending = MembershipRequest(
            user=applicant, comment="Join", grants=[Grant.organization_role(org.id, Role.ADMIN)]
        )
        org.requests = [pending]
        org.save()
        response = self.post(url_for("api.accept_membership", org=org, id=pending.id))
        self.assert403(response)
        assert not org.reload().is_member(applicant)

    @pytest.mark.parametrize("action, status", [(Action.MEMBERS, 403), (Action.MANAGE_KEYS, 200)])
    def test_listing_keys_requires_key_management(self, action, status):
        org = org_with(self.login(), "contributor", action)
        url = url_for("api.api_tokens", organization=str(org.id))
        self.assertStatus(self.get(url), status)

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
            org = OrganizationFactory(admins=[self.login()], readers=[user])
            url = url_for("api.member_grants", org=org, user=user)
            data = {"scope": f"organization:{org.id}", "permission": "dataset:update"}
        set_request_attr("fs_paa", 0)
        self.assert401(self.post(url, data))
        stored = user.reload().grants if kind == "user" else org.reload().member(user).grants
        assert stored == []


class ContentPermissionsTest(PytestOnlyAPITestCase):
    @pytest.mark.parametrize(
        "actions, status",
        [([Action.RESTORE_DATASET], 200), ([Action.DELETE_DATASET, Action.UPDATE_DATASET], 403)],
        ids=["restore", "delete-and-update"],
    )
    def test_restore_and_delete_are_separate(self, actions, status):
        dataset = DatasetFactory(org=True, deleted=datetime.now(UTC))
        self.login(grantee(*actions, target=dataset))
        response = self.put(url_for("api.dataset", dataset=dataset), {"deleted": None})
        self.assertStatus(response, status)
        assert (dataset.reload().deleted is None) == (status == 200)

    def test_organization_update_does_not_delete(self):
        org = OrganizationFactory()
        self.login(grantee(Action.UPDATE_ORGANIZATION))
        response = self.put(
            url_for("api.organization", org=org), {"deleted": "2025-01-01T00:00:00"}
        )
        self.assert403(response)
        assert org.reload().deleted is None

    def test_topic_visibility_does_not_replace_elements(self):
        topic = TopicFactory(organization=OrganizationFactory())
        element = TopicElementFactory(topic=topic)
        self.login(grantee(Action.TOPIC_VISIBILITY))
        response = self.put(url_for("apiv2.topic", topic=topic), {"elements": []})
        self.assert403(response)
        assert list(topic.elements.no_cache()) == [element]

    @pytest.mark.parametrize(
        "endpoint, factory, accepted_for_owner",
        [
            ("api.dataset", DatasetFactory, {"to_me", "clear"}),
            ("api.reuse", ReuseFactory, {"to_me"}),
            ("api.dataservice", DataserviceFactory, {"to_me"}),
            ("apiv2.topic", TopicFactory, {"to_me"}),
            ("api.contact_point", ContactPointFactory, set()),
        ],
    )
    @pytest.mark.parametrize("change", ["to_org", "to_me", "clear"])
    @pytest.mark.parametrize("owned", ["org", "user"])
    def test_producer_cannot_change_without_reassign(
        self, endpoint, factory, accepted_for_owner, change, owned
    ):
        user = self.login()
        kind = endpoint.rsplit(".", 1)[-1]
        method = self.patch if kind == "dataservice" else self.put
        if owned == "org":
            obj = factory(organization=OrganizationFactory(editors=[user]))
        else:
            obj = factory(owner=user)
        obj.reload()
        before = (obj.owner, obj.organization)
        if change == "to_org":
            data = {"organization": str(OrganizationFactory(editors=[user]).id)}
        else:
            data = {"owner": str(user.id) if change == "to_me" else None, "organization": None}
        response = method(url_for(endpoint, **{kind: obj}), data)
        if owned == "user" and change in accepted_for_owner:
            self.assert200(response)
        else:
            self.assert400(response)
            assert ("transfer" in response.get_data(as_text=True)) == (kind != "contact_point")
        obj.reload()
        assert (obj.owner, obj.organization) == before
