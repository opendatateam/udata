from bson import ObjectId
from mongoengine.connection import get_db

from udata.db import migrations
from udata.tests.api import PytestOnlyDBTestCase

MIGRATION = "2026-09-11-backfill-filter-cls.py"


def migrate():
    migrations.get(MIGRATION).migrate(get_db())


def insert_chart(*elements):
    """A chart as stored at that date (before `spec`), its filter group holding `elements`."""
    group = {"_cls": "AndFilters", "filters": list(elements)}
    return (
        get_db()
        .chart.insert_one(
            {"_id": ObjectId(), "title": "t", "series": [{"resource_id": "r", "filters": group}]}
        )
        .inserted_id
    )


def stored_group(chart_id):
    return get_db().chart.find_one({"_id": chart_id})["series"][0]["filters"]


class BackfillFilterClsMigrationTest(PytestOnlyDBTestCase):
    def test_elements_without_cls_get_filter_cls(self):
        chart_id = insert_chart(
            {"column": "col1", "condition": "exact", "value": "1"},
            {"column": "col2", "condition": "exact", "value": "2"},
        )

        migrate()

        assert [f["_cls"] for f in stored_group(chart_id)["filters"]] == ["Filter", "Filter"]

    def test_elements_already_having_cls_are_left_alone(self):
        chart_id = insert_chart({"_cls": "Filter", "column": "a", "condition": "is_null"})

        migrate()

        assert stored_group(chart_id)["filters"][0]["_cls"] == "Filter"

    def test_other_chart_fields_are_untouched(self):
        chart_id = insert_chart({"column": "col1", "condition": "exact", "value": "1"})

        migrate()

        stored = get_db().chart.find_one({"_id": chart_id})
        assert stored["title"] == "t"
        assert stored["series"][0]["filters"]["filters"][0]["column"] == "col1"
