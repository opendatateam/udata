from contextlib import contextmanager
from unittest import mock

import pytest
from mongoengine.connection import get_db
from pymongo.collection import Collection
from pymongo.errors import OperationFailure

from udata.core.visualizations.constants import MAX_CHART_SERIES
from udata.core.visualizations.factories import ChartFactory, DataSeriesFactory
from udata.core.visualizations.models import Chart, Visualization
from udata.db import migrations
from udata.mongo.slug_fields import SlugFollow
from udata.tests.api import PytestOnlyDBTestCase
from udata.tests.helpers import insert_raw_chart

MIGRATION = "2026-11-24-chart-collection-to-visualization.py"
ASIDE = "visualization_before_chart_move"


def migrate():
    migrations.get(MIGRATION).migrate(get_db())


@contextmanager
def write_after_counting_visualization():
    """A worker writes to `visualization` right after the migration counted it empty."""
    real_count = Collection.count_documents

    def count_then_write(collection, *args, **kwargs):
        result = real_count(collection, *args, **kwargs)
        if collection.name == "visualization":
            collection.insert_one({"_cls": "Visualization.Chart", "title": "Écrit pendant"})
        return result

    with mock.patch.object(Collection, "count_documents", count_then_write):
        yield


def text_index_keys(collection):
    return [
        index["key"]
        for index in collection.index_information().values()
        if ("_fts", "text") in index["key"]
    ]


class ChartCollectionToVisualizationMigrationTest(PytestOnlyDBTestCase):
    def setup_method(self, method):
        # Collections outlive the tests (only their documents are deleted): start without them
        get_db().drop_collection("chart")
        get_db().drop_collection(ASIDE)

    def assert_migrated(self, title):
        assert "chart" not in get_db().list_collection_names()
        chart = Visualization.objects.get(title=title)
        assert type(chart) is Chart
        assert chart.series[0].type == "line"

    def test_chart_collection_is_renamed_and_typed(self):
        insert_raw_chart(title="Ancien", series__0__type="line")
        migrate()
        self.assert_migrated("Ancien")
        raw = get_db()["visualization"].find_one({"title": "Ancien"})
        assert raw["_cls"] == "Visualization.Chart"

    def test_an_empty_visualization_collection_is_replaced_without_leftover(self):
        Visualization.ensure_indexes()
        insert_raw_chart(title="Ancien", series__0__type="line")
        migrate()
        self.assert_migrated("Ancien")
        assert ASIDE not in get_db().list_collection_names()

    def test_a_visualization_written_during_the_migration_is_kept(self):
        insert_raw_chart(title="Ancien")
        Visualization.ensure_indexes()
        with write_after_counting_visualization(), pytest.raises(RuntimeError, match=ASIDE):
            migrate()
        db = get_db()
        titles = {
            document["title"]
            for name in db.list_collection_names()
            if name.startswith("visualization")
            for document in db[name].find()
        }
        assert "Écrit pendant" in titles

    def test_moved_charts_are_typed_and_redirected_before_the_aside_error(self):
        insert_raw_chart(title="Ancien", series__0__type="line")
        SlugFollow.objects.create(namespace="Chart", old_slug="vieux", new_slug="ancien")
        Visualization.ensure_indexes()
        with write_after_counting_visualization(), pytest.raises(RuntimeError, match=ASIDE):
            migrate()
        self.assert_migrated("Ancien")
        assert SlugFollow.objects.get(old_slug="vieux").namespace == "Visualization"
        assert get_db()[ASIDE].count_documents({"title": "Écrit pendant"}) == 1

    def test_stale_indexes_are_dropped_and_recreatable(self):
        insert_raw_chart(title="Ancien")
        get_db()["chart"].create_index([("title", "text")])
        migrate()
        Visualization.ensure_indexes()
        keys = text_index_keys(get_db()["visualization"])
        assert len(keys) == 1
        assert keys[0][0] == ("_cls", 1)

    def test_a_visualization_recreated_before_the_chart_move_fails_it(self):
        raw_id = insert_raw_chart(title="Ancien")
        Visualization.ensure_indexes()
        real_rename = Collection.rename

        def rename_then_recreate(collection, new_name, *args, **kwargs):
            result = real_rename(collection, new_name, *args, **kwargs)
            if new_name == ASIDE:
                # A worker writes once `visualization` is set aside, recreating it
                collection.database["visualization"].insert_one({"title": "Recréée"})
            return result

        with (
            mock.patch.object(Collection, "rename", rename_then_recreate),
            pytest.raises(OperationFailure, match="target namespace exists"),
        ):
            migrate()
        db = get_db()
        assert db["chart"].count_documents({"_id": raw_id}) == 1
        assert db["visualization"].count_documents({"title": "Recréée"}) == 1

    def test_an_aside_collection_left_by_an_earlier_run_fails_the_migration(self):
        raw_id = insert_raw_chart(title="Ancien")
        aside_id = get_db()[ASIDE].insert_one({"title": "Mise de côté"}).inserted_id
        with pytest.raises(RuntimeError, match=f"`{ASIDE}` is left from an earlier run"):
            migrate()
        assert get_db()[ASIDE].count_documents({"_id": aside_id}) == 1
        assert get_db()["chart"].count_documents({"_id": raw_id}) == 1

    def test_conflict_fails_and_keeps_both_collections(self):
        chart = ChartFactory()
        raw_id = insert_raw_chart(title="Ancien")
        SlugFollow.objects.create(namespace="Chart", old_slug="vieux", new_slug="ancien")
        with pytest.raises(
            RuntimeError, match=r"`chart` \(1\) and `visualization` \(1\).*merge them"
        ):
            migrate()
        assert get_db()["visualization"].count_documents({"_id": chart.id}) == 1
        assert get_db()["chart"].count_documents({"_id": raw_id}) == 1
        assert SlugFollow.objects.get(old_slug="vieux").namespace == "Chart"

    def test_charts_over_the_series_limit_are_reported(self):
        over_id = insert_raw_chart(series=DataSeriesFactory.build_batch(MAX_CHART_SERIES + 1))
        at_limit_id = insert_raw_chart(series=DataSeriesFactory.build_batch(MAX_CHART_SERIES))
        output = migrations.get(MIGRATION).execute()
        warnings = [message for level, message in output if level == "warning"]
        assert len(warnings) == 1
        assert str(over_id) in warnings[0]
        assert str(at_limit_id) not in warnings[0]

    def test_rerun_is_a_no_op(self):
        insert_raw_chart(title="Ancien")
        migrate()
        Visualization.ensure_indexes()
        collection = get_db()["visualization"]
        documents, indexes = list(collection.find()), sorted(collection.index_information())
        migrate()
        assert list(collection.find()) == documents
        assert sorted(collection.index_information()) == indexes

    def test_empty_chart_collection_keeps_visualizations(self):
        chart = ChartFactory()
        get_db().create_collection("chart")
        migrate()
        assert "chart" not in get_db().list_collection_names()
        assert Visualization.objects.get(id=chart.id) == chart

    def test_slug_redirections_move_to_the_base_namespace(self):
        insert_raw_chart(title="Ancien")
        SlugFollow.objects.create(namespace="Chart", old_slug="vieux", new_slug="ancien")
        migrate()
        assert SlugFollow.objects.get(old_slug="vieux").namespace == "Visualization"

    def test_missing_chart_collection_is_a_no_op(self):
        chart = ChartFactory()
        migrate()
        assert "chart" not in get_db().list_collection_names()
        assert Visualization.objects.get(id=chart.id) == chart
