"""Endpoints of the AI assistant.

Every command and worker registers these routes: what needs pydantic-ai, which takes half a
second to import, stays in `chat`, imported to answer a message, or at startup by `udata.wsgi`.
"""

import logging

from flask import current_app, request

from udata.api import API, api, fields
from udata.auth import current_user
from udata.auth.grants import Action
from udata.core.assistant.ai_models import AIModel
from udata.i18n import gettext as _

log = logging.getLogger(__name__)

ns = api.namespace("assistant", "Assistant related operations")

# Guards against scripted or tampered clients, far above any real conversation.
MAX_REQUEST_BYTES = 512 * 1024


def _missing_setting() -> str | None:
    """The setting an enabled assistant lacks to answer, if any."""
    for setting in ("AI_API_KEY", "AI_MODELS"):
        if not current_app.config[setting]:
            return setting
    return None


model_fields = api.model(
    "AssistantModel",
    {
        "id": fields.String(
            attribute="name", description="The identifier to send as `model` to the chat"
        ),
        "label": fields.String(description="The name to display to the user"),
    },
)


@ns.route("/models/", endpoint="assistant_models")
class AssistantModelsAPI(API):
    @api.require(current_user, Action.USE_ASSISTANT)
    @api.doc("assistant_models")
    @api.marshal_list_with(model_fields)
    def get(self):
        """List the models offered to the user by the assistant

        The first one is the default model.
        """
        return [AIModel.from_config(entry) for entry in current_app.config["AI_MODELS"]]


chat_fields = api.model(
    "AssistantChat",
    {
        "id": fields.String(required=True, description="The conversation id, unique per user"),
        "messages": fields.List(
            fields.Raw,
            required=True,
            description=(
                "The Vercel AI UI messages; only the user's new turn is read. A turn whose last"
                " message has the id of the conversation's last question replaces that question"
                " and its answer"
            ),
        ),
        "resource_id": fields.String(description="The UUID of the resource the user explores"),
        "visualization": fields.Raw(description="The current state of the user's visualization"),
        "model": fields.String(
            description=(
                "The `id` of a model listed by `/assistant/models/`. Absent, the conversation's"
                " model, or the default one for a new conversation"
            )
        ),
    },
)


@ns.route("/chat/", endpoint="assistant_chat")
class AssistantChatAPI(API):
    @api.require(current_user, Action.USE_ASSISTANT)
    @api.doc("assistant_chat")
    @api.expect(chat_fields)
    @api.response(
        400, "Invalid body, context, model or conversation id, or an edit of an older question"
    )
    @api.response(
        409,
        "The conversation uses another model, its model is no longer offered,"
        " it can no longer be read, or another first turn created it meanwhile",
    )
    @api.response(413, "Body or user message too long")
    @api.response(415, "The body is not JSON")
    @api.response(
        429,
        "The user reached AI_MAX_TOKENS_PER_USER_PER_DAY, until midnight UTC:"
        " `retry_after` in the body gives the seconds left, as the Retry-After header",
    )
    @api.response(503, "The assistant is disabled or a setting is missing")
    def post(self):
        """Stream an assistant reply as Vercel AI SSE events"""
        # One byte over: werkzeug cuts a chunked body at the limit instead of refusing it.
        request.max_content_length = MAX_REQUEST_BYTES + 1
        # Without AI_BASE_URL the assistant is off; without a key or a model it is misconfigured.
        if not current_app.config["AI_BASE_URL"]:
            api.abort(503, _("The assistant is not available."))
        if missing := _missing_setting():
            log.error("Assistant enabled without its %s setting", missing)
            api.abort(503, _("The assistant is not available."))

        # Requiring JSON blocks cross-site form posts: this API has no CSRF token.
        if not request.is_json:
            api.abort(415)

        body = request.get_data()
        if len(body) > MAX_REQUEST_BYTES:
            api.abort(413)

        from udata.core.assistant.chat import stream_reply

        return stream_reply(body)
