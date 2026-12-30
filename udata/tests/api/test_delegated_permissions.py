from datetime import UTC, datetime

import pytest
import requests_mock
from flask import url_for

from udata.auth.grants import Action, Role
from udata.core.dataservices.factories import DataserviceFactory
from udata.core.dataset.factories import CommunityResourceFactory, DatasetFactory, ResourceFactory
from udata.core.discussions.factories import DiscussionFactory, MessageDiscussionFactory
from udata.core.jobs.models import PeriodicTask
from udata.core.organization.factories import OrganizationFactory
from udata.core.organization.tasks import purge_organizations
from udata.core.reports.models import Report
from udata.core.reuse.factories import ReuseFactory
from udata.core.topic.factories import TopicFactory
from udata.core.user.factories import AdminFactory, UserFactory
from udata.core.visualizations.factories import VisualizationFactory
from udata.harvest.models import HarvestError
from udata.harvest.notifications import HarvestSourcePending
from udata.harvest.tests.factories import (
    HarvestJobFactory,
    HarvestSourceFactory,
    MockBackendsMixin,
)
from udata.tests.api import PytestOnlyAPITestCase
from udata.tests.helpers import create_test_image

from .permission_helpers import grantee, key_headers


class HarvestDelegationTest(MockBackendsMixin, PytestOnlyAPITestCase):
    @pytest.mark.parametrize("as_key", [False, True], ids=["user", "organization-key"])
    def test_create_source_for_organization_does_not_allow_deletion(self, as_key):
        org = OrganizationFactory()
        data = {"name": "Source", "url": "https://example.org", "backend": "factory"}
        headers = {}
        if as_key:
            headers = key_headers(org, Action.CREATE_SOURCE)
        else:
            self.login(grantee(Action.CREATE_SOURCE, target=org))
            data["organization"] = str(org.id)

        response = self.post(url_for("api.harvest_sources"), data, headers=headers)
        self.assert201(response)
        assert response.json["organization"]["id"] == str(org.id)
        self.assert403(
            self.delete(url_for("api.harvest_source", source=response.json["id"]), headers=headers)
        )

    def test_pending_source_reaches_eligible_reviewers(self):
        moderator = grantee(Role.MODERATOR)
        owner = grantee(Action.VALIDATE)
        source = HarvestSourceFactory(organization=OrganizationFactory(admins=[owner]))
        recipients = {r.user.id for r in HarvestSourcePending(source).recipients()}
        assert moderator.id in recipients
        assert owner.id in recipients

    def test_personal_key_can_validate_own_harvester(self):
        user = self.login(grantee(Action.VALIDATE))
        source = HarvestSourceFactory(organization=OrganizationFactory(admins=[user]))
        response = self.post(
            url_for("api.api_tokens"),
            {
                "owner": f"user:{user.id}",
                "grants": [{"scope": "platform", "permission": Action.VALIDATE}],
            },
        )
        self.assert201(response)
        self.logout()
        headers = {"X-API-KEY": response.json["token"]}
        url = url_for("api.validate_harvest_source", source=source)
        self.assert200(self.post(url, {"state": "accepted"}, headers=headers))
        assert source.reload().validation.state == "accepted"

    def test_moderator_validates_harvester(self, mocker):
        user = self.login(grantee(Role.MODERATOR))
        source = HarvestSourceFactory(organization=OrganizationFactory(admins=[user]))
        preview = mocker.patch("udata.harvest.actions.preview", return_value={"items": []})
        self.assert200(self.get(url_for("api.preview_harvest_source", source=source)))
        preview.assert_called_once_with(source)
        url = url_for("api.validate_harvest_source", source=source)
        self.assert200(self.post(url, {"state": "accepted"}))
        assert source.reload().validation.state == "accepted"

    @pytest.mark.parametrize(
        "action,details",
        [(Action.UPDATE_DATASET, None), (Action.READ_HARVEST_ERROR_DETAILS, "trace")],
    )
    def test_read_harvest_error_details(self, action, details):
        self.login(grantee(action))
        job = HarvestJobFactory(errors=[HarvestError(message="oops", details="trace")])
        response = self.get(url_for("api.harvest_job", job=job))
        self.assert200(response)
        assert response.json["errors"][0]["details"] == details

    @pytest.mark.parametrize("action,status", [(Action.RUN, 403), (Action.SCHEDULE, 200)])
    def test_schedule_harvest_source(self, action, status):
        self.login(grantee(action))
        source = HarvestSourceFactory(organization=OrganizationFactory())
        url = url_for("api.schedule_harvest_source", source=source)
        self.assertStatus(self.post(url, "0 0 * * *"), status)


