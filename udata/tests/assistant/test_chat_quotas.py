import asyncio
import gc
import threading
import time

import pytest
from flask import Response, request, url_for
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.models.function import FunctionModel

from udata.app import cache
from udata.core.assistant import quotas
from udata.core.assistant.api import AssistantAdapter
from udata.core.assistant.quotas import KEY_PREFIX, GlobalBudget, QuotaStore
from udata.core.dataset.factories import DatasetFactory, ResourceFactory
from udata.tests.api import PytestOnlyAPITestCase
from udata.tests.assistant.test_api import PAYLOAD, RecordingModel, agent_with_model

pytestmark = [
    pytest.mark.options(AI_BASE_URL="http://albert.test/v1", AI_API_KEY="test-key"),
    pytest.mark.usefixtures("quota_cache"),
]

T = 1_800_000_000.0


@pytest.fixture
def frozen_clock(monkeypatch):
    monkeypatch.setattr(quotas, "clock", lambda: T)


def fill_slots(user, count):
    store = QuotaStore(cache.cache)
    for _ in range(count):
        store.acquire(f"turns-in-progress:{user.id}", count, ttl=60)


REFUSALS = {
    "concurrent-2": (
        {"AI_MAX_CONCURRENT_TURNS_PER_USER": 2},
        lambda test, user: fill_slots(user, 2),
        "concurrent_turns",
    ),
    "concurrent-1": (
        {"AI_MAX_CONCURRENT_TURNS_PER_USER": 1},
        lambda test, user: fill_slots(user, 1),
        "concurrent_turns",
    ),
    "daily": (
        {"AI_MAX_TURNS_PER_USER_PER_DAY": 1},
        lambda test, user: test.chat().get_data(),
        "user_daily_limit",
    ),
    "global": (
        {"AI_GLOBAL_REQUESTS_PER_MINUTE": 1},
        lambda test, user: GlobalBudget.from_config().add_request(),
        "global_budget",
    ),
}


