from flask import url_for

import udata.models  # noqa: F401
from udata.auth import login_user
from udata.auth.grants import Action, Grant, Role, Scope
from udata.core.api_token.models import ApiToken
from udata.core.dataset.factories import DatasetFactory
from udata.core.organization.assignment import assign, assignments_for
from udata.core.organization.factories import OrganizationFactory
from udata.core.organization.models import Member, MembershipRequest
from udata.core.user.activities import MemberPermissionsChanged
from udata.core.user.factories import UserFactory
from udata.features.transfer.actions import accept_transfer
from udata.features.transfer.factories import TransferFactory
from udata.models import Dataset

from . import APITestCase, DBTestCase


class AutoAssignWithoutRequestContextTest(DBTestCase):
    """Regression: creating a dataset via factory outside a request context
    (e.g. CLI fixtures import) must not crash the auto-assign signal."""

    def test_auto_assign_signal_with_no_current_user(self):
        import json
        import os
        import subprocess
        import tempfile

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
        with (
            tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f,
            tempfile.NamedTemporaryFile(mode="w", suffix=".cfg", delete=False) as cfg,
        ):
            json.dump(fixture_data, f)
            f.flush()
            cfg.write(f'MONGODB_HOST = "{self.app.config["MONGODB_HOST"]}"\n')
            cfg.write(
                f'API_TOKEN_SECRET = "{self.app.config.get("API_TOKEN_SECRET", "test-secret")}"\n'
            )
            cfg.flush()
            env = {**os.environ, "UDATA_SETTINGS": cfg.name}
            result = subprocess.run(
                ["uv", "run", "udata", "import-fixtures", f.name],
                check=False,
                capture_output=True,
                text=True,
                env=env,
            )
        assert result.returncode == 0, result.stderr


