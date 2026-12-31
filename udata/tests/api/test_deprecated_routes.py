from datetime import date, timedelta

import pytest
from flask import url_for

from udata.api import API, api
from udata.api.factories import OAuth2TokenFactory
from udata.core.api_token.models import ApiToken, ApiTokenCall
from udata.core.api_token.tasks import notify_deprecated_calls
from udata.core.organization.factories import OrganizationFactory
from udata.core.user.factories import UserFactory
from udata.tests.api import PytestOnlyAPITestCase
from udata.tests.helpers import assert200, assert400, assert401, assert_status, capture_mails

ns = api.namespace("fake-deprecated", "A fake namespace with deprecated routes")


@ns.route("/<org:org>/things/", endpoint="fake_deprecated")
class FakeDeprecatedAPI(API):
    @api.deprecated_route(
        replacement="`/api/1/things/?organization=<id>`",
        since=date(2026, 12, 30),
        sunset=date(2027, 6, 30),
    )
    def get(self, org):
        """List the things"""
        return []

    def post(self, org):
        return {}, 201


@ns.route("/undated/", endpoint="fake_undated")
class FakeUndatedAPI(API):
    @api.secure
    @api.deprecated_route(replacement="`/api/1/things/`", since=date(2026, 12, 30))
    def get(self):
        raise ValueError("Wrong")


class DeprecatedRoutesTest(PytestOnlyAPITestCase):
    def test_headers(self):
        url = url_for("api.fake_deprecated", org=OrganizationFactory())

        deprecated = self.get(url)
        kept = self.post(url)

        assert200(deprecated)
        assert deprecated.headers["Deprecation"] == "@1798588800"
        assert deprecated.headers["Sunset"] == "Wed, 30 Jun 2027 00:00:00 GMT"
        assert "Deprecation" not in kept.headers

    def test_headers_of_a_refused_request(self):
        response = self.get(url_for("api.fake_undated"))

        assert401(response)
        assert "Deprecation" in response.headers
        assert "Sunset" not in response.headers

    def test_documentation(self):
        path = self.get(url_for("api.specs")).json["paths"]["/fake-deprecated/{org}/things/"]

        assert path["get"]["deprecated"] is True
        assert "/api/1/things/?organization=<id>" in path["get"]["description"]
        assert "deprecated" not in path["post"]

    def test_successful_calls_are_recorded_without_the_response(self):
        token, plaintext = ApiToken.generate(UserFactory())
        url = url_for("api.fake_deprecated", org=OrganizationFactory(), q="Jean Dupont")

        for _ in range(2):
            assert200(self.get(url, headers={"X-API-KEY": plaintext}))
        assert_status(self.post(url, headers={"X-API-KEY": plaintext}), 201)

        call = ApiTokenCall.objects.get(token=token)
        assert (call.method, call.route) == ("GET", "/api/1/fake-deprecated/<org>/things/")
        assert (call.status, call.count) == (200, 2)
        assert call.last_response is None
        assert "Dupont" not in call.last_url

    def test_redirections_are_not_recorded(self):
        _token, plaintext = ApiToken.generate(UserFactory())
        OrganizationFactory(slug="an-org")

        response = self.get(
            "/api/1/fake-deprecated/An_Org/things/", headers={"X-API-KEY": plaintext}
        )

        assert_status(response, 308)
        assert ApiTokenCall.objects.count() == 0

    def test_oauth_calls_are_not_recorded(self):
        OAuth2TokenFactory(access="access-token")
        url = url_for("api.fake_deprecated", org=OrganizationFactory())

        assert200(self.get(url, headers={"Authorization": "Bearer access-token"}))

        assert ApiTokenCall.objects.count() == 0

    def test_errors_of_a_deprecated_route_are_recorded_with_the_response(self):
        _token, plaintext = ApiToken.generate(UserFactory())

        assert400(self.get(url_for("api.fake_undated"), headers={"X-API-KEY": plaintext}))

        assert "Wrong" in ApiTokenCall.objects.get().last_response


class NotifyDeprecatedCallsTest(PytestOnlyAPITestCase):
    route = "/api/1/fake-deprecated/<org>/things/"

    @pytest.fixture(autouse=True)
    def today(self, app):
        from udata.core.api_token.tasks import today

        self.today = today()

    def record(self, token, *, days_ago=1, count=1, status=200, route=None):
        day = self.today - timedelta(days=days_ago)
        ApiTokenCall(
            token=token,
            day=day,
            method="GET",
            route=route or self.route,
            status=status,
            count=count,
            last_called_at=day,
            last_url="/",
        ).save()

    def notify(self):
        with capture_mails() as mails:
            notify_deprecated_calls()
        return mails

    def test_one_mail_by_user_with_the_calls_of_the_week(self):
        user, other = UserFactory.create_batch(2)
        script, _ = ApiToken.generate(user, name="script-meteo")
        nightly, _ = ApiToken.generate(user, name="nightly")
        other_token, _ = ApiToken.generate(other, name="of-another-user")
        self.record(script, days_ago=1, count=12)
        self.record(script, days_ago=7, count=5)
        self.record(nightly, count=3, route="/api/1/fake-deprecated/undated/")
        self.record(other_token)

        mails = {next(iter(mail.send_to)): mail for mail in self.notify()}

        assert set(mails) == {user.email, other.email}
        body = mails[user.email].body
        assert "script-meteo" in body
        assert "17" in body
        assert "2027-06-30" in body
        assert "/api/1/things/?organization=<id>" in body
        assert "nightly" in body
        assert "of-another-user" not in body
        # The replacement and the name of the key are text, not HTML.
        assert "organization=&lt;id&gt;" in mails[user.email].html

    def test_only_what_the_user_can_act_on(self):
        token, _ = ApiToken.generate(UserFactory())
        self.record(token, days_ago=0)
        self.record(token, days_ago=8)
        self.record(token, status=400)
        self.record(token, route="/api/1/datasets/<dataset>/")
        revoked, _ = ApiToken.generate(UserFactory())
        self.record(revoked)
        revoked.revoke()
        inactive, _ = ApiToken.generate(UserFactory(active=False))
        self.record(inactive)

        assert self.notify() == []
