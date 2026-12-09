import json
import os
from pathlib import Path
from typing import Literal, get_args, get_origin
from uuid import uuid4

import mongoengine.fields as mongo_fields
import pytest
from flask import url_for
from pydantic import TypeAdapter, ValidationError
from pydantic_ai import Agent
from pydantic_ai.models.test import TestModel

from udata.api_fields import get_fields, resolve_choices
from udata.core.assistant import charts, data_query, indicators
from udata.core.assistant.charts import UpdateChartInput, to_update_output
from udata.core.assistant.data_query import AndFilters, Filter, GenericFilter, OrFilters
from udata.core.assistant.tabular import TabularClient
from udata.core.assistant.tools import AssistantDeps, register_tools
from udata.core.visualizations import models as chart_models
from udata.core.visualizations.constants import MAX_CHART_SERIES
from udata.core.visualizations.factories import ChartFactory, VisualizationFactory
from udata.core.visualizations.models import VISUALIZATION_TYPES
from udata.tests import PytestOnlyTestCase
from udata.tests.api import PytestOnlyAPITestCase
from udata.tests.assistant import make_chart_input

# The assistant model written for each document a visualization content is made of.
MODEL_OF_DOCUMENT = {
    chart_models.Chart: charts.ChartContentOutput,
    chart_models.XAxis: charts.XAxis,
    chart_models.YAxis: charts.YAxis,
    chart_models.DataSeries: charts.DataSeries,
    chart_models.Indicator: indicators.IndicatorContentOutput,
    chart_models.Filter: data_query.Filter,
    chart_models.AndFilters: data_query.AndFilters,
    chart_models.OrFilters: data_query.OrFilters,
}


def documents_reached_from(documents) -> set[type]:
    reached, pending = set(), list(documents)
    while pending:
        document = pending.pop()
        if document in reached:
            continue
        reached.add(document)
        for _, field, _ in get_fields(document):
            inner = field.field if isinstance(field, mongo_fields.ListField) else field
            if isinstance(inner, mongo_fields.GenericEmbeddedDocumentField):
                pending.extend(resolve_choices(inner.choices))
            elif isinstance(inner, mongo_fields.EmbeddedDocumentField):
                pending.append(inner.document_type)
    return reached


def test_every_document_of_a_visualization_content_has_an_assistant_model():
    assert documents_reached_from(VISUALIZATION_TYPES.values()) == set(MODEL_OF_DOCUMENT)


def choices_of(annotation) -> set:
    if get_origin(annotation) is Literal:
        return set(get_args(annotation))
    return set().union(*(choices_of(arg) for arg in get_args(annotation)))


@pytest.mark.parametrize("document", MODEL_OF_DOCUMENT, ids=lambda document: document.__name__)
def test_the_assistant_model_has_the_fields_of_its_document(document):
    model = MODEL_OF_DOCUMENT[document]
    fields = {name: info for name, info in model.model_fields.items() if name != "cls"}

    assert set(fields) == {name for name, _, _ in get_fields(document)}
    for name, field, _ in get_fields(document):
        info = fields[name]
        assert info.is_required() == bool(field.required), name
        if field.default is not None and not callable(field.default):
            assert info.default == field.default, name
        if isinstance(field, mongo_fields.StringField) and field.choices:
            assert choices_of(info.annotation) == set(field.choices), name


FILTERS = {
    "_cls": "AndFilters",
    "filters": [
        {"_cls": "Filter", "column": "jour", "condition": "greater", "value": "2021-01-01"},
        {
            "_cls": "OrFilters",
            "filters": [
                {"_cls": "Filter", "column": "dep", "condition": "exact", "value": "75"},
                {"_cls": "Filter", "column": "dep", "condition": "is_null", "value": None},
            ],
        },
    ],
}


def every_field_of_a_chart(resource_id: str) -> charts.ChartOutput:
    return charts.ChartOutput(
        title="Doses",
        description="Doses par département",
        content={
            "x_axis": {
                "column_x": "dep",
                "type": "continuous",
                "sort_x_by": "axis_y",
                "sort_x_direction": "desc",
                "limit": 10,
            },
            "y_axis": {
                "min": 0,
                "max": 100,
                "label": "Doses",
                "unit": "%",
                "unit_position": "prefix",
            },
            "series": [
                {
                    "type": "histogram",
                    "column_y": "n_cum_dose1",
                    "aggregate_y": "sum",
                    "resource_id": resource_id,
                    "column_x_name_override": "departement",
                    "filters": FILTERS,
                }
            ]
            * MAX_CHART_SERIES,
        },
    )


def every_field_of_an_indicator(resource_id: str) -> indicators.IndicatorOutput:
    return indicators.IndicatorOutput(
        title="Doses",
        description="Total des doses",
        content={
            "resource_id": resource_id,
            "column": "n_cum_dose1",
            "aggregate": "sum",
            "filters": FILTERS,
            "unit": "doses",
            "unit_position": "prefix",
        },
    )


