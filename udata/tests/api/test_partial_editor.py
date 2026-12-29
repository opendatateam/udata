import json
import os
import subprocess

import pytest
from flask import url_for

from udata.auth.grants import Action, Grant, Role, Scope
from udata.core.dataset.factories import DatasetFactory
from udata.core.dataset.tasks import purge_datasets
from udata.core.organization.factories import OrganizationFactory
from udata.core.user.activities import MemberPermissionsChanged
from udata.core.user.factories import UserFactory
from udata.features.transfer.actions import accept_transfer
from udata.features.transfer.factories import TransferFactory
from udata.models import Dataset

from . import PytestOnlyAPITestCase, PytestOnlyDBTestCase
from .permission_helpers import key_headers


class AutoAssignWithoutRequestContextTest(PytestOnlyDBTestCase):
    def test_auto_assign_signal_with_no_current_user(self, tmp_path):
        fixture_data = {
            "datasets": [
                {
                    "dataset": {"title": "Test", "description": "Test dataset"},
                    "organization": {
                        "id": "000000000000000000000001",
                        "name": "Test Org",
                        "slug": "test-org",
                        "members": [{"email": "fixture-admin@test.com", "role": "admin"}],
                    },
                    "resources": [],
                    "reuses": [],
                    "community_resources": [],
                    "discussions": [],
                    "dataservices": [],
                }
            ]
        }
        fixtures = tmp_path / "fixtures.json"
        fixtures.write_text(json.dumps(fixture_data))
        config = tmp_path / "udata.cfg"
        config.write_text(
            f"MONGODB_HOST = {self.app.config['MONGODB_HOST']!r}\n"
            f"API_TOKEN_SECRET = {self.app.config.get('API_TOKEN_SECRET', 'test-secret')!r}\n"
        )
        # A separate process keeps the CLI outside pytest's request context.
        result = subprocess.run(
            ["uv", "run", "udata", "import-fixtures", fixtures],
            check=False,
            capture_output=True,
            text=True,
            env={**os.environ, "UDATA_SETTINGS": str(config)},
        )
        assert result.returncode == 0, result.stderr
        assert Dataset.objects.get(title="Test").organization.slug == "test-org"


