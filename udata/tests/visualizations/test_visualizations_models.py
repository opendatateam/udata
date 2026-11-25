import pytest
from mongoengine import ValidationError
from mongoengine.connection import get_db
from mongoengine.signals import post_delete

from udata.api_fields import undecorated_subclasses
from udata.core import storages
from udata.core.activity.models import Activity
from udata.core.visualizations.constants import MAX_CHART_SERIES
from udata.core.visualizations.factories import ChartFactory
from udata.core.visualizations.models import (
    VISUALIZATION_TYPES,
    Chart,
    Visualization,
    VisualizationQuerySet,
    visualization_types,
)
from udata.tests.api import PytestOnlyDBTestCase
from udata.tests.helpers import create_test_image


class VisualizationModelTest(PytestOnlyDBTestCase):
    def test_chart_is_stored_in_the_visualization_collection(self):
        chart = ChartFactory()
        raw = get_db()["visualization"].find_one({"_id": chart.id})
        assert raw["_cls"] == "Visualization.Chart"

    def test_base_queryset_returns_charts(self):
        chart = ChartFactory()
        assert type(Visualization.objects.get(id=chart.id)) is Chart

    def test_queryset_class_is_shared(self):
        assert isinstance(Chart.objects, VisualizationQuerySet)
        assert isinstance(Visualization.objects, VisualizationQuerySet)

    def test_chart_gets_a_slug(self):
        assert ChartFactory(title="Mon graphique").slug == "mon-graphique"

    def test_chart_series_are_capped(self):
        chart = ChartFactory.build()
        chart.series = chart.series[:1] * MAX_CHART_SERIES
        chart.validate()
        chart.series = chart.series[:1] * (MAX_CHART_SERIES + 1)
        with pytest.raises(ValidationError) as excinfo:
            chart.validate()
        assert list(excinfo.value.errors) == ["series"]

    def test_type_filter_offers_every_subclass(self):
        # Filled at the end of models.py: a subclass decorated elsewhere would be missing.
        assert VISUALIZATION_TYPES == list(visualization_types()) == ["chart"]

    def test_every_subclass_is_serialized_polymorphically(self):
        # An undecorated subclass would make the list endpoint answer 400 `Unknown class`.
        assert undecorated_subclasses(Visualization) == []

    @pytest.mark.usefixtures("instance_path")
    def test_deleting_a_chart_removes_its_image_files(self):
        chart = ChartFactory()
        chart.image.save(create_test_image(), filename="chart.png")
        chart.save()
        filenames = [chart.image.filename, chart.image.original]
        assert all(storages.images.exists(filename) for filename in filenames)

        chart.delete()

        assert not any(storages.images.exists(filename) for filename in filenames)

    @pytest.mark.usefixtures("instance_path")
    def test_bulk_deleting_charts_removes_their_image_files(self):
        chart = ChartFactory()
        chart.image.save(create_test_image(), filename="chart.png")
        chart.save()
        filenames = [chart.image.filename, chart.image.original]

        Chart.objects(id=chart.id).delete()

        assert not any(storages.images.exists(filename) for filename in filenames)

    def test_image_cleanup_does_not_slow_down_bulk_deletes_of_other_models(self):
        # MongoEngine deletes one document at a time any model with a `post_delete` receiver
        assert not post_delete.has_receivers_for(Activity)