@pytest.mark.usefixtures("frozen_clock")
class ChatQuotaTest(PytestOnlyAPITestCase):
    def chat(self, data=PAYLOAD):
        return self.post(url_for("api.assistant_chat"), data=data)

    def refused(self, app, mocker, case):
        options, prepare, _code = REFUSALS[case]
        app.config.update(options)
        model = RecordingModel()
        mocker.patch("udata.core.assistant.api.get_agent", return_value=agent_with_model(model))
        user = self.login()
        prepare(self, user)
        model.seen.clear()
        return self.chat(), model

    def slots(self):
        return cache.get(f"{KEY_PREFIX}turns-in-progress:{self.user.id}") or 0

    @pytest.mark.parametrize("case", REFUSALS)
    def test_a_quota_refusal_is_a_429_json_before_any_stream(self, app, mocker, case):
        response, model = self.refused(app, mocker, case)
        assert response.status_code == 429
        assert response.json["code"] == REFUSALS[case][2]
        assert response.json["retry_after"] == int(response.headers["Retry-After"]) >= 1
        assert response.content_type == "application/json"
        assert model.seen == []

    @pytest.mark.parametrize(
        "case,message",
        [
            ("concurrent-2", "2 réponses sont déjà en cours. Attendez qu'une se termine."),
            ("concurrent-1", "Une réponse est déjà en cours. Attendez qu'elle se termine."),
            ("daily", "Vous avez atteint la limite de questions pour aujourd'hui."),
        ],
    )
    def test_each_refusal_has_its_own_french_message(self, app, mocker, case, message):
        response, _model = self.refused(app, mocker, case)
        assert response.json["message"] == message

    def test_the_global_refusal_says_when_to_try_again(self, app, mocker):
        response, _model = self.refused(app, mocker, "global")
        message = response.json["message"]
        assert message.startswith("L'assistant est très sollicité. Réessayez dans ")
        assert message.endswith(".")

    @pytest.mark.options(AI_MAX_TURNS_PER_USER_PER_DAY=1)
    def test_a_refused_turn_costs_no_resource_load_nor_agent(self, mocker):
        resource = ResourceFactory()
        DatasetFactory(resources=[resource])
        get_agent = mocker.patch(
            "udata.core.assistant.api.get_agent", return_value=agent_with_model()
        )
        self.login()
        self.chat().get_data()
        get_agent.reset_mock()
        load = mocker.patch("udata.core.assistant.api.load_active_resource")
        response = self.chat({**PAYLOAD, "resource_id": str(resource.id)})
        assert response.status_code == 429
        load.assert_not_called()
        get_agent.assert_not_called()

    @pytest.mark.options(AI_MAX_CONCURRENT_TURNS_PER_USER=1)
    def test_the_slot_is_released_after_a_successful_turn(self, mocker):
        mocker.patch("udata.core.assistant.api.get_agent", return_value=agent_with_model())
        self.login()
        self.chat().get_data()
        assert self.chat().status_code == 200

    @pytest.mark.options(AI_MAX_CONCURRENT_TURNS_PER_USER=1)
    def test_the_slot_is_released_after_a_failed_turn(self, mocker):
        async def failing_model(messages, info):
            raise ModelHTTPError(500, "m")
            yield  # an async generator, as stream_function expects

        model = FunctionModel(stream_function=failing_model)
        mocker.patch("udata.core.assistant.api.get_agent", return_value=agent_with_model(model))
        self.login()
        self.chat().get_data()
        assert self.chat().status_code == 200

    @pytest.mark.options(AI_MAX_CONCURRENT_TURNS_PER_USER=1)
    def test_the_slot_is_released_after_a_timed_out_turn(self, mocker):
        mocker.patch("udata.core.assistant.api.AI_TURN_TIMEOUT", 0.05)

        async def slow_model(messages, info):
            await asyncio.sleep(5)
            yield "trop tard"

        model = FunctionModel(stream_function=slow_model)
        mocker.patch("udata.core.assistant.api.get_agent", return_value=agent_with_model(model))
        self.login()
        self.chat().get_data()
        assert self.chat().status_code == 200

    @pytest.mark.options(AI_MAX_CONCURRENT_TURNS_PER_USER=1)
    def test_the_slot_is_released_when_the_client_leaves(self, mocker):
        async def endless_text(messages, info):
            while True:
                yield "mot "
                await asyncio.sleep(0.01)

        model = FunctionModel(stream_function=endless_text)
        mocker.patch("udata.core.assistant.api.get_agent", return_value=agent_with_model(model))
        self.login()
        chunks = self.chat().response
        next(chunks)
        chunks.close()
        deadline = time.monotonic() + 5
        while self.slots() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert self.slots() == 0

    @pytest.mark.options(AI_MAX_CONCURRENT_TURNS_PER_USER=1)
    def test_the_slot_is_released_when_the_response_is_never_read(self, mocker):
        mocker.patch("udata.core.assistant.api.get_agent", return_value=agent_with_model())
        self.login()
        response = self.chat()
        assert self.slots() == 1
        response.close()
        assert self.slots() == 0

    @pytest.mark.options(AI_MAX_CONCURRENT_TURNS_PER_USER=1)
    def test_the_slot_is_released_when_building_the_stream_fails(self, mocker):
        mocker.patch("udata.core.assistant.api.get_agent", return_value=agent_with_model())
        mocker.patch.object(AssistantAdapter, "encode_stream", side_effect=RuntimeError("boom"))
        self.login()
        assert self.chat().status_code == 500
        assert self.slots() == 0

    @pytest.mark.options(AI_MAX_CONCURRENT_TURNS_PER_USER=1)
    def test_the_slot_is_released_when_an_after_request_replaces_the_response(self, app, mocker):
        mocker.patch("udata.core.assistant.api.get_agent", return_value=agent_with_model())

        @app.after_request
        def replace(response):
            if request.endpoint == "api.assistant_chat":
                return Response("{}", content_type="application/json")
            return response

        self.login()
        assert self.chat().json == {}
        gc.collect()
        assert self.slots() == 0

    @pytest.mark.options(AI_MAX_CONCURRENT_TURNS_PER_USER=1)
    def test_the_slot_is_released_when_the_stream_thread_cannot_start(self, mocker):
        mocker.patch("udata.core.assistant.api.get_agent", return_value=agent_with_model())
        mocker.patch.object(threading.Thread, "start", side_effect=RuntimeError("no thread"))
        self.login()
        with pytest.raises(RuntimeError, match="no thread"):
            # Buffered, the test client closes the response on the error, as WSGI servers do.
            self.post(url_for("api.assistant_chat"), data=PAYLOAD, buffered=True)
        assert self.slots() == 0

    @pytest.mark.options(AI_MAX_TURNS_PER_USER_PER_DAY=1)
    def test_an_invalid_request_spends_no_daily_turn(self, mocker):
        mocker.patch("udata.core.assistant.api.get_agent", return_value=agent_with_model())
        self.login()
        assert self.chat({**PAYLOAD, "messages": []}).status_code == 400
        assert self.chat().status_code == 200

    def test_the_refusal_is_documented(self):
        specs = self.get(url_for("api.specs")).json
        assert "429" in specs["paths"]["/assistant/chat/"]["post"]["responses"]
