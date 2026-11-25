from mongoengine.connection import get_db

from udata.core.visualizations.factories import ChartFactory
from udata.core.visualizations.models import Chart, Visualization
from udata.db import migrations
from udata.mongo.slug_fields import SlugFollow
from udata.tests.api import PytestOnlyDBTestCase

MIGRATION = "2026-11-24-chart-collection-to-visualization.py"


def migrate():
    migrations.get(MIGRATION).migrate(get_db())


def insert_raw_chart(**kwargs):
    """Store a chart in the `chart` collection, as before it became a Visualization."""
    raw = ChartFactory.build(**kwargs).to_mongo().to_dict()
    raw.pop("_cls")
    raw.pop("_id", None)
    return get_db()["chart"].insert_one(raw).inserted_id


def text_index_keys(collection):
    return [
        index["key"]
        for index in collection.index_information().values()
        if ("_fts", "text") in index["key"]
    ]


class ChartCollectionToVisualizationMigrationTest(PytestOnlyDBTestCase):
    def setUp(self):
        # Collections outlive the tests (only their documents are deleted): start without `chart`
        get_db().drop_collection("chart")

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

    def test_empty_visualization_collection_is_replaced(self):
        Visualization.ensure_indexes()
        insert_raw_chart(title="Ancien", series__0__type="line")
        migrate()
        self.assert_migrated("Ancien")

    def test_stale_indexes_are_dropped_and_recreatable(self):
        insert_raw_chart(title="Ancien")
        get_db()["chart"].create_index([("title", "text")])
        migrate()
        Visualization.ensure_indexes()
        keys = text_index_keys(get_db()["visualization"])
        assert len(keys) == 1
        assert keys[0][0] == ("_cls", 1)

    def test_non_empty_visualization_collection_is_kept(self):
        chart = ChartFactory()
        raw_id = insert_raw_chart(title="Ancien")
        SlugFollow.objects.create(namespace="Chart", old_slug="vieux", new_slug="ancien")
        migrate()
        assert get_db()["visualization"].count_documents({"_id": chart.id}) == 1
        assert get_db()["chart"].count_documents({"_id": raw_id}) == 1
        assert SlugFollow.objects.get(old_slug="vieux").namespace == "Chart"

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
