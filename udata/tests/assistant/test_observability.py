import asyncio
import functools
import json
from uuid import uuid4

import pytest
from flask import url_for
from langfuse import LangfuseOtelSpanAttributes
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic_ai.exceptions import (
    ContentFilterError,
    ModelAuthenticationError,
    ModelContextWindowExceededError,
    ModelRequestRejectedError,
    ModelServerError,
    UnexpectedModelBehavior,
    UsageLimitExceeded,
)
from pydantic_ai.messages import ModelRequest, ToolReturnPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from pydantic_ai.models.test import TestModel

from udata.core.assistant import observability
from udata.core.assistant.models import AssistantConversation
from udata.core.assistant.observability import (
    REFUSAL_CATEGORIES,
    Capture,
    ErrorCategory,
    Outcome,
    Refusal,
    error_category,
    resolve_capture,
    turn_outcome,
)
from udata.core.assistant.prompts import PROMPT_VERSION
from udata.core.dataset.factories import DatasetFactory, ResourceFactory
from udata.tests.api import PytestOnlyAPITestCase
from udata.tests.assistant.test_api import PAYLOAD, agent_with_model, user_message

pytestmark = pytest.mark.options(AI_BASE_URL="http://albert.test/v1", AI_API_KEY="test-key")

Attr = LangfuseOtelSpanAttributes
CALLER_TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
CALLER_SPAN_ID = "00f067aa0ba902b7"
TRACEPARENT = f"00-{CALLER_TRACE_ID}-{CALLER_SPAN_ID}-01"

# Text only the content of a turn holds: never in a MINIMAL trace.
QUESTION = "question-secrete-42"
ANSWER = "reponse-secrete-43"
PURPOSE = "purpose-secret-44"
UNKNOWN_COLUMN = "colonne-secrete-45"
TITLE = "titre-secret-46"


def metadata(span, key):
    """A trace metadata value: the SDK stores metadata values JSON-encoded."""
    return json.loads(span.attributes[f"{Attr.TRACE_METADATA}.{key}"])


def turn_root(spans):
    """The turn's root span: no parent, or a parent in the caller's process."""
    roots = [span for span in spans if span.parent is None or span.parent.is_remote]
    assert len(roots) == 1, [span.name for span in roots]
    return roots[0]


def summary_of(spans):
    [summary] = [span for span in spans if span.name == observability.TURN_SUMMARY_NAME]
    return summary


def tool_span(spans, tool):
    [span] = [span for span in spans if span.name == f"execute_tool {tool}"]
    return span


def content_keys(value) -> set[str]:
    """The keys of a message tree that hold content."""
    if isinstance(value, dict):
        found = {key for key in value if key in {"content", "arguments", "result"}}
        return found.union(*(content_keys(v) for v in value.values()))
    if isinstance(value, list):
        return set().union(*(content_keys(v) for v in value))
    return set()


def all_attribute_text(spans) -> str:
    return "\n".join(str(value) for span in spans for value in span.attributes.values())


def trace_ids(body: str) -> list[str]:
    return [
        chunk["messageMetadata"]["traceId"]
        for chunk in sse_chunks_of(body)
        if chunk["type"] == "message-metadata" and "traceId" in chunk["messageMetadata"]
    ]


def sse_chunks_of(body: str) -> list[dict]:
    return [
        json.loads(line[len("data: ") :])
        for line in body.splitlines()
        if line.startswith("data: {")
    ]


def calling(tool, args, answer=ANSWER, before=None):
    """A model that calls `tool` once, then answers; `before` runs just before the call."""

    async def stream(messages, info):
        replied = ("tool-return", "retry-prompt")
        if any(getattr(p, "part_kind", "") in replied for m in messages for p in m.parts):
            yield answer
        else:
            if before:
                before()
            yield {0: DeltaToolCall(name=tool, json_args=json.dumps(args))}

    return FunctionModel(stream_function=stream)


def refusal_of(span) -> tuple[str, str]:
    """The refusal code and error category recorded on a tool span."""
    return tuple(
        json.loads(span.attributes[f"{Attr.OBSERVATION_METADATA}.{key}"])
        for key in ("refusal_reason", "error_category")
    )


@pytest.fixture(autouse=True)
def fresh_tracing():
    observability.reset_tracing()
    yield
    observability.reset_tracing()


