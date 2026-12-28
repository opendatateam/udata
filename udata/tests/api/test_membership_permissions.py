from datetime import UTC, datetime

import pytest
from flask import url_for
from mongoengine import ValidationError
from mongoengine.signals import pre_save

from udata.auth.grant_api import parse_grants
from udata.auth.grants import Action, Grant, Role, Scope
from udata.core.dataset.factories import DatasetFactory
from udata.core.organization.factories import OrganizationFactory
from udata.core.organization.models import Member, MembershipRequest, Organization
from udata.core.post.factories import PostFactory
from udata.core.reuse.factories import ReuseFactory
from udata.core.user.activities import MemberAssignmentsChanged, MemberPermissionsChanged
from udata.core.user.factories import AdminFactory, UserFactory
from udata.core.user.models import User
from udata.tests.api import PytestOnlyAPITestCase

from .permission_helpers import grantee


class OrganizationTest(PytestOnlyAPITestCase):
    def test_manager_can_see_the_email_they_invited(self):
        manager = self.login()
        org = OrganizationFactory(editors=[manager])
        org.member(manager).grants = [
            Grant(scope=Scope.ORGANIZATION, target=org.id, permission=Action.MEMBERS)
        ]
        org.save()
        response = self.post(
            url_for("api.invite_member", org=org), {"email": "invitee@example.org"}
        )
        self.assert201(response)
        assert response.json["email"] == "invitee@example.org"

    def test_member_manager_can_only_invite_within_their_rights(self):
        manager = self.login()
        org = OrganizationFactory(partial_editors=[manager])
        org.member(manager).grants = [
            Grant(scope=Scope.ORGANIZATION, target=org.id, permission=Action.MEMBERS)
        ]
        org.save()
        url = url_for("api.invite_member", org=org)
        invite = {"user": str(UserFactory().id), "role": "editor"}
        self.assert403(self.post(url, invite))
        invite["role"] = "partial_editor"
        self.assert201(self.post(url, invite))
        assert [req.role for req in org.reload().requests] == ["partial_editor"]

    def test_deleting_a_user_preserves_other_members_new_assignments(self):
        departing, partial = UserFactory(), UserFactory()
        org = OrganizationFactory(editors=[departing], partial_editors=[partial])
        dataset = DatasetFactory(organization=org)
        # Cache the departing user's memberships before the concurrent assignment.
        assert list(departing.organizations) == [org]
        org.member(partial).set_assignments([dataset])
        org.save()
        departing.mark_as_deleted(notify=False)
        assert org.reload().member(departing) is None
        assert [grant.target for grant in org.member(partial).grants] == [dataset.id]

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
            partial_editors=[partial],
            requests=[MembershipRequest(user=applicant, comment="Join")],
        )
        dataset = DatasetFactory(organization=org)
        if revoke:
            org.member(partial).set_assignments([dataset])
            org.save()
        stale = Organization.objects.get(id=org.id)
        org.member(partial).set_assignments([] if revoke else [dataset])
        org.save()
        stale.accept_membership_request(stale.requests[0], handled_by=admin)
        assert org.reload().is_member(applicant)
        assert bool(org.member(partial).grants) != revoke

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
        org.members = [Member(user=user, role="partial_editor")]
        org.save()
        self.assert403(
            self.post(
                url_for("api.invite_member", org=org),
                {"email": "new@example.org", "role": "editor"},
            )
        )
        self.assert403(self.put(url_for("api.member", org=org, user=user), {"role": "admin"}))
        data = {"grants": [{"scope": f"organization:{org.id}", "permission": "dataset:delete"}]}
        self.assert403(self.put(url_for("api.member_grants", org=org, user=user), data))
        self.assert403(self.post(url_for("api.organization_tokens", org=org), data))
        assert not org.reload().is_member(manager)

    def test_moderator_cannot_invite_themselves_by_id(self):
        user = self.login(UserFactory(grants=[Grant(scope=Scope.PLATFORM, role=Role.MODERATOR)]))
        org = OrganizationFactory()
        response = self.post(url_for("api.invite_member", org=org), {"user": str(user.id)})
        assert (response.status_code, len(org.reload().requests)) == (403, 0)

    def test_role_change_conflicts_with_a_concurrent_removal(self):
        admin = self.login()
        alice, bob, chloe = UserFactory(), UserFactory(), UserFactory()
        org = OrganizationFactory(
            members=[
                Member(user=alice, role="editor"),
                Member(user=bob, role="editor"),
                Member(user=chloe, role="editor"),
                Member(user=admin, role="admin"),
            ]
        )

        def remove_alice(sender, document, **kwargs):
            Organization.objects(id=org.id).update_one(pull__members__user=alice)

        with pre_save.connected_to(remove_alice, sender=Organization):
            response = self.put(url_for("api.member", org=org, user=bob), {"role": "admin"})
        org.reload()
        assert (response.status_code, org.member(bob).role, org.member(chloe).role) == (
            409,
            "editor",
            "editor",
        )

    def test_member_removal_conflicts_with_a_concurrent_role_change(self, mocker):
        admin = self.login()
        bob = UserFactory()
        org = OrganizationFactory(admins=[admin], editors=[bob])
        read_member = Organization.member

        def promoted_after_read(self, user):
            member = read_member(self, user)
            Organization.objects(id=org.id, members__user=bob).update_one(
                set__members__S__role="admin"
            )
            return member

        mocker.patch.object(Organization, "member", promoted_after_read)
        response = self.delete(url_for("api.member", org=org, user=bob))
        mocker.stopall()
        assert (response.status_code, org.reload().is_member(bob)) == (409, True)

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
        org.members = [Member(user=UserFactory(), role="partial_editor", grants=[grant])]
        with pytest.raises(ValidationError, match="exactly one"):
            org.save()

    @pytest.mark.parametrize("change", ["remove", "promote", "unassign"])
    def test_admin_manages_page_editors_of_a_deleted_organization(self, change):
        admin, bob = self.login(), UserFactory()
        org = OrganizationFactory(admins=[admin], partial_editors=[bob])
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
            self.assert200(self.put(member, {"role": "editor"}))
        else:
            self.assert200(self.put(url_for("api.member_assignments", org=org, user=bob), []))

    def test_manager_cannot_remove_a_member_with_individual_rights_they_lack(self):
        manager, bob = self.login(), UserFactory()
        org = OrganizationFactory(editors=[manager], partial_editors=[bob])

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

    @pytest.mark.parametrize("role", ["admin", "editor"])
    def test_role_change_keeps_individual_permissions(self, role):
        admin, bob = self.login(), UserFactory()
        org = OrganizationFactory(
            members=[Member(user=admin, role="admin"), Member(user=bob, role=role)]
        )
        grant = Grant(scope=Scope.ORGANIZATION, target=org.id, permission=Action.MANAGE_KEYS)
        org.member(bob).grants = [grant]
        org.save()
        url = url_for("api.member", org=org, user=bob)
        self.assert200(self.put(url, {"role": "partial_editor"}))
        assert org.reload().member(bob).grants == [grant]

    @pytest.mark.parametrize("change", ["remove", "promote"])
    def test_manager_needs_the_rights_on_the_assignments_they_remove(self, change):
        manager, bob = self.login(), UserFactory()
        org = OrganizationFactory(partial_editors=[manager, bob])
        dataset = DatasetFactory(organization=org)
        org.member(manager).grants = [
            Grant(scope=Scope.ORGANIZATION, target=org.id, permission=action)
            for action in (Action.MEMBERS, Action.ROLES)
        ]
        org.member(bob).grants = [Grant.editor(dataset)]
        org.save()
        url = url_for("api.member", org=org, user=bob)
        response = self.delete(url) if change == "remove" else self.put(url, {"role": "editor"})
        self.assert403(response)
        assert org.reload().member(bob).grants

    def test_member_removal_records_the_rights_removed(self):
        admin, bob = self.login(), UserFactory()
        org = OrganizationFactory(admins=[admin], partial_editors=[bob])
        dataset = DatasetFactory(organization=org)
        org.member(bob).grants = [
            Grant.editor(dataset),
            Grant(scope=Scope.ORGANIZATION, target=org.id, permission=Action.MANAGE_KEYS),
        ]
        org.save()
        self.assert204(self.delete(url_for("api.member", org=org, user=bob)))
        for activity, right in (
            (MemberAssignmentsChanged, {"scope": f"dataset:{dataset.id}", "role": "editor"}),
            (
                MemberPermissionsChanged,
                {"scope": f"organization:{org.id}", "permission": "organization:manage_tokens"},
            ),
        ):
            [recorded] = activity.objects(related_to=bob)
            assert recorded.extras == {"added": [], "removed": [right]}

    def test_no_grants_on_deleted_accounts_and_organizations(self):
        self.login(AdminFactory())
        bob = UserFactory()
        org = OrganizationFactory(editors=[bob], deleted=datetime.now(UTC))
        member = url_for("api.member_grants", org=org, user=bob)
        self.assertStatus(self.put(member, {"grants": []}), 410)
        gone = UserFactory(deleted=datetime.now(UTC))
        self.assertStatus(self.put(url_for("api.user_grants", user=gone), {"grants": []}), 410)

    @pytest.mark.parametrize("before", [[], [Action.ARCHIVE_DATASET]])
    def test_concurrent_user_grant_changes_conflict(self, before, mocker):
        self.login(AdminFactory())
        bob = grantee(*before)

        def grant(action):
            return Grant(scope=Scope.PLATFORM, permission=action)

        def other_admin_grants(*args, **kwargs):
            User.objects(id=bob.id).update_one(set__grants=[grant(Action.DELETE_DATASET)])
            return parse_grants(*args, **kwargs)

        mocker.patch("udata.auth.permissions_api.parse_grants", other_admin_grants)
        data = {"grants": [{"scope": "platform", "permission": "dataset:update"}]}
        response = self.put(url_for("api.user_grants", user=bob), data)
        assert response.status_code == 409
        assert [g.permission for g in bob.reload().grants] == [Action.DELETE_DATASET]
