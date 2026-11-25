from mongoengine.connection import get_db

from udata.core.visualizations.factories import ChartFactory, FilterFactory
from udata.core.visualizations.models import AndFilters
from udata.db import migrations
from udata.tests.api import PytestOnlyDBTestCase

MIGRATION = "2026-09-11-backfill-filter-cls.py"


def migrate():
    migrations.get(MIGRATION).migrate(get_db())


def insert_raw_chart(collection="chart", **kwargs):
    """Store a chart the way it was when this migration ran: in `chart`, without `_cls`."""
    raw = ChartFactory.build(**kwargs).to_mongo().to_dict()
    raw.pop("_cls")
    raw.pop("_id", None)
    return get_db()[collection].insert_one(raw).inserted_id


def strip_cls(chart_id, *indexes, collection="chart"):
    """Rewrite a chart's stored filter group elements without their `_cls`,
    as they were before nested filter groups existed."""
    group = {"_cls": "AndFilters", "filters": []}
    for i in indexes:
        group["filters"].append({"column": f"col{i}", "condition": "exact", "value": str(i)})
    get_db()[collection].update_one({"_id": chart_id}, {"$set": {"series.0.filters": group}})


def stored_filters(chart_id, collection="chart"):
    return get_db()[collection].find_one({"_id": chart_id})["series"][0]["filters"]


class BackfillFilterClsMigrationTest(PytestOnlyDBTestCase):
    def test_elements_without_cls_get_filter_cls(self):
        chart_id = insert_raw_chart()

        strip_cls(chart_id, 1, 2)
        migrate()

        group = stored_filters(chart_id)
        assert [f["_cls"] for f in group["filters"]] == ["Filter", "Filter"]

    def test_elements_already_having_cls_are_left_alone(self):
        chart_id = insert_raw_chart(series__0__filters=AndFilters(filters=[FilterFactory()]))

        migrate()

        assert stored_filters(chart_id)["filters"][0]["_cls"] == "Filter"

    def test_other_chart_fields_are_untouched(self):
        chart_id = insert_raw_chart(title="Ancien")

        strip_cls(chart_id, 1)
        migrate()

        raw = get_db()["chart"].find_one({"_id": chart_id})
        assert raw["title"] == "Ancien"
        assert raw["series"][0]["filters"]["filters"][0]["column"] == "col1"

    def test_visualization_collection_is_not_read(self):
        # It runs before the charts move to `visualization`, which it must not touch
        chart_id = insert_raw_chart(collection="visualization")

        strip_cls(chart_id, 1, collection="visualization")
        migrate()

        assert "_cls" not in stored_filters(chart_id, collection="visualization")["filters"][0]