class ResolveCaptureTest(PytestOnlyAPITestCase):
    @pytest.mark.parametrize(
        "eval_instance,eval_request,consent,expected",
        [
            (True, True, True, Capture.FULL),
            (True, True, False, Capture.FULL),
            (True, True, None, Capture.FULL),
            (True, False, True, Capture.FULL),
            (True, False, False, Capture.MINIMAL),
            (True, False, None, Capture.FULL),
            (False, True, True, Capture.FULL),
            (False, True, False, Capture.MINIMAL),
            (False, True, None, Capture.MINIMAL),
            (False, False, True, Capture.FULL),
            (False, False, False, Capture.MINIMAL),
            (False, False, None, Capture.MINIMAL),
        ],
    )
    def test_capture(self, eval_instance, eval_request, consent, expected):
        self.app.config["AI_TRACE_EVAL"] = eval_instance
        assert resolve_capture(consent=consent, eval_request=eval_request) is expected


class ErrorCategoryTest:
    @pytest.mark.parametrize(
        "error,expected",
        [
            # One per category, and the subclasses the order of the checks decides.
            (ModelAuthenticationError("albert", "Invalid API Key"), ErrorCategory.CONFIG),
            (ModelServerError("albert", "Internal server error"), ErrorCategory.EXTERNAL),
            (ContentFilterError("Filtered"), ErrorCategory.EXTERNAL),
            (UsageLimitExceeded("Too many requests"), ErrorCategory.AGENT_LIMIT),
            (
                ModelContextWindowExceededError("albert", "Too long"),
                ErrorCategory.AGENT_LIMIT,
            ),
            (UnexpectedModelBehavior("Tool exceeded max retries"), ErrorCategory.AGENT_INPUT),
            (ModelRequestRejectedError("albert", "Bad request"), ErrorCategory.INTERNAL),
            (ValueError("bug"), ErrorCategory.INTERNAL),
        ],
    )
    def test_error_category(self, error, expected):
        assert error_category(error) is expected

    def test_every_refusal_has_a_category(self):
        assert set(REFUSAL_CATEGORIES) == set(Refusal)


def returned(tool, status="ok"):
    """A model request returning `tool`'s result."""
    return ModelRequest(
        parts=[ToolReturnPart(tool_name=tool, content={"status": status}, tool_call_id=tool)]
    )


class TurnOutcomeTest:
    @pytest.mark.parametrize(
        "messages,expected",
        [
            ([], Outcome.TEXT),
            ([returned("query_data")], Outcome.TEXT),
            ([returned("create_indicator")], Outcome.INDICATOR),
            ([returned("update_chart")], Outcome.CHART_UPDATE),
            # An update refines the chart created in the same turn.
            ([returned("create_chart"), returned("update_chart")], Outcome.CHART),
            # The last visualization wins.
            ([returned("create_chart"), returned("create_indicator")], Outcome.INDICATOR),
            ([returned("create_indicator", status="error")], Outcome.TEXT),
        ],
    )
    def test_turn_outcome(self, messages, expected):
        assert turn_outcome(messages) is expected


