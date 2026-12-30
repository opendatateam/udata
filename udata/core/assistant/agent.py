"""pydantic-ai agent wiring for the AI assistant.

The agent talks to the Albert API through an OpenAI-compatible provider.
Build it with :func:`get_agent` inside an application context: the chat
endpoint streams it through pydantic-ai's Vercel AI adapter.
"""

from flask import current_app
from pydantic_ai import Agent
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIChatModelSettings
from pydantic_ai.providers.openai import OpenAIProvider

from udata.core.assistant.ai_models import AIModel
from udata.core.assistant.prompts import SYSTEM_INSTRUCTIONS, model_instructions
from udata.core.assistant.tools import AssistantDeps, register_tools
from udata.http import user_agent

# Retries the model gets for invalid tool arguments or output. A failed model call is
# retried by the OpenAI client itself (twice, on rate limits, 5xx and connection errors),
# within the turn timeout; a call still failing then ends the turn.
MODEL_RETRIES = 2


def get_agent(ai_model: AIModel) -> Agent[AssistantDeps, str]:
    """Build the assistant agent for an `AI_MODELS` entry."""
    model = OpenAIChatModel(
        ai_model.name,
        provider=OpenAIProvider(
            base_url=current_app.config["AI_BASE_URL"],
            api_key=current_app.config["AI_API_KEY"],
        ),
    )
    # pydantic-ai sets its own User-Agent on each request: only a per-request header replaces it.
    model_settings: OpenAIChatModelSettings = {
        "extra_headers": {"User-Agent": user_agent("assistant")}
    }
    if ai_model.max_output_tokens:
        model_settings["max_tokens"] = ai_model.max_output_tokens
    if ai_model.reasoning_effort:
        model_settings["openai_reasoning_effort"] = ai_model.reasoning_effort
    agent: Agent[AssistantDeps, str] = Agent(
        model,
        output_type=str,
        instructions="\n\n".join(
            [
                SYSTEM_INSTRUCTIONS,
                model_instructions(ai_model.label, current_app.config["AI_BASE_URL"]),
            ]
        ),
        deps_type=AssistantDeps,
        retries=MODEL_RETRIES,
        model_settings=model_settings,
    )
    register_tools(agent)
    return agent