class ContributorDatasetAPITest(PytestOnlyAPITestCase):
    @pytest.fixture(autouse=True)
    def organization(self):
        self.admin, self.editor, self.contributor = UserFactory.create_batch(3)
        self.org = OrganizationFactory(
            admins=[self.admin], editors=[self.editor], contributors=[self.contributor]
        )
        self.dataset, self.other = DatasetFactory.create_batch(2, organization=self.org)
        self.grants_url = url_for("api.member_grants", org=self.org, user=self.contributor)
        self.assignment = {"scope": f"dataset:{self.dataset.id}", "role": "editor"}

    @pytest.mark.parametrize("personal_key", [False, True], ids=["session", "personal-key"])
    def test_creation_assigns_the_dataset_to_the_contributor(self, personal_key):
        data = DatasetFactory.as_dict() | {"organization": str(self.org.id)}
        if personal_key:
            headers = key_headers(self.contributor, Action.CREATE_DATASET, target=self.org)
            data.update(private=True, resources=[])
        else:
            headers = {}
            self.login(self.contributor)
        response = self.post(url_for("api.datasets"), data, headers=headers)
        self.assert201(response)
        assert Dataset.objects.count() == 3
        created = Dataset.objects.get(id=response.json["id"])
        grants = self.org.reload().member(self.contributor).grants
        assert [(g.scope, g.target) for g in grants if g.is_assignment] == [
            (Scope.DATASET, created.id)
        ]

        self.login(self.contributor)
        self.assert200(
            self.put(url_for("api.dataset", dataset=created), {"title": "Updated in session"})
        )
        assert created.reload().title == "Updated in session"

    def test_reader_can_be_granted_dataset_creation_alone(self):
        user = UserFactory()
        org = OrganizationFactory(readers=[user], admins=[self.admin])
        draft = DatasetFactory(organization=org, private=True)
        self.login(user)
        url = url_for("api.dataset", dataset=draft)
        self.assert200(self.get(url))
        self.assert403(self.put(url, {"title": "Changed"}))
        data = DatasetFactory.as_dict()
        data.update(organization=str(org.id), resources=[])
        self.assert403(self.post(url_for("api.datasets"), data))
        self.login(self.admin)
        self.assert201(
            self.post(
                url_for("api.member_grants", org=org, user=user),
                {"scope": f"organization:{org.id}", "permission": "dataset:create"},
            )
        )
        self.login(user)
        created = self.post(url_for("api.datasets"), data)
        self.assert201(created)
        self.assert200(
            self.put(url_for("api.dataset", dataset=created.json["id"]), {"title": "Mine"})
        )
        self.assert403(self.put(url, {"title": "Other"}))
        assert org.reload().member(user).roles == []

    def test_assignment_only_allows_editing_the_assigned_dataset(self):
        self.login(self.contributor)
        other = url_for("api.dataset", dataset=self.other)
        original = self.other.description
        self.assert403(self.put(other, {"description": "Before assignment"}))
        assert self.other.reload().description == original

        self.login(self.admin)
        self.assert201(self.post(self.grants_url, self.assignment))
        self.login(self.contributor)
        assigned = url_for("api.dataset", dataset=self.dataset)
        self.assert200(self.put(assigned, {"description": "Updated by contributor"}))
        assert self.dataset.reload().description == "Updated by contributor"
        self.assert403(self.put(other, {"description": "After assignment"}))
        assert self.other.reload().description == original

    @pytest.mark.parametrize("role", [Role.EDITOR, Role.ADMIN])
    def test_organization_role_allows_editing_all_datasets(self, role):
        self.login(self.editor if role == Role.EDITOR else self.admin)
        for dataset in (self.dataset, self.other):
            self.assert200(
                self.put(url_for("api.dataset", dataset=dataset), {"description": "Updated"})
            )
            assert dataset.reload().description == "Updated"

    def test_admin_can_list_and_revoke_assignments(self):
        self.login(self.admin)
        response = self.post(self.grants_url, self.assignment)
        self.assert201(response)
        grant_id = response.json["id"]

        def member_grants():
            response = self.get(url_for("api.organization", org=self.org))
            self.assert200(response)
            return next(
                member["grants"]
                for member in response.json["members"]
                if member["user"]["id"] == str(self.contributor.id)
            )

        before = member_grants()
        assert [g["id"] for g in before if g["scope"] == self.assignment["scope"]] == [grant_id]
        self.assert204(self.delete(f"{self.grants_url}{grant_id}/"))
        assert member_grants() == [g for g in before if g["id"] != grant_id]

        self.login(self.contributor)
        dataset = url_for("api.dataset", dataset=self.dataset)
        self.assert403(self.put(dataset, {"description": "Revoked"}))

    def test_editor_cannot_manage_assignments(self):
        self.login(self.editor)
        self.assert403(self.post(self.grants_url, self.assignment))

    def test_malformed_assignment_is_rejected(self):
        self.login(self.admin)
        for payload in (
            [self.assignment],
            {"scope": "dataset:not-an-object-id", "role": "editor"},
            42,
        ):
            self.assert400(self.post(self.grants_url, payload))
        grants = self.org.reload().member(self.contributor).grants
        assert not any(g.is_assignment for g in grants)

    def test_removing_member_cleans_up_assignments(self):
        self.login(self.admin)
        self.assert201(self.post(self.grants_url, self.assignment))
        self.assert204(self.delete(url_for("api.member", org=self.org, user=self.contributor)))
        assert self.org.reload().member(self.contributor) is None
        self.login(self.contributor)
        dataset = url_for("api.dataset", dataset=self.dataset)
        self.assert403(self.put(dataset, {"description": "Former member"}))


