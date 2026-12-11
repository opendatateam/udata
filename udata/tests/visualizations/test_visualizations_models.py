import pytest
from mongoengine import ValidationError

from udata.core.visualizations.constants import MAX_CHART_SERIES
from udata.core.visualizations.factories import (
    ChartFactory,
    DataSeriesFactory,
    VisualizationFactory,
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
