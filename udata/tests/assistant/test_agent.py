import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from udata.core.assistant.agent import get_agent
from udata.core.assistant.ai_models import AIModel, UnknownModel, default_model, find_model
from udata.core.assistant.prompts import SYSTEM_INSTRUCTIONS
from udata.core.assistant.tabular import TabularClient
from udata.core.assistant.tools import AssistantDeps
from udata.http import user_agent
from udata.tests.api import PytestOnlyDBTestCase

TWO_MODELS = [
    {"name": "first", "label": "First", "max_output_tokens": 2048, "reasoning_effort": "none"},
    {"name": "second", "max_output_tokens": 1024},
]


def what_the_model_receives(ai_model: AIModel | None = None) -> AgentInfo:
    """The instructions and tools the agent of `ai_model` (the default one) gives the model on a first message."""
    received = []

    def record(messages, info: AgentInfo):
        received.append(info)
        return ModelResponse(parts=[TextPart("ok")])

    deps = AssistantDeps(tabular=TabularClient())
    agent = get_agent(ai_model or default_model())
    agent.run_sync("Bonjour", model=FunctionModel(record), deps=deps)
    return received[0]


@pytest.mark.options(AI_API_KEY="test-key")
class AssistantAgentTest(PytestOnlyDBTestCase):
    def test_agent_uses_the_first_model_and_its_settings(self):
        self.app.config["AI_MODELS"] = TWO_MODELS
        agent = get_agent(default_model())
        assert agent.model.model_name == "first"
        assert agent.model_settings == {
            "extra_headers": {"User-Agent": user_agent("assistant")},
            "max_tokens": 2048,
            "openai_reasoning_effort": "none",
        }

    def test_agent_bounds_the_output_tokens_by_default(self):
        assert get_agent(default_model()).model_settings["max_tokens"] == 8192

    def test_agent_only_identifies_itself_without_settings(self):
        self.app.config["AI_MODELS"] = [{"name": "gpt-oss-120b"}]
        assert get_agent(default_model()).model_settings == {
            "extra_headers": {"User-Agent": user_agent("assistant")}
        }

    def test_agent_uses_the_requested_model_and_its_settings(self):
        self.app.config["AI_MODELS"] = TWO_MODELS
        agent = get_agent(find_model("second"))
        assert agent.model.model_name == "second"
        assert agent.model_settings == {
            "extra_headers": {"User-Agent": user_agent("assistant")},
            "max_tokens": 1024,
        }

    @pytest.mark.parametrize("name", ["third", ""])
    def test_an_unknown_model_is_refused(self, name):
        self.app.config["AI_MODELS"] = TWO_MODELS
        with pytest.raises(UnknownModel):
            find_model(name)

    def test_a_model_found_by_name_gets_the_defaults_of_its_missing_settings(self):
        self.app.config["AI_MODELS"] = TWO_MODELS
        assert find_model("second") == AIModel(
            name="second", label="second", max_output_tokens=1024, reasoning_effort=None
        )

    def test_the_model_receives_the_instructions_and_tool_descriptions(self):
        info = what_the_model_receives()
        descriptions = {tool.name: tool.description for tool in info.function_tools}
        assert SYSTEM_INSTRUCTIONS in info.instructions
        assert descriptions["query_data"]
        assert descriptions["create_chart"]
        assert descriptions["create_indicator"]

    def test_the_instructions_describe_the_visualization_context_and_its_types(self):
        assert "`exists`" in SYSTEM_INSTRUCTIONS
        assert "`content.class`" in SYSTEM_INSTRUCTIONS
        assert '"Chart"' in SYSTEM_INSTRUCTIONS
        assert '"Indicator"' in SYSTEM_INSTRUCTIONS
        assert "create_indicator" in SYSTEM_INSTRUCTIONS

    @pytest.mark.options(AI_BASE_URL="https://albert.test/v1")
    @pytest.mark.parametrize("name,label", [("first", "First"), ("second", "second")])
    def test_the_model_knows_its_label_and_provider(self, name, label):
        self.app.config["AI_MODELS"] = TWO_MODELS
        info = what_the_model_receives(find_model(name))
        assert (
            f"The active model is {label}, provided through albert.test: "
            "that host is the access provider, not the name of the model."
        ) in info.instructions

    def test_query_data_requires_a_purpose(self):
        info = what_the_model_receives()
        tools = {tool.name: tool for tool in info.function_tools}
        schema = tools["query_data"].parameters_json_schema
        assert schema["properties"]["purpose"]["description"]
        assert "purpose" in schema["required"]