class PartialEditorDatasetAPITest(APITestCase):
    def setUp(self):
        super().setUp()
        self.admin_user = UserFactory()
        self.editor_user = UserFactory()
        self.partial_editor_user = UserFactory()

        self.org = OrganizationFactory(
            admins=[self.admin_user],
            editors=[self.editor_user],
            contributors=[self.partial_editor_user],
        )

        self.dataset_assigned = DatasetFactory(organization=self.org)
        self.dataset_other = DatasetFactory(organization=self.org)

    def assign_dataset_to_partial_editor(self):
        """Admin assigns dataset_assigned to the partial_editor via API."""
        self.login(self.admin_user)
        response = self.put(
            url_for(
                "api.member_assignments",
                org=self.org,
                user=self.partial_editor_user,
            ),
            [{"class": "Dataset", "id": str(self.dataset_assigned.id)}],
        )
        self.assert200(response)
        self.logout()
        return response

    def test_personal_key_assigns_the_new_dataset_to_its_holder(self):
        _, secret = ApiToken.generate(
            self.partial_editor_user,
            grants=[
                Grant(
                    scope=Scope.ORGANIZATION,
                    target=self.org.id,
                    permission=Action.CREATE_DATASET,
                )
            ],
        )
        data = DatasetFactory.as_dict()
        data.update(organization=str(self.org.id), private=True, resources=[])
        response = self.post(url_for("api.datasets"), data, headers={"X-API-KEY": secret})
        self.assert201(response)
        self.login(self.partial_editor_user)
        url = url_for("api.dataset", dataset=response.json["id"])
        self.assert200(self.put(url, {"title": "Updated in session"}))

    def test_reader_can_be_granted_dataset_creation_alone(self):
        user = UserFactory()
        org = OrganizationFactory(readers=[user], admins=[self.admin_user])
        draft = DatasetFactory(organization=org, private=True)
        self.login(user)
        url = url_for("api.dataset", dataset=draft)
        self.assert200(self.get(url))
        self.assert403(self.put(url, {"title": "Changed"}))
        data = DatasetFactory.as_dict()
        data.update(organization=str(org.id), resources=[])
        self.assert403(self.post(url_for("api.datasets"), data))
        self.login(self.admin_user)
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

    def test_partial_editor_can_create_dataset_and_is_auto_assigned(self):
        """A partial_editor can create a dataset and gets auto-assigned to it."""
        self.login(self.partial_editor_user)
        data = DatasetFactory.as_dict()
        data["organization"] = str(self.org.id)
        response = self.post(url_for("api.datasets"), data)
        self.assert201(response)
        self.assertEqual(Dataset.objects.count(), 3)

        created_dataset = Dataset.objects.get(id=response.json["id"])
        self.assertEqual(
            [a.subject for a in assignments_for(self.org.reload(), self.partial_editor_user)],
            [created_dataset],
        )

        # Verify the partial editor can edit the dataset they just created
        data = created_dataset.to_dict()
        data["description"] = "updated after creation"
        response = self.put(url_for("api.dataset", dataset=created_dataset), data)
        self.assert200(response)

    def test_partial_editor_cannot_edit_unassigned_dataset(self):
        """A partial_editor cannot edit a dataset they are not assigned to."""
        self.login(self.partial_editor_user)
        data = self.dataset_other.to_dict()
        data["description"] = "hacked description"
        response = self.put(url_for("api.dataset", dataset=self.dataset_other), data)
        self.assert403(response)
        self.dataset_other.reload()
        self.assertNotEqual(self.dataset_other.description, "hacked description")

    def test_partial_editor_can_edit_assigned_dataset(self):
        """A partial_editor can edit a dataset they are assigned to."""
        self.assign_dataset_to_partial_editor()

        self.login(self.partial_editor_user)
        data = self.dataset_assigned.to_dict()
        data["description"] = "updated by partial editor"
        response = self.put(url_for("api.dataset", dataset=self.dataset_assigned), data)
        self.assert200(response)
        self.dataset_assigned.reload()
        self.assertEqual(self.dataset_assigned.description, "updated by partial editor")

    def test_partial_editor_still_cannot_edit_other_dataset_after_assignment(self):
        """After being assigned one dataset, partial_editor still can't edit other datasets."""
        self.assign_dataset_to_partial_editor()

        self.login(self.partial_editor_user)
        data = self.dataset_other.to_dict()
        data["description"] = "should not work"
        response = self.put(url_for("api.dataset", dataset=self.dataset_other), data)
        self.assert403(response)

    def test_editor_can_still_edit_all_datasets(self):
        """Regular editor can edit all datasets regardless of assignments."""
        self.login(self.editor_user)

        data = self.dataset_assigned.to_dict()
        data["description"] = "editor update 1"
        response = self.put(url_for("api.dataset", dataset=self.dataset_assigned), data)
        self.assert200(response)

        data = self.dataset_other.to_dict()
        data["description"] = "editor update 2"
        response = self.put(url_for("api.dataset", dataset=self.dataset_other), data)
        self.assert200(response)

    def test_admin_can_still_edit_all_datasets(self):
        """Admin can edit all datasets regardless of assignments."""
        self.login(self.admin_user)

        data = self.dataset_assigned.to_dict()
        data["description"] = "admin update 1"
        response = self.put(url_for("api.dataset", dataset=self.dataset_assigned), data)
        self.assert200(response)

        data = self.dataset_other.to_dict()
        data["description"] = "admin update 2"
        response = self.put(url_for("api.dataset", dataset=self.dataset_other), data)
        self.assert200(response)

    def test_admin_can_sync_assignments(self):
        """Admin can sync assignments for a partial_editor."""
        self.login(self.admin_user)
        url = url_for(
            "api.member_assignments",
            org=self.org,
            user=self.partial_editor_user,
        )

        # Assign one dataset
        response = self.put(url, [{"class": "Dataset", "id": str(self.dataset_assigned.id)}])
        self.assert200(response)
        self.assertEqual(len(response.json), 1)

        # List all org assignments
        response = self.get(url_for("api.organization_assignments", org=self.org))
        self.assert200(response)
        self.assertEqual(len(response.json), 1)

        # Sync with both datasets
        response = self.put(
            url,
            [
                {"class": "Dataset", "id": str(self.dataset_assigned.id)},
                {"class": "Dataset", "id": str(self.dataset_other.id)},
            ],
        )
        self.assert200(response)
        self.assertEqual(len(response.json), 2)

        # Sync with empty list (remove all)
        response = self.put(url, [])
        self.assert200(response)
        self.assertEqual(len(response.json), 0)

        # Verify partial_editor can no longer edit
        self.login(self.partial_editor_user)
        data = self.dataset_assigned.to_dict()
        data["description"] = "should fail now"
        response = self.put(url_for("api.dataset", dataset=self.dataset_assigned), data)
        self.assert403(response)

    def test_editor_cannot_manage_assignments(self):
        """Only admins can manage assignments, not editors."""
        self.login(self.editor_user)
        response = self.put(
            url_for(
                "api.member_assignments",
                org=self.org,
                user=self.partial_editor_user,
            ),
            [{"class": "Dataset", "id": str(self.dataset_assigned.id)}],
        )
        self.assert403(response)

    def test_cannot_assign_object_from_another_org(self):
        """Cannot assign an object that doesn't belong to the organization."""
        other_org = OrganizationFactory()
        other_dataset = DatasetFactory(organization=other_org)

        self.login(self.admin_user)
        response = self.put(
            url_for(
                "api.member_assignments",
                org=self.org,
                user=self.partial_editor_user,
            ),
            [{"class": "Dataset", "id": str(other_dataset.id)}],
        )
        self.assert400(response)

    def test_malformed_assignments_payload_is_rejected(self):
        """A payload that isn't a list of {class, id} objects returns 400, not 500."""
        self.login(self.admin_user)
        url = url_for(
            "api.member_assignments",
            org=self.org,
            user=self.partial_editor_user,
        )

        for payload in (
            # Double-encoded JSON: iterating the string yields characters
            f'[{{"class": "Dataset", "id": "{self.dataset_assigned.id}"}}]',
            # A single object instead of a list: iterating a dict yields keys
            {"class": "Dataset", "id": str(self.dataset_assigned.id)},
            # A list of ids instead of a list of objects
            [str(self.dataset_assigned.id)],
            42,
        ):
            response = self.put(url, payload)
            self.assert400(response)

        assert not list(assignments_for(self.org.reload(), self.partial_editor_user))

    def test_assignment_with_invalid_id_is_rejected(self):
        """An id that isn't a valid ObjectId returns 400, not 500."""
        self.login(self.admin_user)
        response = self.put(
            url_for(
                "api.member_assignments",
                org=self.org,
                user=self.partial_editor_user,
            ),
            [{"class": "Dataset", "id": "not-an-object-id"}],
        )
        self.assert400(response)

    def test_cannot_assign_to_non_partial_editor(self):
        """Cannot assign objects to members who are not partial_editors."""
        self.login(self.admin_user)
        response = self.put(
            url_for(
                "api.member_assignments",
                org=self.org,
                user=self.editor_user,
            ),
            [{"class": "Dataset", "id": str(self.dataset_assigned.id)}],
        )
        self.assert400(response)

    def test_removing_member_cleans_up_assignments(self):
        """When a partial_editor is removed from the org, their assignments are deleted."""
        self.assign_dataset_to_partial_editor()

        self.login(self.admin_user)

        # Remove the partial_editor from the org
        response = self.delete(url_for("api.member", org=self.org, user=self.partial_editor_user))
        self.assert204(response)

        # Verify assignments are cleaned up
        response = self.get(url_for("api.organization_assignments", org=self.org))
        self.assert200(response)
        self.assertEqual(len(response.json), 0)


