from datetime import UTC, datetime

import pytest
from flask import url_for
from mongoengine import ValidationError

from udata.auth.grants import Action, Grant, Role, Scope
from udata.core.api_token.models import ApiToken
from udata.core.dataservices.factories import DataserviceFactory
from udata.core.dataset.factories import CommunityResourceFactory, DatasetFactory, ResourceFactory
from udata.core.discussions.factories import DiscussionFactory, MessageDiscussionFactory
from udata.core.organization.factories import OrganizationFactory
from udata.core.organization.models import Member, MembershipRequest
from udata.core.post.factories import PostFactory
from udata.core.reuse.factories import ReuseFactory
from udata.core.topic.factories import TopicFactory
from udata.core.user.factories import AdminFactory, UserFactory
from udata.core.visualizations.factories import VisualizationFactory
from udata.features.notifications.events import responsible_recipients
from udata.models import Dataset
from udata.tests.helpers import capture_mails

from . import APITestCase
from .permission_helpers import grantee


class GrantManagementTest(APITestCase):
    def test_platform_manager_can_only_grant_and_revoke_rights_they_hold(self):
        target = AdminFactory()
        url = url_for("api.user_grants", user=target)
        self.login(grantee(Action.MANAGE_PERMISSIONS, Action.UPDATE_DATASET))
        response = self.get(url)
        self.assert200(response)
        existing = response.json["grants"][0]
        self.assert403(self.delete(f"{url}{existing['id']}/"))
        self.assert403(self.post(url, {"role": "moderator", "scope": "platform"}))
        dataset = DatasetFactory()
        scope = f"dataset:{dataset.id}"
        self.assert403(self.post(url, {"permission": "dataset:delete", "scope": scope}))
        added = self.post(url, {"permission": "dataset:update", "scope": scope})
        self.assert201(added)
        self.assert204(self.delete(f"{url}{added.json['id']}/"))
        assert target.reload().sysadmin

    def test_platform_manager_cannot_promote_themselves(self):
        manager = self.login(grantee(Action.MANAGE_PERMISSIONS))
        url = url_for("api.user_grants", user=manager)
        self.assert403(self.post(url, {"role": "sysadmin", "scope": "platform"}))
        assert not manager.reload().sysadmin

    def test_manager_cannot_turn_membership_into_permanent_direct_grants(self):
        manager = self.login(grantee(Action.MANAGE_PERMISSIONS))
        org = OrganizationFactory(admins=[manager])
        request = {"scope": f"organization:{org.id}", "permission": "dataset:update"}
        self.assert403(self.post(url_for("api.user_grants", user=manager), request))
        assert len(manager.reload().grants) == 1

    def test_sysadmin_promotion_and_revocation(self):
        self.login(AdminFactory())
        target = UserFactory()
        url = url_for("api.user_grants", user=target)
        role = {"scope": "platform", "role": "sysadmin"}
        self.assert400(
            self.post(url, {**role, "scope": f"organization:{OrganizationFactory().id}"})
        )
        response = self.post(url, role)
        self.assert201(response)
        assert target.reload().sysadmin
        assert "roles" not in self.get(url_for("api.user", user=target)).json
        self.assert204(self.delete(f"{url}{response.json['id']}/"))
        assert not target.reload().sysadmin

    def test_sysadmin_has_all_platform_actions_without_membership(self):
        self.login(AdminFactory())
        assert self.get(url_for("api.me")).json["platform_permissions"] == sorted(Action)

    def test_individual_grants_round_trip_on_the_same_scope(self):
        self.login(AdminFactory())
        user = UserFactory()
        url = url_for("api.user_grants", user=user)
        grants = [
            {"scope": "platform", "role": "moderator"},
            {"scope": "platform", "permission": "dataset:feature"},
            {"scope": "platform", "permission": "dataset:delete"},
        ]
        created = [self.post(url, grant).json for grant in grants]
        stored = user._get_collection().find_one({"_id": user.id})["grants"]
        for grant, response, requested in zip(stored, created, grants, strict=True):
            assert datetime.fromisoformat(response["created_at"]) == grant["created_at"].replace(
                tzinfo=UTC
            )
            assert {k: v for k, v in grant.items() if k not in {"id", "created_at"}} == requested
        assert self.get(url).json["grants"] == created
        repeated = self.post(url, grants[0])
        self.assert200(repeated)
        assert repeated.json == created[0]
        self.assert204(self.delete(f"{url}{created[1]['id']}/"))
        assert self.get(url).json["grants"] == [created[0], created[2]]
        self.assert404(self.delete(f"{url}{created[1]['id']}/"))

    def test_user_scope_delegates_only_one_personal_catalogue(self):
        alice, bob = UserFactory(), UserFactory()
        self.login(AdminFactory())
        grant = {"scope": f"user:{alice.id}", "permission": "dataset:update"}
        self.assert201(self.post(url_for("api.user_grants", user=bob), grant))
        self.logout()
        self.login(bob.reload())
        payload = {"title": "Changed"}
        own = DatasetFactory(owner=alice)
        self.assert200(self.put(url_for("api.dataset", dataset=own), payload))
        other = DatasetFactory(organization=OrganizationFactory(editors=[alice]))
        self.assert403(self.put(url_for("api.dataset", dataset=other), payload))
        org = OrganizationFactory(admins=[bob])
        self.assert400(
            self.post(
                url_for("api.api_tokens"), {"owner": f"organization:{org.id}", "grants": [grant]}
            )
        )

    def test_public_permission_catalogue(self):
        response = self.get(url_for("api.permission_catalogue"))
        self.assert200(response)
        catalogue = response.json
        assert set(catalogue) == {"roles", "scopes", "member_permissions"}
        assert catalogue["scopes"]["platform"] == sorted(Action)
        roles = catalogue["roles"]
        assert set(roles) == set(Role)
        for role in roles.values():
            assert role["label"] and role["description"] and role["permissions"]
        assert roles["sysadmin"]["scopes"] == roles["moderator"]["scopes"] == ["platform"]
        assert roles["admin"]["scopes"] == ["organization"]
        assert roles["contributor"]["scopes"] == ["organization", "user"]
        assert roles["editor"]["scopes"] == sorted(catalogue["scopes"])
        assert roles["admin"]["label"] == "Administrateur"
        assert roles["contributor"]["description"] == "Peut créer des contenus."
        assert "dataset:create" in roles["contributor"]["permissions"]
        assert "dataset:update" not in roles["contributor"]["permissions"]
        assert "dataset:update" in roles["moderator"]["permissions"]
        assert "dataset:delete" not in roles["moderator"]["permissions"]
        assert "resource:write_checks" in catalogue["scopes"]["dataset"]
        assert "contact_point:create" in catalogue["scopes"]["organization"]
        assert "contact_point:update" in catalogue["scopes"]["contact_point"]
        assert "harvest_source:run" in catalogue["scopes"]["harvest_source"]
        assert "harvest_error:read_details" in catalogue["scopes"]["platform"]
        assert "harvest_error:read_details" not in catalogue["scopes"]["organization"]
        assert "community_resource:update" in catalogue["scopes"]["organization"]
        assert "community_resource:update" in catalogue["scopes"]["community_resource"]
        assert "me:read" in catalogue["scopes"]["platform"]
        assert "api_token:manage" in catalogue["scopes"]["organization"]
        assert "api_token:manage" not in catalogue["scopes"]["user"]
        assert "dataset:update" in catalogue["scopes"]["user"]
        assert "user:delete" not in catalogue["scopes"]["user"]
        assert "user:delete" not in catalogue["scopes"]["organization"]
        assert "resource:write_checks" not in catalogue["member_permissions"]

    def test_grants_and_effective_permissions_still_require_authentication(self):
        user = UserFactory()
        org = OrganizationFactory(editors=[user])
        self.assert401(self.get(url_for("api.user_grants", user=user)))
        self.assert401(self.get(url_for("api.member_grants", org=org, user=user)))
        self.assert401(self.get(url_for("api.effective_permissions", user=user)))

    @pytest.mark.options(
        SECURITY_TWO_FACTOR_REQUIRED=False, SECURITY_TWO_FACTOR_REQUIRED_FOR_ADMIN=True
    )
    def test_platform_grants_and_effective_permissions(self):
        user = self.login()
        dataset = DatasetFactory(organization=OrganizationFactory())
        url = url_for("api.user_grants", user=user)
        effective = url_for("api.effective_permissions", user=user, scope=f"dataset:{dataset.id}")
        moderation = {"scope": "platform", "role": "moderator"}
        archiving = {
            "scope": f"organization:{dataset.organization.id}",
            "permission": "dataset:archive",
        }
        self.assert403(self.post(url, moderation))
        assert self.get(url).json == {"grants": []}
        self.assert403(self.get(url_for("api.user_grants", user=UserFactory())))
        self.assert403(self.get(url_for("api.effective_permissions", user=UserFactory())))
        assert self.get(effective).json["permissions"] == []
        self.login(AdminFactory())
        # A right limited to an organization or an object asks for no second factor.
        self.assert201(self.post(url, archiving))
        assert not user.reload().two_factor_required_by_policy
        response = self.post(url, moderation)
        self.assert201(response)
        assert user.reload().two_factor_required_by_policy
        assert self.get(effective).json["permissions"] == ["dataset:archive", "dataset:update"]
        self.login(user)
        self.assert403(self.delete(f"{url}{response.json['id']}/"))
        self.login(AdminFactory())
        self.assert204(self.delete(f"{url}{response.json['id']}/"))
        assert not user.reload().two_factor_required_by_policy
        assert self.get(effective).json["permissions"] == ["dataset:archive"]

    def test_invalid_user_grants_are_refused(self):
        self.login(AdminFactory())
        user = UserFactory(grants=[Grant(scope=Scope.PLATFORM, role=Role.MODERATOR)])
        url = url_for("api.user_grants", user=user)
        for item in (
            {"scope": "platform", "role": "admin"},
            {"scope": "platform", "role": "moderator", "created_at": "2025-06-12T00:00:00Z"},
            {"scope": "platform", "permission": "dataset:update", "role": "moderator"},
            {"scope": "dataset:bad", "permission": "dataset:update"},
            {"scope": f"dataset:{CommunityResourceFactory().id}", "permission": "dataset:update"},
            {"scope": f"community_resource:{user.id}", "permission": "community_resource:update"},
            {"scope": f"dataset:{DatasetFactory().id}", "permission": "reuse:update"},
        ):
            self.assert400(self.post(url, item))
        assert [grant.role for grant in user.reload().grants] == [Role.MODERATOR]

    def test_community_resource_grant_targets_only_one_uuid(self):
        self.login(AdminFactory())
        user = UserFactory()
        resource = CommunityResourceFactory()
        other = CommunityResourceFactory(dataset=resource.dataset)
        scope = f"community_resource:{resource.id}"
        grant = {"scope": scope, "permission": "community_resource:update"}
        url = url_for("api.user_grants", user=user)
        self.assert201(self.post(url, grant))
        assert self.get(url).json["grants"][0]["scope"] == scope
        self.login(user.reload())
        effective = url_for("api.effective_permissions", user=user, scope=scope)
        assert self.get(effective).json["permissions"] == ["community_resource:update"]
        data = {"description": "Edited"}
        self.assert200(self.put(url_for("api.community_resource", community=resource), data))
        self.assert403(self.put(url_for("api.community_resource", community=other), data))
        resource.delete()
        assert not user.reload().grants

    def test_community_resource_assignment_is_listed_and_purged(self):
        contributor = self.login()
        admin = UserFactory()
        org = OrganizationFactory(admins=[admin], contributors=[contributor])
        resource = CommunityResourceFactory(organization=org)
        self.login(admin)
        url = url_for("api.organization", org=org)
        member = next(
            m for m in self.get(url).json["members"] if m["user"]["id"] == str(contributor.id)
        )
        assert any(
            grant["scope"] == f"community_resource:{resource.id}" and grant["role"] == "editor"
            for grant in member["grants"]
        )
        resource.delete()
        assert not any(grant.is_assignment for grant in org.reload().member(contributor).grants)

    def test_member_can_be_assigned_a_topic(self):
        admin, editor = UserFactory(), UserFactory()
        org = OrganizationFactory(admins=[admin], contributors=[editor])
        topic = TopicFactory(organization=org)
        other = TopicFactory(organization=org)
        self.login(admin)
        grant = {"scope": f"topic:{topic.id}", "role": "editor"}
        self.assert201(self.post(url_for("api.member_grants", org=org, user=editor), grant))
        self.login(editor)
        self.assert200(self.put(url_for("apiv2.topic", topic=topic), {"name": "Edited"}))
        self.assert403(self.put(url_for("apiv2.topic", topic=other), {"name": "Denied"}))
        assert editor in [r.user for r in responsible_recipients(topic.reload())]
        assert editor not in [r.user for r in responsible_recipients(other.reload())]

    def test_partial_editor_is_assigned_the_visualization_they_create(self):
        editor = self.login()
        org = OrganizationFactory(contributors=[editor])
        chart = VisualizationFactory(organization=org)
        (grant,) = [g for g in org.reload().member(editor).grants if g.is_assignment]
        assert grant.is_assignment and grant.target == chart.id
        self.login(editor)
        url = url_for("api.visualization", visualization=chart.id)
        self.assert200(self.patch(url, {"title": "Edited"}))

    def test_member_grants_visibility_is_scoped_to_the_organization(self):
        manager, user = UserFactory(), UserFactory()
        org = OrganizationFactory(editors=[user], readers=[manager])
        other = OrganizationFactory(admins=[manager], editors=[user])
        url = url_for("api.organization", org=org)
        member = self.get(url).json["members"][0]
        assert member["roles"] == ["editor"]
        assert member["grants"] is None

        self.login(manager)
        assert self.get(url).json["members"][0]["grants"] is None
        assert self.get(url_for("api.organization", org=other)).json["members"][1]["grants"]
        org.add_member_grant(
            manager, Grant(scope=Scope.ORGANIZATION, target=org.id, permission=Action.ROLES)
        )
        self.login(manager)
        grants_url = url_for("api.member_grants", org=org, user=user)
        assert self.get(url).json["members"][0]["grants"] == self.get(grants_url).json["grants"]

    def test_member_grants_are_bounded_and_keep_assignments(self):
        admin = UserFactory()
        user = UserFactory()
        org = OrganizationFactory()
        assigned = DatasetFactory(organization=org)
        other = DatasetFactory(organization=org)
        assignment = Grant.editor(assigned)
        assignment.created_at = datetime(2025, 6, 12, tzinfo=UTC)
        org.members = [
            Member(user=admin, grants=[Grant.organization_role(org.id, Role.ADMIN)]),
            Member(user=user, grants=[assignment]),
        ]
        org.save()
        url = url_for("api.member_grants", org=org, user=user)
        data = {"scope": f"dataset:{other.id}", "permission": "dataset:update"}
        self.login(user)
        self.assert403(self.post(url, data))
        self.login(UserFactory(grants=[Grant(scope=Scope.PLATFORM, role=Role.MODERATOR)]))
        self.assert403(self.post(url, data))
        self.login(admin)
        for scope, permission in (
            ("platform", "dataset:update"),
            (f"organization:{OrganizationFactory().id}", "dataset:update"),
            (f"dataset:{DatasetFactory().id}", "dataset:update"),
            (f"dataset:{other.id}", "resource:write_analysis"),
        ):
            self.assert400(self.post(url, {"scope": scope, "permission": permission}))
        response = self.post(url, data)
        self.assert201(response)
        listed = {
            "grants": [
                {
                    "id": str(assignment.id),
                    "scope": f"dataset:{assigned.id}",
                    "role": "editor",
                    "created_at": assignment.created_at.isoformat(),
                },
                {"id": response.json["id"], "created_at": response.json["created_at"], **data},
            ]
        }
        assert self.get(url).json == listed
        org_url = url_for("api.organization", org=org)
        assert self.get(org_url).json["members"][1]["grants"] == listed["grants"]
        self.login(user)
        admin_member, own_member = self.get(org_url).json["members"]
        assert admin_member["grants"] is None
        assert own_member["grants"] == listed["grants"]
        effective = url_for("api.effective_permissions", user=user, scope=f"dataset:{other.id}")
        assert self.get(effective).json["permissions"] == ["dataset:update"]
        assert self.get(url).json == listed
        self.assert403(self.delete(f"{url}{response.json['id']}/"))
        self.login(admin)
        self.assert204(self.delete(f"{url}{response.json['id']}/"))
        assert self.get(url).json["grants"] == [listed["grants"][0]]


