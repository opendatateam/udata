"""Langfuse tracing for the AI assistant.

pydantic-ai emits OpenTelemetry spans for agent runs, model requests and
tool calls; Langfuse exports them. Tracing is enabled only when the
``LANGFUSE_PUBLIC_KEY``, ``LANGFUSE_SECRET_KEY`` and ``LANGFUSE_BASE_URL``
settings are all set.

What a turn sends depends on its capture (see :func:`resolve_capture`):
``MINIMAL`` keeps the shape of the turn (spans, durations, tokens, counts,
outcome, errors and refused tool calls by type and category) without any text,
``FULL`` adds the content (messages, tool arguments and results, error messages).
:class:`TurnTrace` lists the data the assistant adds to pydantic-ai's spans, and at
which capture.

The tracer provider is private to the assistant, so enabling tracing never
changes the process-wide OpenTelemetry provider. It is created lazily, on
the first chat turn of each worker process, after any fork.
"""

import dataclasses
import hashlib
import hmac
import json
import logging
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from flask import current_app
from langfuse import Langfuse, LangfuseOtelSpanAttributes, propagate_attributes
from opentelemetry import context as otel_context
from opentelemetry import trace as otel_trace
from opentelemetry.baggage.propagation import W3CBaggagePropagator
from opentelemetry.propagators.composite import CompositePropagator
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from pydantic_ai.exceptions import (
    ContentFilterError,
    IncompleteToolCall,
    ModelAPIError,
    ModelAuthenticationError,
    ModelContextWindowExceededError,
    ModelFeatureUnsupportedError,
    ModelNotFoundError,
    ModelQuotaExceededError,
    ModelRequestRejectedError,
    ModelSchemaTooComplexError,
    RunTimedOut,
    UnexpectedModelBehavior,
    UsageLimitExceeded,
)
from pydantic_ai.messages import ModelMessage, ModelRequest, ToolReturnPart
from pydantic_ai.models.instrumented import InstrumentationSettings

from udata.core.assistant.prompts import PROMPT_VERSION

log = logging.getLogger(__name__)

TRACE_NAME = "assistant-chat"
TURN_SUMMARY_NAME = "turn-summary"
# The tag of an evaluation request: traced in full on an AI_TRACE_EVAL instance.
EVAL_TAG = "eval"


class Capture(StrEnum):
    """How much of a turn is traced."""

    # The metadata and the content: messages, tool arguments and results, error messages.
    FULL = "full"
    # The metadata only: what the turn did and how it went, never what was said.
    MINIMAL = "minimal"


class Outcome(StrEnum):
    """What a turn ended with, for the user."""

    TEXT = "text"
    CHART = "chart"
    CHART_UPDATE = "chart_update"
    INDICATOR = "indicator"
    ERROR = "error"
    CANCELLED = "cancelled"


class ErrorCategory(StrEnum):
    """Where a failure comes from, to sort the failed turns and refused tool calls."""

    # A service the agent depends on failed: api-tabular or the model provider.
    EXTERNAL = "external"
    # The model asked for something wrong: a malformed tool call, an unknown column,
    # a query api-tabular refuses, a chart to update that does not exist.
    AGENT_INPUT = "agent_input"
    # The turn reached one of the assistant's bounds: tools, queries, requests, time,
    # context window or output length.
    AGENT_LIMIT = "agent_limit"
    # The instance is misconfigured: an API key, a model, a service URL, a quota.
    CONFIG = "config"
    # Anything else: a bug.
    INTERNAL = "internal"


