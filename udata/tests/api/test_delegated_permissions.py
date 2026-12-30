from flask import url_for

from udata.auth.grants import Action
from udata.core.dataset.factories import DatasetFactory
from udata.core.discussions.factories import DiscussionFactory, MessageDiscussionFactory
from udata.core.organization.factories import OrganizationFactory
from udata.core.user.factories import UserFactory
from udata.core.visualizations.factories import VisualizationFactory
from udata.harvest.tests.factories import MockBackendsMixin
from udata.tests.api import PytestOnlyAPITestCase

from .permission_helpers import grantee


class HarvestDelegationTest(MockBackendsMixin, PytestOnlyAPITestCase):
    def test_create_source_for_organization_does_not_allow_deletion(self):
        org = OrganizationFactory()
        data = {"name": "Source", "url": "https://example.org", "backend": "factory"}
        self.login(grantee(Action.CREATE_SOURCE, target=org))
        data["organization"] = str(org.id)
        response = self.post(url_for("api.harvest_sources"), data)
        self.assert201(response)
        assert response.json["organization"]["id"] == str(org.id)
        self.assert403(self.delete(url_for("api.harvest_source", source=response.json["id"])))


class DelegatedTest(PytestOnlyAPITestCase):
    def test_visualization_visibility_can_echo_content(self):
        chart = VisualizationFactory(organization=OrganizationFactory())
        self.login(grantee(Action.VISUALIZATION_VISIBILITY, target=chart))
        url = url_for("api.visualization", visualization=chart.id)
        data = self.get(url).json
        data["private"] = True
        self.assert200(self.patch(url, data))
        assert chart.reload().private
        self.assert403(self.patch(url, {"title": "Denied"}))
        data["content"]["y_axis"]["label"] = "Denied"
        self.assert403(self.patch(url, data))
        assert chart.reload().content.y_axis.label != "Denied"

    def test_member_grant_can_speak_for_an_organization(self):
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
        self.login(grantee(Action.SPEAK, target=org))
        response = self.put(
            url_for("api.discussion_comment", id=discussion.id, cidx=1), {"comment": "Edited"}
        )
        self.assert200(response)
        assert discussion.reload().discussion[1].content == "Edited"
