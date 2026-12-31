from datetime import UTC, datetime

import pytest
from flask import url_for
from mongoengine import ValidationError

from udata.auth.grants import Action, Grant, Role, Scope
from udata.core.dataservices.factories import DataserviceFactory
from udata.core.dataset.factories import CommunityResourceFactory, DatasetFactory, ResourceFactory
from udata.core.organization.factories import OrganizationFactory
from udata.core.organization.models import Member
from udata.core.post.factories import PostFactory
from udata.core.reuse.factories import ReuseFactory
from udata.core.topic.factories import TopicFactory
from udata.core.user.factories import UserFactory
from udata.core.visualizations.factories import VisualizationFactory
from udata.features.notifications.events import responsible_recipients

from . import APITestCase, PytestOnlyAPITestCase
from .permission_helpers import grant, grantee


class GrantManagementTest(APITestCase):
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
        assert roles["admin"]["scopes"] == ["organization"]
        assert roles["contributor"]["scopes"] == ["organization", "user"]
        assert roles["editor"]["scopes"] == sorted(catalogue["scopes"])
        assert roles["admin"]["label"] == "Administrateur"
        assert roles["contributor"]["description"] == "Peut créer des contenus."
        assert "dataset:create" in roles["contributor"]["permissions"]
        assert "dataset:update" not in roles["contributor"]["permissions"]
        assert "resource:write_checks" in catalogue["scopes"]["dataset"]
        assert "contact_point:create" in catalogue["scopes"]["organization"]
        assert "contact_point:update" in catalogue["scopes"]["contact_point"]
        assert "harvest_source:run" in catalogue["scopes"]["harvest_source"]
        assert "harvest_error:read_details" in catalogue["scopes"]["platform"]
        assert "harvest_error:read_details" not in catalogue["scopes"]["organization"]
        assert "community_resource:update" in catalogue["scopes"]["organization"]
        assert "community_resource:update" in catalogue["scopes"]["community_resource"]
        assert "me:read" in catalogue["scopes"]["platform"]
        assert "dataset:update" in catalogue["scopes"]["user"]
        assert "user:delete" not in catalogue["scopes"]["user"]
        assert "user:delete" not in catalogue["scopes"]["organization"]
        assert "resource:write_checks" not in catalogue["member_permissions"]

    def test_member_grants_require_authentication(self):
        user = UserFactory()
        org = OrganizationFactory(editors=[user])
        self.assert401(self.get(url_for("api.member_grants", org=org, user=user)))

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
        org.add_member_grant(manager, grant(Action.ROLES, org))
        self.login(manager)
        grants_url = url_for("api.member_grants", org=org, user=user)
        assert self.get(url).json["members"][0]["grants"] == self.get(grants_url).json["grants"]

    def test_member_grants_are_bounded_and_keep_assignments(self):
        admin = UserFactory()
        user = UserFactory()
        org = OrganizationFactory(admins=[admin], readers=[user])
        assigned = DatasetFactory(organization=org)
        other = DatasetFactory(organization=org)
        assignment = Grant.editor(assigned)
        assignment.created_at = datetime(2025, 6, 12, tzinfo=UTC)
        org.add_member_grant(user, assignment)
        url = url_for("api.member_grants", org=org, user=user)
        data = {"scope": f"dataset:{other.id}", "permission": "dataset:update"}
        self.login(user)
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
        permissions = self.get(url_for("api.dataset", dataset=other)).json["permissions"]
        assert permissions == ["dataset:update"]
        assert self.get(url).json == listed
        self.assert403(self.delete(f"{url}{response.json['id']}/"))
        self.login(admin)
        self.assert204(self.delete(f"{url}{response.json['id']}/"))
        assert self.get(url).json["grants"] == [listed["grants"][0]]

    def test_organization_scope_cannot_grant_platform_management(self):
        org = OrganizationFactory()
        with pytest.raises(ValidationError, match=f"{Action.UPDATE_SITE}.*{Scope.ORGANIZATION}"):
            grant(Action.UPDATE_SITE, org).validate()