class AccountDelegationTest(PytestOnlyAPITestCase):
    def test_user_listing_cannot_search_email(self):
        target = UserFactory(first_name="Olivia", email="secretalias@secret-domain.fr")
        self.login(grantee(Action.LIST_USERS))
        for query in ("secretalias@secret-domain.fr", "secret-domain.fr"):
            assert self.get(url_for("api.users", q=query)).json["total"] == 0
        assert self.get(url_for("api.users", q="Olivia")).json["data"][0]["id"] == str(target.id)

    def test_update_user_allows_changing_a_sysadmin_avatar(self):
        self.login(grantee(Action.UPDATE_USER))
        target = AdminFactory()
        response = self.post(
            url_for("api.user_avatar", user=target),
            {"file": (create_test_image(), "test.png")},
            json=False,
        )
        self.assert200(response)
        assert target.reload().avatar

    @pytest.mark.parametrize("factory", [UserFactory, AdminFactory])
    def test_rotating_password_requires_its_own_permission(self, factory):
        target = factory()
        url = url_for("api.rotate_user_password", user=target)
        self.login(grantee(Action.UPDATE_USER))
        self.assert403(self.post(url))
        assert not target.reload().password_rotation_demanded

        self.login(grantee(Action.ROTATE_PASSWORD))
        self.assert204(self.post(url))
        assert target.reload().password_rotation_demanded

    def test_deleting_a_sysadmin_requires_delete_user(self):
        target = AdminFactory()
        url = url_for("api.user", user=target)
        self.login(grantee(Action.UPDATE_USER))
        self.assert403(self.delete(url))
        assert not target.reload().deleted

        self.login(grantee(Action.DELETE_USER))
        self.assert204(self.delete(url))
        assert target.reload().deleted

    @pytest.mark.parametrize("factory", [UserFactory, AdminFactory])
    def test_update_user_can_echo_status_but_changing_it_requires_change_status(self, factory):
        target = factory()
        url = url_for("api.user", user=target)
        self.login(grantee(Action.UPDATE_USER))
        self.assert200(self.put(url, {"first_name": "Alice", "active": target.active}))
        assert target.reload().first_name == "Alice"
        self.assert403(self.put(url, {"active": False}))
        assert target.reload().active

        self.login(grantee(Action.UPDATE_USER, Action.CHANGE_STATUS))
        self.assert200(self.put(url, {"active": False}))
        assert not target.reload().active


class JobDelegationTest(PytestOnlyAPITestCase):
    def test_disable_obsolete_job(self):
        task = PeriodicTask(
            name="old", task="removed", enabled=True, crontab=PeriodicTask.Crontab()
        ).save()
        self.login(grantee(Action.MANAGE_JOBS))
        url = url_for("api.job", id=task.id)
        self.assert200(self.put(url, {"enabled": False}))
        assert not task.reload().enabled
        self.assert400(self.put(url, {"enabled": True}))

    def test_job_manager_only_schedules_registered_jobs(self):
        self.login(grantee(Action.MANAGE_JOBS))
        data = {"name": "unlisted", "task": "unlisted", "crontab": {"minute": "0", "hour": "0"}}
        self.assert400(self.post(url_for("api.jobs"), data))
        assert PeriodicTask.objects.count() == 0

    @pytest.mark.parametrize("action,status", [(Action.READ_JOBS, 403), (Action.MANAGE_JOBS, 204)])
    def test_delete_job(self, action, status):
        self.login(grantee(action))
        task = PeriodicTask.objects.create(
            name="job", task="test-job", crontab=PeriodicTask.Crontab(minute="0", hour="0")
        )
        self.assertStatus(self.delete(url_for("api.job", id=task.id)), status)