class Refusal(StrEnum):
    """Why a tool refused a call: recorded on the tool's span, whatever the capture."""

    # Arguments that do not match the tool's schema: refused by pydantic-ai before the tool.
    INVALID_ARGUMENTS = "invalid_arguments"
    NO_ACTIVE_RESOURCE = "no_active_resource"
    UNKNOWN_COLUMN = "unknown_column"
    INVALID_QUERY = "invalid_query"
    INVALID_CONFIG = "invalid_config"
    RESULT_TOO_WIDE = "result_too_wide"
    NO_CHART_TO_UPDATE = "no_chart_to_update"
    NO_CHANGE = "no_change"
    # api-tabular refused a data query (4xx): the query the model built is wrong.
    TABULAR_REFUSED = "tabular_refused"
    # api-tabular is down, answered 5xx or in an unreadable form, or has no profile of
    # the active resource.
    TABULAR_ERROR = "tabular_error"
    TABULAR_NOT_CONFIGURED = "tabular_not_configured"
    TOOL_BUDGET = "tool_budget"
    QUERY_BUDGET = "query_budget"

    @property
    def category(self) -> ErrorCategory:
        return REFUSAL_CATEGORIES[self]


REFUSAL_CATEGORIES = {
    Refusal.INVALID_ARGUMENTS: ErrorCategory.AGENT_INPUT,
    Refusal.NO_ACTIVE_RESOURCE: ErrorCategory.AGENT_INPUT,
    Refusal.UNKNOWN_COLUMN: ErrorCategory.AGENT_INPUT,
    Refusal.INVALID_QUERY: ErrorCategory.AGENT_INPUT,
    Refusal.INVALID_CONFIG: ErrorCategory.AGENT_INPUT,
    Refusal.RESULT_TOO_WIDE: ErrorCategory.AGENT_INPUT,
    Refusal.NO_CHART_TO_UPDATE: ErrorCategory.AGENT_INPUT,
    Refusal.NO_CHANGE: ErrorCategory.AGENT_INPUT,
    Refusal.TABULAR_REFUSED: ErrorCategory.AGENT_INPUT,
    Refusal.TABULAR_ERROR: ErrorCategory.EXTERNAL,
    Refusal.TABULAR_NOT_CONFIGURED: ErrorCategory.CONFIG,
    Refusal.TOOL_BUDGET: ErrorCategory.AGENT_LIMIT,
    Refusal.QUERY_BUDGET: ErrorCategory.AGENT_LIMIT,
}


def error_category(error: BaseException) -> ErrorCategory:
    """The category of the error that ended a turn. The order of the checks matters:
    several provider errors are also `UnexpectedModelBehavior`."""
    if isinstance(
        error,
        ModelAuthenticationError
        | ModelNotFoundError
        | ModelQuotaExceededError
        | ModelSchemaTooComplexError
        | ModelFeatureUnsupportedError,
    ):
        return ErrorCategory.CONFIG
    if isinstance(
        error,
        UsageLimitExceeded | RunTimedOut | ModelContextWindowExceededError | IncompleteToolCall,
    ):
        return ErrorCategory.AGENT_LIMIT
    if isinstance(error, ModelRequestRejectedError):
        # Any other 4xx of the provider: the request udata built is invalid.
        return ErrorCategory.INTERNAL
    if isinstance(error, ModelAPIError | ContentFilterError):
        # Rate limits, outages, 5xx, timeouts, empty or unreadable responses.
        return ErrorCategory.EXTERNAL
    if isinstance(error, UnexpectedModelBehavior):
        # Mostly tool calls still invalid once pydantic-ai's retries are spent.
        return ErrorCategory.AGENT_INPUT
    return ErrorCategory.INTERNAL


# The tools whose success the user sees, and the outcome each gives the turn.
VISUALIZATION_OUTCOMES = {
    "create_chart": Outcome.CHART,
    "create_indicator": Outcome.INDICATOR,
    "update_chart": Outcome.CHART_UPDATE,
}


def _succeeded(content) -> bool:
    """Whether a tool output is a success: its `status` is "ok", read as a model or a dict."""
    status = (
        content.get("status") if isinstance(content, dict) else getattr(content, "status", None)
    )
    return status == "ok"