class InvitationGrantsTest(PytestOnlyAPITestCase):
    @pytest.fixture(autouse=True)
    def organization(self):
        self.invited = UserFactory()
        self.org = OrganizationFactory(admins=[self.login()])
        self.invite_url = url_for("api.invite_member", org=self.org)

    def invite(self, **payload):
        return self.post(self.invite_url, {"user": str(self.invited.id), **payload})

    def accept(self, invitation):
        self.login(self.invited)
        self.assert200(self.post(url_for("api.accept_org_invitation", id=invitation["id"])))
        return self.org.reload().member(self.invited).grants

    def test_invitation_grants_dataset_role_and_individual_permission(self):
        first, second = DatasetFactory.create_batch(2, organization=self.org)
        grants = [
            {"scope": f"dataset:{first.id}", "role": "editor"},
            {"scope": f"dataset:{second.id}", "permission": "dataset:update"},
        ]
        response = self.invite(grants=grants)
        self.assert201(response)
        assert response.json["grants"] == grants

        held = self.accept(response.json)
        assert [(g.scope, g.target) for g in held if g.is_assignment] == [(Scope.DATASET, first.id)]
        event = MemberPermissionsChanged.objects.get(related_to=self.invited)
        assert event.extras["added"] == grants
        url = url_for("api.dataset", dataset=second)
        self.assert200(self.put(url, {"description": "Updated by invitee"}))
        self.assert403(self.delete(url))

    def test_invite_rejects_obsolete_assignments(self):
        dataset = DatasetFactory(organization=self.org)
        self.assert400(self.invite(assignments=[{"class": "Dataset", "id": str(dataset.id)}]))

    def test_invite_with_grants_from_other_org(self):
        dataset = DatasetFactory(organization=OrganizationFactory())
        self.assert400(self.invite(grants=[{"scope": f"dataset:{dataset.id}", "role": "editor"}]))

    def test_invitation_with_organization_permission(self):
        grant = {"scope": f"organization:{self.org.id}", "permission": "organization:update"}
        response = self.invite(grants=[grant])
        self.assert201(response)
        [held] = self.accept(response.json)
        assert (held.target, held.permission) == (self.org.id, Action.UPDATE_ORGANIZATION)

    @pytest.fixture
    def dataset_invitation(self):
        removed, remaining = DatasetFactory.create_batch(2, organization=self.org)
        grants = [
            {"scope": f"dataset:{dataset.id}", "role": "editor"} for dataset in (removed, remaining)
        ]
        response = self.invite(grants=grants)
        self.assert201(response)
        return removed, remaining, response.json

    def test_purge_updates_both_invitation_lists(self, dataset_invitation):
        removed, remaining, invitation = dataset_invitation
        invitations = url_for("api.my_org_invitations")
        admin = self.user
        self.login(self.invited)
        listing = self.get(invitations)
        self.assert200(listing)
        [pending] = listing.json
        assert pending["grants"] == invitation["grants"]

        self.login(admin)
        self.assert204(self.delete(url_for("api.dataset", dataset=removed)))
        purge_datasets()
        expected = [{"scope": f"dataset:{remaining.id}", "role": "editor"}]
        requests = self.get(url_for("api.request_membership", org=self.org))
        self.assert200(requests)
        assert requests.json[0]["grants"] == expected
        self.login(self.invited)
        listing = self.get(invitations)
        self.assert200(listing)
        assert listing.json[0]["grants"] == expected

    @pytest.mark.parametrize("change", ["delete", "transfer"])
    def test_acceptance_skips_unavailable_datasets(self, dataset_invitation, change):
        removed, remaining, invitation = dataset_invitation
        if change == "transfer":
            removed.organization = OrganizationFactory()
            removed.save()
        else:
            removed.delete()

        [assignment] = self.accept(invitation)
        assert assignment.is_assignment
        assert (assignment.scope, assignment.target) == (Scope.DATASET, remaining.id)


class AssignmentIntegrityTest(PytestOnlyAPITestCase):
    @pytest.fixture
    def assigned_dataset(self):
        self.admin, self.contributor = UserFactory.create_batch(2)
        self.org = OrganizationFactory(admins=[self.admin], contributors=[self.contributor])
        self.dataset = DatasetFactory(organization=self.org)
        self.org.add_member_grant(self.contributor, Grant.editor(self.dataset))

    @pytest.mark.parametrize("to_organization", [True, False], ids=["organization", "user"])
    def test_transfer_permanently_revokes_assignments(self, assigned_dataset, to_organization):
        user = UserFactory()
        recipient = OrganizationFactory(admins=[user]) if to_organization else user
        transfer = TransferFactory(owner=self.org, recipient=recipient, subject=self.dataset)
        self.login(user)
        accept_transfer(transfer)

        grants = self.org.reload().member(self.contributor).grants
        assert not any(g.is_assignment for g in grants)
        dataset = self.dataset.reload()
        self.login(self.contributor)
        url = url_for("api.dataset", dataset=dataset)
        self.assert403(self.put(url, {"description": "Outside the organization"}))
        dataset.owner = None
        dataset.organization = self.org
        dataset.save()
        self.assert403(self.put(url, {"description": "Back in the organization"}))

    def test_role_changes_preserve_explicit_grants(self, assigned_dataset):
        other = DatasetFactory(organization=self.org)
        before = self.org.reload().member(self.contributor).grants
        self.login(self.admin)
        url = url_for("api.member_grants", org=self.org, user=self.contributor)
        response = self.post(url, {"role": "editor", "scope": f"organization:{self.org.id}"})
        self.assert201(response)
        self.assert204(self.delete(f"{url}{response.json['id']}/"))
        grants = self.org.reload().member(self.contributor).grants
        assert [grant.to_mongo() for grant in grants] == [grant.to_mongo() for grant in before]
        assert MemberPermissionsChanged.objects(related_to=self.contributor).count() == 2
        self.login(self.contributor)
        self.assert200(self.put(url_for("api.dataset", dataset=self.dataset), {"title": "Mine"}))
        self.assert403(self.put(url_for("api.dataset", dataset=other), {"title": "Other"}))

    def test_revoking_editor_does_not_leave_automatic_assignments(self):
        editor, admin = self.login(), UserFactory()
        org = OrganizationFactory(admins=[admin], editors=[editor])
        [grant] = org.member(editor).grants
        DatasetFactory(organization=org)
        self.login(admin)
        self.assert204(self.delete(url_for("api.member_grant", org=org, user=editor, id=grant.id)))
        assert org.reload().member(editor).grants == []
