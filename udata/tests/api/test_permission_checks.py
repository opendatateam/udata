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
from udata.core.user.factories import AdminFactory, UserFactory
from udata.core.visualizations.factories import VisualizationFactory
from udata.features.notifications.constants import MailCadence
from udata.features.transfer.factories import TransferFactory
from udata.harvest.models import VALIDATION_ACCEPTED, HarvestSourceValidation
from udata.harvest.tests.factories import HarvestSourceFactory, MockBackendsMixin
from udata.models import Dataset
from udata.tests.api import PytestOnlyAPITestCase

from .permission_helpers import REMOTE, grant, grantee, key_headers


def visualization_payload():
    data = VisualizationFactory.build().to_dict()
    data["content"]["class"] = data["content"].pop("_cls")
    return data


CREATIONS = {
    "community_resource": (
        "api.community_resources",
        lambda: {**REMOTE, "dataset": str(DatasetFactory().id)},
    ),
    "reuse": ("api.reuses", ReuseFactory.as_dict),
    "dataservice": (
        "api.dataservices",
        lambda: {"title": "API", "base_api_url": "https://example.org"},
    ),
    "topic": ("apiv2.topics_list", lambda: {"name": "T", "description": "d", "tags": ["tag-a"]}),
    "visualization": ("api.visualizations", visualization_payload),
    "post": (
        "api.posts",
        lambda: {
            "name": "Page",
            "headline": "News",
            "kind": "page",
            "body_type": "blocs",
            "blocs": [],
        },
    ),
}


