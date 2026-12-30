from datetime import UTC, datetime, timedelta

import pytest
from bson import ObjectId
from flask import url_for
from flask_security.utils import set_request_attr

from udata.auth.grants import Action, Grant, Role, Scope
from udata.core.api_token.models import ApiToken
from udata.core.contact_point.models import ContactPoint
from udata.core.dataset.factories import DatasetFactory
from udata.core.discussions.factories import DiscussionFactory, MessageDiscussionFactory
from udata.core.organization.factories import OrganizationFactory
from udata.core.post.factories import PostFactory
from udata.core.topic.factories import TopicFactory
from udata.core.user.factories import AdminFactory, UserFactory
from udata.models import Dataset
from udata.tests.api import PytestOnlyAPITestCase
from udata.tests.helpers import capture_mails

from .permission_helpers import REMOTE, grantee, key_headers, token_key


class KeysTest(PytestOnlyAPITestCase):
    def issue_key(self, user, *permissions, owner=None, scope="platform", role=None):
        self.login(user)
        grants = [{"scope": scope, "permission": p} for p in permissions]
        if role:
            grants.append({"scope": scope, "role": role})
        response = self.post(
            url_for("api.api_tokens"), {**(owner or {"owner": str(user.id)}), "grants": grants}
        )
        self.assert201(response)
        self.logout()
        return {"X-API-KEY": response.json["token"]}

    def test_personal_key_authenticates_only_for_requested_actions(self):
        user = UserFactory()
        headers = self.issue_key(user, "me:read")
        me = url_for("api.me")
        response = self.get(me, headers=headers)
        self.assert200(response)
        assert response.json["id"] == str(user.id)
        self.assert403(self.put(me, {"first_name": "Denied"}, headers=headers))
        self.assert403(self.delete(me, headers=headers))
        self.assert403(self.post(url_for("api.organizations"), {}, headers=headers))
        self.assert403(
            self.post(url_for("api.user_followers", id=UserFactory().id), headers=headers)
        )
        self.assert403(self.get(url_for("api.notifications"), headers=headers))
        self.assert403(self.get(url_for("api.api_tokens", owner=str(user.id)), headers=headers))
        self.assert401(self.get(me))

    def test_personal_key_can_edit_profile_follow_and_create_an_organization(self):
        user = UserFactory()
        headers = self.issue_key(user, "me:update", "follow:manage", "organization:create")
        response = self.put(url_for("api.me"), {"first_name": "Alice"}, headers=headers)
        self.assert200(response)
        assert response.json["email"] is None
        assert user.reload().first_name == "Alice"
        self.assert201(
            self.post(url_for("api.user_followers", id=UserFactory().id), headers=headers)
        )
        self.assert201(
            self.post(
                url_for("api.organizations"),
                {"name": "Org", "description": "Test organization"},
                headers=headers,
            )
        )

    def test_personal_key_can_participate_without_moderating(self):
        user = UserFactory()
        headers = self.issue_key(user, "discussion:participate")
        dataset = DatasetFactory()
        data = {
            "title": "Question",
            "comment": "Hello",
            "subject": {"class": "Dataset", "id": dataset.id},
        }
        self.assert201(self.post(url_for("api.discussions"), data, headers=headers))
        discussion = self.discussion(dataset)
        url = url_for("api.discussion", id=discussion.id)
        self.assert200(self.post(url, {"comment": "Reply"}, headers=headers))
        assert discussion.reload().discussion[-1].posted_by == user
        self.assert403(self.post(url, {"close": True}, headers=headers))

    def test_personal_resource_key_cannot_act_as_its_holder(self):
        user = UserFactory()
        headers = self.issue_key(user, "resource:replace")
        self.assert403(self.get(url_for("api.me"), headers=headers))
        self.assert403(self.put(url_for("api.me"), {"first_name": "Denied"}, headers=headers))
        self.assert403(self.get(url_for("api.user_grants", user=user), headers=headers))
        discussion = self.discussion(DatasetFactory(owner=user))
        url = url_for("api.discussion", id=discussion.id)
        self.assert403(self.post(url, {"comment": "Denied"}, headers=headers))
        org = OrganizationFactory(editors=[user])
        self.assert403(self.get(url_for("api.member_grants", org=org, user=user), headers=headers))

    def test_personal_key_can_close_without_participating(self):
        user = UserFactory()
        discussion = self.discussion(DatasetFactory(owner=user))
        headers = self.issue_key(user, "discussion:close")
        url = url_for("api.discussion", id=discussion.id)
        self.assert403(self.post(url, {"close": True, "comment": "Denied"}, headers=headers))
        self.assert200(self.post(url, {"close": True}, headers=headers))
        assert discussion.reload().closed_by == user

    def test_personal_key_cannot_create_another_key(self):
        user = UserFactory()
        headers = self.issue_key(user, "me:read_tokens")
        self.assert200(self.get(url_for("api.api_tokens", owner=str(user.id)), headers=headers))
        self.assert401(
            self.post(url_for("api.api_tokens"), {"owner": str(user.id)}, headers=headers)
        )

    def test_owner_is_required_and_cannot_name_another_user(self):
        user = self.login(AdminFactory())
        url = url_for("api.api_tokens")
        for selectors in (
            {},
            {"organization": "invalid"},
            {"owner": f"user:{user.id}"},
            {"platform": False},
            {"owner": str(user.id), "organization": str(OrganizationFactory().id)},
            {"owner": str(user.id), "platform": True},
        ):
            self.assert400(self.get(url_for("api.api_tokens", **selectors)))
            self.assert400(self.post(url, selectors))
        other = str(UserFactory().id)
        self.assert403(self.get(url_for("api.api_tokens", owner=other)))
        self.assert403(self.post(url, {"owner": other}))
        assert not ApiToken.objects.count()

    @pytest.mark.parametrize("data", [{}, {"grants": []}], ids=["omitted", "empty"])
    def test_service_keys_require_grants(self, data):
        user = self.login(AdminFactory())
        org = OrganizationFactory(admins=[user])
        url = url_for("api.api_tokens")
        for selector in ({"platform": True}, {"organization": str(org.id)}):
            self.assert400(self.post(url, {**selector, **data}))
        assert not ApiToken.objects.count()

    def test_personal_key_without_grants_inherits_permissions_until_revoked(self):
        user = self.login(AdminFactory())
        url = url_for("api.api_tokens")
        created = self.post(url, {"owner": str(user.id)})
        self.assert201(created)
        assert created.json["inherit_permissions"] is True
        assert created.json["owner"]["id"] == str(user.id)
        listed = self.get(url_for("api.api_tokens", owner=str(user.id))).json
        assert [item["id"] for item in listed] == [created.json["id"]]
        assert "token" not in listed[0]
        revoke = url_for("api.api_token", api_token=created.json["id"])
        self.assert204(self.delete(revoke))
        self.assert410(self.delete(revoke))

    def test_key_manager_key_can_list_but_cannot_revoke(self):
        org = OrganizationFactory()
        headers = key_headers(org, Action.MANAGE_KEYS)
        self.assert200(
            self.get(url_for("api.api_tokens", organization=str(org.id)), headers=headers)
        )
        for target in [OrganizationFactory(), org]:
            token, _ = token_key(target, Action.UPDATE_DATASET)
            url = url_for("api.api_token", api_token=token.id)
            self.assert403(self.delete(url, headers=headers))
            assert token.reload().revoked_at is None

    @pytest.mark.options(SECURITY_FRESHNESS_GRACE_PERIOD=timedelta(0))
    def test_revoking_keys_requires_a_fresh_session(self):
        user = self.login()
        org = OrganizationFactory(admins=[user])
        personal, _ = ApiToken.generate(user)
        service, _ = token_key(org, Action.UPDATE_DATASET)
        set_request_attr("fs_paa", 0)
        self.assert401(self.delete(url_for("api.api_token", api_token=personal.id)))
        self.assert401(self.delete(url_for("api.api_token", api_token=service.id)))
        assert personal.reload().revoked_at is service.reload().revoked_at is None

    def discussion(self, subject):
        author = UserFactory()
        message = MessageDiscussionFactory(posted_by=author)
        return DiscussionFactory(subject=subject, user=author, discussion=[message])

    def test_key_can_close_discussion_without_posting_as_a_user(self):
        org = OrganizationFactory()
        discussion = self.discussion(DatasetFactory(organization=org))
        url = url_for("api.discussion", id=discussion.id)
        headers = key_headers(org, Action.CLOSE)
        self.assert403(self.post(url, {"comment": "Reply"}, headers=headers))
        with capture_mails() as mails:
            self.assert200(self.post(url, {"close": True}, headers=headers))
        assert discussion.reload().closed
        assert discussion.closed_by_organization == org
        assert mails and all(org.name in mail.body for mail in mails)

    def test_platform_key_rejects_misspelled_expiration(self):
        self.login(AdminFactory())
        data = {
            "platform": True,
            "grants": [{"scope": "platform", "permission": "resource:write_checks"}],
            "expire_at": "2027-01-01",
        }
        self.assert400(self.post(url_for("api.api_tokens"), data))
        assert ApiToken.objects.count() == 0

    def test_missing_owner_cannot_issue_a_platform_key(self):
        with pytest.raises(TypeError, match="Scope.PLATFORM"):
            ApiToken.generate(None, grants=[Grant(scope=Scope.PLATFORM, permission=Action.CLOSE)])

    def test_platform_key_closes_a_discussion_without_an_author(self):
        discussion = self.discussion(DatasetFactory())
        headers = key_headers(Scope.PLATFORM, Action.CLOSE)
        url = url_for("api.discussion", id=discussion.id)
        with capture_mails() as mails:
            self.assert200(self.post(url, {"close": True}, headers=headers))
        assert mails and not any("None." in mail.body for mail in mails)

    @pytest.mark.parametrize("personal", [True, False], ids=["personal", "platform"])
    def test_site_post_creation_key_reads_the_drafts_of_its_holder(self, personal):
        holder = grantee(Action.CREATE_POST)
        PostFactory(published=None)
        draft = PostFactory(published=None, owner=holder)
        headers = key_headers(holder if personal else Scope.PLATFORM, Action.CREATE_POST)
        listed = self.get(url_for("api.posts", with_drafts=True), headers=headers)
        self.assert200(listed)
        assert [post["id"] for post in listed.json["data"]] == ([str(draft.id)] if personal else [])
        read = self.get(url_for("api.post", post=draft.id), headers=headers)
        self.assertStatus(read, 200 if personal else 404)

    def test_organization_key_writes_the_extras_of_its_organization(self):
        org = OrganizationFactory()
        headers = key_headers(org, Action.UPDATE_ORGANIZATION)
        url = url_for("apiv2.organization_extras", org=org)
        self.assert200(self.put(url, {"key": "value"}, headers=headers))
        assert org.reload().extras == {"key": "value"}
        self.assert204(self.delete(url, ["key"], headers=headers))
        other = url_for("apiv2.organization_extras", org=OrganizationFactory())
        self.assert403(self.put(other, {"key": "value"}, headers=headers))

    def test_contact_permissions_are_independent_and_scoped(self):
        manager = UserFactory()
        org = OrganizationFactory(admins=[manager])
        scope = f"organization:{org.id}"
        headers = self.issue_key(
            manager, "contact_point:create", owner={"organization": str(org.id)}, scope=scope
        )
        contacts = url_for("api.contact_points")
        data = {"name": "Support", "email": "support@example.org", "role": "contact"}
        created = self.post(contacts, data, headers=headers)
        self.assert201(created)
        point = ContactPoint.objects.get(id=created.json["id"])
        assert point.organization == org
        self.assert200(self.post(contacts, dict(data, organization=str(org.id)), headers=headers))
        self.assert400(
            self.post(
                contacts, dict(data, organization=str(OrganizationFactory().id)), headers=headers
            )
        )
        detail = url_for("api.contact_point", contact_point=point)
        self.assert403(self.put(detail, {"name": "Other"}, headers=headers))
        self.assert403(self.delete(detail, headers=headers))
        update = key_headers(org, Action.UPDATE_CONTACT, target=point)
        self.assert200(self.put(detail, {"name": "Other"}, headers=update))
        self.assert403(self.delete(detail, headers=update))
        self.assert204(self.delete(detail, headers=key_headers(org, Action.DELETE_CONTACT)))

    def test_platform_key_needs_each_user_permission(self):
        headers = self.issue_key(AdminFactory(), "user:list", owner={"platform": True})
        users = url_for("api.users")
        self.assert200(self.get(users, headers=headers))
        self.assert403(self.post(users, {}, headers=headers))
        self.assert403(self.get(url_for("api.me"), headers=headers))
        self.assert403(
            self.post(url_for("api.api_tokens"), {"owner": str(UserFactory().id)}, headers=headers)
        )

    def test_personal_key_loses_delegated_platform_permission(self):
        user = grantee(Action.LIST_USERS)
        headers = self.issue_key(user, "user:list")
        self.assert200(self.get(url_for("api.users"), headers=headers))
        user.update(set__grants=[])
        self.assert403(self.get(url_for("api.users"), headers=headers))

    def test_organization_key_can_only_edit_its_own_profile(self):
        org = OrganizationFactory()
        headers = key_headers(org, Action.UPDATE_ORGANIZATION)
        url = url_for("api.organization", org=org)
        self.assert200(self.put(url, {"name": "Updated"}, headers=headers))
        self.assert403(self.delete(url_for("api.organization", org=org.reload()), headers=headers))
        self.assert403(
            self.put(
                url_for("api.organization", org=OrganizationFactory()),
                {"name": "Other"},
                headers=headers,
            )
        )

    def test_organization_keys_can_request_and_accept_transfers(self):
        source, target = OrganizationFactory(), OrganizationFactory()
        dataset = DatasetFactory(organization=source)
        data = {
            "subject": {"class": "Dataset", "id": str(dataset.id)},
            "recipient": {"class": "Organization", "id": str(target.id)},
            "comment": "Handover",
        }
        request = self.post(
            url_for("api.transfers"), data, headers=key_headers(source, Action.TRANSFER)
        )
        self.assert201(request)
        url = url_for("api.transfer", id=request.json["id"])
        self.assert403(
            self.post(url, {"response": "accept"}, headers=key_headers(source, Action.RESPOND))
        )
        self.assert200(
            self.post(url, {"response": "accept"}, headers=key_headers(target, Action.RESPOND))
        )
        assert dataset.reload().organization == target

    def test_platform_permission_follows_promotion_within_its_action(self):
        user = UserFactory()
        headers = self.issue_key(user, "dataset:delete")
        url = url_for("api.dataset", dataset=DatasetFactory().id)
        self.assert403(self.delete(url, headers=headers))
        user.update(push__grants=Grant(scope=Scope.PLATFORM, role=Role.SYSADMIN))
        assert user.reload().sysadmin
        self.assert403(self.put(url, {"title": "Changed"}, headers=headers))
        self.assert204(self.delete(url, headers=headers))
        self.assert204(
            self.delete(
                url_for("api.dataset", dataset=DatasetFactory(owner=user).id), headers=headers
            )
        )

    def test_last_target_purge_does_not_restore_personal_key_rights(self):
        user = UserFactory()
        dataset = DatasetFactory(owner=user)
        token, headers = token_key(user, Action.UPDATE_DATASET, target=dataset)
        dataset.delete()
        assert not token.reload().inherit_permissions
        assert not token.grants
        other = url_for("api.dataset", dataset=DatasetFactory(owner=user).id)
        self.assert403(self.delete(other, headers=headers))

    def test_inaccessible_draft_and_missing_key_target_are_indistinguishable(self):
        self.login()
        draft = DatasetFactory(private=True)
        url = url_for("api.api_tokens")
        for target in (ObjectId(), draft.id):
            grant = {"scope": f"dataset:{target}", "permission": "dataset:update"}
            response = self.post(url, {"owner": str(self.user.id), "grants": [grant]})
            self.assert400(response)
            assert response.json["message"] == f"Invalid target dataset:{target}"

    def test_sysadmin_key_keeps_its_explicit_limits(self):
        headers = self.issue_key(AdminFactory(), "dataset:update")
        url = url_for("api.dataset", dataset=DatasetFactory().id)
        self.assert200(self.put(url, {"title": "Correction"}, headers=headers))
        self.assert403(self.delete(url, headers=headers))

    def test_invalid_key_fails_even_with_a_session(self):
        self.login()
        self.assert401(self.get(url_for("api.datasets"), headers={"X-API-KEY": "invalid"}))

    def test_user_scope_excludes_organizations_even_for_sysadmins(self):
        alice = AdminFactory()
        org = OrganizationFactory(editors=[alice])
        own = DatasetFactory(owner=alice, private=True)
        others = [DatasetFactory(organization=org, private=True), DatasetFactory(private=True)]
        headers = self.issue_key(
            alice, "dataset:update", "dataset:create", scope=f"user:{alice.id}"
        )
        url = url_for("api.datasets")
        drafts = self.get(url, headers=headers)
        assert [row["id"] for row in drafts.json["data"]] == [str(own.id)]
        self.assert201(self.post(url, DatasetFactory.as_dict(), headers=headers))
        payload = {"title": "Changed"}
        self.assert200(self.put(url_for("api.dataset", dataset=own), payload, headers=headers))
        for dataset in others:
            dataset.update(set__private=False)
            self.assert403(
                self.put(url_for("api.dataset", dataset=dataset), payload, headers=headers)
            )

    def test_personal_contributor_key_can_only_create_in_its_own_catalogue(self):
        alice = UserFactory()
        org = OrganizationFactory(editors=[alice])
        headers = self.issue_key(alice, scope=f"user:{alice.id}", role="contributor")

        datasets = url_for("api.datasets")
        created = self.post(datasets, DatasetFactory.as_dict(), headers=headers)
        self.assert201(created)
        assert created.json["owner"]["id"] == str(alice.id)
        url = url_for("api.dataset", dataset=created.json["id"])
        self.assert403(self.put(url, {"title": "Changed"}, headers=headers))
        data = DatasetFactory.as_dict()
        data["organization"] = str(org.id)
        self.assert400(self.post(datasets, data, headers=headers))
        assert not Dataset.objects(organization=org).count()

    def test_personal_editor_key_is_limited_to_its_owner(self):
        alice = UserFactory()
        org = OrganizationFactory(editors=[alice])
        headers = self.issue_key(alice, scope=f"user:{alice.id}", role="editor")
        own = url_for("api.dataset", dataset=DatasetFactory(owner=alice))
        other = url_for("api.dataset", dataset=DatasetFactory(organization=org))
        self.assert204(self.delete(own, headers=headers))
        self.assert403(self.delete(other, headers=headers))

    def test_personal_editor_key_requires_every_action_on_the_target(self):
        dataset = DatasetFactory()
        self.login(grantee(Action.UPDATE_DATASET, target=dataset))
        grant = {"scope": f"dataset:{dataset.id}", "role": "editor"}
        response = self.post(
            url_for("api.api_tokens"), {"owner": str(self.user.id), "grants": [grant]}
        )
        self.assert403(response)
        message = response.json["message"]
        assert grant["scope"] in message
        assert "dataset:delete" in message and "resource:delete" in message
        assert "dataset:update" not in message

    def test_user_scope_requires_rights_on_that_owner(self):
        alice = self.login()
        bob = UserFactory()
        url = url_for("api.api_tokens")
        grant = {"scope": f"user:{bob.id}", "permission": "dataset:update"}
        self.assert403(self.post(url, {"owner": str(alice.id), "grants": [grant]}))
        grant["scope"] = f"user:{alice.id}"
        self.assert201(self.post(url, {"owner": str(alice.id), "grants": [grant]}))

    def test_user_scope_key_loses_delegated_access_on_revocation(self):
        alice = UserFactory()
        bob = grantee(Action.UPDATE_DATASET, target=alice)
        headers = self.issue_key(bob, "dataset:update", scope=f"user:{alice.id}")
        url = url_for("api.dataset", dataset=DatasetFactory(owner=alice).id)
        self.assert200(self.put(url, {"title": "Before"}, headers=headers))
        bob.update(set__grants=[])
        self.assert403(self.put(url, {"title": "After"}, headers=headers))
        own = url_for("api.dataset", dataset=DatasetFactory(owner=bob))
        self.assert403(self.put(own, {"title": "After"}, headers=headers))

    def test_personal_key_on_own_catalogue(self):
        user = UserFactory()
        headers = self.issue_key(user, "dataset:update")
        own = url_for("api.dataset", dataset=DatasetFactory(owner=user))
        other = url_for("api.dataset", dataset=DatasetFactory())
        self.assert200(self.put(own, {"title": "Updated"}, headers=headers))
        self.assert403(self.put(other, {"title": "Denied"}, headers=headers))

    def test_scoped_key_with_session_is_rejected(self):
        self.login()
        headers = key_headers(OrganizationFactory(), Action.UPDATE_DATASET)
        self.assert400(self.get(url_for("api.datasets"), headers=headers))

    def test_key_lists_only_authorized_private_topics(self):
        org = OrganizationFactory()
        topic = TopicFactory(organization=org, private=True)
        TopicFactory(private=True)
        headers = key_headers(org, Action.UPDATE_TOPIC)
        response = self.get(url_for("apiv2.topics_list", private="true"), headers=headers)
        self.assert200(response)
        assert [item["id"] for item in response.json["data"]] == [str(topic.id)]

    def test_org_admin_cannot_revoke_key_of_another_org(self):
        admin = self.login()
        mine = OrganizationFactory(admins=[admin])
        token, _ = token_key(OrganizationFactory(), Action.UPDATE_DATASET)
        url = url_for("api.api_token", api_token=token.id, organization=str(mine.id))
        self.assert403(self.delete(url))
        assert token.reload().revoked_at is None

    def test_platform_admin_cannot_revoke_another_users_personal_key(self):
        self.login(AdminFactory())
        token, _ = ApiToken.generate(UserFactory())
        self.assert404(self.delete(url_for("api.api_token", api_token=token.id)))
        assert token.reload().revoked_at is None

    @pytest.mark.parametrize(
        "change",
        [{"set__active": False}, {"set__deleted": datetime.now(UTC)}],
        ids=["disabled", "deleted"],
    )
    def test_scoped_key_stops_working_when_user_loses_access(self, change):
        user = UserFactory()
        dataset = DatasetFactory(owner=user)
        headers = key_headers(user, Action.UPDATE_DATASET, target=dataset)
        url = url_for("api.dataset", dataset=dataset.id)
        self.assert200(self.put(url, {"title": "Before"}, headers=headers))
        user.update(**change)
        self.assert401(self.put(url, {"title": "After"}, headers=headers))
        assert dataset.reload().title == "Before"

    def test_personal_key_loses_access_when_leaving_its_target_organization(self):
        user = UserFactory()
        target, other = OrganizationFactory.create_batch(2, editors=[user])
        dataset = DatasetFactory(organization=target)
        headers = key_headers(user, Action.UPDATE_DATASET, target=target)
        url = url_for("api.dataset", dataset=dataset)
        self.assert200(self.put(url, {"description": "Before"}, headers=headers))
        target.update(set__members=[])
        assert other.reload().is_member(user)
        self.assert403(self.put(url, {"description": "After"}, headers=headers))
        assert dataset.reload().description == "Before"

    def test_key_limited_to_a_dataset_does_not_borrow_another_subject(self):
        lost, kept = DatasetFactory(org=True), DatasetFactory()
        user = grantee(Action.UPDATE_DATASET, target=kept)
        headers = key_headers(user, Action.UPDATE_DATASET, target=lost)
        for dataset in (lost, kept):
            url = url_for("api.dataset", dataset=dataset)
            self.assert403(self.put(url, {"title": "Denied"}, headers=headers))

    def assert_only_initial_resources(self, org, headers=None, **fields):
        headers = headers or {}
        data = DatasetFactory.as_dict(resources=[REMOTE]) | fields
        response = self.post(url_for("api.datasets"), data, headers=headers)
        self.assert201(response)
        dataset = Dataset.objects.get(id=response.json["id"])
        assert dataset.organization == org
        self.assert403(
            self.post(url_for("api.resources", dataset=dataset), REMOTE, headers=headers)
        )
        assert [resource.url for resource in dataset.reload().resources] == [REMOTE["url"]]

    def test_contributor_key_allows_only_initial_resources(self):
        user = UserFactory()
        org = OrganizationFactory(contributors=[user])
        headers = key_headers(user, Action.CREATE_DATASET, target=org)
        self.assert_only_initial_resources(org, headers, organization=str(org.id))

    def test_create_grant_allows_only_initial_resources(self):
        org = OrganizationFactory()
        self.login(grantee(Action.CREATE_DATASET, target=org))
        self.assert_only_initial_resources(org, organization=str(org.id))

    def test_organization_key_allows_only_initial_resources(self):
        org = OrganizationFactory()
        self.assert_only_initial_resources(org, key_headers(org, Action.CREATE_DATASET))

    def test_platform_key_notifies_its_creator(self):
        admin = AdminFactory()
        with capture_mails() as mails:
            self.issue_key(admin, "resource:write_checks", owner={"platform": True})
        assert [mail.recipients for mail in mails] == [[admin.email]]

    def test_deleted_organization_keys_can_be_revoked_before_restoration(self):
        admin = UserFactory()
        org = OrganizationFactory(admins=[admin])
        token, headers = token_key(org, Action.UPDATE_DATASET)
        url = url_for("api.dataset", dataset=DatasetFactory(organization=org).id)
        self.assert200(self.put(url, {"title": "Before deletion"}, headers=headers))
        org.update(set__deleted=datetime.now(UTC))
        self.assert401(self.put(url, {"title": "While deleted"}, headers=headers))

        self.login(admin)
        listed = self.get(url_for("api.api_tokens", organization=str(org.id)))
        self.assert200(listed)
        assert [key["id"] for key in listed.json] == [str(token.id)]
        self.assert204(self.delete(url_for("api.api_token", api_token=token.id)))
        self.logout()

        org.update(unset__deleted=1)
        self.assert401(self.put(url, {"title": "After restoration"}, headers=headers))

    def test_cannot_create_a_key_on_a_deleted_organization(self):
        org = OrganizationFactory(admins=[self.login()], deleted=datetime.now(UTC))
        scope = f"organization:{org.id}"
        grant = {"scope": scope, "permission": "dataset:update"}
        self.assert410(
            self.post(url_for("api.api_tokens"), {"organization": str(org.id), "grants": [grant]})
        )
        assert not ApiToken.objects.count()

    def test_org_key_cannot_target_the_dataset_of_another_org(self):
        org = OrganizationFactory(admins=[self.login()])
        foreign = DatasetFactory(org=True)
        grant = {"scope": f"dataset:{foreign.id}", "permission": "dataset:update"}
        data = {"organization": str(org.id), "grants": [grant]}
        self.assert400(self.post(url_for("api.api_tokens"), data))
        assert not ApiToken.objects.count()

    @pytest.mark.options(
        SECURITY_FRESHNESS=timedelta(hours=24), SECURITY_FRESHNESS_GRACE_PERIOD=timedelta(0)
    )
    def test_service_key_creation_requires_a_fresh_session(self):
        org = OrganizationFactory(admins=[self.login()])
        set_request_attr("fs_paa", 0)
        scope = f"organization:{org.id}"
        grant = {"scope": scope, "permission": "dataset:update"}
        response = self.post(
            url_for("api.api_tokens"), {"organization": str(org.id), "grants": [grant]}
        )
        self.assert401(response)
        assert not ApiToken.objects.count()
        assert response.json["response"]["reauth_required"]


@pytest.mark.options(READ_ONLY_MODE=True)
class ReadOnlyTest(PytestOnlyAPITestCase):
    def test_scoped_key_is_held_by_read_only_mode(self):
        response = self.post(
            url_for("api.datasets"),
            DatasetFactory.as_dict(),
            headers=key_headers(OrganizationFactory(), Action.CREATE_DATASET),
        )
        self.assertStatus(response, 423)
        assert not Dataset.objects.count()
