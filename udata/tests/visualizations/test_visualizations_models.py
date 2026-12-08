import pytest
from mongoengine import ValidationError

from udata.core import storages
from udata.core.visualizations.constants import MAX_CHART_SERIES
from udata.core.visualizations.factories import (
    ChartFactory,
    DataSeriesFactory,
    IndicatorFactory,
    VisualizationFactory,
)
from udata.core.visualizations.models import Visualization
from udata.tests.api import PytestOnlyDBTestCase
from udata.tests.helpers import create_test_image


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


@pytest.mark.usefixtures("instance_path")
class VisualizationImageOnTypeChangeTest(PytestOnlyDBTestCase):
    def visualization_with_an_image(self, **kwargs):
        visualization = VisualizationFactory(**kwargs)
        visualization.image.save(create_test_image(), filename="visualization.png")
        visualization.save()
        return visualization

    def test_changing_the_type_deletes_the_image_and_keeps_id_and_slug(self):
        visualization = self.visualization_with_an_image(title="Logements")
        filenames = [visualization.image.filename, visualization.image.original]
        assert all(storages.images.exists(filename) for filename in filenames)

        visualization.content = IndicatorFactory.build()
        visualization.save()

        assert not any(storages.images.exists(filename) for filename in filenames)
        stored = Visualization.objects.get(id=visualization.id)
        assert not stored.image
        assert stored.slug == "logements"

    def test_a_missing_image_file_does_not_fail_the_type_change(self):
        visualization = self.visualization_with_an_image()
        storages.images.delete(visualization.image.filename)

        visualization.content = IndicatorFactory.build()
        visualization.save()

        assert not Visualization.objects.get(id=visualization.id).image

    def test_an_image_added_after_a_type_change_survives_a_save_without_change(self):
        visualization = VisualizationFactory()
        visualization.content = IndicatorFactory.build()
        visualization.save()
        # Another request uploads an image after the type change
        uploader = Visualization.objects.get(id=visualization.id)
        uploader.image.save(create_test_image(), filename="visualization.png")
        uploader.save()
        filename = uploader.image.filename

        visualization.reload()
        visualization.save()

        assert storages.images.exists(filename)
        assert Visualization.objects.get(id=visualization.id).image.filename == filename

    def test_replacing_the_content_by_one_of_the_same_type_keeps_the_image(self):
        visualization = self.visualization_with_an_image()
        filename = visualization.image.filename

        visualization.content = ChartFactory.build()
        visualization.save()

        assert storages.images.exists(filename)
        assert Visualization.objects.get(id=visualization.id).image.filename == filename

    def test_changing_another_field_keeps_the_image(self):
        visualization = self.visualization_with_an_image()
        filename = visualization.image.filename

        visualization.title = "Another title"
        visualization.save()
        visualization.save()

        assert storages.images.exists(filename)
        assert Visualization.objects.get(id=visualization.id).image.filename == filename