class PermissionChecksTest(MockBackendsMixin, PytestOnlyAPITestCase):
    def test_dataset_update_key_cannot_create_a_dataset(self):
        headers = key_headers(UserFactory(), Action.UPDATE_DATASET)
        response = self.post(url_for("api.datasets"), DatasetFactory.as_dict(), headers=headers)
        assert (response.status_code, Dataset.objects.count()) == (403, 0)

    @pytest.mark.parametrize("kind", CREATIONS)
    def test_org_key_needs_create_and_publishes_for_its_organization(self, kind):
        endpoint, payload = CREATIONS[kind]
        org = OrganizationFactory()
        url, data = url_for(endpoint), payload()
        update = key_headers(org, Action(f"{kind}:update"))
        create = key_headers(org, Action(f"{kind}:create"))
        self.assert403(self.post(url, data, headers=update))
        response = self.post(url, data, headers=create)
        self.assert201(response)
        assert response.json["organization"]["id"] == str(org.id)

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

    def test_personal_key_can_publish_its_own_community_upload_for_an_organization(self):
        user = grantee(Action.UPDATE_COMMUNITY)
        org = OrganizationFactory(editors=[user])
        headers = key_headers(user, Action.CREATE_COMMUNITY, Action.UPDATE_COMMUNITY)
        upload = url_for("api.upload_new_community_resource", dataset=DatasetFactory())
        # Multipart requests bypass perform(), which isolates API key authentication.
        with self.app.app_context():
            response = self.post(
                upload, {"file": (BytesIO(b"aaa"), "test.csv")}, headers=headers, json=False
            )
        self.assert201(response)
        data = {"organization": str(org.id)}
        other = CommunityResourceFactory(owner=UserFactory(), organization=None)
        self.assert400(
            self.put(url_for("api.community_resource", community=other), data, headers=headers)
        )
        url = url_for("api.community_resource", community=response.json["id"])
        published = self.put(url, data, headers=headers)
        self.assert200(published)
        assert published.json["organization"]["id"] == str(org.id)
        assert published.json["owner"] is None

    def test_community_upload_defaults_to_key_organization(self):
        org = OrganizationFactory()
        headers = key_headers(org, Action.CREATE_COMMUNITY)
        url = url_for("api.upload_new_community_resource", dataset=DatasetFactory())
        response = self.post(
            url, {"file": (BytesIO(b"aaa"), "test.csv")}, headers=headers, json=False
        )
        self.assert201(response)
        assert response.json["organization"]["id"] == str(org.id)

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

    def test_discussion_right_does_not_open_drafts(self):
        dataset = DatasetFactory(organization=OrganizationFactory(), private=True)
        self.login(grantee(Action.CLOSE))
        one = self.get(url_for("api.dataset", dataset=dataset)).status_code
        total = self.get(url_for("api.datasets")).json["total"]
        assert (one, total) == (404, 0)

    def test_marking_a_reuse_deleted_requires_delete(self):
        reuse = ReuseFactory(organization=OrganizationFactory())
        url = url_for("api.reuse", reuse=reuse)
        data = {"deleted": "2025-01-01T00:00:00"}
        self.login(grantee(Action.RESTORE_REUSE))
        self.assert403(self.put(url, data))
        assert reuse.reload().deleted is None
        self.login(grantee(Action.DELETE_REUSE))
        self.assert200(self.put(url, data))
        assert reuse.reload().deleted

    def test_resource_right_on_another_org(self):
        user = UserFactory()
        org = OrganizationFactory(editors=[user])
        other = OrganizationFactory(editors=[user])
        headers = key_headers(user, Action.CREATE_RESOURCE, target=org)
        dataset = DatasetFactory(organization=other)
        self.assert403(
            self.post(url_for("api.resources", dataset=dataset), REMOTE, headers=headers)
        )

    def test_key_cannot_set_another_owner(self):
        user, other = UserFactory(), UserFactory()
        data = DatasetFactory.as_dict()
        data["owner"] = str(other.id)
        response = self.post(
            url_for("api.datasets"),
            data,
            headers=key_headers(user, Action.CREATE_DATASET),
        )
        assert (response.status_code, Dataset.objects.count()) == (400, 0)

    def test_moderator_is_a_platform_role(self):
        self.login(AdminFactory())
        org, user = OrganizationFactory(), UserFactory()
        response = self.post(
            url_for("api.user_grants", user=user),
            {"scope": f"organization:{org.id}", "role": "moderator"},
        )
        assert (response.status_code, len(user.reload().grants)) == (400, 0)

    @pytest.mark.parametrize("member", [False, True])
    def test_granting_twice_keeps_one_grant(self, member):
        admin, user = self.login(AdminFactory()), UserFactory()
        org = OrganizationFactory(admins=[admin], readers=[user])
        url = (
            url_for("api.member_grants", org=org, user=user)
            if member
            else url_for("api.user_grants", user=user)
        )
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
        self.login(grantee(action))
        self.assert403(self.delete(url_for(endpoint, **{arg: obj})))

    def test_user_update_does_not_create(self):
        self.login(grantee(Action.UPDATE_USER))
        data = {"first_name": "A", "last_name": "B", "email": "a@example.org"}
        self.assert403(self.post(url_for("api.users"), data))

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

    def test_site_post_creation(self):
        self.login(grantee(Action.CREATE_POST))
        data = {"name": "Article", "headline": "h", "kind": "news", "content": "c"}
        response = self.post(url_for("api.posts"), data)
        self.assert201(response)
        url = url_for("api.post", post=response.json["id"])
        self.assert200(self.get(url))
        listed = self.get(url_for("api.posts", with_drafts=True)).json["data"]
        assert [post["id"] for post in listed] == [response.json["id"]]
        denied = self.put(url, {"name": "Changed"})
        self.assert403(denied)
        assert "post:update" in denied.json["message"]

    def test_unset_private_is_public(self):
        # Topic.private has no default, unlike the other models.
        topic = TopicFactory(organization=OrganizationFactory(), private=None)
        assert topic.reload().private is None
        self.login(grantee(Action.UPDATE_TOPIC))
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

    def test_support_can_change_email_without_reading_it(self):
        target = AdminFactory()
        self.login(grantee(Action.UPDATE_USER, Action.CHANGE_EMAIL_WITHOUT_VERIFICATION))
        data = {"email": "new.address@example.org"}
        response = self.put(url_for("api.user", user=target), data)
        self.assert200(response)
        assert response.json["email"] is None
        assert target.reload().email == data["email"]
        self.assert400(self.put(url_for("api.me"), {"email": "other@example.org"}))

    @pytest.mark.parametrize("can_read", [False, True])
    def test_updating_a_user_does_not_allow_guessing_or_changing_email(self, can_read):
        target = UserFactory()
        original = target.email
        actions = [Action.UPDATE_USER]
        if can_read:
            actions.append(Action.READ_EMAIL)
        self.login(grantee(*actions))
        url = url_for("api.user", user=target)
        if not can_read:
            # A different response for a correct guess would reveal the address.
            self.assert403(self.put(url, {"email": original}))
        self.assert403(self.put(url, {"email": "other@example.org"}))
        assert target.reload().email == original

    @pytest.mark.parametrize("email", ["hidden", "omitted", "visible"])
    def test_hidden_preferences_survive_update(self, email):
        actions = [Action.UPDATE_USER]
        if email == "visible":
            actions.append(Action.READ_EMAIL)
        self.login(grantee(*actions))
        target = UserFactory(mail_cadence=MailCadence.WEEKLY, notifications_paused=True)
        url = url_for("api.user", user=target)
        data = self.get(url).json
        assert data["email"] == (target.email if email == "visible" else None)
        if email == "omitted":
            del data["email"]
        self.assert200(self.put(url, data))
        assert target.reload().mail_cadence == MailCadence.WEEKLY
        assert target.notifications_paused
        self.assert200(self.put(url, {"notifications_paused": False}))
        assert not target.reload().notifications_paused
        assert target.mail_cadence == MailCadence.WEEKLY

    @pytest.mark.parametrize("action", [Action.DELETE_MESSAGE, Action.DELETE_DISCUSSION])
    def test_delete_comments_requires_both_message_and_thread_deletion(self, action):
        target = UserFactory()
        self.login(grantee(Action.DELETE_USER, action))
        self.assert403(self.delete(url_for("api.user", user=target, delete_comments=True)))
        assert not target.reload().deleted

    def test_search_public_names(self):
        self.login(grantee(Action.LIST_USERS))
        UserFactory(first_name="Zoé", last_name="Martin")
        url = url_for("api.users")
        assert self.get(url, query_string={"q": "@@"}).json["total"] == 0
        assert self.get(url, query_string={"q": "Martin Zoé"}).json["total"] == 1

    @pytest.mark.parametrize("manual_run", [True, False])
    def test_force_run_alone(self, mocker, app, manual_run):
        app.config["HARVEST_ENABLE_MANUAL_RUN"] = manual_run
        launch = mocker.patch("udata.harvest.actions.launch")
        self.login(grantee(Action.FORCE_RUN))
        source = HarvestSourceFactory(
            backend="factory",
            owner=UserFactory(),
            validation=HarvestSourceValidation(state=VALIDATION_ACCEPTED),
        )
        response = self.post(url_for("api.run_harvest_source", source=source))
        self.assert200(response)
        assert response.json["permissions"] == ["harvest_source:force_run"]
        launch.assert_called_once()
        pending = HarvestSourceFactory(backend="factory", owner=UserFactory())
        self.assert400(self.post(url_for("api.run_harvest_source", source=pending)))
        launch.assert_called_once()

    def test_reuse_permissions(self):
        self.login(grantee(Action.UPDATE_REUSE))
        reuse = ReuseFactory(organization=OrganizationFactory())
        assert self.get(url_for("api.reuse", reuse=reuse)).json["permissions"] == ["reuse:update"]

    def test_organization_reference_uses_the_current_key_permissions(self):
        user = UserFactory()
        org = OrganizationFactory(editors=[user])
        dataset = DatasetFactory(organization=org)
        headers = key_headers(user, Action.CREATE_DATASET, target=org)
        url = url_for("api.dataset", dataset=dataset)
        reference = self.get(url, headers=headers).json["organization"]
        assert reference["permissions"] == ["dataset:create"]
        assert reference["is_member"] is False

    def test_organization_update_and_restore_are_independent(self):
        org = OrganizationFactory(deleted=datetime.now(UTC))
        url = url_for("api.organization", org=org)
        self.login(grantee(Action.UPDATE_ORGANIZATION))
        self.assert410(self.get(url))

        self.login(grantee(Action.RESTORE_ORGANIZATION))
        assert self.get(url).json["permissions"] == ["organization:restore"]
        self.assert403(self.put(url, {"deleted": None, "name": "Other"}))
        self.assert200(self.put(url, {"deleted": None}))
        assert org.reload().deleted is None

    def test_my_platform_permissions_exclude_memberships(self):
        user = self.login(grantee(Action.UPDATE_TOPIC))
        OrganizationFactory(admins=[user])
        assert self.get(url_for("api.me")).json["platform_permissions"] == ["topic:update"]
        assert "platform_permissions" not in self.get(url_for("api.user", user=user)).json

    def test_refusal_names_the_missing_permission(self):
        self.login(grantee(Action.UPDATE_REUSE))
        url = url_for("api.reuse", reuse=ReuseFactory())
        response = self.put(url, {"title": "Corrected", "private": True})
        self.assert403(response)
        assert Action.REUSE_VISIBILITY in response.json["message"]

    def test_refused_request(self):
        admin = self.login()
        refused = MembershipRequest(user=UserFactory(), status="refused")
        org = OrganizationFactory(admins=[admin], requests=[refused])
        self.assert400(self.post(url_for("api.accept_membership", org=org, id=refused.id)))

    @pytest.mark.parametrize("removal", ["member", "grant"])
    def test_transferred_target_does_not_block_removal(self, removal):
        manager = self.login()
        user = UserFactory()
        org = OrganizationFactory(admins=[manager], editors=[user])
        target = DatasetFactory(organization=org)
        dormant = grant(Action.UPDATE_DATASET, target)
        org.member(user).grants = [dormant]
        org.save()
        target.organization = OrganizationFactory()
        target.save()
        if removal == "member":
            url = url_for("api.member", org=org, user=user)
        else:
            url = url_for("api.member_grant", org=org, user=user, id=dormant.id)
        self.assert204(self.delete(url))

    def test_service_key_activity(self):
        manager = self.login()
        org = OrganizationFactory(admins=[manager])
        grants = [{"scope": f"organization:{org.id}", "permission": "dataset:update"}]
        token = self.post(
            url_for("api.api_tokens"), {"organization": str(org.id), "grants": grants}
        ).json
        self.assert204(self.delete(url_for("api.api_token", api_token=token["id"])))
        feed = url_for("api.activity", organization=org.id)
        items = self.get(feed).json["data"]
        keys = {"api_token:created", "api_token:revoked"}
        assert keys <= {item["key"] for item in items}
        assert token["token"] not in str(items)
        self.logout()
        assert not keys.intersection(item["key"] for item in self.get(feed).json["data"])