class DelegatedTest(PytestOnlyAPITestCase):
    @pytest.mark.parametrize(
        "action,status", [(Action.READ_REPORTS, 403), (Action.HANDLE_REPORTS, 200)]
    )
    def test_update_and_dismiss_report(self, action, status):
        self.login(grantee(action))
        report = Report(subject=DatasetFactory(), reason="spam").save()
        self.assertStatus(self.patch(url_for("api.report", report=report), {}), status)
        self.assertStatus(self.post(url_for("api.dismiss_report", report=report)), status)

    @pytest.mark.parametrize(
        "action,status", [(Action.READ_REPORTS, 403), (Action.UPDATE_SITE, 200)]
    )
    def test_update_site(self, action, status):
        self.login(grantee(action))
        self.assertStatus(self.patch(url_for("api.site"), {"title": "New"}), status)

    def test_editing_a_community_resource_cannot_take_ownership(self):
        user = self.login(grantee(Action.UPDATE_COMMUNITY))
        org = OrganizationFactory(editors=[user])
        resource = CommunityResourceFactory(
            owner=UserFactory(), organization=None, dataset=DatasetFactory()
        )
        url = url_for("api.community_resource", community=resource)
        self.assert400(self.put(url, {"organization": str(org.id)}))
        assert resource.reload().organization is None

    def test_purge_org_revokes_grants(self):
        org = OrganizationFactory(deleted=datetime.now(UTC))
        user = grantee(Action.UPDATE_DATASET, target=org)
        purge_organizations()
        assert not user.reload().grants

    @pytest.mark.parametrize(
        "actions,expected_status",
        [
            ([Action.UPDATE_COMMUNITY], None),
            ([Action.UPDATE_COMMUNITY, Action.COMMUNITY_EXTRAS], 200),
        ],
    )
    def test_community_reserved_extras(self, actions, expected_status):
        self.login(grantee(*actions))
        resource = CommunityResourceFactory(
            organization=OrganizationFactory(), dataset=DatasetFactory()
        )
        url = url_for("api.community_resource", community=resource)
        self.assert200(self.put(url, {"extras": {"check:status": 200}}))
        assert resource.reload().extras.get("check:status") == expected_status

    def test_visualization_visibility_can_echo_content(self):
        chart = VisualizationFactory(organization=OrganizationFactory())
        self.login(grantee(Action.VISUALIZATION_VISIBILITY))
        url = url_for("api.visualization", visualization=chart.id)
        data = self.get(url).json
        data["private"] = True
        self.assert200(self.patch(url, data))
        assert chart.reload().private
        self.assert403(self.patch(url, {"title": "Denied"}))
        data["content"]["y_axis"]["label"] = "Denied"
        self.assert403(self.patch(url, data))
        assert chart.reload().content.y_axis.label != "Denied"

    def test_direct_grant_can_speak_for_an_organization(self):
        org, author = OrganizationFactory(), UserFactory()
        discussion = DiscussionFactory(
            subject=DatasetFactory(organization=org),
            user=author,
            organization=org,
            discussion=[
                MessageDiscussionFactory(posted_by=author, posted_by_organization=org)
                for _ in range(2)
            ],
        )
        self.login(grantee(Action.SPEAK))
        response = self.put(
            url_for("api.discussion_comment", id=discussion.id, cidx=1), {"comment": "Edited"}
        )
        self.assert200(response)
        assert discussion.reload().discussion[1].content == "Edited"

    @pytest.mark.options(
        PUBLISH_ON_RESOURCE_EVENTS=True,
        RESOURCES_ANALYSER_URI="http://hydra.test",
        RESOURCES_ANALYSER_API_KEY="key",
    )
    @pytest.mark.parametrize(
        "action,status", [(Action.UPDATE_RESOURCE, 403), (Action.ANALYZE, 202)]
    )
    def test_request_resource_analysis(self, action, status):
        self.login(grantee(action))
        resource = ResourceFactory()
        dataset = DatasetFactory(organization=OrganizationFactory(), resources=[resource])
        url = url_for("api.resource_analysis", dataset=dataset, rid=resource.id)
        with requests_mock.Mocker() as rmock:
            rmock.post("http://hydra.test/api/checks", json={"timeout": False, "error": None})
            self.assertStatus(self.post(url), status)

    @pytest.mark.parametrize(
        "factory,endpoint,name",
        [
            (DatasetFactory, "api.dataset_featured", "dataset"),
            (ReuseFactory, "api.reuse_featured", "reuse"),
            (DataserviceFactory, "api.dataservice_featured", "dataservice"),
            (TopicFactory, "apiv2.topic_featured", "topic"),
        ],
    )
    def test_feature_and_unfeature_require_feature_permission(self, factory, endpoint, name):
        obj = factory(featured=False, organization=OrganizationFactory())
        url = url_for(endpoint, **{name: obj})
        editor = grantee(Action(f"{name}:update"))
        curator = grantee(Action(f"{name}:feature"))

        self.login(editor)
        self.assert403(self.post(url))
        assert not obj.reload().featured
        self.login(curator)
        self.assert200(self.post(url))
        assert obj.reload().featured

        self.login(editor)
        self.assert403(self.delete(url))
        assert obj.reload().featured
        self.login(curator)
        self.assert200(self.delete(url))
        assert not obj.reload().featured

    @pytest.mark.parametrize(
        "factory,resource,argument,kind",
        [
            (DatasetFactory, "dataset", "dataset", "test-1"),
            (ReuseFactory, "reuse", "reuse", "test-1"),
            (OrganizationFactory, "organization", "org", "certified"),
        ],
    )
    def test_add_and_remove_badge_require_badge_permission(
        self, mocker, factory, resource, argument, kind
    ):
        mocker.patch.dict("udata.core.dataset.models.BADGES", {"test-1": "Test"})
        mocker.patch.dict("udata.core.reuse.models.BADGES", {"test-1": "Test"})
        obj = factory()
        add_url = url_for(f"api.{resource}_badges", **{argument: obj})
        remove_url = url_for(f"api.{resource}_badge", badge_kind=kind, **{argument: obj})
        editor = grantee(Action(f"{resource}:update"))
        curator = grantee(Action(f"{resource}:manage_badges"))

        self.login(editor)
        self.assert403(self.post(add_url, {"kind": kind}))
        assert obj.reload().get_badge(kind) is None
        self.login(curator)
        self.assert201(self.post(add_url, {"kind": kind}))
        assert obj.reload().get_badge(kind)

        self.login(editor)
        self.assert403(self.delete(remove_url))
        assert obj.reload().get_badge(kind)
        self.login(curator)
        self.assert204(self.delete(remove_url))
        assert obj.reload().get_badge(kind) is None


@pytest.mark.options(
    DOI_PREFIX="10.1234",
    DOI_REPO_USER="user",
    DOI_REPO_PASSWORD="pwd",
    DOI_PLATFORM_URI="https://api.test.datacite.org",
    CDATA_BASE_URL="https://www.data.gouv.fr",
)
class MintTest(PytestOnlyAPITestCase):
    @pytest.mark.parametrize(
        "action,status", [(Action.UPDATE_DATASET, 403), (Action.MINT_DOI, 200)]
    )
    def test_mint_doi(self, datacite, action, status):
        self.login(grantee(action))
        dataset = DatasetFactory(organization=OrganizationFactory())
        self.assertStatus(self.post(url_for("api.dataset_doi", dataset=dataset)), status)