class InvitationGrantsTest(APITestCase):
    def setUp(self):
        super().setUp()
        self.admin_user = UserFactory()
        self.org = OrganizationFactory(admins=[self.admin_user])
        self.dataset1 = DatasetFactory(organization=self.org)
        self.dataset2 = DatasetFactory(organization=self.org)

    def test_invite_partial_editor_with_grants_then_accept(self):
        invited_user = UserFactory()
        self.login(self.admin_user)
        grants = [
            {"scope": f"dataset:{self.dataset1.id}", "role": "editor"},
            {"scope": f"dataset:{self.dataset2.id}", "permission": "dataset:update"},
        ]
        response = self.post(
            url_for("api.invite_member", org=self.org),
            {
                "user": str(invited_user.id),
                "grants": grants,
            },
        )
        self.assert201(response)
        assert response.json["grants"] == grants

        # Accept the invitation
        invitation_id = response.json["id"]
        self.login(invited_user)
        response = self.post(url_for("api.accept_org_invitation", id=invitation_id))
        self.assert200(response)

        # Verify assignments were created
        assignments = assignments_for(self.org.reload(), invited_user)
        self.assertEqual({a.subject for a in assignments}, {self.dataset1})
        event = MemberPermissionsChanged.objects.get(related_to=invited_user)
        assert {item["scope"] for item in event.extras["added"]} == {
            f"dataset:{self.dataset1.id}",
            f"dataset:{self.dataset2.id}",
        }

        # Verify partial_editor can edit assigned datasets
        url = url_for("api.dataset", dataset=self.dataset2.id)
        self.assert200(self.put(url, {"description": "updated by partial editor"}))
        self.assert403(self.delete(url))

    def test_invite_rejects_obsolete_assignments(self):
        invited_user = UserFactory()
        self.login(self.admin_user)
        response = self.post(
            url_for("api.invite_member", org=self.org),
            {
                "user": str(invited_user.id),
                "assignments": [{"class": "Dataset", "id": str(self.dataset1.id)}],
            },
        )
        self.assert400(response)

    def test_invite_with_grants_from_other_org(self):
        """Cannot assign objects from another organization."""
        invited_user = UserFactory()
        other_org = OrganizationFactory()
        other_dataset = DatasetFactory(organization=other_org)

        self.login(self.admin_user)
        response = self.post(
            url_for("api.invite_member", org=self.org),
            {
                "user": str(invited_user.id),
                "grants": [{"scope": f"dataset:{other_dataset.id}", "role": "editor"}],
            },
        )
        self.assert400(response)

    def test_invite_without_grants(self):
        invited_user = UserFactory()
        self.login(self.admin_user)
        response = self.post(
            url_for("api.invite_member", org=self.org),
            {
                "user": str(invited_user.id),
            },
        )
        self.assert201(response)
        assert response.json["grants"] == []

    def test_editor_invitation_with_organization_permission(self):
        invited = UserFactory()
        self.login(self.admin_user)
        grant = {"scope": f"organization:{self.org.id}", "permission": "organization:update"}
        response = self.post(
            url_for("api.invite_member", org=self.org),
            {"user": str(invited.id), "grants": [grant]},
        )
        self.assert201(response)
        self.login(invited)
        self.assert200(self.post(url_for("api.accept_org_invitation", id=response.json["id"])))
        (held,) = self.org.reload().member(invited).grants
        assert held.target == self.org.id and held.permission == Action.UPDATE_ORGANIZATION

    def test_list_invitations_includes_grants(self):
        invited_user = UserFactory()
        invitation = MembershipRequest(
            kind="invitation",
            user=invited_user,
            created_by=self.admin_user,
            grants=[Grant.editor(self.dataset1)],
        )
        self.org.requests.append(invitation)
        self.org.save()

        self.login(invited_user)
        response = self.get(url_for("api.my_org_invitations"))
        self.assert200(response)
        self.assertEqual(len(response.json), 1)
        assert response.json[0]["grants"] == [
            {"scope": f"dataset:{self.dataset1.id}", "role": "editor"}
        ]

    def test_accept_invitation_skips_deleted_subjects(self):
        """If a dataset is deleted between invitation and acceptance, the assignment is skipped."""
        invited_user = UserFactory()
        invitation = MembershipRequest(
            kind="invitation",
            user=invited_user,
            created_by=self.admin_user,
            grants=[Grant.editor(self.dataset1), Grant.editor(self.dataset2)],
        )
        self.org.requests.append(invitation)
        self.org.save()

        self.dataset1.delete()

        self.login(invited_user)
        response = self.post(url_for("api.accept_org_invitation", id=invitation.id))
        self.assert200(response)

        # Only dataset2 should have an assignment
        assignments = assignments_for(self.org.reload(), invited_user)
        self.assertEqual([a.subject for a in assignments], [self.dataset2])

    def test_accept_invitation_skips_transferred_subjects(self):
        """If a dataset is transferred to another org between invitation and acceptance,
        the assignment is skipped."""
        invited_user = UserFactory()
        invitation = MembershipRequest(
            kind="invitation",
            user=invited_user,
            created_by=self.admin_user,
            grants=[Grant.editor(self.dataset1), Grant.editor(self.dataset2)],
        )
        self.org.requests.append(invitation)
        self.org.save()

        other_org = OrganizationFactory()
        self.dataset1.organization = other_org
        self.dataset1.save()

        self.login(invited_user)
        response = self.post(url_for("api.accept_org_invitation", id=invitation.id))
        self.assert200(response)

        assignments = assignments_for(self.org.reload(), invited_user)
        self.assertEqual([a.subject for a in assignments], [self.dataset2])


