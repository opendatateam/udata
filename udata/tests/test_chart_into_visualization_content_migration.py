import pytest
from bson import ObjectId
from mongoengine.connection import get_db

from udata.core.visualizations.constants import MAX_CHART_SERIES
from udata.core.visualizations.models import ChartContent, Visualization
from udata.db import migrations
from udata.mongo.slug_fields import SlugFollow
from udata.tests.api import PytestOnlyDBTestCase

MIGRATION = "2026-12-02-chart-into-visualization-content.py"

X_AXIS = {"column_x": "year", "type": "discrete", "sort_x_by": "axis_x", "sort_x_direction": "asc"}
SERIES = [{"type": "line", "column_y": "n", "resource_id": "6e9b8a3c-2a4e-4a8e-9a8e-1c1c1c1c1c1c"}]


def series(count):
    return [{**SERIES[0], "column_y": f"n{index}"} for index in range(count)]


def migrate():
    migrations.get(MIGRATION).migrate(get_db())


def migrate_and_log():
    return [message for _, message in migrations.get(MIGRATION).execute()]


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

    def test_a_populated_visualization_collection_stops_the_migration(self):
        chart_id = insert_chart()
        get_db().visualization.insert_one({"title": "From the former migration"})

        with pytest.raises(RuntimeError, match="visualization collection holds 1 document"):
            migrate()

        assert "content" not in get_db().chart.find_one({"_id": chart_id})

    def test_without_a_chart_collection_nothing_happens(self):
        get_db().drop_collection("chart")
        get_db().slug_follow.insert_one(
            {"namespace": "Chart", "old_slug": "old", "new_slug": "new"}
        )

        messages = migrate_and_log()

        assert "chart" not in get_db().list_collection_names()
        assert SlugFollow.objects(namespace="Chart").count() == 1
        assert messages == ["No chart collection, nothing to migrate"]

    def test_charts_without_x_axis_or_series_are_reported_and_migrated(self):
        missing_x_axis_id = insert_chart()
        null_x_axis_id = insert_chart(x_axis=None)
        missing_series_id = insert_chart()
        null_series_id = insert_chart(series=None)
        get_db().chart.update_one({"_id": missing_x_axis_id}, {"$unset": {"x_axis": ""}})
        get_db().chart.update_one({"_id": missing_series_id}, {"$unset": {"series": ""}})

        messages = migrate_and_log()

        assert (
            f"2 chart(s) without x_axis, migrated as they are: {missing_x_axis_id}, {null_x_axis_id}"
            in messages
        )
        assert (
            f"2 chart(s) without series, migrated as they are: {missing_series_id}, {null_series_id}"
            in messages
        )
        assert get_db().chart.count_documents({"content._cls": "ChartContent"}) == 4

    def test_an_empty_series_list_is_reported_as_without_series(self):
        chart_id = insert_chart(series=[])

        messages = migrate_and_log()

        assert f"1 chart(s) without series, migrated as they are: {chart_id}" in messages

    def test_charts_over_the_series_cap_keep_their_first_series_and_are_reported(self):
        at_cap_id = insert_chart(series=series(MAX_CHART_SERIES))
        one_over_id = insert_chart(series=series(MAX_CHART_SERIES + 1))
        three_over_id = insert_chart(series=series(MAX_CHART_SERIES + 3))

        messages = migrate_and_log()

        assert (
            f"2 chart(s) over {MAX_CHART_SERIES} series, truncated to the first "
            f"{MAX_CHART_SERIES}: {one_over_id} (1 dropped), {three_over_id} (3 dropped)"
            in messages
        )
        for chart_id in (at_cap_id, one_over_id, three_over_id):
            visualization = Visualization.objects.get(id=chart_id)
            assert [data_series.column_y for data_series in visualization.content.series] == [
                f"n{index}" for index in range(MAX_CHART_SERIES)
            ]
            visualization.validate()

    def test_complete_charts_report_no_anomaly(self):
        insert_chart()

        messages = migrate_and_log()

        assert messages == [
            "Moved 1 chart(s) into their content",
            "Moved 0 slug redirection(s) to Visualization",
        ]
