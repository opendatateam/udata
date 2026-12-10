from uuid import uuid4

import pytest
from flask import url_for
from pydantic import ValidationError

from udata.core.assistant.data_query import filter_errors
from udata.core.assistant.indicators import (
    indicator_value,
    to_indicator_output,
    validate_indicator,
)
from udata.core.assistant.tabular import TabularPage
from udata.core.visualizations.models import (
    INDICATOR_COLUMN_REQUIRED,
    Filter,
    Indicator,
    Visualization,
)
from udata.tests.api import PytestOnlyAPITestCase
from udata.tests.assistant import make_indicator_input as make

COLUMNS = {"dep": "string", "n_cum_dose1": "int"}


def test_a_row_count_without_column_is_valid():
    assert validate_indicator(make(aggregate="count", column=None), COLUMNS) == []


def test_a_row_count_drops_its_column_even_unknown():
    config = make(aggregate="count", column="foo")
    assert config.content.column is None
    assert validate_indicator(config, COLUMNS) == []


@pytest.mark.parametrize("aggregate", ["sum", "avg", "min", "max"])
def test_an_aggregate_of_a_column_without_column_is_refused(aggregate):
    config = make(aggregate=aggregate, column=None)
    assert validate_indicator(config, COLUMNS) == [INDICATOR_COLUMN_REQUIRED]


def test_an_empty_column_is_refused_by_the_input():
    with pytest.raises(ValidationError):
        make(column="")


def test_a_column_is_kept_as_the_profile_names_it():
    config = make(column="Montant ")
    assert validate_indicator(config, {"Montant ": "int"}) == []
    assert to_indicator_output(config, str(uuid4())).content.column == "Montant "


def test_a_null_unit_position_is_the_suffix():
    assert make(unit_position=None).content.unit_position == "suffix"


def test_unknown_columns_are_refused():
    config = make(column="foo", filters={"column": "bar", "condition": "exact", "value": "1"})
    assert validate_indicator(config, COLUMNS) == ["Unknown column: foo.", "Unknown column: bar."]


def test_a_numeric_aggregate_on_text_is_refused():
    assert validate_indicator(make(column="dep"), COLUMNS) == [
        "The sum aggregate needs a numeric column: dep is of type string."
    ]


def test_filter_errors_are_relayed():
    config = make(filters={"column": "dep", "condition": "exact"})
    assert validate_indicator(config, COLUMNS) == filter_errors(config.content.filters)
    assert validate_indicator(config, COLUMNS) != []


def test_the_output_is_a_visualization_holding_an_indicator():
    rid = str(uuid4())
    output = to_indicator_output(make(aggregate="count", column=None), rid).model_dump()
    assert output == {
        "title": "Doses",
        "description": "Total des doses",
        "content": {
            "class": "Indicator",
            "resource_id": rid,
            "column": None,
            "aggregate": "count",
            "filters": None,
            "unit": None,
            "unit_position": "suffix",
        },
    }


def page(rows, total=None) -> TabularPage:
    return TabularPage(data=rows, meta={"total": total})


@pytest.mark.parametrize(
    "answer,value",
    [
        (page([{"n_cum_dose1__sum": 1234}]), 1234),
        (page([{"n_cum_dose1__sum": 12.5}]), 12.5),
        (page([{"n_cum_dose1__sum": "12.5"}]), 12.5),
        (page([{"n_cum_dose1__sum": None}]), None),
        (page([{"n_cum_dose1__sum": "abc"}]), None),
        (page([{"n_cum_dose1__sum": "NaN"}]), None),
        (page([{"n_cum_dose1__sum": True}]), None),
        (page([]), None),
    ],
)
def test_the_value_of_an_aggregate_is_read_from_its_column(answer, value):
    assert indicator_value(make().content, answer) == value


@pytest.mark.parametrize("column", [None, "dep"])
def test_the_value_of_a_row_count_is_the_total(column):
    rows = [{"dep": "01", "dep__count": 1}, {"dep": "02"}]
    assert indicator_value(make(aggregate="count", column=column).content, page(rows, 926)) == 926


class IndicatorOutputMatchesTheIndicatorModelTest(PytestOnlyAPITestCase):
    """The visualization API accepts what the assistant builds, as cdata saves it."""

    def test_the_visualizations_api_accepts_the_indicator_output(self):
        self.login()
        config = make(
            filters={"column": "dep", "condition": "differs", "value": 75},
            unit="doses",
            unit_position="prefix",
        )
        output = to_indicator_output(config, str(uuid4())).model_dump()

        response = self.post(url_for("api.visualizations"), output)

        assert response.status_code == 201, response.json
        content = Visualization.objects.get(id=response.json["id"]).content
        assert isinstance(content, Indicator)
        assert (content.aggregate, content.column) == ("sum", "n_cum_dose1")
        assert isinstance(content.filters, Filter)
        assert (content.filters.column, content.filters.condition) == ("dep", "differs")
        assert content.filters.value == "75"
        assert (content.unit, content.unit_position) == ("doses", "prefix")