class AssistantTracingTest(PytestOnlyAPITestCase):
    def configure_langfuse(self, mocker) -> InMemorySpanExporter:
        """Configure Langfuse with spans captured in memory instead of exported."""
        # A fresh key per test: the SDK keeps one client per public key.
        self.app.config["LANGFUSE_PUBLIC_KEY"] = f"pk-lf-{uuid4()}"
        self.app.config["LANGFUSE_SECRET_KEY"] = "sk-lf-test"
        self.app.config["LANGFUSE_BASE_URL"] = "http://langfuse.test"
        exporter = InMemorySpanExporter()
        mocker.patch.object(
            observability,
            "Langfuse",
            functools.partial(observability.Langfuse, span_exporter=exporter),
        )
        return exporter

    def chat(self, mocker, model=None, data=PAYLOAD, headers=None):
        """Run one turn, failing the test unless the chat answers 200."""
        mocker.patch("udata.core.assistant.api.get_agent", return_value=agent_with_model(model))
        response = self.post(url_for("api.assistant_chat"), data=data, headers=headers or {})
        assert response.status_code == 200
        return response.get_data(as_text=True)

    def traced_chat(self, mocker, model=None, data=PAYLOAD, headers=None, exporter=None):
        """Run one traced turn; return its SSE body and finished spans."""
        exporter = exporter or self.configure_langfuse(mocker)
        if getattr(self, "user", None) is None:
            self.login()
        exporter.clear()
        body = self.chat(mocker, model or TestModel(), data=data, headers=headers)
        observability._client.flush()
        return body, exporter.get_finished_spans()

    def resource_chat(self, mocker, tabular, model, title="Doses", question=None, **extra):
        """A traced turn on a resource of the user, whose profile api-tabular knows."""
        user = self.login()
        resource = ResourceFactory(title=title)
        DatasetFactory(owner=user, resources=[resource])
        tabular.add_resource(resource.id, {"dep": "string", "n": "int"}, [{"dep": "01", "n": 2}])
        data = {**PAYLOAD, "resource_id": str(resource.id), **extra}
        if question:
            data["messages"] = [user_message(question)]
        return self.traced_chat(mocker, model, data=data)

    # Tracing switched on and off

    def test_tracing_disabled_without_settings(self, mocker):
        self.login()
        body = self.chat(mocker, TestModel())
        assert "data: " in body
        assert "traceId" not in body
        assert observability._client is None
        assert observability.instrumentation(Capture.FULL) is None

    def test_tracing_disabled_when_base_url_missing(self, mocker, caplog):
        """Without a base URL the SDK would default to Langfuse Cloud: stay off."""
        self.app.config["LANGFUSE_PUBLIC_KEY"] = "pk-lf-test"
        self.app.config["LANGFUSE_SECRET_KEY"] = "sk-lf-test"
        self.login()
        self.chat(mocker, TestModel())
        assert observability._client is None
        assert "LANGFUSE_BASE_URL" in caplog.text

    # The trace of a turn

    def test_turn_spans_form_one_trace_with_session(self, mocker, tabular):
        self.app.config["LANGFUSE_ENVIRONMENT"] = "staging"
        _, spans = self.resource_chat(mocker, tabular, calling("query_data", {"purpose": PURPOSE}))

        names = [span.name for span in spans]
        assert "execute_tool query_data" in names, names
        assert any(name.startswith("chat") for name in names), names
        assert len({span.context.trace_id for span in spans}) == 1
        span_ids = {span.context.span_id for span in spans}
        assert all(span.parent.span_id in span_ids for span in spans if span.parent)

        for span in spans:
            assert span.attributes[Attr.TRACE_SESSION_ID] == PAYLOAD["id"]
            # Set on pydantic-ai's spans too, not only on the SDK's own.
            assert span.attributes[Attr.ENVIRONMENT] == "staging"
        root = turn_root(spans)
        assert root.attributes[Attr.TRACE_NAME] == observability.TRACE_NAME
        assert root.attributes[Attr.VERSION] == PROMPT_VERSION

    def test_turn_metadata_describes_the_request(self, mocker, tabular):
        self.app.config["AI_MODELS"] = [{"name": "gpt-oss-120b"}]
        visualization = {"content": {"class": "Chart"}}
        _, spans = self.resource_chat(mocker, tabular, TestModel(), visualization=visualization)

        root = turn_root(spans)
        assert metadata(root, "model") == "gpt-oss-120b"
        assert metadata(root, "locale") == "fr"
        assert metadata(root, "context_injected") == "true"
        assert metadata(root, "profile_ok") == "true"
        assert metadata(root, "open_visualization") == "Chart"
        assert metadata(root, "capture") == "minimal"
        assert f"{Attr.TRACE_METADATA}.reasoning_effort" not in root.attributes

    def test_the_open_visualization_class_is_never_traced_as_sent(self, mocker):
        """The client writes `visualization`: tracing it raw would put its text in a
        MINIMAL trace. Only the known classes are traced, any other as "other"."""
        data = {**PAYLOAD, "visualization": {"content": {"class": "free text from the client"}}}
        _, spans = self.traced_chat(mocker, data=data)

        assert metadata(turn_root(spans), "open_visualization") == "other"

    def test_a_resource_the_agent_does_not_get_is_traced_as_such(self, mocker):
        """A resource that does not exist, or that the user cannot read, never reaches the
        agent: the trace says so, to tell a missing context from a wrong answer.

        Without a resource, its profile is not in question: `profile_ok` is left out,
        while a resource whose profile api-tabular lacks has it "false"."""
        data = {**PAYLOAD, "resource_id": str(uuid4())}
        _, spans = self.traced_chat(mocker, data=data)

        root = turn_root(spans)
        assert metadata(root, "context_injected") == "false"
        assert f"{Attr.TRACE_METADATA}.profile_ok" not in root.attributes

    def test_the_stream_returns_the_trace_id_before_the_end(self, mocker):
        body, spans = self.traced_chat(mocker)

        assert trace_ids(body) == [format(turn_root(spans).context.trace_id, "032x")]
        types = [chunk["type"] for chunk in sse_chunks_of(body)]
        assert types.index("message-metadata") < types.index("finish")

    def test_the_conversation_is_saved_while_traced(self, mocker):
        self.traced_chat(mocker)

        conversation = AssistantConversation.objects(user=self.user, chat_id=PAYLOAD["id"]).get()
        assert conversation.messages

    # The end of a turn

    def test_turn_summary_records_the_outcome_and_budget_use(self, mocker, tabular):
        _, spans = self.resource_chat(mocker, tabular, calling("query_data", {"purpose": PURPOSE}))

        root = turn_root(spans)
        summary = summary_of(spans)
        assert summary.parent.span_id == root.context.span_id
        assert metadata(summary, "outcome") == "text"
        assert metadata(summary, "tool_count") == "1"
        assert metadata(summary, "query_count") == "1"
        tool = tool_span(spans, "query_data")
        assert Attr.OBSERVATION_LEVEL not in tool.attributes

    def test_a_created_visualization_is_the_outcome(self, mocker, tabular):
        """The outcome is read from the turn's tool results: see `TurnOutcomeTest`."""
        config = {
            "title": "Total",
            "description": "Nombre de lignes",
            "content": {"aggregate": "count"},
        }
        _, spans = self.resource_chat(
            mocker, tabular, calling("create_indicator", {"config": config})
        )

        assert metadata(summary_of(spans), "outcome") == "indicator"

    def test_a_failed_run_is_an_error_and_streams_its_trace_id(self, mocker):
        async def failing_model(messages, info):
            raise ModelServerError("albert", "Internal server error")
            yield

        body, spans = self.traced_chat(mocker, FunctionModel(stream_function=failing_model))

        summary = summary_of(spans)
        assert metadata(summary, "outcome") == "error"
        assert metadata(summary, "error_type") == "ModelServerError"
        assert metadata(summary, "error_category") == "external"
        types = [chunk["type"] for chunk in sse_chunks_of(body)]
        assert types.index("message-metadata") < types.index("error")
        assert trace_ids(body) == [format(turn_root(spans).context.trace_id, "032x")]

    def test_a_timed_out_run_is_an_error_at_the_agent_s_limit(self, mocker):
        """A timeout ends the run through its cancellation, not as a failure."""
        mocker.patch("udata.core.assistant.api.AI_TURN_TIMEOUT", 0.05)

        async def slow_model(messages, info):
            await asyncio.sleep(5)
            yield ANSWER

        body, spans = self.traced_chat(mocker, FunctionModel(stream_function=slow_model))

        summary = summary_of(spans)
        assert metadata(summary, "outcome") == "error"
        assert metadata(summary, "error_type") == "RunTimedOut"
        assert metadata(summary, "error_category") == "agent_limit"
        assert trace_ids(body) == [format(turn_root(spans).context.trace_id, "032x")]

    # Refused tool calls

    def test_a_refused_tool_call_is_a_warning_with_its_reason(self, mocker, tabular):
        args = {"purpose": PURPOSE, "columns": [UNKNOWN_COLUMN]}
        body, spans = self.resource_chat(mocker, tabular, calling("query_data", args))

        tool = tool_span(spans, "query_data")
        assert tool.attributes[Attr.OBSERVATION_LEVEL] == "WARNING"
        assert refusal_of(tool) == ("unknown_column", "agent_input")
        # The message quotes the column: content, left out of a MINIMAL trace.
        assert Attr.OBSERVATION_STATUS_MESSAGE not in tool.attributes
        # A refusal is not a failed turn.
        summary = summary_of(spans)
        assert f"{Attr.TRACE_METADATA}.error_category" not in summary.attributes
        assert ANSWER in body

    def test_invalid_tool_arguments_are_a_refusal(self, mocker, tabular):
        body, spans = self.resource_chat(mocker, tabular, calling("query_data", {"groupby": 3}))

        tool = tool_span(spans, "query_data")
        assert tool.attributes[Attr.OBSERVATION_LEVEL] == "WARNING"
        assert refusal_of(tool) == ("invalid_arguments", "agent_input")
        assert Attr.OBSERVATION_STATUS_MESSAGE not in tool.attributes
        # pydantic-ai still asks the model to retry: the turn goes on.
        assert ANSWER in body
        assert metadata(summary_of(spans), "outcome") == "text"

    @pytest.mark.parametrize(
        "status,expected",
        [(400, ("tabular_refused", "agent_input")), (502, ("tabular_error", "external"))],
    )
    def test_a_failed_data_query_is_refused_by_cause(self, mocker, tabular, status, expected):
        model = calling(
            "query_data", {"purpose": PURPOSE}, before=lambda: tabular.fails_with(status, "Nope")
        )
        _, spans = self.resource_chat(mocker, tabular, model)

        assert refusal_of(tool_span(spans, "query_data")) == expected

    def test_a_missing_profile_is_an_external_error(self, mocker, tabular):
        """The active resource comes from the request, never from the model: a profile
        api-tabular does not have is an external failure, not the model's."""
        tabular.fails_with(404, "Resource not found")
        _, spans = self.resource_chat(mocker, tabular, calling("query_data", {"purpose": PURPOSE}))

        assert metadata(turn_root(spans), "profile_ok") == "false"
        assert refusal_of(tool_span(spans, "query_data")) == ("tabular_error", "external")

    def test_an_unconfigured_tabular_api_is_a_config_error(self, mocker, tabular):
        self.app.config["TABULAR_API_URL"] = None
        _, spans = self.resource_chat(mocker, tabular, calling("query_data", {"purpose": PURPOSE}))

        assert refusal_of(tool_span(spans, "query_data")) == ("tabular_not_configured", "config")

    def test_a_full_trace_keeps_the_refusal_message(self, mocker, tabular):
        # Without a consent, an eval instance traces in full.
        self.app.config["AI_TRACE_EVAL"] = True
        args = {"purpose": PURPOSE, "columns": [UNKNOWN_COLUMN]}
        _, spans = self.resource_chat(mocker, tabular, calling("query_data", args))

        status = tool_span(spans, "query_data").attributes[Attr.OBSERVATION_STATUS_MESSAGE]
        assert UNKNOWN_COLUMN in status

    # Capture

    def captured_text(self, mocker, tabular, **extra):
        model = calling("query_data", {"purpose": PURPOSE})
        _, spans = self.resource_chat(mocker, tabular, model, TITLE, QUESTION, **extra)
        return spans, all_attribute_text(spans)

    def test_a_minimal_trace_holds_no_content(self, mocker, tabular):
        spans, text = self.captured_text(mocker, tabular)

        for secret in (QUESTION, ANSWER, PURPOSE, TITLE):
            assert secret not in text
        for span in spans:
            # The messages keep their roles and part types, never a content.
            for key in (
                "gen_ai.input.messages",
                "gen_ai.output.messages",
                "pydantic_ai.all_messages",
            ):
                if key in span.attributes:
                    assert not content_keys(json.loads(span.attributes[key])), key
            assert "gen_ai.tool.call.arguments" not in span.attributes
            assert "gen_ai.tool.call.result" not in span.attributes
            assert Attr.TRACE_USER_ID not in span.attributes
        # The shape of the turn is still there.
        root = turn_root(spans)
        assert root.attributes["gen_ai.aggregated_usage.input_tokens"] > 0
        assert metadata(summary_of(spans), "tool_count") == "1"

    def test_an_eval_request_on_an_eval_instance_is_traced_in_full(self, mocker, tabular):
        self.app.config["AI_TRACE_EVAL"] = True
        spans, text = self.captured_text(mocker, tabular, trace_tags=["eval"])

        for secret in (QUESTION, ANSWER, PURPOSE, TITLE):
            assert secret in text
        root = turn_root(spans)
        assert metadata(root, "capture") == "full"
        assert root.attributes[Attr.TRACE_USER_ID] == observability.pseudonymous_user_id(
            self.user.id
        )
        assert str(self.user.id) not in text

    # Caller's trace

    def test_caller_traceparent_parents_the_turn_on_an_eval_instance(self, mocker):
        self.app.config["AI_TRACE_EVAL"] = True
        body, spans = self.traced_chat(mocker, headers={"traceparent": TRACEPARENT})

        assert {span.context.trace_id for span in spans} == {int(CALLER_TRACE_ID, 16)}
        root = turn_root(spans)
        assert root.parent.is_remote
        assert root.parent.span_id == int(CALLER_SPAN_ID, 16)
        assert root.attributes[Attr.TRACE_NAME] == observability.TRACE_NAME
        assert root.attributes[Attr.TRACE_SESSION_ID] == PAYLOAD["id"]
        assert trace_ids(body) == [CALLER_TRACE_ID]

    def test_caller_traceparent_ignored_by_default(self, mocker):
        _, spans = self.traced_chat(mocker, headers={"traceparent": TRACEPARENT})

        root = turn_root(spans)
        assert root.parent is None
        assert root.context.trace_id != int(CALLER_TRACE_ID, 16)

    def test_caller_baggage_reaches_spans_but_not_the_session(self, mocker):
        """On an eval instance, the caller's `langfuse_*` baggage reaches the spans: that is
        how a turn joins its experiment. It never overrides what udata sets, such as the
        session, which stays the chat id."""
        self.app.config["AI_TRACE_EVAL"] = True
        headers = {
            "traceparent": TRACEPARENT,
            "baggage": "langfuse_experiment_id=exp-1,langfuse_session_id=hijacked",
        }
        _, spans = self.traced_chat(mocker, headers=headers)

        root = turn_root(spans)
        assert root.attributes[Attr.EXPERIMENT_ID] == "exp-1"
        assert root.attributes[Attr.TRACE_SESSION_ID] == PAYLOAD["id"]

    # Tags

    def test_trace_tags_are_propagated_once_each_on_an_eval_instance(self, mocker):
        self.app.config["AI_TRACE_EVAL"] = True
        data = {**PAYLOAD, "trace_tags": ["eval", "run-1", "eval"]}
        _, spans = self.traced_chat(mocker, data=data)

        for span in spans:
            assert tuple(span.attributes[Attr.TRACE_TAGS]) == ("eval", "run-1")

    @pytest.mark.parametrize(
        "tags",
        [
            "eval",
            [f"tag-{index}" for index in range(51)],
            ["x" * 201],
            ["espace interdit"],
            # Langfuse takes ASCII tags only.
            ["é"],
        ],
    )
    def test_invalid_trace_tags_are_rejected_on_an_eval_instance(self, mocker, tags):
        self.app.config["AI_TRACE_EVAL"] = True
        self.login()
        agent = mocker.patch("udata.core.assistant.api.get_agent")
        response = self.post(url_for("api.assistant_chat"), data={**PAYLOAD, "trace_tags": tags})
        assert response.status_code == 400
        assert "trace_tags" in response.json["message"]
        agent.assert_not_called()

    def test_valid_trace_tags_are_accepted(self, mocker):
        """Tags at the limits of the rule are accepted, even with Langfuse unset."""
        self.app.config["AI_TRACE_EVAL"] = True
        self.login()
        mocker.patch(
            "udata.core.assistant.api.get_agent", return_value=agent_with_model(TestModel())
        )
        tags = ["eval", "run:2026-12-22.a", "x" * 200]

        response = self.post(url_for("api.assistant_chat"), data={**PAYLOAD, "trace_tags": tags})

        assert response.status_code == 200

    @pytest.mark.parametrize("tags", [["eval", "run-1"], "eval"])
    def test_trace_tags_are_ignored_outside_an_eval_instance(self, mocker, tags):
        """Valid or not: a real user's trace carries no client tag, and the chat answers.

        Not even `eval`: the turn stays minimal."""
        # The chat still answers 200: `chat`, called by `traced_chat`, fails the test otherwise.
        _, spans = self.traced_chat(mocker, data={**PAYLOAD, "trace_tags": tags})

        for span in spans:
            assert Attr.TRACE_TAGS not in span.attributes
        assert metadata(turn_root(spans), "capture") == "minimal"
