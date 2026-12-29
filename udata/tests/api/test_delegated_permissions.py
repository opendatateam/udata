from datetime import UTC, datetime

import pytest
import requests_mock
from flask import url_for

from udata.auth.grants import Action, Grant, Role, Scope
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

from .permission_helpers import grantee, org_key


class DelegatedTest(MockBackendsMixin, PytestOnlyAPITestCase):
    def test_organization_key_creates_a_harvester(self):
        org = OrganizationFactory()
        data = {"name": "Source", "url": "https://example.org", "backend": "factory"}
        headers = org_key(org, Action.CREATE_SOURCE)[1]
        response = self.post(url_for("api.harvest_sources"), data, headers=headers)
        self.assert201(response)
        assert response.json["organization"]["id"] == str(org.id)
        self.assert403(
            self.delete(url_for("api.harvest_source", source=response.json["id"]), headers=headers)
        )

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
        user = grantee(Action.UPDATE_DATASET, scope=Scope.ORGANIZATION, target=org.id)
        purge_organizations()
        assert not user.reload().grants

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

    def test_disable_obsolete_job(self):
        task = PeriodicTask(
            name="old", task="removed", enabled=True, crontab=PeriodicTask.Crontab()
        ).save()
        self.login(grantee(Action.MANAGE_JOBS))
        url = url_for("api.job", id=task.id)
        self.assert200(self.put(url, {"enabled": False}))
        assert not task.reload().enabled
        self.assert400(self.put(url, {"enabled": True}))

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

    def test_direct_harvest_creation(self):
        org = OrganizationFactory()
        self.login(grantee(Action.CREATE_SOURCE, scope=Scope.ORGANIZATION, target=org.id))
        data = {
            "name": "S",
            "url": "https://example.org",
            "backend": "factory",
            "organization": str(org.id),
        }
        self.assert201(self.post(url_for("api.harvest_sources"), data))

    def test_pending_source_reaches_eligible_reviewers(self):
        moderator = UserFactory(grants=[Grant(scope=Scope.PLATFORM, role=Role.MODERATOR)])
        owner = grantee(Action.VALIDATE)
        source = HarvestSourceFactory(organization=OrganizationFactory(admins=[owner]))
        recipients = {r.user.id for r in HarvestSourcePending(source).recipients()}
        assert moderator.id in recipients
        assert owner.id in recipients

    def test_account_permissions_apply_to_sysadmins(self):
        target = AdminFactory()
        url = url_for("api.user", user=target)
        rotate = url_for("api.rotate_user_password", user=target)
        self.login(grantee(Action.UPDATE_USER))
        self.assert403(self.put(url, {"active": False}))
        self.assert403(self.post(rotate))
        self.assert403(self.delete(url))

        self.login(grantee(Action.ROTATE_PASSWORD))
        self.assert204(self.post(rotate))
        assert target.reload().password_rotation_demanded
        self.login(grantee(Action.UPDATE_USER, Action.CHANGE_STATUS))
        self.assert200(self.put(url, {"active": False}))
        assert not target.reload().active
        self.login(grantee(Action.DELETE_USER))
        self.assert204(self.delete(url))
        assert target.reload().deleted

    def test_account_update_ignores_unchanged_status(self):
        target = UserFactory()
        self.login(grantee(Action.UPDATE_USER))
        url = url_for("api.user", user=target)
        self.assert200(self.put(url, {"first_name": "Alice", "active": target.active}))
        assert target.reload().first_name == "Alice"
        self.assert403(self.put(url, {"active": False}))

    def test_job_manager_only_schedules_registered_jobs(self):
        self.login(grantee(Action.MANAGE_JOBS))
        self.assert400(
            self.post(
                url_for("api.jobs"),
                {"name": "unlisted", "task": "unlisted", "crontab": {"minute": "0", "hour": "0"}},
            )
        )
        assert PeriodicTask.objects.count() == 0

    def test_personal_key_can_validate_own_harvester(self):
        user = self.login(grantee(Action.VALIDATE))
        source = HarvestSourceFactory(organization=OrganizationFactory(admins=[user]))
        response = self.post(
            url_for("api.api_tokens"),
            {"owner": "me", "grants": [{"scope": "platform", "permission": Action.VALIDATE}]},
        )
        self.assert201(response)
        self.logout()
        self.assert200(
            self.post(
                url_for("api.validate_harvest_source", source=source),
                {"state": "accepted"},
                headers={"X-API-KEY": response.json["token"]},
            )
        )

    def test_moderator_validates_harvester(self, mocker):
        user = self.login(UserFactory(grants=[Grant(scope=Scope.PLATFORM, role=Role.MODERATOR)]))
        source = HarvestSourceFactory(organization=OrganizationFactory(admins=[user]))
        preview = mocker.patch("udata.harvest.actions.preview", return_value={"items": []})
        self.assert200(self.get(url_for("api.preview_harvest_source", source=source)))
        preview.assert_called_once_with(source)
        response = self.post(
            url_for("api.validate_harvest_source", source=source), {"state": "accepted"}
        )
        assert (response.status_code, source.reload().validation.state) == (200, "accepted")

    def test_report_reader_cannot_handle(self):
        report = Report(subject=DatasetFactory(), reason="spam").save()
        url = url_for("api.dismiss_report", report=report)
        statuses = []
        for action in (Action.READ_REPORTS, Action.HANDLE_REPORTS):
            self.login(grantee(action))
            statuses.append(self.patch(url_for("api.report", report=report), {}).status_code)
            statuses.append(self.post(url).status_code)
        assert statuses == [403, 403, 200, 200]

    def test_job_reader_cannot_manage(self):
        statuses = []
        for action in (Action.READ_JOBS, Action.MANAGE_JOBS):
            task = PeriodicTask.objects.create(
                name=f"job {action}",
                task="test-job",
                crontab=PeriodicTask.Crontab(minute="0", hour="0"),
            )
            self.login(grantee(action))
            statuses.append(self.delete(url_for("api.job", id=task.id)).status_code)
        assert statuses == [403, 204]

    def test_report_reader_cannot_update_site(self):
        statuses = []
        for action in (Action.READ_REPORTS, Action.UPDATE_SITE):
            self.login(grantee(action))
            statuses.append(self.patch(url_for("api.site"), {"title": "New"}).status_code)
        assert statuses == [403, 200]

    def test_user_updater_cannot_rotate_password(self):
        target, statuses = UserFactory(), []
        for action in (Action.UPDATE_USER, Action.ROTATE_PASSWORD):
            self.login(grantee(action))
            statuses.append(self.post(url_for("api.rotate_user_password", user=target)).status_code)
        assert statuses == [403, 204]

    def test_harvest_errors_need_their_own_right(self):
        job = HarvestJobFactory(errors=[HarvestError(message="oops", details="trace")])
        details = []
        for action in (Action.UPDATE_DATASET, Action.READ_HARVEST_ERROR_DETAILS):
            self.login(grantee(action))
            job_json = self.get(url_for("api.harvest_job", job=job)).json
            details.append(job_json["errors"][0]["details"])
        assert details == [None, "trace"]

    def test_community_reserved_extras(self):
        extras = []
        for actions in (
            [Action.UPDATE_COMMUNITY],
            [Action.UPDATE_COMMUNITY, Action.COMMUNITY_EXTRAS],
        ):
            resource = CommunityResourceFactory(
                organization=OrganizationFactory(), dataset=DatasetFactory()
            )
            self.login(grantee(*actions))
            self.put(
                url_for("api.community_resource", community=resource),
                {"extras": {"check:status": 200}},
            )
            extras.append(resource.reload().extras.get("check:status"))
        assert extras == [None, 200]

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

    def test_schedule_is_not_run(self):
        source = HarvestSourceFactory(organization=OrganizationFactory())
        statuses = []
        for action in (Action.RUN, Action.SCHEDULE):
            self.login(grantee(action))
            statuses.append(
                self.post(
                    url_for("api.schedule_harvest_source", source=source), "0 0 * * *"
                ).status_code
            )
        assert statuses == [403, 200]

    @pytest.mark.options(
        PUBLISH_ON_RESOURCE_EVENTS=True,
        RESOURCES_ANALYSER_URI="http://hydra.test",
        RESOURCES_ANALYSER_API_KEY="key",
    )
    def test_analyze_is_not_resource_update(self):
        resource = ResourceFactory()
        dataset = DatasetFactory(organization=OrganizationFactory(), resources=[resource])
        statuses = []
        with requests_mock.Mocker() as rmock:
            rmock.post("http://hydra.test/api/checks", json={"timeout": False, "error": None})
            for action in (Action.UPDATE_RESOURCE, Action.ANALYZE):
                self.login(grantee(action))
                statuses.append(
                    self.post(
                        url_for("api.resource_analysis", dataset=dataset, rid=resource.id)
                    ).status_code
                )
        assert statuses == [403, 202]

    def test_feature_is_not_update(self):
        statuses = {}
        for factory, endpoint, name, update, feature in (
            (
                ReuseFactory,
                "api.reuse_featured",
                "reuse",
                Action.UPDATE_REUSE,
                Action.FEATURE_REUSE,
            ),
            (
                DataserviceFactory,
                "api.dataservice_featured",
                "dataservice",
                Action.UPDATE_DATASERVICE,
                Action.FEATURE_DATASERVICE,
            ),
            (
                TopicFactory,
                "apiv2.topic_featured",
                "topic",
                Action.UPDATE_TOPIC,
                Action.FEATURE_TOPIC,
            ),
        ):
            url = url_for(endpoint, **{name: factory(organization=OrganizationFactory())})
            statuses[name] = []
            for action in (update, feature):
                self.login(grantee(action))
                statuses[name].append(self.post(url).status_code)
        assert statuses == {k: [403, 200] for k in ("reuse", "dataservice", "topic")}

    def test_badges_are_not_update(self, mocker):
        mocker.patch.dict("udata.core.dataset.models.BADGES", {"test-1": "Test"})
        mocker.patch.dict("udata.core.reuse.models.BADGES", {"test-1": "Test"})
        statuses = {}
        for factory, endpoint, name, update, badge, kind in (
            (
                DatasetFactory,
                "api.dataset_badges",
                "dataset",
                Action.UPDATE_DATASET,
                Action.DATASET_BADGES,
                "test-1",
            ),
            (
                ReuseFactory,
                "api.reuse_badges",
                "reuse",
                Action.UPDATE_REUSE,
                Action.REUSE_BADGES,
                "test-1",
            ),
            (
                OrganizationFactory,
                "api.organization_badges",
                "org",
                Action.UPDATE_ORGANIZATION,
                Action.ORGANIZATION_BADGES,
                "certified",
            ),
        ):
            url = url_for(endpoint, **{name: factory()})
            statuses[name] = []
            for action in (update, badge):
                self.login(grantee(action))
                statuses[name].append(self.post(url, {"kind": kind}).status_code)
        assert statuses == {k: [403, 201] for k in ("dataset", "reuse", "org")}


@pytest.mark.options(
    DOI_PREFIX="10.1234",
    DOI_REPO_USER="user",
    DOI_REPO_PASSWORD="pwd",
    DOI_PLATFORM_URI="https://api.test.datacite.org",
    CDATA_BASE_URL="https://www.data.gouv.fr",
)
class MintTest(PytestOnlyAPITestCase):
    def test_mint_doi_is_not_update(self, datacite):
        dataset = DatasetFactory(organization=OrganizationFactory())
        statuses = []
        for action in (Action.UPDATE_DATASET, Action.MINT_DOI):
            self.login(grantee(action))
            statuses.append(self.post(url_for("api.dataset_doi", dataset=dataset)).status_code)
        assert statuses == [403, 200]
