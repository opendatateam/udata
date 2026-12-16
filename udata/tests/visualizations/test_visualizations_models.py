import pytest
from mongoengine import ValidationError

from udata.core.visualizations.constants import MAX_CHART_SERIES
from udata.core.visualizations.factories import (
    ChartFactory,
    DataSeriesFactory,
    VisualizationFactory,
    XAxisFactory,
)
from udata.core.visualizations.models import (
    CIRCULAR_AGGREGATE,
    CIRCULAR_DISCRETE_X,
    CIRCULAR_SINGLE_SERIES,
)
from udata.tests.api import PytestOnlyDBTestCase


class VisualizationVerboseNameTest(PytestOnlyDBTestCase):
    @pytest.mark.options(DEFAULT_LANGUAGE="en")
    def test_the_verbose_name_of_a_visualization_is_visualization(self):
        assert str(VisualizationFactory().verbose_name) == "visualization"


class ChartSeriesCapTest(PytestOnlyDBTestCase):
    def test_a_chart_holds_up_to_the_series_cap(self):
        content = ChartFactory.build(
            series=[DataSeriesFactory.build() for _ in range(MAX_CHART_SERIES)]
        )
        content.validate()

    def test_a_chart_over_the_series_cap_is_refused(self):
        content = ChartFactory.build(
            series=[DataSeriesFactory.build() for _ in range(MAX_CHART_SERIES + 1)]
        )
        with pytest.raises(ValidationError) as error:
            content.validate()
        assert list(error.value.errors) == ["series"]


class ChartTypesTest(PytestOnlyDBTestCase):
    @pytest.mark.parametrize("series_type", ["pie", "donut"])
    def test_a_circular_chart_of_one_raw_series_on_a_discrete_axis_is_valid(self, series_type):
        content = ChartFactory.build(
            x_axis=XAxisFactory.build(type="discrete"),
            series=[DataSeriesFactory.build(type=series_type)],
        )
        content.validate()

    def test_a_circular_chart_has_exactly_one_series(self):
        content = ChartFactory.build(
            series=[DataSeriesFactory.build(type="line"), DataSeriesFactory.build(type="pie")]
        )
        with pytest.raises(ValidationError) as error:
            content.validate()
        assert CIRCULAR_SINGLE_SERIES in str(error.value)

    def test_a_circular_chart_of_averages_is_refused(self):
        content = ChartFactory.build(
            x_axis=XAxisFactory.build(type="discrete"),
            series=[DataSeriesFactory.build(type="pie", aggregate_y="avg")],
        )
        with pytest.raises(ValidationError) as error:
            content.validate()
        assert CIRCULAR_AGGREGATE in str(error.value)

    def test_a_circular_chart_needs_a_discrete_x_axis(self):
        content = ChartFactory.build(
            x_axis=XAxisFactory.build(type="continuous"),
            series=[DataSeriesFactory.build(type="donut")],
        )
        with pytest.raises(ValidationError) as error:
            content.validate()
        assert CIRCULAR_DISCRETE_X in str(error.value)
