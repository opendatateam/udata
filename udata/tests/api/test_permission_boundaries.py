import pytest
from flask import url_for
from mongoengine import ValidationError
from werkzeug.exceptions import Conflict

from udata.auth.access import Access, effective_permissions
from udata.auth.grant_api import check_organization_grants
from udata.auth.grants import CREATE, Action, Grant, Scope
from udata.core.api_token.models import ApiToken
from udata.core.dataset.factories import CommunityResourceFactory, DatasetFactory
from udata.core.discussions.factories import DiscussionFactory
from udata.core.organization.factories import OrganizationFactory
from udata.core.organization.models import Member, MembershipRequest, Organization
from udata.core.post.factories import PostFactory
from udata.core.reuse.factories import ReuseFactory
from udata.core.user.factories import AdminFactory, UserFactory
from udata.tests.api import PytestOnlyAPITestCase

from .permission_helpers import grant, grantee, key_headers, token_key


class PermissionBoundaryTest(PytestOnlyAPITestCase):
    def test_explicit_empty_rights_do_not_inherit_the_callers_permissions(self):
        self.login(grantee(Action.UPDATE_DATASET))
        assert effective_permissions(Scope.PLATFORM) == [Action.UPDATE_DATASET]
        assert effective_permissions(Scope.PLATFORM, set()) == []

    def test_dataset_permission_cannot_authorize_a_reuse(self):
        self.login(grantee(Action.UPDATE_DATASET))
        assert not Access(ReuseFactory(), Action.UPDATE_DATASET).can()

    def test_grant_requires_a_role_or_permission(self):
        with pytest.raises(ValidationError, match="exactly one"):
            Grant(scope=Scope.PLATFORM).validate()

    def test_unknown_permission_is_rejected_on_write(self):
        grant = Grant(scope=Scope.PLATFORM, permission="dataset:unknown")
        with pytest.raises(ValidationError):
            grant.validate()

    def test_delegated_moderator_can_close_site_discussion(self):
        discussion = DiscussionFactory(subject=PostFactory())
        self.login(grantee(Action.CLOSE))
        self.assert200(self.post(url_for("api.discussion", id=discussion.id), {"close": True}))

    def test_demoted_sysadmin_key_loses_platform_rights(self):
        admin = AdminFactory()
        headers = key_headers(admin, Action.UPDATE_DATASET)
        url = url_for("api.dataset", dataset=DatasetFactory().id)
        self.assert200(self.put(url, {"title": "Before"}, headers=headers))
        admin.grants = []
        admin.save()
        self.assert403(self.put(url, {"title": "After"}, headers=headers))

    @pytest.mark.parametrize("members", ["editors", "contributors", "readers"])
    def test_members_do_not_see_permission_changes(self, members):
        admin, member, target = UserFactory(), UserFactory(), UserFactory()
        org = OrganizationFactory(admins=[admin], **{members: [member, target]})
        dataset = DatasetFactory(organization=org)
        self.login(admin)
        self.assert201(
            self.post(
                url_for("api.member_grants", org=org, user=target),
                {"scope": f"dataset:{dataset.id}", "permission": "dataset:update"},
            )
        )
        feed = url_for("api.activity", organization=org.id)
        key = "organization:member_permissions"
        assert key in {item["key"] for item in self.get(feed).json["data"]}
        self.login(member)
        assert key not in {item["key"] for item in self.get(feed).json["data"]}

    @pytest.mark.parametrize("before", [[], [Action.ARCHIVE_DATASET]])
    def test_assignment_preserves_concurrent_grants(self, before, mocker):
        admin, bob = self.login(), UserFactory()
        org = OrganizationFactory(admins=[admin], readers=[bob])

        org.member(bob).grants = [grant(action, org) for action in before]
        org.save()
        dataset = DatasetFactory(organization=org)

        def other_admin_grants(*args, **kwargs):
            Organization.objects(id=org.id, members__user=bob).update_one(
                set__members__S__grants=[grant(Action.DELETE_DATASET, org)]
            )
            return check_organization_grants(*args, **kwargs)

        mocker.patch("udata.auth.permissions_api.check_organization_grants", other_admin_grants)
        data = {"scope": f"dataset:{dataset.id}", "role": "editor"}
        self.assert201(self.post(url_for("api.member_grants", org=org, user=bob), data))
        individual, assignment = org.reload().member(bob).grants
        assert individual.permission == Action.DELETE_DATASET
        assert assignment.is_assignment and assignment.target == dataset.id

    @pytest.mark.parametrize(
        "concurrent_change,expected_memberships", [("refused", 0), ("joined", 1), ("accepted", 1)]
    )
    def test_accepting_a_stale_request_conflicts(self, concurrent_change, expected_memberships):
        admin, applicant = UserFactory(), UserFactory()
        org = OrganizationFactory(
            admins=[admin], requests=[MembershipRequest(user=applicant, comment="Join")]
        )
        stale = Organization.objects.get(id=org.id)
        if concurrent_change == "refused":
            org.requests[0].status = "refused"
            org.save()
        elif concurrent_change == "joined":
            org.members.append(Member(user=applicant))
            org.save()
        else:
            org.accept_membership_request(org.requests[0], handled_by=admin)

        with pytest.raises(Conflict):
            stale.accept_membership_request(stale.requests[0], handled_by=admin)
        assert [m.user for m in org.reload().members].count(applicant) == expected_memberships

    def test_external_manager_with_every_delegated_action_can_invite(self):
        org = OrganizationFactory()
        self.login(grantee(Action.MEMBERS, *CREATE, target=org))
        response = self.post(
            url_for("api.invite_member", org=org),
            {
                "user": str(UserFactory().id),
                "grants": [{"scope": f"organization:{org.id}", "role": "contributor"}],
            },
        )
        assert (response.status_code, len(org.reload().requests)) == (201, 1)

    def test_organization_key_targets_one_community_resource_until_transfer(self):
        org = OrganizationFactory(admins=[self.login()])
        resource = CommunityResourceFactory(organization=org)
        other = CommunityResourceFactory(organization=org, dataset=resource.dataset)
        grant = {
            "scope": f"community_resource:{resource.id}",
            "permission": "community_resource:update",
        }
        response = self.post(
            url_for("api.api_tokens"), {"owner": f"organization:{org.id}", "grants": [grant]}
        )
        self.assert201(response)
        self.logout()
        headers = {"X-API-KEY": response.json["token"]}
        url = url_for("api.community_resource", community=resource)
        other_url = url_for("api.community_resource", community=other)
        self.assert200(self.put(url, {"title": "Updated"}, headers=headers))
        assert resource.reload().title == "Updated"
        self.assert403(self.put(other_url, {"title": "Forbidden"}, headers=headers))

        resource.organization = OrganizationFactory()
        resource.save()
        assert ApiToken.objects.get(id=response.json["id"]).grants == []
        self.assert403(self.put(url, {"title": "Transferred"}, headers=headers))

    def test_transfer_from_organization_without_members(self):
        org = OrganizationFactory()
        dataset = DatasetFactory(organization=org)
        key, _ = token_key(org, Action.UPDATE_DATASET, target=dataset)
        org.update(unset__members=1)
        dataset.organization = OrganizationFactory()
        dataset.save()
        assert key.reload().grants == []

    def test_manager_can_add_rights_but_not_remove_those_they_lack(self):
        manager = grantee(Action.ROLES, Action.MEMBERS)
        target = UserFactory()
        org = OrganizationFactory(contributors=[manager], readers=[target])
        dataset = DatasetFactory(organization=org)
        member = org.member(target)
        member.grants.append(Grant.editor(dataset))
        member.grants.append(grant(Action.DELETE_DATASET, dataset))
        org.save()
        self.login(manager)
        url = url_for("api.member_grants", org=org, user=target)
        grants = self.get(url).json["grants"]
        assert len(grants) == 2
        for item in grants:
            self.assert403(self.delete(f"{url}{item['id']}/"))
        data = {"scope": f"organization:{org.id}", "permission": "dataset:create"}
        self.assert201(self.post(url, data))
        assert len(org.reload().member(target).grants) == 3
        self.assert403(self.delete(url_for("api.member", org=org, user=target)))
