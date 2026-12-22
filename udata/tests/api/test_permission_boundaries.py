from io import BytesIO

import pytest
from flask import url_for
from mongoengine import ValidationError
from mongoengine.signals import pre_save
from werkzeug.exceptions import Conflict

from udata.auth.access import Access
from udata.auth.grants import CREATE, Action, Grant, Scope
from udata.core.api_token.models import ApiToken
from udata.core.dataservices.factories import DataserviceFactory
from udata.core.dataset.factories import DatasetFactory, ResourceFactory
from udata.core.discussions.factories import DiscussionFactory
from udata.core.organization.factories import OrganizationFactory
from udata.core.organization.models import Member, MembershipRequest, Organization
from udata.core.post.factories import PostFactory
from udata.core.reuse.factories import ReuseFactory
from udata.core.topic.factories import TopicFactory
from udata.core.user.factories import AdminFactory, UserFactory
from udata.models import Dataset
from udata.tests.api import PytestOnlyAPITestCase

from .permission_helpers import grantee, org_key

REMOTE = {
    "title": "r",
    "url": "https://example.org/a.csv",
    "filetype": "remote",
    "type": "main",
    "format": "csv",
}


class PermissionBoundaryTest(PytestOnlyAPITestCase):
    def test_dataset_permission_cannot_authorize_a_reuse(self):
        self.login(grantee(Action.UPDATE_DATASET))
        assert not Access(ReuseFactory(), Action.UPDATE_DATASET).can()

    def test_grant_requires_a_role_or_permission(self):
        with pytest.raises(ValidationError, match="exactly one"):
            Grant(scope=Scope.PLATFORM).validate()

    def test_unknown_permission_is_detected_and_rejected_on_write(self):
        grant = Grant(scope=Scope.PLATFORM, permission="dataset:retired")
        assert grant.has_retired_values
        with pytest.raises(ValidationError):
            grant.validate()

    def test_delegated_moderator_can_close_site_discussion(self):
        discussion = DiscussionFactory(subject=PostFactory())
        self.login(grantee(Action.CLOSE))
        self.assert200(self.post(url_for("api.discussion", id=discussion.id), {"close": True}))

    def test_demoted_sysadmin_key_loses_platform_rights(self):
        admin = AdminFactory()
        grant = Grant(scope=Scope.PLATFORM, permission=Action.UPDATE_DATASET)
        _, secret = ApiToken.generate(admin, grants=[grant])
        url = url_for("api.dataset", dataset=DatasetFactory().id)
        headers = {"X-API-KEY": secret}
        self.assert200(self.put(url, {"title": "Before"}, headers=headers))
        admin.roles = []
        admin.save()
        self.assert403(self.put(url, {"title": "After"}, headers=headers))

    @pytest.mark.parametrize("role", ["editor", "partial_editor"])
    def test_members_do_not_see_permission_changes(self, role):
        admin, member, target = UserFactory(), UserFactory(), UserFactory()
        org = OrganizationFactory(
            admins=[admin],
            members=[
                Member(user=admin, role="admin"),
                Member(user=member, role=role),
                Member(user=target, role="partial_editor"),
            ],
        )
        dataset = DatasetFactory(organization=org)
        self.login(admin)
        self.assert200(
            self.put(
                url_for("api.member_grants", org=org, user=target),
                {"grants": [{"scope": f"dataset:{dataset.id}", "permission": "dataset:update"}]},
            )
        )
        feed = url_for("api.activity", organization=org.id)
        key = "organization:member_permissions"
        assert key in {item["key"] for item in self.get(feed).json["data"]}
        self.login(member)
        assert key not in {item["key"] for item in self.get(feed).json["data"]}

    @pytest.mark.usefixtures("instance_path")
    @pytest.mark.parametrize(
        "operation,neighbour,action,status",
        [
            ("create", Action.UPDATE_RESOURCE, Action.CREATE_RESOURCE, 201),
            ("upload", Action.UPDATE_RESOURCE, Action.CREATE_RESOURCE, 201),
            ("delete", Action.UPDATE_RESOURCE, Action.DELETE_RESOURCE, 204),
        ],
    )
    def test_resource_actions_are_separate(self, operation, neighbour, action, status):
        dataset = DatasetFactory(organization=OrganizationFactory(), resources=[ResourceFactory()])
        statuses = []
        for granted in (neighbour, action):
            self.login(grantee(granted))
            if operation == "create":
                response = self.post(url_for("api.resources", dataset=dataset), REMOTE)
            elif operation == "upload":
                response = self.post(
                    url_for("api.upload_new_dataset_resource", dataset=dataset),
                    {"file": (BytesIO(b"aaa"), f"{granted.name.lower()}.csv")},
                    json=False,
                )
            else:
                rid = dataset.resources[0].id
                response = self.delete(url_for("api.resource", dataset=dataset, rid=rid))
            statuses.append(response.status_code)
        assert statuses == [403, status]

    @pytest.mark.parametrize(
        "factory,endpoint,name,kind,neighbour,action",
        [
            (
                DatasetFactory,
                "api.dataset_badge",
                "dataset",
                "test-1",
                Action.UPDATE_DATASET,
                Action.DATASET_BADGES,
            ),
            (
                ReuseFactory,
                "api.reuse_badge",
                "reuse",
                "test-1",
                Action.UPDATE_REUSE,
                Action.REUSE_BADGES,
            ),
            (
                OrganizationFactory,
                "api.organization_badge",
                "org",
                "certified",
                Action.UPDATE_ORGANIZATION,
                Action.ORGANIZATION_BADGES,
            ),
        ],
    )
    def test_badge_removal_is_not_update(
        self, mocker, factory, endpoint, name, kind, neighbour, action
    ):
        mocker.patch.dict("udata.core.dataset.models.BADGES", {"test-1": "Test"})
        mocker.patch.dict("udata.core.reuse.models.BADGES", {"test-1": "Test"})
        obj = factory()
        obj.add_badge(kind)
        statuses = []
        for granted in (neighbour, action):
            self.login(grantee(granted))
            url = url_for(endpoint, badge_kind=kind, **{name: obj})
            statuses.append(self.delete(url).status_code)
        assert statuses == [403, 204]

    @pytest.mark.parametrize(
        "factory,endpoint,name,neighbour,action",
        [
            (
                DatasetFactory,
                "api.dataset_featured",
                "dataset",
                Action.UPDATE_DATASET,
                Action.FEATURE_DATASET,
            ),
            (
                ReuseFactory,
                "api.reuse_featured",
                "reuse",
                Action.UPDATE_REUSE,
                Action.FEATURE_REUSE,
            ),
            (
                DataserviceFactory,
                "api.dataservice_featured",
                "dataservice",
                Action.UPDATE_DATASERVICE,
                Action.FEATURE_DATASERVICE,
            ),
            (
                TopicFactory,
                "apiv2.topic_featured",
                "topic",
                Action.UPDATE_TOPIC,
                Action.FEATURE_TOPIC,
            ),
        ],
    )
    def test_unfeature_is_not_update(self, factory, endpoint, name, neighbour, action):
        obj = factory(featured=True, organization=OrganizationFactory())
        statuses = []
        for granted in (neighbour, action):
            self.login(grantee(granted))
            statuses.append(self.delete(url_for(endpoint, **{name: obj})).status_code)
        assert statuses == [403, 200]

    def test_partial_editor_create_key_cannot_create_resources(self):
        user = UserFactory()
        org = OrganizationFactory(partial_editors=[user])
        grant = Grant(scope=Scope.ORGANIZATION, target=org.id, permission=Action.CREATE_DATASET)
        _, secret = ApiToken.generate(user, grants=[grant])
        headers = {"X-API-KEY": secret}
        data = DatasetFactory.as_dict()
        data["organization"] = str(org.id)
        data["resources"] = []
        self.assert201(self.post(url_for("api.datasets"), data, headers=headers))
        data["resources"] = [REMOTE]
        response = self.post(url_for("api.datasets"), data, headers=headers)
        assert (response.status_code, Dataset.objects.count()) == (403, 1)

    @pytest.mark.parametrize("before", [[], [Action.ARCHIVE_DATASET]])
    @pytest.mark.parametrize("endpoint", ["api.member_grants", "api.member_assignments"])
    def test_concurrent_grant_changes_conflict(self, before, endpoint):
        admin, bob = self.login(), UserFactory()
        org = OrganizationFactory(admins=[admin], partial_editors=[bob])

        def grants(*actions):
            return [
                Grant(scope=Scope.ORGANIZATION, target=org.id, permission=action)
                for action in actions
            ]

        org.member(bob).grants = grants(*before)
        org.save()
        dataset = DatasetFactory(organization=org)

        def other_admin_grants(sender, document, **kwargs):
            Organization.objects(id=org.id, members__user=bob).update_one(
                set__members__S__grants=grants(Action.DELETE_DATASET)
            )

        data = (
            {"grants": [{"scope": f"organization:{org.id}", "permission": "dataset:update"}]}
            if endpoint == "api.member_grants"
            else [{"class": "Dataset", "id": str(dataset.id)}]
        )
        with pre_save.connected_to(other_admin_grants, sender=Organization):
            response = self.put(url_for(endpoint, org=org, user=bob), data)
        stored = [g.permission for g in org.reload().member(bob).grants]
        assert (response.status_code, stored) == (409, [Action.DELETE_DATASET])

    def test_accepting_a_request_refused_meanwhile_conflicts(self):
        admin, applicant = UserFactory(), UserFactory()
        org = OrganizationFactory(
            admins=[admin], requests=[MembershipRequest(user=applicant, comment="Join")]
        )
        stale = Organization.objects.get(id=org.id)
        org.requests[0].status = "refused"
        org.save()
        with pytest.raises(Conflict):
            stale.accept_membership_request(stale.requests[0], handled_by=admin)
        assert not org.reload().is_member(applicant)

    def test_accepting_a_user_who_joined_meanwhile_conflicts(self):
        admin, applicant = UserFactory(), UserFactory()
        org = OrganizationFactory(
            admins=[admin], requests=[MembershipRequest(user=applicant, comment="Join")]
        )
        stale = Organization.objects.get(id=org.id)
        org.members.append(Member(user=applicant, role="editor"))
        org.save()
        with pytest.raises(Conflict):
            stale.accept_membership_request(stale.requests[0], handled_by=admin)
        assert [m.user for m in org.reload().members].count(applicant) == 1

    def test_accepting_the_same_request_twice_conflicts(self):
        admin, applicant = UserFactory(), UserFactory()
        org = OrganizationFactory(
            admins=[admin], requests=[MembershipRequest(user=applicant, comment="Join")]
        )
        stale = Organization.objects.get(id=org.id)
        org.accept_membership_request(org.requests[0], handled_by=admin)
        with pytest.raises(Conflict):
            stale.accept_membership_request(stale.requests[0], handled_by=admin)
        assert [m.user for m in org.reload().members].count(applicant) == 1

    def test_external_manager_with_every_delegated_action_cannot_invite(self):
        org = OrganizationFactory()
        self.login(grantee(Action.MEMBERS, *CREATE, scope=Scope.ORGANIZATION, target=org.id))
        response = self.post(
            url_for("api.invite_member", org=org),
            {"user": str(UserFactory().id), "role": "partial_editor"},
        )
        assert (response.status_code, len(org.reload().requests)) == (403, 0)

    def test_key_rejects_misspelled_grants(self):
        self.login()
        self.assert400(self.post(url_for("api.my_api_tokens"), {"permissions": []}))
        assert not ApiToken.objects.count()

    def test_organization_key_creates_page_for_its_organization(self):
        org = OrganizationFactory()
        _, headers = org_key(org, Action.CREATE_POST)
        data = {
            "name": "Page",
            "headline": "News",
            "kind": "page",
            "body_type": "blocs",
            "blocs": [],
        }
        response = self.post(url_for("api.posts"), data, headers=headers)
        self.assert201(response)
        assert response.json["organization"]["id"] == str(org.id)

    def test_transfer_from_organization_without_members(self):
        org = OrganizationFactory()
        dataset = DatasetFactory(organization=org)
        key, _ = org_key(org, Action.UPDATE_DATASET, scope=Scope.DATASET, target=dataset.id)
        org.update(unset__members=1)
        dataset.organization = OrganizationFactory()
        dataset.save()
        assert key.reload().grants == []

    def test_manager_can_preserve_but_not_remove_rights_they_lack(self):
        manager = grantee(Action.ROLES, Action.MEMBERS)
        target = UserFactory()
        org = OrganizationFactory(partial_editors=[manager, target])
        dataset = DatasetFactory(organization=org)
        member = org.member(target)
        member.set_assignments([dataset])
        member.grants.append(
            Grant(scope=Scope.DATASET, target=dataset.id, permission=Action.DELETE_DATASET)
        )
        org.save()
        self.login(manager)
        url = url_for("api.member_grants", org=org, user=target)
        self.assert403(self.put(url, {"grants": []}))
        self.assert403(self.put(url_for("api.member_assignments", org=org, user=target), []))
        data = self.get(url).json
        data["grants"].append({"scope": f"organization:{org.id}", "permission": "dataset:create"})
        self.assert200(self.put(url, data))
        assert len(org.reload().member(target).grants) == 3
        self.assert403(self.delete(url_for("api.member", org=org, user=target)))