class ToolOutputsRoundTripThroughTheAPITest(PytestOnlyAPITestCase):
    @pytest.mark.parametrize("build", [every_field_of_a_chart, every_field_of_an_indicator])
    def test_the_api_saves_and_returns_the_output_unchanged(self, build):
        self.login()
        output = build(str(uuid4())).model_dump()

        response = self.post(url_for("api.visualizations"), output)

        assert response.status_code == 201, response.json
        assert {key: response.json[key] for key in output} == output

    def test_the_api_accepts_the_changes_of_update_chart_once_merged_into_the_current_chart(self):
        owner = self.login()
        url = url_for("api.visualization", visualization=VisualizationFactory(owner=owner))
        y_axis = {"min": 1, "max": 2, "label": "Doses", "unit": "%", "unit_position": "prefix"}
        changes = to_update_output(
            UpdateChartInput(title="Neuf", content={"type": "histogram", "y_axis": y_axis})
        ).model_dump()
        # Merged into the current chart as cdata does: the type applies to every series.
        content = self.get(url).json["content"]
        content["y_axis"] = {**(content["y_axis"] or {}), **changes["content"]["y_axis"]}
        for series in content["series"]:
            series["type"] = changes["content"]["type"]

        response = self.patch(url, {"title": changes["title"], "content": content})

        assert response.status_code == 200, response.json
        assert (response.json["title"], response.json["content"]) == ("Neuf", content)

    def test_the_api_content_reads_back_into_the_output_model(self):
        content = ChartFactory(
            series__0__filters=chart_models.AndFilters(
                filters=[chart_models.Filter(column="dep", condition="exact", value="75")]
            )
        )
        visualization = VisualizationFactory(content=content)

        read = self.get(url_for("api.visualization", visualization=visualization)).json["content"]

        assert charts.ChartContentOutput.model_validate(read).model_dump() == read


def test_a_filter_without_cls_is_a_filter_at_any_depth():
    adapter = TypeAdapter(GenericFilter)
    bare = {"column": "a", "condition": "is_null"}

    assert isinstance(adapter.validate_python(bare), Filter)
    group = adapter.validate_python(
        {"_cls": "AndFilters", "filters": [bare, {"_cls": "OrFilters", "filters": [bare]}]}
    )
    assert isinstance(group, AndFilters)
    assert isinstance(group.filters[0], Filter)
    assert isinstance(group.filters[1], OrFilters)
    assert isinstance(group.filters[1].filters[0], Filter)


def test_a_condition_outside_the_model_is_refused():
    with pytest.raises(ValidationError):
        TypeAdapter(GenericFilter).validate_python({"column": "a", "condition": "like"})


def test_a_filter_group_refuses_null_filters():
    with pytest.raises(ValidationError):
        TypeAdapter(GenericFilter).validate_python({"_cls": "AndFilters", "filters": None})


def test_a_field_with_a_default_keeps_it_and_refuses_null():
    content = make_chart_input().content

    assert (content.x_axis.sort_x_by, content.x_axis.sort_x_direction) == ("axis_x", "asc")
    with pytest.raises(ValidationError):
        make_chart_input(x_axis={"column_x": "dep", "type": "discrete", "sort_x_by": None})


def test_a_null_unit_position_of_a_chart_is_the_suffix():
    config = make_chart_input(y_axis={"unit": "doses", "unit_position": None})

    assert config.content.y_axis.unit_position == "suffix"


def test_a_field_without_a_default_stays_nullable():
    config = make_chart_input(x_axis={"column_x": "dep", "type": "discrete", "limit": None})

    assert config.content.x_axis.limit is None


# Regenerate after a reviewed change, then review the diff of the JSON file:
# UPDATE_TOOL_SCHEMAS=1 UDATA_SETTINGS=/nonexistent uv run pytest udata/tests/assistant/test_tool_schemas.py
TOOL_SCHEMAS = Path(__file__).parent / "tool_schemas.json"


class ToolSchemasTest(PytestOnlyTestCase):
    def current_tool_schemas(self) -> dict:
        agent = Agent(deps_type=AssistantDeps)
        register_tools(agent)
        model = TestModel(call_tools=[])
        agent.run_sync("Bonjour", model=model, deps=AssistantDeps(tabular=TabularClient()))
        # The model is not sent the return schemas: they come from the tools themselves.
        returns = {
            name: tool.tool_def.return_schema
            for toolset in agent.toolsets
            for name, tool in toolset.tools.items()
        }
        return {
            tool.name: {
                "description": tool.description,
                "parameters": tool.parameters_json_schema,
                "returns": returns[tool.name],
            }
            for tool in sorted(
                model.last_model_request_parameters.function_tools, key=lambda tool: tool.name
            )
        }

    def test_the_tool_schemas_match_their_reviewed_snapshot(self):
        current = self.current_tool_schemas()
        if os.environ.get("UPDATE_TOOL_SCHEMAS"):
            TOOL_SCHEMAS.write_text(
                json.dumps(current, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
            )

        assert current == json.loads(TOOL_SCHEMAS.read_text()), (
            f"The tool schemas changed: review the diff of {TOOL_SCHEMAS.name} after "
            "UPDATE_TOOL_SCHEMAS=1 UDATA_SETTINGS=/nonexistent uv run pytest "
            "udata/tests/assistant/test_tool_schemas.py"
        )
