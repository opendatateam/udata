import asyncio
import json

from pydantic_ai import Agent
from pydantic_ai.models.function import DeltaThinkingPart, FunctionModel

from udata.core.assistant.chat import AssistantAdapter

PAYLOAD = {
    "id": "chat-test",
    "trigger": "submit-message",
    "messages": [{"id": "msg-1", "role": "user", "parts": [{"type": "text", "text": "Bonjour"}]}],
}


def stream_chunks(agent):
    """The chunks the assistant adapter streams to the client for one turn."""
    run_input = AssistantAdapter.build_run_input(json.dumps(PAYLOAD).encode())
    adapter = AssistantAdapter(agent, run_input)

    async def collect():
        return [chunk async for chunk in adapter.run_stream()]

    return asyncio.run(collect())


def test_the_model_reasoning_is_not_streamed():
    async def think(messages, info):
        yield {0: DeltaThinkingPart(content="Je réfléchis ")}
        yield {0: DeltaThinkingPart(content="longuement.")}
        yield "Bonjour."

    chunks = stream_chunks(Agent(FunctionModel(stream_function=think)))
    types = [chunk.type for chunk in chunks]
    assert "text-delta" in types
    assert not [t for t in types if t.startswith("reasoning")]
