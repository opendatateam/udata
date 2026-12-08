import pytest
from mongoengine import ValidationError
from mongoengine.connection import get_db

from udata.core.visualizations.factories import IndicatorContentFactory, VisualizationFactory
from udata.core.visualizations.models import (
    INDICATOR_COLUMN_REQUIRED,
    Visualization,
    indicator_column_error,
)
from udata.tests.api import PytestOnlyDBTestCase


@pytest.mark.parametrize("aggregate", ["sum", "avg", "min", "max"])
@pytest.mark.parametrize("column", [None, ""])
def test_a_column_aggregate_without_column_is_an_error(aggregate, column):
    assert indicator_column_error(aggregate, column) == INDICATOR_COLUMN_REQUIRED


@pytest.mark.parametrize(
    ("aggregate", "column"), [("count", None), ("count", "code"), ("sum", "n")]
)
def test_a_count_or_an_aggregate_with_a_column_is_no_error(aggregate, column):
    assert indicator_column_error(aggregate, column) is None


def indicator(**content):
    return VisualizationFactory(content=IndicatorContentFactory.build(**content))


def stored_content(visualization):
    return get_db()["chart"].find_one({"_id": visualization.id})["content"]


class IndicatorModelTest(PytestOnlyDBTestCase):
    @pytest.mark.parametrize("aggregate", ["count", "sum"])
    def test_the_column_is_stored_without_surrounding_spaces(self, aggregate):
        assert stored_content(indicator(aggregate=aggregate, column=" code "))["column"] == "code"

    def test_a_count_with_a_blank_column_is_stored_without_column(self):
        visualization = indicator(aggregate="count", column="  ")
        assert Visualization.objects.get(id=visualization.id).content.column is None

    @pytest.mark.parametrize("column", [None, "  "])
    def test_a_sum_without_column_is_refused(self, column):
        with pytest.raises(ValidationError) as error:
            indicator(aggregate="sum", column=column)
        assert INDICATOR_COLUMN_REQUIRED in str(error.value)

    @pytest.mark.parametrize("column", [3, True, ["code"]])
    def test_a_non_string_column_is_refused(self, column):
        with pytest.raises(ValidationError) as error:
            indicator(aggregate="sum", column=column)
        assert "column" in str(error.value)

    def test_the_resource_id_is_stored_as_a_string(self):
        visualization = indicator(aggregate="count")
        assert stored_content(visualization)["resource_id"] == str(
            visualization.content.resource_id
        )