class ScopedContentTest(APITestCase):
    def test_email_access_is_independent_of_moderation_and_account_management(self):
        target = UserFactory()
        url = url_for("api.user", user=target)
        self.login(UserFactory(grants=[Grant(scope=Scope.PLATFORM, role=Role.MODERATOR)]))
        assert self.get(url).json["email"] is None
        grant = Grant(scope=Scope.PLATFORM, permission=Action.READ_EMAIL)
        self.login(UserFactory(grants=[grant]))
        assert self.get(url).json["email"] == target.email
        self.assert403(self.put(url, {"first_name": "Bob"}))
        self.assert403(self.get(url_for("api.users")))

    def test_message_moderation_is_scoped_and_does_not_allow_edit_or_notice(self):
        author = UserFactory()
        dataset = DatasetFactory()
        grant = Grant(scope=Scope.DATASET, target=dataset.id, permission=Action.DELETE_MESSAGE)
        self.login(UserFactory(grants=[grant]))
        for subject in (DatasetFactory(), dataset):
            discussion = DiscussionFactory(
                subject=subject,
                user=author,
                discussion=[MessageDiscussionFactory(posted_by=author) for _ in range(2)],
            )
            url = url_for("api.discussion_comment", id=discussion.id, cidx=1)
            self.assert403(self.put(url, {"content": "Edited"}))
            self.assert403(self.delete(url_for("api.discussion", id=discussion.id)))
            with capture_mails() as mails:
                response = self.delete(url + "?send_legal_notice=true")
            self.assertStatus(response, 204 if subject == dataset else 403)
            assert not mails

    def test_discussion_deletion_with_legal_notice(self):
        author = UserFactory()
        discussion = DiscussionFactory(user=author)
        self.login(grantee(Action.DELETE_DISCUSSION, Action.SEND_NOTICE))
        with capture_mails() as mails:
            self.assert204(
                self.delete(url_for("api.discussion", id=discussion.id, send_legal_notice="true"))
            )
        assert len(mails) == 1
        assert mails[0].recipients[0] == author.email

    def test_feature_one_dataset_only(self):
        dataset = DatasetFactory(featured=False)
        other = DatasetFactory(featured=False)
        grant = Grant(scope=Scope.DATASET, target=dataset.id, permission=Action.FEATURE_DATASET)
        self.login(UserFactory(grants=[grant]))
        self.assert200(self.post(url_for("api.dataset_featured", dataset=dataset)))
        assert dataset.reload().featured
        self.assert403(self.post(url_for("api.dataset_featured", dataset=other)))
        self.assert403(self.delete(url_for("api.dataset", dataset=dataset)))
        assert not other.reload().featured

    def test_user_update_cannot_promote_or_disable(self):
        target = UserFactory()
        grant = Grant(scope=Scope.PLATFORM, permission=Action.UPDATE_USER)
        self.login(UserFactory(grants=[grant]))
        url = url_for("api.user", user=target)
        self.assert200(self.put(url, {"first_name": "Alice"}))
        self.assert400(self.put(url, {"first_name": "Bob", "roles": ["admin"]}))
        self.assert403(self.put(url, {"active": False}))
        assert target.reload().first_name == "Alice"
        assert target.active and not target.sysadmin

    def test_read_private_user_fields_does_not_include_email_or_update(self):
        target = UserFactory(notifications_paused=True)
        self.login(grantee(Action.READ_PRIVATE_USER))
        url = url_for("api.user", user=target)
        data = self.get(url).json
        assert data["notifications_paused"] is True
        assert data["email"] is None
        self.assert403(self.put(url, {"notifications_paused": False}))

    def test_user_delete_does_not_allow_removing_comments_or_sending_legal_notice(self):
        target = UserFactory()
        self.login(grantee(Action.DELETE_USER))
        url = url_for("api.user", user=target)
        for option in ("delete_comments", "send_legal_notice"):
            self.assert403(self.delete(f"{url}?{option}=true"))
            assert not target.reload().deleted
        with capture_mails() as mails:
            self.assert204(self.delete(url))
        assert [mail.recipients for mail in mails] == [[target.email]]

    def test_platform_post_update_covers_site_posts_and_organization_pages(self):
        post = PostFactory(published=None)
        page = PostFactory(organization_page=True, published=None)
        self.login(grantee(Action.UPDATE_POST))
        url = url_for("api.post", post=post.id)
        self.assert200(self.get(url))
        self.assert200(self.put(url, {"name": "Updated post"}))
        self.assert403(self.delete(url))
        self.assert200(self.put(url_for("api.post", post=page), {"name": "Updated page"}))

    def test_site_post_owner_and_organization_editor_need_platform_permissions(self):
        author = self.login()
        OrganizationFactory(editors=[author])
        draft = PostFactory(owner=author, published=None)
        url = url_for("api.post", post=draft.id)
        self.assert404(self.get(url))
        self.assert403(self.put(url, {"name": "Denied"}))
        self.assert403(self.delete(url))

    def test_targeted_post_update_covers_only_the_selected_site_draft(self):
        post = PostFactory(published=None)
        other = PostFactory(published=None)
        user = self.login(grantee(Action.UPDATE_POST, scope=Scope.POST, target=post.id))
        effective = self.get(
            url_for("api.effective_permissions", user=user, scope=f"post:{post.id}")
        )
        self.assert200(effective)
        assert "post:update" in effective.json["permissions"]
        listed = self.get(url_for("api.posts", with_drafts=True))
        assert [p["id"] for p in listed.json["data"]] == [str(post.id)]
        assert self.get(url_for("api.posts")).json["data"] == []
        url = url_for("api.post", post=post.id)
        self.assert200(self.get(url))
        self.assert200(self.put(url, {"name": "Edited"}))
        self.assert403(self.delete(url))
        other_url = url_for("api.post", post=other.id)
        self.assert404(self.get(other_url))
        self.assert403(self.put(other_url, {"name": "Denied"}))

    def test_targeted_post_delete_is_limited_to_one_site_post(self):
        post = PostFactory(published=None)
        other = PostFactory(published=None)
        self.login(grantee(Action.DELETE_POST, scope=Scope.POST, target=post.id))
        listed = self.get(url_for("api.posts", with_drafts=True))
        assert [p["id"] for p in listed.json["data"]] == [str(post.id)]
        self.assert200(self.get(url_for("api.post", post=post.id)))
        self.assert404(self.get(url_for("api.post", post=other.id)))
        self.assert403(self.delete(url_for("api.post", post=other.id)))
        self.assert204(self.delete(url_for("api.post", post=post.id)))

    def test_personal_catalogue_excludes_site_posts(self):
        author = UserFactory()
        draft = PostFactory(published=None, owner=author)
        self.login(
            grantee(Action.UPDATE_POST, Action.DELETE_POST, scope=Scope.USER, target=author.id)
        )
        assert self.get(url_for("api.posts", with_drafts=True)).json["data"] == []
        url = url_for("api.post", post=draft.id)
        self.assert404(self.get(url))
        self.assert403(self.put(url, {"name": "Denied"}))
        self.assert403(self.delete(url))

    def test_targeted_key_loses_site_draft_when_the_author_loses_access(self):
        author = grantee(Action.UPDATE_POST)
        draft = PostFactory(published=None, owner=author)
        grant = Grant(scope=Scope.POST, target=draft.id, permission=Action.UPDATE_POST)
        _, secret = ApiToken.generate(author, grants=[grant])
        headers = {"X-API-KEY": secret}
        url = url_for("api.posts", with_drafts=True)
        assert self.get(url, headers=headers).json["total"] == 1
        author.update(set__grants=[])
        assert self.get(url, headers=headers).json["total"] == 0
        self.assert404(self.get(url_for("api.post", post=draft.id), headers=headers))

    def test_platform_editor_key_can_manage_site_posts(self):
        post = PostFactory(published=None)
        grant = Grant(scope=Scope.PLATFORM, role=Role.EDITOR)
        _, secret = ApiToken.generate(Scope.PLATFORM, grants=[grant])
        headers = {"X-API-KEY": secret}
        url = url_for("api.post", post=post.id)
        self.assert200(self.get(url, headers=headers))
        self.assert200(self.put(url, {"name": "Updated"}, headers=headers))
        self.assert204(self.delete(url, headers=headers))

    def test_report_reader_cannot_list_users(self):
        grant = Grant(scope=Scope.PLATFORM, permission=Action.READ_REPORTS)
        self.login(UserFactory(grants=[grant]))
        self.assert200(self.get(url_for("api.reports")))
        self.assert403(self.get(url_for("api.users")))

    def test_topic_drafts_remain_accessible_by_link(self):
        topic = TopicFactory(private=True)
        urls = [
            url_for(endpoint, topic=topic) for endpoint in ("apiv2.topic", "apiv2.topic_elements")
        ]
        for url in urls:
            self.assert200(self.get(url))
        self.login(
            UserFactory(
                grants=[Grant(scope=Scope.TOPIC, target=topic.id, permission=Action.UPDATE_TOPIC)]
            )
        )
        for url in urls:
            self.assert200(self.get(url))

    def test_organization_key_creates_reuses_in_its_own_catalogue(self):
        org = OrganizationFactory()
        _, secret = ApiToken.generate(
            org,
            grants=[Grant(scope=Scope.ORGANIZATION, target=org.id, permission=Action.CREATE_REUSE)],
        )
        headers = {"X-API-KEY": secret}
        payload = ReuseFactory.as_dict()
        url = url_for("api.reuses")
        result = self.post(url, payload, headers=headers)
        self.assert201(result)
        assert result.json["organization"]["id"] == str(org.id)
        assert result.json["permissions"] == []
        payload = ReuseFactory.as_dict()
        payload["organization"] = OrganizationFactory().id
        self.assert400(self.post(url, payload, headers=headers))

    def test_moderator_cannot_manage_members_or_keys(self):
        moderator = self.login(
            UserFactory(grants=[Grant(scope=Scope.PLATFORM, role=Role.MODERATOR)])
        )
        admin = UserFactory()
        applicant = UserFactory()
        own = MembershipRequest(user=moderator, comment="Self")
        pending = MembershipRequest(user=applicant, comment="Join")
        org = OrganizationFactory(admins=[admin], requests=[pending, own])
        self.assert403(self.post(url_for("api.accept_membership", org=org, id=pending.id)))
        self.assert403(self.post(url_for("api.accept_membership", org=org, id=own.id)))
        self.assert403(
            self.post(
                url_for("api.member_grants", org=org, user=applicant),
                {"scope": f"organization:{org.id}", "role": "admin"},
            )
        )
        self.assert403(self.delete(url_for("api.member", org=org, user=admin)))
        self.assert403(
            self.post(url_for("api.invite_member", org=org), {"email": moderator.email.upper()})
        )
        self.assert403(self.get(url_for("api.api_tokens", owner=f"organization:{org.id}")))
        assert not org.reload().member(applicant)
        assert org.is_admin(admin)
        assert not org.member(moderator)

    def test_moderator_can_correct_content_without_changing_lifecycle(self):
        org = OrganizationFactory()
        self.login(UserFactory(grants=[Grant(scope=Scope.PLATFORM, role=Role.MODERATOR)]))
        for obj, method, url, title_field, deleted, archived in (
            (ReuseFactory(organization=org), self.put, "api.reuse", "title", "deleted", "archived"),
            (
                DataserviceFactory(organization=org),
                self.patch,
                "api.dataservice",
                "title",
                "deleted_at",
                "archived_at",
            ),
            (TopicFactory(organization=org), self.put, "apiv2.topic", "name", None, None),
        ):
            endpoint = url_for(url, **{Scope.of(obj).value: obj.id})
            self.assert200(method(endpoint, {title_field: "Correction"}))
            self.assert403(self.delete(endpoint))
            self.assert403(method(endpoint, {title_field: "Denied", "private": not obj.private}))
            for field in (deleted, archived):
                if field:
                    self.assert403(method(endpoint, {field: "2025-01-01T00:00:00"}))
            assert getattr(obj.reload(), title_field) == "Correction"

    def test_organization_key_only_sees_and_edits_its_own_reuses(self):
        org = OrganizationFactory()
        reuse = ReuseFactory(organization=org, private=True)
        other = ReuseFactory(organization=OrganizationFactory(), private=True)
        dataset = DatasetFactory(organization=org, private=True)
        _, secret = ApiToken.generate(
            org,
            grants=[Grant(scope=Scope.ORGANIZATION, target=org.id, permission=Action.UPDATE_REUSE)],
        )
        headers = {"X-API-KEY": secret}
        url = url_for("api.reuse", reuse=reuse.id)
        self.assert200(self.put(url, {"title": "Correction"}, headers=headers))
        self.assert403(self.delete(url, headers=headers))
        self.assert403(
            self.put(url_for("api.reuse", reuse=other), {"title": "Denied"}, headers=headers)
        )
        self.assert404(self.get(url_for("api.dataset", dataset=dataset), headers=headers))
        result = self.get(url_for("api.reuses", private="true"), headers=headers)
        self.assert200(result)
        assert [row["id"] for row in result.json["data"]] == [str(reuse.id)]

    def test_same_id_on_different_types_does_not_share_permissions(self):
        reuse = ReuseFactory(organization=OrganizationFactory(), private=True)
        dataset = DatasetFactory(id=reuse.id, organization=reuse.organization, private=True)
        self.login(
            UserFactory(grants=[Grant(scope=Scope.REUSE, target=reuse.id, role=Role.EDITOR)])
        )
        self.assert200(self.get(url_for("api.reuse", reuse=reuse)))
        self.assert404(self.get(url_for("api.dataset", dataset=dataset)))
        self.assert403(self.delete(url_for("api.dataset", dataset=dataset)))

    def test_targeted_visualization_update_cannot_publish(self):
        chart = VisualizationFactory(organization=OrganizationFactory(), private=True)
        self.login(
            UserFactory(
                grants=[
                    Grant(
                        scope=Scope.VISUALIZATION,
                        target=chart.id,
                        permission=Action.UPDATE_VISUALIZATION,
                    )
                ]
            )
        )
        url = url_for("api.visualization", visualization=chart.id)
        self.assert200(self.patch(url, {"title": "Correction"}))
        self.assert403(self.patch(url, {"private": False}))
        self.assert403(self.delete(url))

    def test_assignments_are_idempotent_and_preserve_individual_grants(self):
        admin = self.login()
        user = UserFactory()
        org = OrganizationFactory(admins=[admin], contributors=[user])
        reuse = ReuseFactory(organization=org)
        service = DataserviceFactory(organization=org)
        org.member(user).grants = [
            Grant(scope=Scope.DATASERVICE, target=service.id, permission=Action.UPDATE_DATASERVICE)
        ]
        org.save()
        url = url_for("api.member_grants", org=org, user=user)
        for scope in (f"reuse:{reuse.id}", f"dataservice:{service.id}"):
            assignment = {"scope": scope, "role": "editor"}
            initial = self.post(url, assignment)
            self.assert201(initial)
            repeated = self.post(url, assignment)
            self.assert200(repeated)
            assert repeated.json == initial.json
            self.assert204(self.delete(f"{url}{initial.json['id']}/"))
        self.login(user)
        self.assert403(self.put(url_for("api.reuse", reuse=reuse), {"title": "Denied"}))
        self.assert200(
            self.patch(url_for("api.dataservice", dataservice=service), {"title": "Correction"})
        )
        self.assert403(self.delete(url_for("api.dataservice", dataservice=service.id)))