def turn_outcome(messages: list[ModelMessage]) -> Outcome:
    """What a successful turn produced, from the tool results among its `messages`.

    The last visualization the turn created or updated, else text. An update after a chart
    created in the same turn only refines it: the turn's outcome stays the chart.
    """
    outcome = Outcome.TEXT
    for message in messages:
        if not isinstance(message, ModelRequest):
            continue
        for part in message.parts:
            produced = (
                VISUALIZATION_OUTCOMES.get(part.tool_name)
                if isinstance(part, ToolReturnPart) and _succeeded(part.content)
                else None
            )
            if produced is None or (produced is Outcome.CHART_UPDATE and outcome is Outcome.CHART):
                continue
            outcome = produced
    return outcome


def resolve_capture(*, consent: bool | None, eval_request: bool) -> Capture:
    """The capture of a turn, from the user's consent and the instance.

    ``consent`` is the user's choice: True to have their turns traced in full, False to
    keep only the metadata, None while unknown. Unknown, the instance decides: in full
    on an evaluation instance (``AI_TRACE_EVAL``), the metadata only otherwise. On an
    evaluation instance, an evaluation request is traced in full whatever the consent.
    """
    eval_instance = current_app.config["AI_TRACE_EVAL"]
    if eval_instance and eval_request:
        return Capture.FULL
    if consent is not None:
        return Capture.FULL if consent else Capture.MINIMAL
    return Capture.FULL if eval_instance else Capture.MINIMAL


@dataclass(frozen=True)
class TurnTrace:
    """What the assistant adds to the spans of a turn: the data model of its trace.

    Every field is sent whatever the capture, except those of ``CONTENT_FIELDS``,
    sent with ``Capture.FULL`` only. A field left None is not sent.
    """

    # The trace's session: every turn of a conversation lands in one.
    session_id: str
    model: str
    locale: str
    tags: tuple[str, ...] = ()
    reasoning_effort: str | None = None
    resource_id: str | None = None
    # Whether the resource's context reached the model, and with its schema.
    context_injected: bool | None = None
    profile_ok: bool | None = None
    # The `content.class` of the visualization the client had open.
    open_visualization: str | None = None
    # Pseudonymous: see `pseudonymous_user_id`.
    user_id: str | None = None

    CONTENT_FIELDS = frozenset({"user_id"})
    # Sent as attributes of their own rather than as metadata.
    TRACE_FIELDS = frozenset({"session_id", "tags", "user_id"})

    def metadata(self, capture: Capture) -> dict[str, str]:
        """The trace metadata of the turn: strings, as Langfuse propagates them."""
        metadata = {"capture": capture.value}
        for field in dataclasses.fields(self):
            value = getattr(self, field.name)
            if field.name in self.TRACE_FIELDS or value is None:
                continue
            if field.name in self.CONTENT_FIELDS and capture is not Capture.FULL:
                continue
            metadata[field.name] = str(value).lower() if isinstance(value, bool) else str(value)
        return metadata

    def user(self, capture: Capture) -> str | None:
        return self.user_id if capture is Capture.FULL else None


class TurnCounters(Protocol):
    """The budget use of a turn, as the tools count it (``AssistantDeps``)."""

    tool_count: int
    query_count: int


@dataclass
class _TurnState:
    capture: Capture
    counters: TurnCounters
    # The turn's first span (the agent run root), once started.
    trace_id: str | None = None
    span_id: str | None = None
    ended: bool = False


_lock = threading.Lock()
_initialized = False
_client: Langfuse | None = None
_instrumentation: dict[Capture, InstrumentationSettings] = {}

# W3C trace context and baggage, explicitly: the process-wide propagator is
# left alone, like the process-wide tracer provider.
_PARENT_PROPAGATOR = CompositePropagator([TraceContextTextMapPropagator(), W3CBaggagePropagator()])

# The current turn. Tasks and tool threads of the turn copy the context, so they share it.
_turn: ContextVar[_TurnState | None] = ContextVar("assistant_turn", default=None)


