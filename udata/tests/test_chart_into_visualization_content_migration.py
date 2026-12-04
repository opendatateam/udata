from bson import ObjectId
from mongoengine.connection import get_db

from udata.core.visualizations.models import ChartContent, Visualization
from udata.db import migrations
from udata.mongo.slug_fields import SlugFollow
from udata.tests.api import PytestOnlyDBTestCase

MIGRATION = "2026-12-02-chart-into-visualization-content.py"

X_AXIS = {"column_x": "year", "type": "discrete", "sort_x_by": "axis_x", "sort_x_direction": "asc"}
SERIES = [{"type": "line", "column_y": "n", "resource_id": "6e9b8a3c-2a4e-4a8e-9a8e-1c1c1c1c1c1c"}]


def migrate():
    migrations.get(MIGRATION).migrate(get_db())


def insert_chart(**fields):
    """A chart as stored before `content`."""
    return (
        get_db()
        .chart.insert_one(
            {
                "_id": ObjectId(),
                "title": "Chart",
                "slug": f"chart-{ObjectId()}",
                "description": "d",
                "x_axis": X_AXIS,
                "series": SERIES,
                **fields,
            }
        )
        .inserted_id
    )


class ChartIntoVisualizationContentMigrationTest(PytestOnlyDBTestCase):
    def test_axes_and_series_move_into_a_chart_spec(self):
        chart_id = insert_chart(y_axis={"label": "people"})

        migrate()

        stored = get_db().chart.find_one({"_id": chart_id})
        assert not {"x_axis", "y_axis", "series"} & set(stored)
        assert stored["content"]["_cls"] == "ChartContent"
        visualization = Visualization.objects.get(id=chart_id)
        assert isinstance(visualization.content, ChartContent)
        assert visualization.content.x_axis.column_x == "year"
        assert visualization.content.y_axis.label == "people"
        assert visualization.content.series[0].column_y == "n"
        visualization.validate()

    def test_a_chart_without_y_axis_keeps_none(self):
        chart_id = insert_chart()

        migrate()

        assert "y_axis" not in get_db().chart.find_one({"_id": chart_id})["content"]
        assert Visualization.objects.get(id=chart_id).content.y_axis is None

    def test_running_twice_changes_nothing(self):
        chart_id = insert_chart()
        migrate()
        before = get_db().chart.find_one({"_id": chart_id})

        migrate()

        assert get_db().chart.find_one({"_id": chart_id}) == before

    def test_slug_redirections_move_to_the_visualization_namespace(self):
        chart_id = insert_chart(slug="new")
        get_db().slug_follow.insert_one(
            {"namespace": "Chart", "old_slug": "old", "new_slug": "new"}
        )

        migrate()

        assert SlugFollow.objects(namespace="Visualization", old_slug="old").count() == 1
        assert Visualization.objects.get(id=chart_id).slug == "new"