class ScopedDatasetTest(APITestCase):
    def setUp(self):
        super().setUp()
        self.org = OrganizationFactory()
        self.dataset = DatasetFactory(
            organization=self.org,
            private=True,
            resources=[ResourceFactory.build(filetype="remote")],
        )
        self.url = url_for("api.dataset", dataset=self.dataset)
        self.rid = self.dataset.resources[0].id
        self.resource = url_for("api.resource", dataset=self.dataset, rid=self.rid)

    def test_dataset_permissions_reflect_the_current_credential(self):
        user = grantee(Action.UPDATE_DATASET, Action.REPLACE_RESOURCE, Action.UPDATE_REUSE)
        grant = Grant(
            scope=Scope.DATASET, target=self.dataset.id, permission=Action.REPLACE_RESOURCE
        )
        _, secret = ApiToken.generate(user, grants=[grant])
        urls = (self.url, url_for("apiv2.dataset", dataset=self.dataset))
        for url in urls:
            response = self.get(url, headers={"X-API-KEY": secret})
            self.assert200(response)
            assert response.json["permissions"] == ["resource:replace"]

        self.login(user)
        effective = url_for(
            "api.effective_permissions", user=user, scope=f"dataset:{self.dataset.id}"
        )
        expected = ["dataset:update", "resource:replace"]
        assert self.get(effective).json["permissions"] == expected
        for url in urls:
            assert self.get(url).json["permissions"] == expected

    def test_reassign_requires_rights_on_the_original_producer(self):
        destination = OrganizationFactory()
        self.login(
            UserFactory(
                grants=[
                    Grant(scope=Scope.PLATFORM, permission=Action.REASSIGN),
                    Grant(
                        scope=Scope.ORGANIZATION,
                        target=self.org.id,
                        permission=Action.UPDATE_DATASET,
                    ),
                    Grant(
                        scope=Scope.ORGANIZATION, target=self.org.id, permission=Action.UPDATE_REUSE
                    ),
                ]
            )
        )
        reuse = ReuseFactory(organization=self.org)
        data = {"organization": {"id": str(destination.id)}}
        self.assert200(self.put(self.url, data))
        self.assert200(self.put(url_for("api.reuse", reuse=reuse), data))
        assert self.dataset.reload().organization == destination
        assert reuse.reload().organization == destination
        self.assert403(self.put(self.url, {"organization": str(self.org.id)}))

    def test_reserved_extras_in_full_dataset_and_resource_updates(self):
        self.dataset.resources[0].extras["analysis:checksum"] = "original"
        self.dataset.extras["transport:url"] = "https://example.org/"
        self.dataset.save()
        self.login(
            grantee(
                Action.UPDATE_DATASET,
                Action.UPDATE_RESOURCE,
                Action.DATASET_RECOMMENDATIONS,
                Action.RESOURCE_CHECKS,
                scope=Scope.DATASET,
                target=self.dataset.id,
            )
        )
        self.assert200(
            self.put(
                self.resource, {"extras": {"check:status": "201", "analysis:checksum": "ignored"}}
            )
        )
        assert self.dataset.reload().resources[0].extras["check:status"] == 201
        assert self.dataset.resources[0].extras["analysis:checksum"] == "original"
        self.assert200(
            self.put(
                self.url,
                {
                    "extras": {"recommendations:sources": ["source"]},
                    "resources": [{"id": str(self.rid), "extras": {"check:status": "202"}}],
                },
            )
        )
        assert self.dataset.reload().extras["recommendations:sources"] == ["source"]
        assert self.dataset.extras["transport:url"] == "https://example.org/"
        assert self.dataset.resources[0].extras["analysis:checksum"] == "original"
        assert self.dataset.resources[0].extras["check:status"] == 202

    def test_reserved_extras_on_creation_follow_the_producer(self):
        org, other = OrganizationFactory(), OrganizationFactory()
        writer = self.login(UserFactory())
        for target, action in (
            (org, Action.CREATE_DATASET),
            (org, Action.DATASET_TRANSPORT),
            (other, Action.CREATE_DATASET),
        ):
            writer.grants.append(
                Grant(scope=Scope.ORGANIZATION, target=target.id, permission=action)
            )
        writer.save()
        for producer, expected in ((org, {"transport:mode": "bus", "own": 1}), (other, {"own": 1})):
            payload = DatasetFactory.as_dict()
            payload |= {"extras": {"transport:mode": "bus", "own": 1}, "organization": producer.id}
            response = self.post(url_for("api.datasets"), payload)
            self.assert201(response)
            assert response.json["extras"] == expected

    def test_personal_key_creation_checks_current_rights(self):
        self.login(UserFactory(grants=[Grant(scope=Scope.PLATFORM, role=Role.MODERATOR)]))
        url = url_for("api.api_tokens")
        for invalid in ([], None, [{"scope": "organization", "permission": "dataset:update"}]):
            self.assert400(self.post(url, {"owner": "me", "grants": invalid}))
        grant = {"scope": f"dataset:{self.dataset.id}", "permission": "dataset:delete"}
        self.assert403(self.post(url, {"owner": "me", "grants": [grant]}))
        grant["permission"] = "dataset:update"
        result = self.post(url, {"owner": "me", "grants": [grant]})
        self.assert201(result)
        assert result.json["inherit_permissions"] is False
        assert self.get(url_for("api.api_tokens", owner="me")).json[0]["grants"] == [grant]

    def test_organization_key_management_is_local(self):
        user = self.login()
        other_admin = UserFactory()
        self.org.members = [
            Member(user=user, grants=[Grant.organization_role(self.org.id, Role.ADMIN)]),
            Member(user=other_admin, grants=[Grant.organization_role(self.org.id, Role.ADMIN)]),
            Member(user=UserFactory(), grants=[Grant.organization_role(self.org.id, Role.EDITOR)]),
        ]
        self.org.save()
        owner = f"organization:{self.org.id}"
        url = url_for("api.api_tokens", owner=owner)
        self.assert403(self.get(url_for("api.api_tokens", owner="platform")))
        self.assert403(
            self.get(url_for("api.api_tokens", owner=f"organization:{OrganizationFactory().id}"))
        )
        grant = {"scope": "platform", "permission": "dataset:update"}
        self.assert400(self.post(url_for("api.api_tokens"), {"owner": owner, "grants": [grant]}))
        grant["scope"] = owner
        with capture_mails() as mails:
            result = self.post(
                url_for("api.api_tokens"), {"owner": owner, "name": "Publisher", "grants": [grant]}
            )
        self.assert201(result)
        assert len(mails) == 2
        assert {mail.recipients[0] for mail in mails} == {user.email, other_admin.email}
        assert all(result.json["token"] not in mail.body for mail in mails)
        assert result.json["token"]
        listed = self.get(url).json
        assert len(listed) == 1 and "token" not in listed[0]
        assert listed[0]["name"] == "Publisher"
        assert listed[0]["created_by"]["id"] == str(user.id)
        assert self.get(url_for("api.api_tokens", owner="me")).json == []
        token = ApiToken.objects.get(id=result.json["id"])
        assert token.created_by == user and token.user is None
        self.assert204(self.delete(url_for("api.api_token", api_token=token.id)))
        assert self.get(url).json == []

    def test_token_manager_scope(self):
        org_keys = url_for("api.api_tokens", owner=f"organization:{self.org.id}")
        other_keys = url_for("api.api_tokens", owner=f"organization:{OrganizationFactory().id}")
        platform_keys = url_for("api.api_tokens", owner="platform")
        self.login(grantee(Action.MANAGE_KEYS, scope=Scope.ORGANIZATION, target=self.org.id))
        self.assert200(self.get(org_keys))
        self.assert403(self.get(other_keys))
        self.assert403(self.get(platform_keys))
        self.login(grantee(Action.MANAGE_KEYS))
        self.assert200(self.get(org_keys))
        self.assert200(self.get(other_keys))
        self.assert200(self.get(platform_keys))

    def test_platform_key_requires_delegated_actions_only_at_creation(self):
        url = url_for("api.api_tokens")
        payload = {
            "owner": "platform",
            "grants": [{"scope": "platform", "permission": "resource:write_checks"}],
        }
        self.login()
        self.assert403(self.post(url, payload))
        self.logout()
        manager = self.login(grantee(Action.MANAGE_KEYS))
        self.assert403(self.post(url, payload))
        self.login(grantee(Action.MANAGE_KEYS, Action.RESOURCE_CHECKS))
        result = self.post(url, payload)
        self.assert201(result)
        assert result.json["owner_type"] == "platform"
        listed = self.get(url_for("api.api_tokens", owner="platform"))
        assert listed.json[0]["grants"] == payload["grants"]
        revoke = url_for("api.api_token", api_token=result.json["id"])
        self.login(grantee(Action.RESOURCE_CHECKS))
        self.assert403(self.delete(revoke))
        self.login(manager)
        self.assert204(self.delete(revoke))

    def test_org_lists_include_only_accessible_drafts(self):
        reuse = ReuseFactory(organization=self.org, private=True)
        ReuseFactory(organization=self.org, private=True)
        DatasetFactory(organization=self.org, private=True)
        self.login(
            UserFactory(
                grants=[
                    Grant(
                        scope=Scope.DATASET,
                        target=self.dataset.id,
                        permission=Action.UPDATE_DATASET,
                    ),
                    Grant(scope=Scope.REUSE, target=reuse.id, permission=Action.UPDATE_REUSE),
                ]
            )
        )
        datasets = self.get(url_for("api.org_datasets", org=self.org)).json["data"]
        reuses = self.get(url_for("api.org_reuses", org=self.org)).json
        assert [d["id"] for d in datasets] == [str(self.dataset.id)]
        assert [r["id"] for r in reuses] == [str(reuse.id)]

    def test_external_editor_sees_only_drafts_in_scope(self):
        other = DatasetFactory(org=True, private=True)
        self.login(
            UserFactory(
                grants=[
                    Grant(
                        scope=Scope.ORGANIZATION,
                        target=self.org.id,
                        permission=Action.UPDATE_DATASET,
                    )
                ]
            )
        )
        self.assert200(self.get(self.url))
        self.assert404(self.get(url_for("api.dataset", dataset=other)))
        for endpoint in ("api.datasets", "apiv2.datasets"):
            result = self.get(url_for(endpoint, private="true", page_size=1))
            self.assert200(result)
            assert result.json["total"] == 1
            assert result.json["data"][0]["id"] == str(self.dataset.id)
        self.assert200(self.put(self.url, {"description": "Edited"}))
        self.assert403(self.put(self.url, {"private": False}))
        self.assert403(self.delete(self.url))
        self.assert403(self.put(self.resource, {"title": "Rejected"}))

    def test_moderator_cannot_change_resources_or_lifecycle(self):
        self.login(UserFactory(grants=[Grant(scope=Scope.PLATFORM, role=Role.MODERATOR)]))
        result = self.put(self.url, {"description": "Edited"})
        self.assert200(result)
        assert result.json["permissions"] == ["dataset:update"]
        nested = self.get(self.url).json["resources"]
        nested[0]["url"] = "https://example.org/replaced.csv"
        for changes in (
            {"resources": nested},
            {"archived": "2025-01-01T00:00:00"},
            {"private": False},
        ):
            self.assert403(self.put(self.url, {"description": "Rejected", **changes}))
        self.assert403(self.delete(self.resource))
        self.assert200(self.put(self.url, {"resources": []}))
        self.dataset.reload()
        assert self.dataset.description == "Edited"
        assert len(self.dataset.resources) == 1

    def test_lifecycle_actions_without_metadata_access(self):
        self.login(
            grantee(
                Action.ARCHIVE_DATASET,
                Action.DATASET_VISIBILITY,
                Action.DELETE_DATASET,
                Action.RESTORE_DATASET,
                scope=Scope.DATASET,
                target=self.dataset.id,
            )
        )
        self.assert403(self.put(self.url, {"private": False, "title": "Denied"}))
        assert self.dataset.reload().private
        self.assert200(self.put(self.url, {"private": False}))
        assert not self.dataset.reload().private
        self.assert200(self.put(self.url, {"archived": "2025-01-01T00:00:00"}))
        assert self.dataset.reload().archived
        self.assert204(self.delete(self.url))
        assert self.dataset.reload().deleted
        self.assert200(self.put(self.url, {"deleted": None}))
        assert not self.dataset.reload().deleted

    def test_resource_metadata_grant_leaves_the_url_untouched(self):
        self.login(
            UserFactory(
                grants=[
                    Grant(
                        scope=Scope.DATASET,
                        target=self.dataset.id,
                        permission=Action.UPDATE_RESOURCE,
                    )
                ]
            )
        )
        self.assert200(self.put(self.resource, {"title": "Correction"}))
        self.assert403(self.put(self.resource, {"url": "https://example.org/other.csv"}))
        assert self.get(self.url).json["permissions"] == ["resource:update_metadata"]
        assert self.dataset.reload().resources[0].title == "Correction"

    def test_reorder_does_not_grant_replacement(self):
        self.login(
            UserFactory(
                grants=[
                    Grant(
                        scope=Scope.DATASET,
                        target=self.dataset.id,
                        permission=Action.REORDER_RESOURCES,
                    )
                ]
            )
        )
        url = url_for("api.resources", dataset=self.dataset)
        self.assert200(self.put(url, [str(self.rid)]))
        self.assert403(
            self.put(url, [{"id": str(self.rid), "url": "https://example.org/file.csv"}])
        )

    def test_speaking_for_an_organization_is_independent_of_editing(self):
        user = UserFactory()
        other = DatasetFactory(organization=self.org)
        self.org.members = [
            Member(
                user=user,
                grants=[
                    Grant(scope=Scope.DATASET, target=self.dataset.id, permission=Action.SPEAK),
                    Grant(scope=Scope.DATASET, target=other.id, permission=Action.UPDATE_DATASET),
                ],
            )
        ]
        self.org.save()
        self.login(user)
        self.assert403(self.put(self.url, {"description": "Rejected"}))
        for subject, expected in ((self.dataset, 201), (other, 400)):
            response = self.post(
                url_for("api.discussions"),
                {
                    "title": "Question",
                    "comment": "Details",
                    "organization": self.org.id,
                    "subject": {"class": "Dataset", "id": subject.id},
                },
            )
            assert response.status_code == expected

    def test_platform_grants_follow_the_dataset_until_purge(self):
        grant = Grant(scope=Scope.DATASET, target=self.dataset.id, permission=Action.UPDATE_DATASET)
        user = UserFactory(grants=[grant])
        self.org.members = [
            Member(
                user=user,
                grants=[
                    Grant(scope=Scope.DATASET, target=self.dataset.id, role=Role.EDITOR),
                ],
            )
        ]
        self.org.save()
        token, secret = ApiToken.generate(Scope.PLATFORM, grants=[grant])
        headers = {"X-API-KEY": secret}
        self.assert200(self.put(self.url, {"description": "Allowed"}, headers=headers))
        self.dataset.reload()
        self.dataset.organization = OrganizationFactory()
        self.dataset.save()
        assert not self.org.reload().member(user).grants
        self.assert200(self.put(self.url, {"description": "Transferred"}, headers=headers))
        self.login(user)
        self.assert200(self.put(self.url, {"description": "Updated by user"}))
        self.assert403(self.delete(self.resource))
        self.dataset.reload().delete()
        assert not self.org.reload().member(user).grants
        assert not user.reload().grants
        assert not token.reload().grants

    def test_personal_key_is_bounded_by_current_membership(self):
        user = UserFactory()
        self.org.members = [
            Member(user=user, grants=[Grant.organization_role(self.org.id, Role.EDITOR)])
        ]
        self.org.save()
        _, secret = ApiToken.generate(
            user,
            grants=[
                Grant(
                    scope=Scope.DATASET, target=self.dataset.id, permission=Action.UPDATE_DATASET
                ),
                Grant(
                    scope=Scope.DATASET, target=self.dataset.id, permission=Action.DELETE_RESOURCE
                ),
            ],
        )
        headers = {"X-API-KEY": secret}
        self.assert200(self.put(self.url, {"description": "Allowed"}, headers=headers))
        self.assert403(self.delete(self.url, headers=headers))
        self.org.update(set__members=[])
        self.assert403(self.put(self.url, {"title": "Denied"}, headers=headers))
        assert self.dataset.reload().description == "Allowed"

    def test_organization_key_survives_creator_and_stops_at_transfer(self):
        user = UserFactory()
        self.org.members = [
            Member(user=user, grants=[Grant.organization_role(self.org.id, Role.ADMIN)])
        ]
        self.org.save()
        _, secret = ApiToken.generate(
            self.org,
            created_by=user,
            grants=[
                Grant(
                    scope=Scope.DATASET,
                    target=self.dataset.id,
                    permission=Action.REPLACE_RESOURCE,
                )
            ],
        )
        headers = {"X-API-KEY": secret}
        self.org.update(set__members=[])
        user.mark_as_deleted()
        self.assert200(
            self.put(self.resource, {"url": "https://example.org/forecast.csv"}, headers=headers)
        )
        self.assert403(self.put(self.resource, {"title": "No"}, headers=headers))
        self.assert403(self.get(url_for("api.me"), headers=headers))
        self.dataset.reload()
        assert self.dataset.resources[0].url == "https://example.org/forecast.csv"
        self.dataset.organization = OrganizationFactory()
        self.dataset.save()
        self.assert403(
            self.put(self.resource, {"url": "https://example.org/old.csv"}, headers=headers)
        )
        self.dataset.organization = self.org
        self.dataset.save()
        self.assert403(
            self.put(self.resource, {"url": "https://example.org/returned.csv"}, headers=headers)
        )

    def test_organization_key_is_suspended_only_while_deleted(self):
        token, secret = ApiToken.generate(
            self.org,
            grants=[
                Grant(
                    scope=Scope.ORGANIZATION,
                    target=self.org.id,
                    permission=Action.UPDATE_DATASET,
                )
            ],
        )
        self.org.deleted = token.created_at
        self.org.save()
        headers = {"X-API-KEY": secret}
        self.assert401(self.put(self.url, {"title": "Denied"}, headers=headers))
        self.org.deleted = None
        self.org.save()
        self.assert200(self.put(self.url, {"description": "Restored"}, headers=headers))
        token.revoke()
        self.org.deleted = token.created_at
        self.org.save()
        self.org.deleted = None
        self.org.save()
        self.assert401(self.put(self.url, {"title": "Revoked"}, headers=headers))

    def test_unrestricted_key_does_not_inherit_platform_grants(self):
        user = UserFactory(grants=[Grant(scope=Scope.PLATFORM, role=Role.MODERATOR)])
        _, secret = ApiToken.generate(user)
        self.assert403(self.put(self.url, {"title": "Denied"}, headers={"X-API-KEY": secret}))

    def test_service_key_only_writes_its_dataset_namespace(self):
        _, secret = ApiToken.generate(
            Scope.PLATFORM,
            grants=[Grant(scope=Scope.PLATFORM, permission=Action.DATASET_RECOMMENDATIONS)],
        )
        headers = {"X-API-KEY": secret}
        url = url_for("apiv2.dataset_extras", dataset=self.dataset)
        self.assert200(self.put(url, {"recommendations:sources": ["source"]}, headers=headers))
        self.assert400(
            self.put(url, {"recommendations:sources": None, "ecologie:test": 1}, headers=headers)
        )
        assert self.dataset.reload().extras["recommendations:sources"] == ["source"]
        self.assert204(self.delete(url, ["recommendations:sources"], headers=headers))

    def test_service_key_only_writes_reserved_extras(self):
        token, secret = ApiToken.generate(
            Scope.PLATFORM,
            grants=[
                Grant(scope=Scope.PLATFORM, permission=Action.RESOURCE_CHECKS),
                Grant(scope=Scope.PLATFORM, permission=Action.RESOURCE_ANALYSIS),
            ],
        )
        headers = {"X-API-KEY": secret}
        url = url_for("apiv2.resource_extras", dataset=self.dataset, rid=self.rid)
        self.assert200(
            self.put(url, {"check:status": 200, "analysis:checksum": "abc"}, headers=headers)
        )
        for key in ("csv-export:model", "validation-report:valid", "dcat"):
            self.assert400(self.put(url, {"check:status": 400, key: None}, headers=headers))
            self.assert400(self.delete(url, [key], headers=headers))
        self.assert403(self.put(url, {"check:status": 400, "other": "x"}, headers=headers))
        self.assert403(self.delete(self.url, headers=headers))
        assert self.dataset.reload().resources[0].extras["check:status"] == 200
        assert self.dataset.resources[0].extras["analysis:checksum"] == "abc"
        self.assert204(self.delete(url, ["analysis:checksum"], headers=headers))
        token.revoke()
        self.assert401(self.put(url, {"check:status": 400}, headers=headers))

    def test_organization_key_creates_for_its_organization(self):
        _, secret = ApiToken.generate(
            self.org,
            grants=[
                Grant(
                    scope=Scope.ORGANIZATION,
                    target=self.org.id,
                    permission=Action.CREATE_DATASET,
                )
            ],
        )
        response = self.post(
            url_for("api.datasets"), DatasetFactory.as_dict(), headers={"X-API-KEY": secret}
        )
        self.assert201(response)
        created = Dataset.objects.get(id=response.json["id"])
        assert created.organization == self.org
        assert created.owner is None

    def test_no_platform_grant_on_an_organization_key(self):
        for grant in (
            Grant(scope=Scope.PLATFORM, role=Role.SYSADMIN),
            Grant(scope=Scope.PLATFORM, permission=Action.UPDATE_DATASET),
            Grant(scope=Scope.ORGANIZATION, target=self.org.id, permission=Action.RESOURCE_CHECKS),
        ):
            with pytest.raises(ValidationError):
                ApiToken.generate(self.org, grants=[grant])

    def test_organization_editor_key_is_limited_to_the_organization(self):
        self.login(AdminFactory())
        grant = {"scope": f"organization:{self.org.id}", "role": "editor"}
        result = self.post(url_for("api.api_tokens"), {"owner": grant["scope"], "grants": [grant]})
        self.assert201(result)
        listed = self.get(url_for("api.api_tokens", owner=grant["scope"]))
        assert listed.json[0]["grants"] == [grant]
        self.logout()
        headers = {"X-API-KEY": result.json["token"]}
        self.assert200(self.put(self.url, {"title": "Changed"}, headers=headers))
        other = url_for("api.dataset", dataset=DatasetFactory())
        self.assert403(self.put(other, {"title": "Changed"}, headers=headers))

    def test_platform_moderator_key(self):
        url = url_for("api.api_tokens")
        data = {"owner": "platform", "grants": [{"scope": "platform", "role": "moderator"}]}
        self.login(grantee(Action.MANAGE_KEYS, Action.UPDATE_DATASET))
        self.assert403(self.post(url, data))
        self.login(AdminFactory())
        result = self.post(url, data)
        self.assert201(result)
        self.logout()
        headers = {"X-API-KEY": result.json["token"]}
        self.assert403(self.delete(self.url, headers=headers))
        self.assert200(self.put(self.url, {"title": "Changed"}, headers=headers))

    def test_only_platform_can_delegate_feature_to_a_service_key(self):
        grant = Grant(
            scope=Scope.DATASET, target=self.dataset.id, permission=Action.FEATURE_DATASET
        )
        self.org.members = [Member(user=UserFactory(), grants=[grant])]
        with pytest.raises(ValidationError, match=f"cannot grant {Action.FEATURE_DATASET}"):
            self.org.save()
        with pytest.raises(ValidationError):
            ApiToken.generate(self.org, grants=[grant])
        _, secret = ApiToken.generate(Scope.PLATFORM, grants=[grant])
        headers = {"X-API-KEY": secret}
        self.assert200(
            self.post(url_for("api.dataset_featured", dataset=self.dataset), headers=headers)
        )
        self.assert403(
            self.post(url_for("api.dataset_featured", dataset=DatasetFactory()), headers=headers)
        )

    def test_organization_scope_cannot_grant_platform_management(self):
        grant = Grant(scope=Scope.ORGANIZATION, target=self.org.id, permission=Action.UPDATE_SITE)
        with pytest.raises(ValidationError, match=f"{Action.UPDATE_SITE}.*{Scope.ORGANIZATION}"):
            grant.validate()