class ScopedContentTest(PytestOnlyAPITestCase):
    def test_personal_catalogue_excludes_site_posts(self):
        author = self.login()
        OrganizationFactory(editors=[author])
        draft = PostFactory(published=None, owner=author)
        assert self.get(url_for("api.posts", with_drafts=True)).json["data"] == []
        url = url_for("api.post", post=draft.id)
        self.assert404(self.get(url))
        self.assert403(self.put(url, {"name": "Denied"}))
        self.assert403(self.delete(url))

    @pytest.mark.parametrize("endpoint", ["apiv2.topic", "apiv2.topic_elements"])
    def test_topic_drafts_remain_accessible_by_link(self, endpoint):
        topic = TopicFactory(private=True, organization=OrganizationFactory())
        url = url_for(endpoint, topic=topic)
        self.assert200(self.get(url))
        self.login(grantee(Action.UPDATE_TOPIC, target=topic))
        self.assert200(self.get(url))

    def test_same_id_on_different_types_does_not_share_permissions(self):
        reuse = ReuseFactory(organization=OrganizationFactory(), private=True)
        dataset = DatasetFactory(id=reuse.id, organization=reuse.organization, private=True)
        self.login(grantee(Role.EDITOR, target=reuse))
        self.assert200(self.get(url_for("api.reuse", reuse=reuse)))
        self.assert200(self.get(url_for("api.dataset", dataset=dataset)))
        self.assert403(self.delete(url_for("api.dataset", dataset=dataset)))

    def test_targeted_visualization_update_cannot_publish(self):
        chart = VisualizationFactory(organization=OrganizationFactory(), private=True)
        self.login(grantee(Action.UPDATE_VISUALIZATION, target=chart))
        url = url_for("api.visualization", visualization=chart.id)
        self.assert200(self.patch(url, {"title": "Correction"}))
        self.assert403(self.patch(url, {"private": False}))
        self.assert403(self.delete(url))

    def test_assignments_are_idempotent_and_preserve_individual_grants(self):
        admin = self.login()
        user = UserFactory()
        org = OrganizationFactory(admins=[admin], readers=[user])
        reuse = ReuseFactory(organization=org)
        service = DataserviceFactory(organization=org)
        org.add_member_grant(user, grant(Action.UPDATE_DATASERVICE, service))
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

    def add_member(self, user, *grants):
        self.org.members.append(Member(user=user, grants=list(grants)))
        self.org.save()

    def test_dataset_permissions_reflect_the_member_grants(self):
        self.login(
            grantee(
                Action.UPDATE_DATASET, Action.REPLACE_RESOURCE, Action.UPDATE_REUSE, target=self.org
            )
        )
        urls = (self.url, url_for("apiv2.dataset", dataset=self.dataset))
        expected = ["dataset:update", "resource:replace"]
        for url in urls:
            assert self.get(url).json["permissions"] == expected

    def test_member_sees_only_drafts_in_their_organization(self):
        other = DatasetFactory(org=True, private=True)
        self.login(grantee(Action.UPDATE_DATASET, target=self.org))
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

    def test_dataset_update_cannot_change_resources_or_lifecycle(self):
        self.login(grantee(Action.UPDATE_DATASET, target=self.dataset))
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
                target=self.dataset,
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
        self.login(grantee(Action.UPDATE_RESOURCE, target=self.dataset))
        self.assert200(self.put(self.resource, {"title": "Correction"}))
        self.assert403(self.put(self.resource, {"url": "https://example.org/other.csv"}))
        assert self.get(self.url).json["permissions"] == ["resource:update_metadata"]
        assert self.dataset.reload().resources[0].title == "Correction"

    def test_reorder_does_not_grant_replacement(self):
        self.login(grantee(Action.REORDER_RESOURCES, target=self.dataset))
        url = url_for("api.resources", dataset=self.dataset)
        self.assert200(self.put(url, [str(self.rid)]))
        self.assert403(
            self.put(url, [{"id": str(self.rid), "url": "https://example.org/file.csv"}])
        )

    def test_speaking_for_an_organization_is_independent_of_editing(self):
        user = UserFactory()
        other = DatasetFactory(organization=self.org)
        self.add_member(
            user, grant(Action.SPEAK, self.dataset), grant(Action.UPDATE_DATASET, other)
        )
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
