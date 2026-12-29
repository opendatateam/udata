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

from .permission_helpers import grantee, org_key


class KeysTest(PytestOnlyAPITestCase):
    def personal_key(self, user, *permissions):
        self.login(user)
        grants = [{"scope": "platform", "permission": p} for p in permissions]
        response = self.post(url_for("api.api_tokens"), {"owner": "me", "grants": grants})
        self.assert201(response)
        self.logout()
        return {"X-API-KEY": response.json["token"]}

    def test_personal_key_authenticates_only_for_requested_actions(self):
        user = UserFactory()
        headers = self.personal_key(user, "me:read")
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
        self.assert403(self.get(url_for("api.api_tokens", owner="me"), headers=headers))
        self.assert401(self.get(me))

    def test_personal_key_can_edit_profile_follow_and_create_an_organization(self):
        user = UserFactory()
        headers = self.personal_key(user, "me:update", "follow:manage", "organization:create")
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
        headers = self.personal_key(user, "discussion:participate")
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
        headers = self.personal_key(user, "resource:replace")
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
        headers = self.personal_key(user, "discussion:close")
        url = url_for("api.discussion", id=discussion.id)
        self.assert403(self.post(url, {"close": True, "comment": "Denied"}, headers=headers))
        self.assert200(self.post(url, {"close": True}, headers=headers))
        assert discussion.reload().closed_by == user

    def test_personal_key_cannot_create_another_key(self):
        headers = self.personal_key(UserFactory(), "me:read_tokens")
        self.assert200(self.get(url_for("api.api_tokens", owner="me"), headers=headers))
        self.assert401(self.post(url_for("api.api_tokens"), {"owner": "me"}, headers=headers))

    def test_owner_is_required_and_cannot_name_another_user(self):
        self.login(AdminFactory())
        url = url_for("api.api_tokens")
        for owner in (None, "organization:invalid", f"user:{UserFactory().id}", "site"):
            self.assert400(self.get(url_for("api.api_tokens", owner=owner)))
            payload = {"grants": [{"scope": "platform", "permission": "dataset:update"}]}
            if owner is not None:
                payload["owner"] = owner
            self.assert400(self.post(url, payload))
        assert not ApiToken.objects.count()

    def test_only_personal_keys_may_omit_grants(self):
        user = self.login(AdminFactory())
        org = OrganizationFactory(admins=[user])
        url = url_for("api.api_tokens")
        for owner in ("platform", f"organization:{org.id}"):
            self.assert400(self.post(url, {"owner": owner}))
            self.assert400(self.post(url, {"owner": owner, "grants": []}))
        created = self.post(url, {"owner": "me"})
        self.assert201(created)
        assert created.json["inherit_permissions"] is True
        assert created.json["owner"]["id"] == str(user.id)
        listed = self.get(url_for("api.api_tokens", owner="me")).json
        assert [item["id"] for item in listed] == [created.json["id"]]
        assert "token" not in listed[0]
        revoke = url_for("api.api_token", api_token=created.json["id"])
        self.assert204(self.delete(revoke))
        self.assertStatus(self.delete(revoke), 410)

    def test_personal_alias_cannot_manage_organization_keys(self):
        org = OrganizationFactory(admins=[self.login()])
        token, _ = org_key(org, Action.UPDATE_DATASET)
        owner = f"organization:{org.id}"
        payload = {"owner": owner, "grants": [{"scope": owner, "role": "editor"}]}
        self.assert400(self.post(url_for("api.my_api_tokens"), payload))
        assert self.get(url_for("api.my_api_tokens", owner=owner)).json == []
        self.assert404(self.delete(url_for("api.my_api_token", api_token=token.id)))
        assert token.reload().revoked_at is None

    def test_key_manager_key_can_list_but_cannot_revoke(self):
        org = OrganizationFactory()
        headers = org_key(org, Action.MANAGE_KEYS)[1]
        self.assert200(
            self.get(url_for("api.api_tokens", owner=f"organization:{org.id}"), headers=headers)
        )
        for target in [OrganizationFactory(), org]:
            token = org_key(target, Action.UPDATE_DATASET)[0]
            url = url_for("api.api_token", api_token=token.id)
            self.assert403(self.delete(url, headers=headers))
            assert token.reload().revoked_at is None

    @pytest.mark.options(SECURITY_FRESHNESS_GRACE_PERIOD=timedelta(0))
    def test_revoking_keys_requires_a_fresh_session(self):
        user = self.login()
        org = OrganizationFactory(admins=[user])
        personal, _ = ApiToken.generate(user)
        service, _ = org_key(org, Action.UPDATE_DATASET)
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
        headers = org_key(org, Action.CLOSE)[1]
        self.assert403(self.post(url, {"comment": "Reply"}, headers=headers))
        with capture_mails() as mails:
            self.assert200(self.post(url, {"close": True}, headers=headers))
        assert discussion.reload().closed
        assert discussion.closed_by_organization == org
        assert mails and all(org.name in mail.body for mail in mails)

    def test_missing_owner_cannot_issue_a_platform_key(self):
        with pytest.raises(TypeError, match="Scope.PLATFORM"):
            ApiToken.generate(None, grants=[Grant(scope=Scope.PLATFORM, permission=Action.CLOSE)])

    def test_platform_key_closes_a_discussion_without_an_author(self):
        discussion = self.discussion(DatasetFactory())
        _, secret = ApiToken.generate(
            Scope.PLATFORM,
            grants=[Grant(scope=Scope.PLATFORM, permission=Action.CLOSE)],
        )
        url = url_for("api.discussion", id=discussion.id)
        with capture_mails() as mails:
            self.assert200(self.post(url, {"close": True}, headers={"X-API-KEY": secret}))
        assert mails and not any("None." in mail.body for mail in mails)

    def test_site_post_creation_key_reads_the_drafts_of_its_holder(self):
        holder = grantee(Action.CREATE_POST)
        grants = [Grant(scope=Scope.PLATFORM, permission=Action.CREATE_POST)]
        PostFactory(published=None)
        draft = PostFactory(published=None, owner=holder)
        for owner, expected in ((holder, [str(draft.id)]), (Scope.PLATFORM, [])):
            headers = {"X-API-KEY": ApiToken.generate(owner, grants=grants)[1]}
            listed = self.get(url_for("api.posts", with_drafts=True), headers=headers)
            self.assert200(listed)
            assert [post["id"] for post in listed.json["data"]] == expected
            read = self.get(url_for("api.post", post=draft.id), headers=headers)
            self.assertStatus(read, 200 if expected else 404)

    def test_organization_key_writes_the_extras_of_its_organization(self):
        org = OrganizationFactory()
        headers = org_key(org, Action.UPDATE_ORGANIZATION)[1]
        url = url_for("apiv2.organization_extras", org=org)
        self.assert200(self.put(url, {"key": "value"}, headers=headers))
        assert org.reload().extras == {"key": "value"}
        self.assert204(self.delete(url, ["key"], headers=headers))
        other = url_for("apiv2.organization_extras", org=OrganizationFactory())
        self.assert403(self.put(other, {"key": "value"}, headers=headers))

    def test_contact_permissions_are_independent_and_scoped(self):
        manager = self.login()
        org = OrganizationFactory(admins=[manager])
        grant = {"scope": f"organization:{org.id}", "permission": "contact_point:create"}
        response = self.post(
            url_for("api.api_tokens"), {"owner": grant["scope"], "grants": [grant]}
        )
        self.assert201(response)
        self.logout()
        headers = {"X-API-KEY": response.json["token"]}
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
        _, update = org_key(org, Action.UPDATE_CONTACT, scope=Scope.CONTACT, target=point.id)
        self.assert200(self.put(detail, {"name": "Other"}, headers=update))
        self.assert403(self.delete(detail, headers=update))
        self.assert204(self.delete(detail, headers=org_key(org, Action.DELETE_CONTACT)[1]))

    def test_platform_key_needs_each_user_permission(self):
        self.login(AdminFactory())
        grants = [{"scope": "platform", "permission": "user:list"}]
        response = self.post(url_for("api.api_tokens"), {"owner": "platform", "grants": grants})
        self.assert201(response)
        self.logout()
        headers = {"X-API-KEY": response.json["token"]}
        users = url_for("api.users")
        self.assert200(self.get(users, headers=headers))
        self.assert403(self.post(users, {}, headers=headers))
        self.assert403(self.get(url_for("api.me"), headers=headers))
        self.assert403(self.post(url_for("api.my_api_tokens"), {}, headers=headers))

    def test_personal_key_loses_delegated_platform_permission(self):
        user = self.login(grantee(Action.LIST_USERS))
        data = {"grants": [{"scope": "platform", "permission": "user:list"}]}
        result = self.post(url_for("api.my_api_tokens"), data)
        self.assert201(result)
        self.logout()
        headers = {"X-API-KEY": result.json["token"]}
        self.assert200(self.get(url_for("api.users"), headers=headers))
        user.update(set__grants=[])
        self.assert403(self.get(url_for("api.users"), headers=headers))

    def test_organization_key_can_only_edit_its_own_profile(self):
        org = OrganizationFactory()
        headers = org_key(org, Action.UPDATE_ORGANIZATION)[1]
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
            url_for("api.transfers"), data, headers=org_key(source, Action.TRANSFER)[1]
        )
        self.assert201(request)
        url = url_for("api.transfer", id=request.json["id"])
        self.assert403(
            self.post(url, {"response": "accept"}, headers=org_key(source, Action.RESPOND)[1])
        )
        self.assert200(
            self.post(url, {"response": "accept"}, headers=org_key(target, Action.RESPOND)[1])
        )
        assert dataset.reload().organization == target

    def test_platform_permission_follows_promotion_within_its_action(self):
        user = self.login()
        grant = {"scope": "platform", "permission": "dataset:delete"}
        response = self.post(url_for("api.my_api_tokens"), {"grants": [grant]})
        self.assert201(response)
        headers = {"X-API-KEY": response.json["token"]}
        self.logout()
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
        token, secret = ApiToken.generate(
            user,
            grants=[
                Grant(scope=Scope.DATASET, target=dataset.id, permission=Action.UPDATE_DATASET)
            ],
        )
        dataset.delete()
        assert not token.reload().inherit_permissions and not token.grants
        self.assert403(
            self.delete(
                url_for("api.dataset", dataset=DatasetFactory(owner=user).id),
                headers={"X-API-KEY": secret},
            )
        )

    def test_inaccessible_draft_and_missing_key_target_are_indistinguishable(self):
        self.login()
        draft = DatasetFactory(private=True)
        url = url_for("api.my_api_tokens")
        for target in (ObjectId(), draft.id):
            grant = {"scope": f"dataset:{target}", "permission": "dataset:update"}
            response = self.post(url, {"grants": [grant]})
            self.assert400(response)
            assert response.json["message"] == f"Invalid target dataset:{target}"

    def test_sysadmin_key_keeps_its_explicit_limits(self):
        self.login(AdminFactory())
        response = self.post(
            url_for("api.my_api_tokens"),
            {"grants": [{"permission": "dataset:update", "scope": "platform"}]},
        )
        self.assert201(response)
        self.logout()
        url = url_for("api.dataset", dataset=DatasetFactory().id)
        headers = {"X-API-KEY": response.json["token"]}
        self.assert200(self.put(url, {"title": "Correction"}, headers=headers))
        self.assert403(self.delete(url, headers=headers))

    def test_invalid_key_fails_even_with_a_session(self):
        self.login()
        self.assertStatus(self.get(url_for("api.datasets"), headers={"X-API-KEY": "invalid"}), 401)

    def test_user_scope_excludes_organizations_even_for_sysadmins(self):
        alice = self.login(AdminFactory())
        org = OrganizationFactory(editors=[alice])
        own = DatasetFactory(owner=alice, private=True)
        others = [DatasetFactory(organization=org, private=True), DatasetFactory(private=True)]
        grants = [
            {"scope": f"user:{alice.id}", "permission": action}
            for action in ("dataset:update", "dataset:create")
        ]
        result = self.post(url_for("api.my_api_tokens"), {"grants": grants})
        self.assert201(result)
        self.logout()
        headers = {"X-API-KEY": result.json["token"]}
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
        alice = self.login()
        org = OrganizationFactory(editors=[alice])
        grant = {"scope": f"user:{alice.id}", "role": "contributor"}
        response = self.post(url_for("api.my_api_tokens"), {"grants": [grant]})
        self.assert201(response)
        self.logout()
        headers = {"X-API-KEY": response.json["token"]}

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
        alice = self.login()
        org = OrganizationFactory(editors=[alice])
        grant = {"scope": f"user:{alice.id}", "role": "editor"}
        response = self.post(url_for("api.my_api_tokens"), {"grants": [grant]})
        self.assert201(response)
        self.logout()
        headers = {"X-API-KEY": response.json["token"]}
        own = url_for("api.dataset", dataset=DatasetFactory(owner=alice))
        other = url_for("api.dataset", dataset=DatasetFactory(organization=org))
        self.assert204(self.delete(own, headers=headers))
        self.assert403(self.delete(other, headers=headers))

    def test_personal_editor_key_requires_every_action_on_the_target(self):
        dataset = DatasetFactory()
        self.login(grantee(Action.UPDATE_DATASET, scope=Scope.DATASET, target=dataset.id))
        grant = {"scope": f"dataset:{dataset.id}", "role": "editor"}
        response = self.post(url_for("api.my_api_tokens"), {"grants": [grant]})
        self.assert403(response)
        message = response.json["message"]
        assert grant["scope"] in message
        assert "dataset:delete" in message and "resource:delete" in message
        assert "dataset:update" not in message

    def test_user_scope_requires_rights_on_that_owner(self):
        alice = self.login()
        bob = UserFactory()
        url = url_for("api.my_api_tokens")
        grant = {"scope": f"user:{bob.id}", "permission": "dataset:update"}
        self.assert403(self.post(url, {"grants": [grant]}))
        grant["scope"] = f"user:{alice.id}"
        self.assert201(self.post(url, {"grants": [grant]}))

    def test_user_scope_key_loses_delegated_access_on_revocation(self):
        alice = UserFactory()
        bob = self.login(grantee(Action.UPDATE_DATASET, scope=Scope.USER, target=alice.id))
        grant = {"scope": f"user:{alice.id}", "permission": "dataset:update"}
        response = self.post(url_for("api.my_api_tokens"), {"grants": [grant]})
        self.assert201(response)
        self.logout()
        headers = {"X-API-KEY": response.json["token"]}
        url = url_for("api.dataset", dataset=DatasetFactory(owner=alice).id)
        self.assert200(self.put(url, {"title": "Before"}, headers=headers))
        bob.update(set__grants=[])
        self.assert403(self.put(url, {"title": "After"}, headers=headers))
        own = url_for("api.dataset", dataset=DatasetFactory(owner=bob))
        self.assert403(self.put(own, {"title": "After"}, headers=headers))

    def test_personal_key_on_own_catalogue(self):
        user = self.login()
        data = {"grants": [{"scope": "platform", "permission": "dataset:update"}]}
        response = self.post(url_for("api.my_api_tokens"), data)
        self.assert201(response)
        headers = {"X-API-KEY": response.json["token"]}
        self.logout()
        own = DatasetFactory(owner=user)
        self.assert200(
            self.put(url_for("api.dataset", dataset=own), {"title": "Updated"}, headers=headers)
        )
        self.assert403(
            self.put(
                url_for("api.dataset", dataset=DatasetFactory()),
                {"title": "Denied"},
                headers=headers,
            )
        )

    def test_scoped_key_with_session_is_rejected(self):
        self.login()
        _, headers = org_key(OrganizationFactory(), Action.UPDATE_DATASET)
        self.assert400(self.get(url_for("api.datasets"), headers=headers))

    def test_key_lists_only_authorized_private_topics(self):
        org = OrganizationFactory()
        topic = TopicFactory(organization=org, private=True)
        TopicFactory(private=True)
        _, headers = org_key(org, Action.UPDATE_TOPIC)
        response = self.get(url_for("apiv2.topics_list", private="true"), headers=headers)
        self.assert200(response)
        assert [item["id"] for item in response.json["data"]] == [str(topic.id)]

    def test_org_admin_cannot_revoke_key_of_another_org(self):
        admin = self.login()
        mine = OrganizationFactory(admins=[admin])
        token, _ = org_key(OrganizationFactory(), Action.UPDATE_DATASET)
        url = url_for("api.api_token", api_token=token.id, owner=f"organization:{mine.id}")
        assert (self.delete(url).status_code, token.reload().revoked_at) == (403, None)

    def test_platform_admin_cannot_revoke_another_users_personal_key(self):
        self.login(AdminFactory())
        token, _ = ApiToken.generate(UserFactory())
        self.assert404(self.delete(url_for("api.api_token", api_token=token.id)))
        assert token.reload().revoked_at is None

    def test_scoped_key_of_disabled_or_deleted_user(self):
        statuses = []
        for change in ({"active": False}, {"deleted": datetime.now(UTC)}):
            user = UserFactory()
            dataset = DatasetFactory(owner=user)
            _, secret = ApiToken.generate(
                user,
                grants=[
                    Grant(scope=Scope.DATASET, target=dataset.id, permission=Action.UPDATE_DATASET)
                ],
            )
            url = url_for("api.dataset", dataset=dataset.id)
            headers = {"X-API-KEY": secret}
            self.assert200(self.put(url, {"title": "Before"}, headers=headers))
            user.update(**{f"set__{k}": v for k, v in change.items()})
            statuses.append(self.put(url, {"title": "After"}, headers=headers).status_code)
        assert statuses == [401, 401]

    def test_key_limited_to_org_a_stops_when_leaving_a(self):
        user = UserFactory()
        a, b = OrganizationFactory(editors=[user]), OrganizationFactory(editors=[user])
        dataset = DatasetFactory(organization=a)
        _, secret = ApiToken.generate(
            user,
            grants=[Grant(scope=Scope.ORGANIZATION, target=a.id, permission=Action.UPDATE_DATASET)],
        )
        url, headers = url_for("api.dataset", dataset=dataset), {"X-API-KEY": secret}
        self.assert200(self.put(url, {"description": "Before"}, headers=headers))
        a.update(set__members=[])
        assert b.reload().is_member(user)
        assert self.put(url, {"description": "After"}, headers=headers).status_code == 403

    def test_key_limited_to_a_dataset_does_not_borrow_another_subject(self):
        lost, kept = DatasetFactory(organization=OrganizationFactory()), DatasetFactory()
        user = grantee(Action.UPDATE_DATASET, scope=Scope.DATASET, target=kept.id)
        _, secret = ApiToken.generate(
            user,
            grants=[Grant(scope=Scope.DATASET, target=lost.id, permission=Action.UPDATE_DATASET)],
        )
        response = self.put(
            url_for("api.dataset", dataset=lost), {"title": "x"}, headers={"X-API-KEY": secret}
        )
        assert response.status_code == 403

    def test_create_with_resources_in_session(self):
        org = OrganizationFactory()
        self.login(grantee(Action.CREATE_DATASET, scope=Scope.ORGANIZATION, target=org.id))
        data = DatasetFactory.as_dict()
        data["organization"] = str(org.id)
        data["resources"] = [
            {
                "title": "r",
                "url": "https://example.org/a.csv",
                "filetype": "remote",
                "type": "main",
                "format": "csv",
            }
        ]
        self.assert201(self.post(url_for("api.datasets"), data))

    def test_organization_key_creates_with_initial_resources(self):
        org = OrganizationFactory()
        data = DatasetFactory.as_dict()
        data["resources"] = [
            {
                "title": "r",
                "url": "https://example.org/a.csv",
                "filetype": "remote",
                "type": "main",
                "format": "csv",
            }
        ]
        url = url_for("api.datasets")
        self.assert201(self.post(url, data, headers=org_key(org, Action.CREATE_DATASET)[1]))

    def test_org_key_cannot_target_the_dataset_of_another_org(self):
        admin = self.login()
        org = OrganizationFactory(admins=[admin])
        foreign = DatasetFactory(organization=OrganizationFactory())
        response = self.post(
            url_for("api.api_tokens"),
            {
                "owner": f"organization:{org.id}",
                "grants": [{"scope": f"dataset:{foreign.id}", "permission": "dataset:update"}],
            },
        )
        assert (response.status_code, ApiToken.objects.count()) == (400, 0)

    @pytest.mark.options(
        SECURITY_FRESHNESS=timedelta(hours=24), SECURITY_FRESHNESS_GRACE_PERIOD=timedelta(0)
    )
    def test_service_key_creation_requires_a_fresh_session(self):

        admin = self.login()
        org = OrganizationFactory(admins=[admin])
        set_request_attr("fs_paa", 0)
        response = self.post(
            url_for("api.api_tokens"),
            {
                "owner": f"organization:{org.id}",
                "grants": [{"scope": f"organization:{org.id}", "permission": "dataset:update"}],
            },
        )
        assert (response.status_code, ApiToken.objects.count()) == (401, 0)
        assert response.json["response"]["reauth_required"]


@pytest.mark.options(READ_ONLY_MODE=True)
class ReadOnlyTest(PytestOnlyAPITestCase):
    def test_scoped_key_is_held_by_read_only_mode(self):
        response = self.post(
            url_for("api.datasets"),
            DatasetFactory.as_dict(),
            headers=org_key(OrganizationFactory(), Action.CREATE_DATASET)[1],
        )
        assert (response.status_code, Dataset.objects.count()) == (423, 0)