# Set by pydantic-ai on the span of a tool call whose arguments fail validation.
_TOOL_FAILURE_STAGE = "pydantic_ai.tool.failure_stage"


class _TurnRecorder(SpanProcessor):
    """Remember the trace and span ids of the first span started in a turn, and flag
    the tool calls with invalid arguments as refused."""

    def on_start(self, span, parent_context=None) -> None:
        turn = _turn.get()
        if turn is not None and turn.trace_id is None:
            span_context = span.get_span_context()
            turn.trace_id = otel_trace.format_trace_id(span_context.trace_id)
            turn.span_id = otel_trace.format_span_id(span_context.span_id)
        # pydantic-ai rejects such a call before the tool runs, and asks the model to retry.
        # It opens the span after every capability has seen the error: only its start can
        # be marked. pydantic-ai records the validation errors itself, in full capture.
        if (span.attributes or {}).get(_TOOL_FAILURE_STAGE) == "validation":
            _mark_refused(span, Refusal.INVALID_ARGUMENTS)


def init_tracing() -> Langfuse | None:
    """Start tracing once per process when Langfuse is configured.

    Returns the Langfuse client, or None when tracing is disabled.
    """
    global _initialized, _client
    if _initialized:
        return _client
    with _lock:
        if _initialized:
            return _client
        config = current_app.config
        public_key = config.get("LANGFUSE_PUBLIC_KEY")
        secret_key = config.get("LANGFUSE_SECRET_KEY")
        base_url = config.get("LANGFUSE_BASE_URL")
        if public_key and secret_key and base_url:
            provider = TracerProvider()
            provider.add_span_processor(_TurnRecorder())
            _client = Langfuse(
                public_key=public_key,
                secret_key=secret_key,
                base_url=base_url,
                environment=config.get("LANGFUSE_ENVIRONMENT"),
                tracer_provider=provider,
            )
            # Given to each agent (see `instrumentation`), never to every agent of the process.
            _instrumentation.update(
                {
                    Capture.FULL: InstrumentationSettings(
                        tracer_provider=provider,
                        include_content=True,
                        include_binary_content=True,
                    ),
                    Capture.MINIMAL: InstrumentationSettings(
                        tracer_provider=provider,
                        include_content=False,
                        include_binary_content=False,
                    ),
                }
            )
            log.info("Assistant tracing enabled (Langfuse at %s)", base_url)
        elif public_key or secret_key or base_url:
            # The SDK would fall back to Langfuse Cloud without a base URL:
            # never send conversations anywhere unless all three are set.
            log.warning(
                "Assistant tracing disabled: LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY "
                "and LANGFUSE_BASE_URL must all be set"
            )
        _initialized = True
        return _client


def instrumentation(capture: Capture) -> InstrumentationSettings | None:
    """The instrumentation of an agent whose turn has this capture, None when tracing is off."""
    return _instrumentation.get(capture) if _client is not None else None


def pseudonymous_user_id(user_id) -> str:
    """A stable id for the user, which Langfuse cannot trace back to the account."""
    key = current_app.config["SECRET_KEY"].encode()
    return hmac.new(key, str(user_id).encode(), hashlib.sha256).hexdigest()[:16]


def extract_parent(headers) -> otel_context.Context | None:
    """Context of the caller's span, from its ``traceparent`` and ``baggage`` headers.

    Only when tracing is on and on an evaluation instance (``AI_TRACE_EVAL``):
    otherwise any client could graft its turns into arbitrary traces. ``langfuse_*``
    baggage entries are copied onto the turn's spans by the Langfuse span processor,
    but the turn's own attributes (trace name, session, version) override them.
    """
    if _client is None or not current_app.config.get("AI_TRACE_EVAL"):
        return None
    return _PARENT_PROPAGATOR.extract(carrier=headers)


