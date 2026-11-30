import pytest
from mongoengine import ValidationError
from mongoengine.connection import get_db

from udata.core import storages
from udata.core.visualizations.factories import ChartFactory, IndicatorFactory
from udata.core.visualizations.models import INDICATOR_COLUMN_REQUIRED, Indicator, Visualization
from udata.tests.api import PytestOnlyDBTestCase
from udata.tests.helpers import create_test_image


class IndicatorModelTest(PytestOnlyDBTestCase):
    def test_count_without_column_is_stored_as_an_indicator(self):
        indicator = IndicatorFactory(aggregate="count", column=None)
        raw = get_db()["visualization"].find_one({"_id": indicator.id})
        assert raw["_cls"] == "Visualization.Indicator"
        assert raw["resource_id"] == str(indicator.resource_id)  # string, not binary
        assert Indicator.objects.get(id=indicator.id).unit_position == "suffix"
        assert type(Visualization.objects.get(id=indicator.id)) is Indicator

    @pytest.mark.parametrize("aggregate", ["sum", "avg", "min", "max"])
    def test_aggregate_requires_a_column(self, aggregate):
        with pytest.raises(ValidationError) as error:
            IndicatorFactory(aggregate=aggregate, column=None)
        assert str(error.value.errors["__all__"]) == INDICATOR_COLUMN_REQUIRED

    def test_blank_column_counts_as_missing(self):
        with pytest.raises(ValidationError) as error:
            IndicatorFactory(aggregate="sum", column="  ")
        assert str(error.value.errors["__all__"]) == INDICATOR_COLUMN_REQUIRED

    @pytest.mark.parametrize("column", [3, True, ["code"]])
    def test_non_string_column_is_refused(self, column):
        with pytest.raises(ValidationError) as error:
            IndicatorFactory(aggregate="sum", column=column)
        assert "column" in error.value.errors

    def test_count_with_a_blank_column_is_stored_without_column(self):
        indicator = IndicatorFactory(aggregate="count", column="  ")
        assert Indicator.objects.get(id=indicator.id).column is None

    @pytest.mark.parametrize("aggregate", ["count", "sum"])
    def test_column_is_stored_without_surrounding_spaces(self, aggregate):
        indicator = IndicatorFactory(aggregate=aggregate, column=" code ")
        assert get_db()["visualization"].find_one({"_id": indicator.id})["column"] == "code"

    def test_count_accepts_a_column(self):
        indicator = IndicatorFactory(aggregate="count", column="code")
        assert Indicator.objects.get(id=indicator.id).column == "code"

    @pytest.mark.parametrize(
        ("field", "value"), [("aggregate", "median"), ("unit_position", "middle")]
    )
    def test_unknown_values_are_refused(self, field, value):
        with pytest.raises(ValidationError) as error:
            IndicatorFactory(**{field: value})
        assert field in error.value.errors

    def test_resource_id_is_required(self):
        with pytest.raises(ValidationError) as error:
            IndicatorFactory(resource_id=None)
        assert "resource_id" in error.value.errors

    def test_resource_id_index(self):
        Indicator.ensure_indexes()
        keys = [index["key"] for index in get_db()["visualization"].index_information().values()]
        assert [("_cls", 1), ("resource_id", 1)] in keys

    def test_indexes_are_the_root_ones_plus_resource_id(self):
        root = [spec["fields"] for spec in Visualization._meta["index_specs"]]
        own = [spec["fields"] for spec in Indicator._meta["index_specs"]]
        resource_index = [("_cls", 1), ("resource_id", 1)]
        assert resource_index in own
        own.remove(resource_index)
        assert own == root

    def test_slug_collides_with_a_chart_of_the_same_title(self):
        assert IndicatorFactory(title="Logements").slug == "logements"
        assert ChartFactory(title="Logements").slug == "logements-1"  # one slug namespace

    @pytest.mark.usefixtures("instance_path")
    def test_deleting_an_indicator_removes_its_image_files(self):
        indicator = IndicatorFactory()
        indicator.image.save(create_test_image(), filename="indicator.png")
        indicator.save()
        filenames = [indicator.image.filename, indicator.image.original]
        assert all(storages.images.exists(filename) for filename in filenames)

        indicator.delete()

        assert not any(storages.images.exists(filename) for filename in filenames)

    @pytest.mark.usefixtures("instance_path")
    def test_bulk_deleting_indicators_removes_their_image_files(self):
        indicator = IndicatorFactory()
        indicator.image.save(create_test_image(), filename="indicator.png")
        indicator.save()
        filenames = [indicator.image.filename, indicator.image.original]

        Indicator.objects(id=indicator.id).delete()

        assert not any(storages.images.exists(filename) for filename in filenames)
