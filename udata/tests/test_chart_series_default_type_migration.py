import pytest
from bson import ObjectId
from mongoengine.connection import get_db

from udata.core.visualizations.models import Visualization
from udata.db import migrations
from udata.tests.api import PytestOnlyDBTestCase

MIGRATION = "2026-12-17-chart-series-default-type.py"

RESOURCE_ID = "6e9b8a3c-2a4e-4a8e-9a8e-1c1c1c1c1c1c"


def migrate_and_log():
    return [message for _, message in migrations.get(MIGRATION).execute()]


def insert_chart(*series):
    # Inserted raw: the model now refuses a series without type.
    return (
        get_db()
        .chart.insert_one(
            {
                "_id": ObjectId(),
                "title": "Chart",
                "slug": f"chart-{ObjectId()}",
                "description": "d",
                "content": {
                    "_cls": "Chart",
                    "x_axis": {"column_x": "year", "type": "discrete"},
                    "series": [{"resource_id": RESOURCE_ID, **s} for s in series],
                },
            }
        )
        .inserted_id
    )


def stored_types(chart_id):
    return [s.get("type") for s in get_db().chart.find_one({"_id": chart_id})["content"]["series"]]


class ChartSeriesDefaultTypeMigrationTest(PytestOnlyDBTestCase):
    @pytest.mark.parametrize("typeless", [{}, {"type": None}], ids=["missing", "null"])
    def test_a_typeless_series_becomes_a_line_next_to_a_typed_one(self, typeless):
        chart_id = insert_chart({"type": "histogram"}, typeless)
        # Without the `$elemMatch`, this document without series fails the `$[typeless]` update.
        get_db().chart.insert_one(
            {
                "_id": ObjectId(),
                "title": "Indicator",
                "slug": "indicator",
                "description": "d",
                "content": {"_cls": "Indicator", "resource_id": RESOURCE_ID, "aggregate": "count"},
            }
        )

        messages = migrate_and_log()

        assert stored_types(chart_id) == ["histogram", "line"]
        Visualization.objects.get(id=chart_id).validate()
        assert messages == ["Gave the line type to the typeless series of 1 chart(s)"]
