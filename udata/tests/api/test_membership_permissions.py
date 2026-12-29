from datetime import UTC, datetime, timedelta

import pytest
from flask import url_for
from flask_security.utils import set_request_attr
from mongoengine import ValidationError

from udata.auth.grant_api import check_organization_grants, check_platform_grants
from udata.auth.grants import Action, Grant, Role, Scope
from udata.core.dataset.factories import DatasetFactory
from udata.core.organization.factories import OrganizationFactory
from udata.core.organization.models import Member, MembershipRequest, Organization
from udata.core.post.factories import PostFactory
from udata.core.reuse.factories import ReuseFactory
from udata.core.user.activities import MemberPermissionsChanged
from udata.core.user.factories import AdminFactory, UserFactory
from udata.core.user.models import User
from udata.tests.api import PytestOnlyAPITestCase

from .permission_helpers import grantee


class OrganizationTest(PytestOnlyAPITestCase):
    def test_manager_can_see_the_email_they_invited(self):
        manager = self.login()
        org = OrganizationFactory(readers=[manager])
        org.member(manager).grants = [
            Grant(scope=Scope.ORGANIZATION, target=org.id, permission=Action.MEMBERS)
        ]
        org.save()
        response = self.post(
            url_for("api.invite_member", org=org), {"email": "invitee@example.org"}
        )
        self.assert201(response)
        assert response.json["email"] == "invitee@example.org"
        assert org.reload().requests[0].grants == []

    def test_member_manager_can_only_invite_within_their_rights(self):
        manager = self.login()
        org = OrganizationFactory(contributors=[manager])
        org.member(manager).grants.append(
            Grant(scope=Scope.ORGANIZATION, target=org.id, permission=Action.MEMBERS)
        )
        org.save()
        url = url_for("api.invite_member", org=org)
        grant = {"scope": f"organization:{org.id}", "role": "editor"}
        invite = {"user": str(UserFactory().id), "grants": [grant]}
        self.assert403(self.post(url, invite))
        grant["role"] = "contributor"
        self.assert201(self.post(url, invite))
        [request] = org.reload().requests
        [held] = request.grants
        assert (held.role, held.target) == (Role.CONTRIBUTOR, org.id)

    def test_deleting_a_user_preserves_other_members_new_assignments(self):
        departing, partial = UserFactory(), UserFactory()
        org = OrganizationFactory(editors=[departing], contributors=[partial])
        dataset = DatasetFactory(organization=org)
        # Cache the departing user's memberships before the concurrent assignment.
        assert list(departing.organizations) == [org]
        org.member(partial).grants.append(Grant.editor(dataset))
        org.save()
        departing.mark_as_deleted(notify=False)
        assert org.reload().member(departing) is None
        assert [g.target for g in org.member(partial).grants if g.is_assignment] == [dataset.id]

    def test_member_manager_cannot_read_invitation_email(self):
        self.login(UserFactory(grants=[Grant(scope=Scope.PLATFORM, permission=Action.MEMBERS)]))
        invitation = MembershipRequest(email="invited@example.org", kind="invitation")
        org = OrganizationFactory(requests=[invitation])
        response = self.get(url_for("api.request_membership", org=org))
        self.assert200(response)
        assert response.json[0]["email"] is None

    @pytest.mark.parametrize("revoke", [True, False])
    def test_accept_preserves_concurrent_assignment(self, revoke):
        admin, partial, applicant = UserFactory(), UserFactory(), UserFactory()
        org = OrganizationFactory(
            admins=[admin],
            contributors=[partial],
            requests=[MembershipRequest(user=applicant, comment="Join")],
        )
        dataset = DatasetFactory(organization=org)
        initial = list(org.member(partial).grants)
        assignment = Grant.editor(dataset)
        if revoke:
            org.member(partial).grants.append(assignment)
            org.save()
        stale = Organization.objects.get(id=org.id)
        org.member(partial).grants = initial if revoke else [*initial, assignment]
        org.save()
        stale.accept_membership_request(stale.requests[0], handled_by=admin)
        assert org.reload().is_member(applicant)
        assert any(g.is_assignment for g in org.member(partial).grants) != revoke

    def test_manager_cannot_delegate_missing_rights(self):
        org = OrganizationFactory()
        manager = self.login(
            UserFactory(
                grants=[
                    Grant(scope=Scope.ORGANIZATION, target=org.id, permission=action)
                    for action in (Action.MEMBERS, Action.ROLES, Action.MANAGE_KEYS)
                ]
            )
        )
        user = UserFactory()
        org.members = [Member(user=user)]
        org.save()
        scope = f"organization:{org.id}"
        self.assert403(
            self.post(
                url_for("api.invite_member", org=org),
                {"email": "new@example.org", "grants": [{"scope": scope, "role": "editor"}]},
            )
        )
        url = url_for("api.member_grants", org=org, user=user)
        self.assert403(self.post(url, {"scope": scope, "role": "admin"}))
        grant = {"scope": scope, "permission": "dataset:delete"}
        self.assert403(self.post(url, grant))
        self.assert403(self.post(url_for("api.organization_tokens", org=org), {"grants": [grant]}))
        assert not org.reload().is_member(manager)

    def test_moderator_cannot_invite_themselves_by_id(self):
        user = self.login(UserFactory(grants=[Grant(scope=Scope.PLATFORM, role=Role.MODERATOR)]))
        org = OrganizationFactory()
        response = self.post(url_for("api.invite_member", org=org), {"user": str(user.id)})
        assert (response.status_code, len(org.reload().requests)) == (403, 0)

    def test_grant_targets_the_right_member_after_a_concurrent_removal(self, mocker):
        admin = self.login()
        alice, bob, chloe = UserFactory(), UserFactory(), UserFactory()
        org = OrganizationFactory(admins=[admin], editors=[alice, bob, chloe])

        def remove_alice(*args, **kwargs):
            Organization.objects(id=org.id).update_one(pull__members__user=alice)
            return check_organization_grants(*args, **kwargs)

        mocker.patch("udata.auth.permissions_api.check_organization_grants", remove_alice)
        url = url_for("api.member_grants", org=org, user=bob)
        self.assert201(self.post(url, {"scope": f"organization:{org.id}", "role": "admin"}))
        org.reload()
        assert not org.is_member(alice)
        assert org.is_admin(bob)
        assert not org.is_admin(chloe)

    def test_concurrent_assignment_preserves_the_original_grant(self, mocker):
        admin, bob = self.login(), UserFactory()
        org = OrganizationFactory(admins=[admin], contributors=[bob])
        dataset = DatasetFactory(organization=org)
        assignment = Grant.editor(dataset)

        def assign_during_request(*args, **kwargs):
            org.add_member_grant(bob, assignment, automatic=True)
            return check_organization_grants(*args, **kwargs)

        mocker.patch("udata.auth.permissions_api.check_organization_grants", assign_during_request)
        url = url_for("api.member_grants", org=org, user=bob)
        self.assertStatus(self.post(url, {"scope": f"dataset:{dataset.id}", "role": "editor"}), 409)
        grants = org.reload().member(bob).grants
        assert [grant.id for grant in grants if grant.is_assignment] == [assignment.id]
        assert not MemberPermissionsChanged.objects(related_to=bob)

    def test_member_removal_survives_another_member_leaving(self, mocker):
        admin = self.login()
        alice, bob, chloe = UserFactory(), UserFactory(), UserFactory()
        org = OrganizationFactory(admins=[admin], editors=[alice, bob, chloe])

        def remove_alice(*args, **kwargs):
            Organization.objects(id=org.id).update_one(pull__members__user=alice)
            return check_organization_grants(*args, **kwargs)

        mocker.patch("udata.core.organization.api.check_organization_grants", remove_alice)
        self.assert204(self.delete(url_for("api.member", org=org, user=bob)))
        assert {member.user.id for member in org.reload().members} == {admin.id, chloe.id}

    @pytest.mark.parametrize("membership", ["editors", "readers"])
    def test_member_removal_conflicts_with_a_concurrent_role_change(self, mocker, membership):
        admin = self.login()
        bob = UserFactory()
        org = OrganizationFactory(admins=[admin], **{membership: [bob]})
        read_member = Organization.member

        def promoted_after_read(self, user):
            member = read_member(self, user)
            Organization.objects(id=org.id, members__user=bob).update_one(
                push__members__S__grants=Grant.organization_role(org.id, Role.ADMIN)
            )
            return member

        mocker.patch.object(Organization, "member", promoted_after_read)
        response = self.delete(url_for("api.member", org=org, user=bob))
        mocker.stopall()
        assert (response.status_code, org.reload().is_admin(bob)) == (409, True)

    def test_public_lists_leave_out_deleted_objects(self):
        org = OrganizationFactory()
        DatasetFactory(organization=org, deleted=datetime.now(UTC))
        ReuseFactory(organization=org, deleted=datetime.now(UTC))
        datasets = self.get(url_for("api.org_datasets", org=org)).json["total"]
        reuses = len(self.get(url_for("api.org_reuses", org=org)).json)
        assert (datasets, reuses) == (0, 0)

    def test_assignment_does_not_carry_individual_permissions(self):
        org = OrganizationFactory()
        dataset = DatasetFactory(organization=org)
        grant = Grant.editor(dataset)
        grant.permission = Action.SPEAK
        org.members = [Member(user=UserFactory(), grants=[grant])]
        with pytest.raises(ValidationError, match="exactly one"):
            org.save()

    @pytest.mark.parametrize("change", ["remove", "promote", "unassign"])
    def test_admin_manages_page_editors_of_a_deleted_organization(self, change):
        admin, bob = self.login(), UserFactory()
        org = OrganizationFactory(admins=[admin], readers=[bob])
        page, other = PostFactory.create_batch(2, organization_page=True, organization=org)
        org.member(bob).grants = [
            Grant.editor(page),
            Grant(scope=Scope.POST, target=other.id, permission=Action.UPDATE_POST),
        ]
        org.deleted = datetime.now(UTC)
        org.save()
        member = url_for("api.member", org=org, user=bob)
        if change == "remove":
            self.assert204(self.delete(member))
        elif change == "promote":
            grant = {"scope": f"organization:{org.id}", "role": "editor"}
            self.assertStatus(
                self.post(url_for("api.member_grants", org=org, user=bob), grant), 410
            )
        else:
            grants = url_for("api.member_grants", org=org, user=bob)
            for grant in self.get(grants).json["grants"]:
                self.assert204(self.delete(f"{grants}{grant['id']}/"))
            assert org.reload().member(bob).grants == []

    def test_manager_cannot_remove_a_member_with_individual_rights_they_lack(self):
        manager, bob = self.login(), UserFactory()
        org = OrganizationFactory(readers=[manager, bob])

        def grant(action):
            return Grant(scope=Scope.ORGANIZATION, target=org.id, permission=action)

        org.member(manager).grants = [grant(Action.MEMBERS)]
        org.member(bob).grants = [grant(Action.MANAGE_KEYS)]
        org.save()
        url = url_for("api.member", org=org, user=bob)
        self.assert403(self.delete(url))
        org.member(manager).grants.append(grant(Action.MANAGE_KEYS))
        org.save()
        self.assert204(self.delete(url))

    @pytest.mark.parametrize("role", [Role.ADMIN, Role.EDITOR])
    def test_role_revocation_keeps_other_roles_and_individual_permissions(self, role):
        admin, bob = self.login(), UserFactory()
        org = OrganizationFactory(admins=[admin], contributors=[bob])
        grant = Grant(scope=Scope.ORGANIZATION, target=org.id, permission=Action.MANAGE_KEYS)
        org.member(bob).grants.append(grant)
        org.save()
        before = org.reload().member(bob).grants
        url = url_for("api.member_grants", org=org, user=bob)
        response = self.post(url, {"role": role, "scope": f"organization:{org.id}"})
        self.assert201(response)
        self.assert204(self.delete(f"{url}{response.json['id']}/"))
        assert org.reload().member(bob).grants == before

    @pytest.mark.parametrize("change", ["remove", "unassign"])
    def test_manager_needs_the_rights_on_the_assignments_they_remove(self, change):
        manager, bob = UserFactory(), UserFactory()
        org = OrganizationFactory(readers=[manager, bob])
        dataset = DatasetFactory(organization=org)
        org.member(manager).grants = [
            Grant(scope=Scope.ORGANIZATION, target=org.id, permission=action)
            for action in (Action.MEMBERS, Action.ROLES)
        ]
        org.member(bob).grants = [Grant.editor(dataset)]
        org.save()
        self.login(manager)
        url = (
            url_for("api.member", org=org, user=bob)
            if change == "remove"
            else url_for("api.member_grant", org=org, user=bob, id=org.member(bob).grants[0].id)
        )
        self.assert403(self.delete(url))
        assert org.reload().member(bob).grants

    def test_member_removal_records_the_rights_removed(self):
        admin, bob = self.login(), UserFactory()
        org = OrganizationFactory(admins=[admin], readers=[bob])
        dataset = DatasetFactory(organization=org)
        org.member(bob).grants = [
            Grant.editor(dataset),
            Grant(scope=Scope.ORGANIZATION, target=org.id, permission=Action.MANAGE_KEYS),
        ]
        org.save()
        self.assert204(self.delete(url_for("api.member", org=org, user=bob)))
        recorded = MemberPermissionsChanged.objects.get(related_to=bob)
        assert recorded.extras == {
            "added": [],
            "removed": [
                {"scope": f"dataset:{dataset.id}", "role": "editor"},
                {"scope": f"organization:{org.id}", "permission": "api_token:manage"},
            ],
        }

    def test_no_grants_on_deleted_accounts_and_organizations(self):
        self.login(AdminFactory())
        bob = UserFactory()
        org = OrganizationFactory(editors=[bob], deleted=datetime.now(UTC))
        grant = {"scope": f"organization:{org.id}", "permission": "dataset:update"}
        member = url_for("api.member_grants", org=org, user=bob)
        self.assertStatus(self.post(member, grant), 410)
        gone = UserFactory(deleted=datetime.now(UTC))
        self.assertStatus(self.post(url_for("api.user_grants", user=gone), grant), 410)

    @pytest.mark.parametrize(
        "before, concurrent, status",
        [
            ([], Action.DELETE_DATASET, 201),
            ([Action.ARCHIVE_DATASET], Action.DELETE_DATASET, 201),
            ([], Action.UPDATE_DATASET, 409),
        ],
    )
    def test_concurrent_user_grants_preserve_each_right_once(
        self, before, concurrent, status, mocker
    ):
        self.login(AdminFactory())
        bob = grantee(*before)
        other = Grant(
            scope=Scope.PLATFORM,
            permission=concurrent,
            created_at=datetime(2025, 6, 12, tzinfo=UTC),
        )

        def other_admin_grants(*args, **kwargs):
            User.objects(id=bob.id).update_one(push__grants=other)
            return check_platform_grants(*args, **kwargs)

        mocker.patch("udata.auth.permissions_api.check_platform_grants", other_admin_grants)
        url = url_for("api.user_grants", user=bob)
        data = {"scope": "platform", "permission": "dataset:update"}
        self.assertStatus(self.post(url, data), status)
        expected = [*before, concurrent]
        if status == 201:
            expected.append(Action.UPDATE_DATASET)
        assert [g.permission for g in bob.reload().grants] == expected
        assert (
            self.get(url).json["grants"][len(before)]["created_at"] == other.created_at.isoformat()
        )

    def test_assigning_keeps_what_the_member_creates_meanwhile(self):
        """An administrator assigns A with a page opened before Bob created B."""
        admin, bob = UserFactory(), UserFactory()
        org = OrganizationFactory(admins=[admin], contributors=[bob])
        picked = DatasetFactory(organization=org)
        url = url_for("api.member_grants", org=org, user=bob)
        self.login(bob)
        data = DatasetFactory.as_dict() | {"organization": str(org.id), "resources": []}
        created = self.post(url_for("api.datasets"), data)
        self.assert201(created)
        self.login(admin)
        response = self.post(url, {"scope": f"dataset:{picked.id}", "role": "editor"})
        self.assert201(response)
        grants = self.get(url).json["grants"]
        assert response.json in grants
        assert {grant["scope"] for grant in grants} == {
            f"organization:{org.id}",
            f"dataset:{picked.id}",
            f"dataset:{created.json['id']}",
        }
        self.assert204(self.delete(f"{url}{response.json['id']}/"))
        [left] = [g for g in org.reload().member(bob).grants if g.is_assignment]
        assert str(left.target) == created.json["id"]
        self.assert404(self.delete(f"{url}{response.json['id']}/"))

    def test_member_roles_are_limited_to_the_organization_and_its_objects(self):
        admin, bob = self.login(), UserFactory()
        org = OrganizationFactory(admins=[admin], readers=[bob])
        url = url_for("api.member_grants", org=org, user=bob)
        elsewhere = f"dataset:{DatasetFactory(organization=OrganizationFactory()).id}"
        for scope, role in (
            (elsewhere, "editor"),
            (f"organization:{OrganizationFactory().id}", "editor"),
            ("platform", "moderator"),
        ):
            self.assert400(self.post(url, {"scope": scope, "role": role}))
        assert org.reload().member(bob).grants == []

    @pytest.mark.options(
        SECURITY_FRESHNESS=timedelta(hours=24), SECURITY_FRESHNESS_GRACE_PERIOD=timedelta(0)
    )
    def test_assignment_changes_require_a_fresh_session(self):
        admin, bob = self.login(), UserFactory()
        org = OrganizationFactory(admins=[admin], readers=[bob])
        dataset = DatasetFactory(organization=org)
        individual = Grant(scope=Scope.ORGANIZATION, target=org.id, permission=Action.MANAGE_KEYS)
        assignment = Grant.editor(DatasetFactory(organization=org))
        org.member(bob).grants = [individual, assignment]
        org.save()
        before = org.reload().member(bob).grants
        url = url_for("api.member_grants", org=org, user=bob)
        set_request_attr("fs_paa", 0)
        response = self.post(url, {"scope": f"dataset:{dataset.id}", "role": "editor"})
        self.assert401(response)
        self.assert401(self.delete(f"{url}{assignment.id}/"))
        self.assert401(self.delete(f"{url}{individual.id}/"))
        self.assert200(self.get(url))
        assert org.reload().member(bob).grants == before

    @pytest.mark.options(SECURITY_FRESHNESS_GRACE_PERIOD=timedelta(0))
    @pytest.mark.parametrize("is_admin, status", [(True, 401), (False, 403)])
    def test_membership_changes_check_permissions_before_session_freshness(self, is_admin, status):
        actor, bob, jane = self.login(), UserFactory(), UserFactory()
        pending = MembershipRequest(user=jane, comment="Join")
        admins = [actor] if is_admin else []
        org = OrganizationFactory(admins=admins, editors=[bob], requests=[pending])
        set_request_attr("fs_paa", 0)
        url = url_for("api.member_grants", org=org, user=bob)
        grant = {"scope": f"organization:{org.id}", "role": "admin"}
        self.assertStatus(self.post(url, grant), status)
        self.assertStatus(self.delete(f"{url}{org.member(bob).grants[0].id}/"), status)
        self.assertStatus(self.delete(url_for("api.member", org=org, user=bob)), status)
        self.assertStatus(
            self.post(url_for("api.invite_member", org=org), {"email": "new@example.org"}), status
        )
        accept = url_for("api.accept_membership", org=org, id=pending.id)
        self.assertStatus(self.post(accept), status)
        [held] = org.reload().member(bob).grants
        assert held.role == Role.EDITOR
        assert not org.is_member(jane)
        assert len(org.requests) == 1

    @pytest.mark.options(SECURITY_FRESHNESS_GRACE_PERIOD=timedelta(0))
    def test_invitation_acceptance_requires_a_fresh_session(self):
        user, admin = self.login(), UserFactory()
        invitation = MembershipRequest(kind="invitation", user=user, created_by=admin)
        org = OrganizationFactory(admins=[admin], requests=[invitation])
        set_request_attr("fs_paa", 0)
        self.assert401(self.post(url_for("api.accept_org_invitation", id=invitation.id)))
        assert not org.reload().is_member(user)
