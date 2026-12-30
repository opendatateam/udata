import json
from datetime import UTC, datetime
from io import BytesIO

import pytest
from flask import url_for

from udata.auth.grants import Action
from udata.core.activity.models import Activity
from udata.core.contact_point.factories import ContactPointFactory
from udata.core.dataset.factories import CommunityResourceFactory, DatasetFactory
from udata.core.organization.factories import OrganizationFactory
from udata.core.organization.models import MembershipRequest
from udata.core.reuse.factories import ReuseFactory
from udata.core.topic.factories import TopicFactory
from udata.core.user.activities import MemberPermissionsChanged
from udata.core.user.factories import UserFactory
from udata.features.transfer.factories import TransferFactory
from udata.harvest.tests.factories import HarvestSourceFactory, MockBackendsMixin
from udata.tests.api import PytestOnlyAPITestCase

from .permission_helpers import REMOTE, grant, grantee


class PermissionChecksTest(MockBackendsMixin, PytestOnlyAPITestCase):
    def test_member_can_add_initial_resources_and_edit_the_dataset_they_create(self):
        org = OrganizationFactory()
        self.login(grantee(Action.CREATE_DATASET, target=org))
        data = DatasetFactory.as_dict(resources=[REMOTE]) | {"organization": str(org.id)}
        response = self.post(url_for("api.datasets"), data)
        self.assert201(response)
        assert [resource["url"] for resource in response.json["resources"]] == [REMOTE["url"]]
        url = url_for("api.dataset", dataset=response.json["id"])
        self.assert200(self.put(url, {"title": "Updated"}))

    def test_reader_cannot_publish_community_resource_for_organization(self):
        user = self.login()
        org = OrganizationFactory(readers=[user])
        dataset = DatasetFactory()
        data = {"organization": str(org.id), "dataset": str(dataset.id)}
        self.assert403(self.post(url_for("api.community_resources"), {**REMOTE, **data}))
        url = url_for("api.upload_new_community_resource", dataset=dataset)
        upload = {"file": (BytesIO(b"aaa"), "test.csv"), "metadata": json.dumps(data)}
        self.assert403(self.post(url, upload, json=False))
        resource = CommunityResourceFactory(owner=user)
        url = url_for("api.community_resource", community=resource)
        self.assert403(self.put(url, {"organization": str(org.id)}))

    def test_member_manager_cannot_change_roles(self):
        manager, target = self.login(), UserFactory()
        org = OrganizationFactory(editors=[manager], contributors=[target])
        org.member(manager).grants = [grant(Action.MEMBERS, org)]
        org.save()
        response = self.post(
            url_for("api.member_grants", org=org, user=target),
            {"scope": f"organization:{org.id}", "role": "editor"},
        )
        assert (response.status_code, org.reload().member(target).roles) == (403, ["contributor"])

    def test_marking_a_reuse_deleted_requires_delete(self):
        reuse = ReuseFactory(organization=OrganizationFactory())
        url = url_for("api.reuse", reuse=reuse)
        data = {"deleted": "2025-01-01T00:00:00"}
        self.login(grantee(Action.RESTORE_REUSE, target=reuse))
        self.assert403(self.put(url, data))
        assert reuse.reload().deleted is None
        self.login(grantee(Action.DELETE_REUSE, target=reuse))
        self.assert200(self.put(url, data))
        assert reuse.reload().deleted

    def test_granting_twice_keeps_one_grant(self):
        admin, user = self.login(), UserFactory()
        org = OrganizationFactory(admins=[admin], readers=[user])
        url = url_for("api.member_grants", org=org, user=user)
        grant = {"scope": f"organization:{org.id}", "permission": "dataset:update"}
        first = self.post(url, grant)
        self.assert201(first)
        second = self.post(url, grant)
        self.assert200(second)
        assert self.get(url).json["grants"] == [first.json] == [second.json]

    @pytest.mark.parametrize(
        "factory,endpoint,arg,action",
        [
            (ContactPointFactory, "api.contact_point", "contact_point", Action.UPDATE_CONTACT),
            (HarvestSourceFactory, "api.harvest_source", "source", Action.UPDATE_SOURCE),
        ],
    )
    def test_update_does_not_allow_deletion(self, factory, endpoint, arg, action):
        obj = factory(organization=OrganizationFactory())
        self.login(grantee(action, target=obj))
        self.assert403(self.delete(url_for(endpoint, **{arg: obj})))

    def test_stranger_cannot_refuse_a_transfer(self):
        owner, recipient = UserFactory(), UserFactory()
        transfer = TransferFactory(
            user=owner,
            owner=owner,
            recipient=recipient,
            subject=DatasetFactory(owner=owner),
            comment="c",
        )
        self.login()
        response = self.post(url_for("api.transfer", id=transfer.id), {"response": "refuse"})
        assert (response.status_code, transfer.reload().status) == (403, "pending")

    def test_unset_private_is_public(self):
        # Topic.private has no default, unlike the other models.
        topic = TopicFactory(organization=OrganizationFactory(), private=None)
        assert topic.reload().private is None
        self.login(grantee(Action.UPDATE_TOPIC, target=topic))
        response = self.put(
            url_for("apiv2.topic", topic=topic), {"name": "Corrected", "private": False}
        )
        self.assert200(response)

    def test_grant_change_is_not_a_public_update(self):
        admin, user = self.login(), UserFactory()
        org = OrganizationFactory(admins=[admin], contributors=[user])
        data = {"scope": f"organization:{org.id}", "permission": "dataset:update"}
        self.assert201(self.post(url_for("api.member_grants", org=org, user=user), data))
        keys = {a.key for a in Activity.objects}
        assert "organization:member_permissions" in keys
        assert MemberPermissionsChanged.objects.get().extras["added"] == [data]
        assert "organization:updated" not in keys

    def test_org_admin_sees_invitation_email(self):
        admin = self.login()
        invitation = MembershipRequest(
            email="invited@example.org", kind="invitation", created_by=UserFactory()
        )
        org = OrganizationFactory(admins=[admin], requests=[invitation])
        response = self.get(url_for("api.request_membership", org=org))
        assert response.json[0]["email"] == "invited@example.org"

    def test_reuse_permissions(self):
        reuse = ReuseFactory(organization=OrganizationFactory())
        self.login(grantee(Action.UPDATE_REUSE, target=reuse))
        assert self.get(url_for("api.reuse", reuse=reuse)).json["permissions"] == ["reuse:update"]

    def test_organization_reference_uses_member_permissions(self):
        org = OrganizationFactory()
        dataset = DatasetFactory(organization=org)
        self.login(grantee(Action.CREATE_DATASET, target=org))
        reference = self.get(url_for("api.dataset", dataset=dataset)).json["organization"]
        assert reference["permissions"] == ["dataset:create"]
        assert reference["is_member"] is True

    def test_organization_update_and_restore_are_independent(self):
        org = OrganizationFactory(deleted=datetime.now(UTC))
        url = url_for("api.organization", org=org)
        self.login(grantee(Action.UPDATE_ORGANIZATION, target=org))
        self.assert403(self.put(url, {"deleted": None}))
        self.login(grantee(Action.RESTORE_ORGANIZATION, target=org))
        assert self.get(url).json["permissions"] == ["organization:restore"]
        self.assert403(self.put(url, {"deleted": None, "name": "Other"}))
        self.assert200(self.put(url, {"deleted": None}))
        assert org.reload().deleted is None

    def test_refusal_names_the_missing_permission(self):
        reuse = ReuseFactory(organization=OrganizationFactory())
        self.login(grantee(Action.UPDATE_REUSE, target=reuse))
        url = url_for("api.reuse", reuse=reuse)
        response = self.put(url, {"title": "Corrected", "private": True})
        self.assert403(response)
        assert Action.REUSE_VISIBILITY in response.json["message"]

    def test_refused_request(self):
        admin = self.login()
        refused = MembershipRequest(user=UserFactory(), status="refused")
        org = OrganizationFactory(admins=[admin], requests=[refused])
        self.assert400(self.post(url_for("api.accept_membership", org=org, id=refused.id)))

    def test_transferred_target_does_not_block_member_removal(self):
        manager = self.login()
        user = UserFactory()
        org = OrganizationFactory(admins=[manager], editors=[user])
        target = DatasetFactory(organization=org)
        org.member(user).grants = [grant(Action.UPDATE_DATASET, target)]
        org.save()
        target.update(set__organization=OrganizationFactory())
        self.assert204(self.delete(url_for("api.member", org=org, user=user)))
