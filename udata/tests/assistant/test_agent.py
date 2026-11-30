import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from udata.core.assistant.agent import UnknownModel, find_model, get_agent, model_choices
from udata.core.assistant.prompts import SYSTEM_INSTRUCTIONS
from udata.core.assistant.tabular import TabularClient
from udata.core.assistant.tools import AssistantDeps
from udata.http import user_agent
from udata.tests.api import PytestOnlyDBTestCase

TWO_MODELS = [
    {"name": "first", "label": "First", "max_output_tokens": 2048, "reasoning_effort": "none"},
    {"name": "second", "max_output_tokens": 1024},
]


def what_the_model_receives() -> AgentInfo:
    """The instructions and tools the assistant agent gives the model on a first message."""
    received = []

    def record(messages, info: AgentInfo):
        received.append(info)
        return ModelResponse(parts=[TextPart("ok")])

    deps = AssistantDeps(tabular=TabularClient())
    get_agent().run_sync("Bonjour", model=FunctionModel(record), deps=deps)
    return received[0]


@pytest.mark.options(AI_API_KEY="test-key")
class AssistantAgentTest(PytestOnlyDBTestCase):
    def test_agent_uses_the_first_model_and_its_settings(self):
        self.app.config["AI_MODELS"] = TWO_MODELS
        agent = get_agent()
        assert agent.model.model_name == "first"
        assert agent.model_settings == {
            "extra_headers": {"User-Agent": user_agent("assistant")},
            "max_tokens": 2048,
            "openai_reasoning_effort": "none",
        }

    def test_agent_bounds_the_output_tokens_by_default(self):
        assert get_agent().model_settings["max_tokens"] == 8192

    def test_agent_only_identifies_itself_without_settings(self):
        self.app.config["AI_MODELS"] = [{"name": "gpt-oss-120b"}]
        assert get_agent().model_settings == {
            "extra_headers": {"User-Agent": user_agent("assistant")}
        }

    def test_agent_uses_the_requested_model_and_its_settings(self):
        self.app.config["AI_MODELS"] = TWO_MODELS
        agent = get_agent("second")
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

    def test_the_choices_label_each_model_and_mark_the_first_as_default(self):
        self.app.config["AI_MODELS"] = TWO_MODELS
        assert model_choices() == [
            {"id": "first", "label": "First", "default": True},
            {"id": "second", "label": "second", "default": False},  # no label: its name
        ]

    def test_the_default_models_are_gpt_oss_then_mistral_medium(self):
        assert self.app.config["AI_MODELS"] == [
            {
                "name": "gpt-oss-120b",
                "label": "GPT-OSS-120B",
                "max_output_tokens": 8192,
                "reasoning_effort": None,
            },
            {
                "name": "mistral-medium-3-5",
                "label": "Mistral Medium 3.5",
                "max_output_tokens": 8192,
                "reasoning_effort": None,
            },
        ]

    def test_the_model_receives_the_instructions_and_tool_descriptions(self):
        info = what_the_model_receives()
        descriptions = {tool.name: tool.description for tool in info.function_tools}
        assert SYSTEM_INSTRUCTIONS in info.instructions
        assert descriptions["query_data"]
        assert descriptions["create_chart"]

    def test_query_data_requires_a_purpose(self):
        info = what_the_model_receives()
        tools = {tool.name: tool for tool in info.function_tools}
        schema = tools["query_data"].parameters_json_schema
        assert schema["properties"]["purpose"]["description"]
        assert "purpose" in schema["required"]