class AssignmentIntegrityTest(APITestCase):
    """Tests for assignment cleanup on lifecycle events."""

    def setUp(self):
        super().setUp()
        self.admin_user = UserFactory()
        self.partial_editor = UserFactory()
        self.org = OrganizationFactory(admins=[self.admin_user], contributors=[self.partial_editor])
        self.dataset = DatasetFactory(organization=self.org)
        assign(self.partial_editor, self.org, self.dataset)

    def test_transfer_to_other_org_cleans_assignments(self):
        other_admin = UserFactory()
        other_org = OrganizationFactory(admins=[other_admin])
        transfer = TransferFactory(owner=self.org, recipient=other_org, subject=self.dataset)

        login_user(other_admin)
        accept_transfer(transfer)

        assert not list(assignments_for(self.org.reload(), self.partial_editor))
        dataset = self.dataset.reload()
        self.login(self.partial_editor)
        url = url_for("api.dataset", dataset=dataset)
        self.assert403(self.put(url, {"description": "Outside the organization"}))
        dataset.organization = self.org
        dataset.save()
        self.assert403(self.put(url, {"description": "Back in the organization"}))

    def test_transfer_to_user_cleans_assignments(self):
        recipient = UserFactory()
        transfer = TransferFactory(owner=self.org, recipient=recipient, subject=self.dataset)

        login_user(recipient)
        accept_transfer(transfer)

        assert not list(assignments_for(self.org.reload(), self.partial_editor))

    def test_role_changes_preserve_explicit_grants(self):
        other = DatasetFactory(organization=self.org)
        before = self.org.reload().member(self.partial_editor).grants
        self.login(self.admin_user)
        url = url_for("api.member_grants", org=self.org, user=self.partial_editor)
        response = self.post(url, {"role": "editor", "scope": f"organization:{self.org.id}"})
        self.assert201(response)
        self.assert204(self.delete(f"{url}{response.json['id']}/"))
        grants = self.org.reload().member(self.partial_editor).grants
        assert [grant.to_mongo() for grant in grants] == [grant.to_mongo() for grant in before]
        assert MemberPermissionsChanged.objects(related_to=self.partial_editor).count() == 2
        self.logout()
        self.login(self.partial_editor)
        self.assert200(self.put(url_for("api.dataset", dataset=self.dataset), {"title": "Mine"}))
        self.assert403(self.put(url_for("api.dataset", dataset=other), {"title": "Other"}))

    def test_revoking_editor_does_not_leave_automatic_assignments(self):
        editor = UserFactory()
        grant = Grant.organization_role(self.org.id, Role.EDITOR)
        self.org.members.append(Member(user=editor, grants=[grant]))
        self.org.save()
        self.login(editor)
        DatasetFactory(organization=self.org)
        self.login(self.admin_user)
        self.assert204(
            self.delete(url_for("api.member_grant", org=self.org, user=editor, id=grant.id))
        )

        assert not self.org.reload().member(editor).grants
