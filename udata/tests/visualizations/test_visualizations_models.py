import pytest
from mongoengine import ValidationError
from mongoengine.connection import get_db
from mongoengine.signals import post_delete, post_save

from udata.api_fields import DEFAULT_GENERIC_KEY, polymorphic_subclasses
from udata.core import storages
from udata.core.activity.models import Activity
from udata.core.user.factories import UserFactory
from udata.core.visualizations.constants import MAX_CHART_SERIES
from udata.core.visualizations.factories import ChartFactory
from udata.core.visualizations.models import (
    VISUALIZATION_CLASSES,
    Chart,
    Visualization,
    VisualizationQuerySet,
)
from udata.tests.api import PytestOnlyDBTestCase
from udata.tests.helpers import create_test_image, undecorated_subclasses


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

    def test_chart_has_exactly_the_root_indexes(self):
        root = [spec["fields"] for spec in Visualization._meta["index_specs"]]
        assert [spec["fields"] for spec in Chart._meta["index_specs"]] == root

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

    def test_class_filter_offers_every_subclass(self):
        # Filled at the end of models.py: a subclass decorated elsewhere would be missing.
        class_enum = Visualization.__read_fields__[DEFAULT_GENERIC_KEY].enum
        assert VISUALIZATION_CLASSES == class_enum == ["Chart", "Indicator"]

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

    def test_creating_a_chart_emits_on_create(self):
        received = []
        with Visualization.on_create.connected_to(lambda sender, **kw: received.append(sender)):
            chart = ChartFactory()
        assert received == [chart]

    def test_updating_a_chart_emits_on_update_with_the_previous_values(self):
        chart = ChartFactory(title="Before")
        received = []

        def receiver(sender, **kwargs):
            received.append((sender, kwargs))

        with Visualization.on_update.connected_to(receiver):
            chart.title = "After"
            chart.save()

        assert len(received) == 1
        sender, kwargs = received[0]
        assert sender == chart
        assert kwargs["changed_fields"] == ["title"]
        assert kwargs["previous"]["title"] == "Before"

    def test_updating_a_chart_series_emits_on_update(self):
        # `series` belongs to `Chart`, not to the root class the signals are declared on.
        chart = ChartFactory()
        received = []
        with Visualization.on_update.connected_to(
            lambda sender, **kw: received.append(kw["changed_fields"])
        ):
            chart.series = chart.series[:1] * 2
            chart.save()
        assert len(received) == 1
        assert {field.split(".")[0] for field in received[0]} == {"series"}

    def test_saving_a_chart_without_changes_emits_no_on_update(self):
        chart = ChartFactory()
        received = []
        with Visualization.on_update.connected_to(lambda sender, **kw: received.append(sender)):
            chart.save()
        assert received == []

    def test_changing_a_non_auditable_field_emits_no_on_update(self):
        chart = ChartFactory()
        received = []
        with Visualization.on_update.connected_to(lambda sender, **kw: received.append(sender)):
            chart.extras = {"key": "value"}
            chart.save()
        assert received == []

    @pytest.mark.parametrize("cls", [Visualization, *polymorphic_subclasses(Visualization)])
    def test_every_visualization_class_is_audited_by_its_own_receiver(self, cls):
        # blinker matches the exact sender class: a subclass without its own connection is silent.
        assert cls.post_save in list(post_save.receivers_for(cls))

    def test_creating_a_root_visualization_emits_on_create(self):
        # blinker matches the exact sender class, so the root class has its own connection.
        received = []
        with Visualization.on_create.connected_to(lambda sender, **kw: received.append(sender)):
            visualization = Visualization(
                title="Root", description="Root", owner=UserFactory()
            ).save()
        assert received == [visualization]

    def test_image_cleanup_does_not_slow_down_bulk_deletes_of_other_models(self):
        # MongoEngine deletes one document at a time any model with a `post_delete` receiver
        assert not post_delete.has_receivers_for(Activity)