@contextmanager
def trace_turn(
    trace: TurnTrace,
    *,
    capture: Capture,
    counters: TurnCounters,
    parent: otel_context.Context | None = None,
):
    """Group one chat turn's spans under the attributes of ``trace``.

    With a ``parent`` (see ``extract_parent``), the turn joins the caller's trace.
    A no-op when tracing is off.
    """
    if _client is None:
        yield
        return
    parent_token = otel_context.attach(parent) if parent is not None else None
    turn_token = _turn.set(_TurnState(capture=capture, counters=counters))
    try:
        with propagate_attributes(
            trace_name=TRACE_NAME,
            session_id=trace.session_id,
            user_id=trace.user(capture),
            version=PROMPT_VERSION,
            metadata=trace.metadata(capture),
            tags=list(trace.tags) or None,
            # `Langfuse(environment=...)` only reaches the SDK's own spans: pydantic-ai's
            # need the environment propagated, or Langfuse files them under "default".
            environment=current_app.config["LANGFUSE_ENVIRONMENT"],
        ):
            yield
    finally:
        _turn.reset(turn_token)
        if parent_token is not None:
            otel_context.detach(parent_token)


def turn_trace_id() -> str | None:
    """Trace id of the current turn, once its first span has started."""
    turn = _turn.get()
    return turn.trace_id if turn else None


def record_turn_end(*, outcome: Outcome, error: BaseException | None = None) -> None:
    """Record how the turn ended and its budget use, only known once the run is over.

    Emitted once per turn, as a ``turn-summary`` event under the turn's root span,
    with the same metadata also propagated to the trace. An ``error`` is recorded by
    its type and category only: its message is on the failed span, in full capture.
    """
    turn = _turn.get()
    if _client is None or turn is None or turn.trace_id is None or turn.ended:
        return
    turn.ended = True
    summary = {
        "outcome": outcome.value,
        "tool_count": str(turn.counters.tool_count),
        "query_count": str(turn.counters.query_count),
    }
    if error is not None:
        summary["error_type"] = type(error).__name__
        summary["error_category"] = error_category(error).value
    root = otel_trace.NonRecordingSpan(
        otel_trace.SpanContext(
            trace_id=int(turn.trace_id, 16),
            span_id=int(turn.span_id, 16),
            is_remote=False,
            trace_flags=otel_trace.TraceFlags(otel_trace.TraceFlags.SAMPLED),
        )
    )
    # Not ``create_event(trace_context=...)``: it would flag the event as the
    # trace root. Parenting through the current context keeps ``agent run`` root.
    with otel_trace.use_span(root), propagate_attributes(metadata=summary):
        _client.create_event(name=TURN_SUMMARY_NAME, metadata=summary)


def mark_tool_warning(message: str, reason: Refusal) -> None:
    """Flag the current tool span as a WARNING (refused or failed tool call).

    The ``reason`` and its category are codes, always recorded; the ``message`` may
    quote columns and values of the data, so it is only recorded with ``Capture.FULL``.
    """
    span = otel_trace.get_current_span()
    if not span.is_recording():
        return
    _mark_refused(span, reason)
    turn = _turn.get()
    if turn is not None and turn.capture is Capture.FULL:
        span.set_attribute(LangfuseOtelSpanAttributes.OBSERVATION_STATUS_MESSAGE, message)


def _mark_refused(span: otel_trace.Span, reason: Refusal) -> None:
    """Flag a tool span as a WARNING, with its refusal code and category."""
    span.set_attribute(LangfuseOtelSpanAttributes.OBSERVATION_LEVEL, "WARNING")
    for key, value in (("refusal_reason", reason), ("error_category", reason.category)):
        # Observation metadata is JSON, as the Langfuse SDK writes it.
        span.set_attribute(
            f"{LangfuseOtelSpanAttributes.OBSERVATION_METADATA}.{key}", json.dumps(value.value)
        )


def reset_tracing() -> None:
    """Forget the tracing state (tests only): the next turn re-reads the settings."""
    global _initialized, _client
    with _lock:
        if _client is not None:
            _client.shutdown()
        _client = None
        _instrumentation.clear()
        _initialized = False
