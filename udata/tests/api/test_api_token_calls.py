from datetime import UTC, datetime, timedelta

import pytest
from flask import g, url_for
from pymongo.errors import AutoReconnect

from udata.api import API, api
from udata.api.factories import OAuth2TokenFactory
from udata.core.api_token.models import ApiToken, ApiTokenCall
from udata.core.api_token.tasks import purge_api_token_calls
from udata.core.dataset.factories import DatasetFactory
from udata.core.user.factories import AdminFactory, UserFactory
from udata.tests.api import PytestOnlyAPITestCase
from udata.tests.helpers import (
    assert200,
    assert400,
    assert401,
    assert403,
    assert404,
    assert410,
    assert500,
)

ns = api.namespace("fake-calls", "A fake namespace answering what it is asked to")


@ns.route("/<dataset:dataset>/", endpoint="fake_calls")
class FakeCallsAPI(API):
    def get(self, dataset):
        return {"title": dataset.title}

    def put(self, dataset):
        raise ValueError(f"Invalid URL: {api.payload['url']}")

    def delete(self, dataset):
        raise RuntimeError("Unexpected")


class ApiTokenCallsTest(PytestOnlyAPITestCase):
    def call(self, method, dataset, plaintext, payload=None, **params):
        url = url_for("api.fake_calls", dataset=dataset, **params)
        args = [payload] if payload else []
        response = getattr(self, method)(url, *args, headers={"X-API-KEY": plaintext})
        # pytest-flask keeps one `g` for the whole test: the next call would still be made by
        # this token, whichever it comes with.
        self.logout()
        g.pop("api_credential")
        return response

    def test_errors_are_counted_by_route_and_keep_the_last_response(self):
        token, plaintext = ApiToken.generate(UserFactory())
        first, second = DatasetFactory.create_batch(2)

        assert400(self.call("put", first, plaintext, {"url": "htp://first"}))
        assert400(self.call("put", second, plaintext, {"url": "htp://second"}))

        call = ApiTokenCall.objects.get(token=token)
        assert call.method == "PUT"
        assert call.route == "/api/1/fake-calls/<dataset>/"
        assert call.status == 400
        assert call.count == 2
        assert call.last_url == url_for("api.fake_calls", dataset=second)
        assert "htp://second" in call.last_response

    def test_errors_of_another_day_are_counted_apart(self):
        token, plaintext = ApiToken.generate(UserFactory())
        dataset = DatasetFactory()
        self.call("put", dataset, plaintext, {"url": "htp://first"})
        yesterday = ApiTokenCall.objects.get()
        yesterday.update(set__day=yesterday.day - timedelta(days=1))

        self.call("put", dataset, plaintext, {"url": "htp://second"})

        assert [call.count for call in ApiTokenCall.objects(token=token)] == [1, 1]

    def test_the_values_of_the_query_are_not_kept(self):
        _token, plaintext = ApiToken.generate(UserFactory())
        dataset = DatasetFactory()

        self.call("put", dataset, plaintext, {"url": "htp://wrong"}, q="Jean Dupont", page=2)

        path = url_for("api.fake_calls", dataset=dataset)
        assert ApiTokenCall.objects.get().last_url == f"{path}?q=…&page=…"

    def test_the_response_of_a_server_error_is_not_kept(self):
        _token, plaintext = ApiToken.generate(UserFactory())

        assert500(self.call("delete", DatasetFactory(), plaintext))

        call = ApiTokenCall.objects.get()
        assert call.status == 500
        assert call.last_response is None

    def test_successes_are_not_recorded(self):
        _token, plaintext = ApiToken.generate(UserFactory())

        assert200(self.call("get", DatasetFactory(), plaintext))

        assert ApiTokenCall.objects.count() == 0

    def test_errors_without_a_token_are_not_recorded(self):
        url = url_for("api.fake_calls", dataset=DatasetFactory())

        assert400(self.put(url, {"url": "htp://wrong"}))
        self.login()
        assert400(self.put(url, {"url": "htp://wrong"}))

        assert ApiTokenCall.objects.count() == 0

    def test_statuses_of_a_route_are_counted_apart(self):
        _token, plaintext = ApiToken.generate(UserFactory())
        dataset = DatasetFactory(owner=UserFactory())
        url = url_for("api.dataset", dataset=dataset)

        assert403(self.put(url, {"title": "Not mine"}, headers={"X-API-KEY": plaintext}))
        dataset.update(set__deleted=datetime.now(UTC))
        assert410(self.put(url, {"title": "Not mine"}, headers={"X-API-KEY": plaintext}))

        assert {call.status: call.count for call in ApiTokenCall.objects} == {403: 1, 410: 1}

    def test_errors_of_the_api_v2_are_recorded(self):
        _token, plaintext = ApiToken.generate(UserFactory())

        response = self.get(url_for("apiv2.datasets", page=0), headers={"X-API-KEY": plaintext})

        assert400(response)
        assert ApiTokenCall.objects.get().route == "/api/2/datasets/"

    def test_a_missing_object_is_recorded(self):
        token, plaintext = ApiToken.generate(UserFactory())

        response = self.put(
            "/api/1/datasets/deleted-since/", {"title": "New"}, headers={"X-API-KEY": plaintext}
        )

        assert404(response)
        call = ApiTokenCall.objects.get(token=token)
        assert call.status == 404
        assert call.route == "/api/1/datasets/<dataset>/"
        assert call.last_url == "/api/1/datasets/deleted-since/"

    def test_expired_and_revoked_tokens_are_recorded(self):
        user = UserFactory()
        expired, expired_plaintext = ApiToken.generate(
            user, expires_at=datetime.now(UTC) - timedelta(days=1)
        )
        revoked, revoked_plaintext = ApiToken.generate(user)
        revoked.revoke()

        for plaintext in (expired_plaintext, revoked_plaintext):
            assert401(self.get(url_for("api.me"), headers={"X-API-KEY": plaintext}))

        assert "Expired" in ApiTokenCall.objects.get(token=expired).last_response
        assert "Revoked" in ApiTokenCall.objects.get(token=revoked).last_response

    def test_oauth_tokens_are_not_recorded(self):
        OAuth2TokenFactory(access="access-token")
        url = url_for("api.fake_calls", dataset=DatasetFactory())

        response = self.put(
            url, {"url": "htp://wrong"}, headers={"Authorization": "Bearer access-token"}
        )

        assert400(response)
        assert ApiTokenCall.objects.count() == 0

    def test_failing_to_record_does_not_change_the_response(self, mocker):
        _token, plaintext = ApiToken.generate(UserFactory())
        mocker.patch.object(ApiTokenCall, "record", side_effect=AutoReconnect("down"))

        response = self.call("put", DatasetFactory(), plaintext, {"url": "htp://wrong"})

        assert400(response)
        assert "htp://wrong" in response.json["message"]

    def test_long_urls_and_responses_are_cut(self):
        _token, plaintext = ApiToken.generate(UserFactory())
        params = {f"param{i}": i for i in range(2000)}

        self.call("put", DatasetFactory(), plaintext, {"url": "a" * 10_000}, **params)

        call = ApiTokenCall.objects.get()
        assert len(call.last_url) == 1000
        assert len(call.last_response) == 5000

    @pytest.mark.options(API_TOKEN_CALLS_RETENTION_DAYS=14)
    def test_purge_old_calls(self):
        _token, plaintext = ApiToken.generate(UserFactory())
        dataset = DatasetFactory()
        self.call("put", dataset, plaintext, {"url": "htp://wrong"})
        self.call("delete", dataset, plaintext)
        for method, days in (("PUT", 15), ("DELETE", 14)):
            call = ApiTokenCall.objects.get(method=method)
            call.update(set__day=call.day - timedelta(days=days))

        purge_api_token_calls()

        assert ApiTokenCall.objects.get().method == "DELETE"

    def test_deleting_an_account_deletes_the_calls_of_its_tokens(self):
        user = UserFactory()
        _token, plaintext = ApiToken.generate(user)
        _other_token, other_plaintext = ApiToken.generate(UserFactory())
        for key in (plaintext, other_plaintext):
            self.call("put", DatasetFactory(), key, {"url": "htp://wrong"})

        user.mark_as_deleted()

        assert ApiTokenCall.objects.get().token != _token

    def test_owner_lists_the_calls_of_a_token(self):
        user = UserFactory()
        token, plaintext = ApiToken.generate(user)
        _other_token, other_plaintext = ApiToken.generate(user)
        dataset = DatasetFactory()
        self.call("put", dataset, plaintext, {"url": "htp://wrong"})
        self.call("delete", dataset, plaintext)
        self.call("put", dataset, other_plaintext, {"url": "htp://other"})
        self.login(user)

        response = self.get(url_for("api.my_api_token_calls", api_token=token))

        assert200(response)
        assert response.json["total"] == 2
        server_error, bad_request = response.json["data"]
        assert server_error["status"] == 500
        assert bad_request["status"] == 400
        assert bad_request["count"] == 1
        assert "htp://wrong" in bad_request["last_response"]

    def test_nobody_else_lists_the_calls_of_a_token(self):
        token, _ = ApiToken.generate(UserFactory())
        url = url_for("api.my_api_token_calls", api_token=token)

        assert401(self.get(url))
        for user in (UserFactory(), AdminFactory()):
            self.login(user)
            assert404(self.get(url))

    def test_a_token_only_lists_its_own_calls(self):
        """The responses given to a script are none of the business of another one"""
        user = UserFactory()
        token, plaintext = ApiToken.generate(user)
        _other_token, other_plaintext = ApiToken.generate(user)
        OAuth2TokenFactory(user=user, access="access-token")
        url = url_for("api.my_api_token_calls", api_token=token)

        for headers, assert_status in (
            ({"X-API-KEY": plaintext}, assert200),
            ({"X-API-KEY": other_plaintext}, assert403),
            ({"Authorization": "Bearer access-token"}, assert403),
        ):
            assert_status(self.get(url, headers=headers))
            self.logout()
            g.pop("api_credential")
