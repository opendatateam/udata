from datetime import UTC, datetime
from io import BytesIO

import pytest
from flask import url_for
from mongoengine.connection import get_db

from udata.core import storages
from udata.core.organization.factories import OrganizationFactory
from udata.core.organization.models import Member
from udata.core.user.factories import UserFactory
from udata.core.visualizations.activities import (
    UserCreatedVisualization,
    UserUpdatedVisualization,
)
from udata.core.visualizations.constants import MAX_CHART_SERIES
from udata.core.visualizations.factories import (
    ChartFactory,
    DataSeriesFactory,
    FilterFactory,
    IndicatorFactory,
)
from udata.core.visualizations.models import (
    INDICATOR_COLUMN_REQUIRED,
    AndFilters,
    Filter,
    Indicator,
    OrFilters,
    Visualization,
)
from udata.tests.helpers import create_test_image

from . import PytestOnlyAPITestCase


class VisualizationAPITest(PytestOnlyAPITestCase):
    def test_visualization_api_list(self):
        """It should list visualizations"""
        ChartFactory()
        response = self.get(url_for("api.visualizations"))
        assert response.status_code == 200
        assert len(response.json["data"]) == 1

    def test_visualization_api_list_excludes_private(self):
        """It should not list private visualizations"""
        ChartFactory()
        ChartFactory(private=True)
        response = self.get(url_for("api.visualizations"))
        assert response.status_code == 200
        assert len(response.json["data"]) == 1

    def test_visualization_api_list_excludes_deleted(self):
        """It should not list deleted visualizations"""
        ChartFactory()
        ChartFactory(deleted_at=datetime.now(UTC))
        response = self.get(url_for("api.visualizations"))
        assert response.status_code == 200
        assert len(response.json["data"]) == 1

    def test_visualization_api_list_includes_own_private(self):
        """It should list private visualizations owned by the authenticated user"""
        user = self.login()
        ChartFactory()
        ChartFactory(owner=user, private=True)
        response = self.get(url_for("api.visualizations"))
        assert response.status_code == 200
        assert len(response.json["data"]) == 2

    def test_visualization_api_get(self):
        """It should fetch a visualization from the API"""
        visualization = ChartFactory()
        response = self.get(url_for("api.visualization", visualization=visualization))
        assert response.status_code == 200
        assert response.json["title"] == visualization.title

    def test_visualization_api_get_by_slug(self):
        """It should fetch a visualization by slug"""
        visualization = ChartFactory(title="My Test Visualization")
        response = self.get(url_for("api.visualization", visualization=visualization.slug))
        assert response.status_code == 200
        assert response.json["id"] == str(visualization.id)

    def test_visualization_api_get_deleted(self):
        """It should return 410 for deleted visualization"""
        visualization = ChartFactory(deleted_at=datetime.now(UTC))
        response = self.get(url_for("api.visualization", visualization=visualization))
        assert response.status_code == 410

    def test_visualization_api_get_deleted_but_authorized(self):
        """It should fetch deleted visualization if user is owner"""
        user = self.login()
        visualization = ChartFactory(deleted_at=datetime.now(UTC), owner=user)
        response = self.get(url_for("api.visualization", visualization=visualization))
        assert response.status_code == 200

    def test_visualization_api_get_private(self):
        """It should return 404 for private visualization"""
        visualization = ChartFactory(private=True)
        response = self.get(url_for("api.visualization", visualization=visualization))
        assert response.status_code == 404

    def test_visualization_api_get_private_but_authorized(self):
        """It should fetch private visualization if user is owner"""
        user = self.login()
        visualization = ChartFactory(owner=user, private=True)
        response = self.get(url_for("api.visualization", visualization=visualization))
        assert response.status_code == 200

    def test_visualization_api_create(self):
        """It should create a visualization"""
        user = self.login()
        chart = ChartFactory.build(owner=user)
        chart.owner = str(user.id)
        response = self.post(
            url_for("api.visualizations"),
            chart.to_dict(),
        )
        assert response.status_code == 201
        assert Visualization.objects.count() == 1

        visualization = Visualization.objects.first()
        assert visualization.title == chart.title
        assert visualization.description == chart.description
        assert visualization.owner == user

    @pytest.mark.parametrize("limit", [1, 50])
    def test_visualization_api_create_with_x_axis_limit(self, limit):
        """It should create a visualization with an X axis value limit"""
        user = self.login()
        chart = ChartFactory.build(owner=user)
        chart.owner = str(user.id)
        data = chart.to_dict()
        data["x_axis"]["limit"] = limit
        response = self.post(url_for("api.visualizations"), data)
        assert response.status_code == 201

        visualization = Visualization.objects.first()
        assert visualization.x_axis.limit == limit

        response = self.get(url_for("api.visualization", visualization=visualization))
        assert response.status_code == 200
        assert response.json["x_axis"]["limit"] == limit

    def test_visualization_api_create_without_x_axis_limit(self):
        """It should create a visualization without an X axis value limit"""
        user = self.login()
        chart = ChartFactory.build(owner=user)
        chart.owner = str(user.id)
        response = self.post(url_for("api.visualizations"), chart.to_dict())
        assert response.status_code == 201

        visualization = Visualization.objects.first()
        assert visualization.x_axis.limit is None

        response = self.get(url_for("api.visualization", visualization=visualization))
        assert response.status_code == 200
        assert response.json["x_axis"]["limit"] is None

    @pytest.mark.parametrize("limit", [0, 51])
    def test_visualization_api_rejects_out_of_range_x_axis_limit(self, limit):
        user = self.login()
        chart = ChartFactory.build(owner=user)
        chart.owner = str(user.id)
        data = chart.to_dict()
        data["x_axis"]["limit"] = limit
        response = self.post(url_for("api.visualizations"), data)
        assert response.status_code == 400
        assert "limit" in response.json["errors"]["x_axis"]
        assert Visualization.objects.count() == 0

    def test_visualization_api_rejects_too_many_series(self):
        data = self.chart_payload()
        data["series"] = data["series"][:1] * (MAX_CHART_SERIES + 1)
        response = self.post(url_for("api.visualizations"), data)
        assert response.status_code == 400
        assert "List is too long" in response.json["errors"]["series"]
        assert Visualization.objects.count() == 0

    def test_visualization_api_create_with_non_object_embedded_document(self):
        user = self.login()
        chart = ChartFactory.build(owner=user)
        chart.owner = str(user.id)

        serie = chart.to_dict()["series"][0]
        cases = [
            ("x_axis", [1, 2, 3], "x_axis"),
            ("series", 1, "series"),
            ("series", [[1, 2, 3]], "series"),
            ("series", [{**serie, "filters": [1]}], "filters"),
            ("series", [{**serie, "filters": {"column": "a"}}], "filters"),
            ("series", [{**serie, "filters": {"_cls": "Unknown"}}], "filters"),
            ("series", [{**serie, "filters": {"_cls": "AndFilters", "filters": 1}}], "filters"),
        ]
        for key, value, error_field in cases:
            data = chart.to_dict()
            data[key] = value
            response = self.post(url_for("api.visualizations"), data)
            assert response.status_code == 400, (key, value)
            assert error_field in response.json["errors"], (key, value)

        assert Visualization.objects.count() == 0

    def test_visualization_api_create_filter(self):
        """It should create a visualization"""
        user = self.login()
        filter = FilterFactory()
        chart = ChartFactory.build(owner=user, series__0__filters=filter)
        chart.owner = str(user.id)
        response = self.post(
            url_for("api.visualizations"),
            chart.to_dict(),
        )
        assert response.status_code == 201
        assert Visualization.objects.count() == 1

        visualization = Visualization.objects.first()
        assert visualization.title == chart.title
        assert visualization.description == chart.description
        assert visualization.owner == user
        assert visualization.series[0].filters == filter

        # GET should serialize the filter fields, not return an empty dict
        response = self.get(url_for("api.visualization", visualization=visualization))
        assert response.status_code == 200
        filters_data = response.json["series"][0]["filters"]
        assert filters_data["column"] == filter.column
        assert filters_data["condition"] == filter.condition
        assert filters_data["value"] == filter.value

    def test_visualization_api_create_and_filter(self):
        """It should create a visualization"""
        user = self.login()
        filters = AndFilters(filters=[FilterFactory(), FilterFactory()])
        chart = ChartFactory.build(owner=user, series__0__filters=filters)
        chart.owner = str(user.id)
        response = self.post(
            url_for("api.visualizations"),
            chart.to_dict(),
        )
        assert response.status_code == 201
        assert Visualization.objects.count() == 1

        visualization = Visualization.objects.first()
        assert visualization.title == chart.title
        assert visualization.description == chart.description
        assert visualization.owner == user
        assert visualization.series[0].filters == filters

    def test_visualization_api_create_or_filter(self):
        """It should create a visualization with an OrFilters group"""
        user = self.login()
        filters = OrFilters(filters=[FilterFactory(), FilterFactory()])
        chart = ChartFactory.build(owner=user, series__0__filters=filters)
        chart.owner = str(user.id)
        response = self.post(
            url_for("api.visualizations"),
            chart.to_dict(),
        )
        assert response.status_code == 201
        assert Visualization.objects.count() == 1

        visualization = Visualization.objects.first()
        assert visualization.series[0].filters == filters

        # GET should serialize the nested filter fields, not return empty dicts
        response = self.get(url_for("api.visualization", visualization=visualization))
        assert response.status_code == 200
        filters_data = response.json["series"][0]["filters"]
        assert filters_data["_cls"] == "OrFilters"
        assert len(filters_data["filters"]) == 2
        assert filters_data["filters"][0]["column"] == filters.filters[0].column

    def test_visualization_api_create_nested_group_filters(self):
        """AndFilters can contain OrFilters groups and vice versa"""
        user = self.login()

        def check_nested(filters, outer_type, inner_type):
            chart = ChartFactory.build(owner=user, series__0__filters=filters)
            chart.owner = str(user.id)
            response = self.post(
                url_for("api.visualizations"),
                chart.to_dict(),
            )
            assert response.status_code == 201

            visualization = Visualization.objects.get(title=chart.title)
            stored = visualization.series[0].filters
            assert isinstance(stored, outer_type)
            assert isinstance(stored.filters[0], Filter)
            assert isinstance(stored.filters[1], inner_type)
            assert len(stored.filters[1].filters) == 2

            response = self.get(url_for("api.visualization", visualization=visualization))
            assert response.status_code == 200
            filters_data = response.json["series"][0]["filters"]
            assert filters_data["filters"][1]["_cls"] == inner_type.__name__

        check_nested(
            AndFilters(
                filters=[
                    FilterFactory(),
                    OrFilters(filters=[FilterFactory(), FilterFactory()]),
                ]
            ),
            AndFilters,
            OrFilters,
        )
        check_nested(
            OrFilters(
                filters=[
                    FilterFactory(),
                    AndFilters(filters=[FilterFactory(), FilterFactory()]),
                ]
            ),
            OrFilters,
            AndFilters,
        )

    @pytest.mark.parametrize(
        "filters",
        [
            {"column": "a", "condition": "exact", "value": "b"},
            {"_cls": "MarkdownBloc", "content": "not a filter"},
            # Nested list of generic filters.
            {"_cls": "AndFilters", "filters": [{"column": "a"}]},
            {"_cls": "AndFilters", "filters": [{"_cls": "MarkdownBloc"}]},
        ],
    )
    def test_visualization_api_create_rejects_filter_without_valid_cls(self, filters):
        user = self.login()
        chart = ChartFactory.build(owner=user)
        chart.owner = str(user.id)
        data = chart.to_dict()
        data["series"][0]["filters"] = filters
        response = self.post(url_for("api.visualizations"), data)
        assert response.status_code == 400
        assert Visualization.objects.count() == 0

    def test_visualization_api_create_for_org(self):
        """It should create a visualization for an organization"""
        user = self.login()
        org = OrganizationFactory()
        org.members.append(Member(user=user, role="admin"))
        org.save()
        chart = ChartFactory.build(organization=org)
        chart.organization = str(org.id)
        response = self.post(
            url_for("api.visualizations"),
            chart.to_dict(),
        )
        assert response.status_code == 201

        visualization = Visualization.objects.first()
        assert visualization.organization == org

    def test_visualization_api_create_assigns_current_user_as_owner(self):
        """It should assign current user as owner when no owner or org is provided"""
        user = self.login()
        chart = ChartFactory.build()
        data = chart.to_dict()
        data.pop("owner", None)
        data.pop("organization", None)
        response = self.post(url_for("api.visualizations"), data)
        assert response.status_code == 201

        visualization = Visualization.objects.first()
        assert visualization.owner == user

    def test_visualization_api_create_requires_auth(self):
        """It should require authentication to create"""
        response = self.post(
            url_for("api.visualizations"),
            {
                "title": "My Visualization",
                "description": "A test visualization",
            },
        )
        assert response.status_code == 401

    def test_visualization_api_update(self):
        """It should update a visualization"""
        user = self.login()
        visualization = ChartFactory(owner=user)

        response = self.patch(
            url_for("api.visualization", visualization=visualization),
            {"title": "Updated Title"},
        )
        assert response.status_code == 200
        assert response.json["title"] == "Updated Title"

    def test_visualization_api_update_as_org_editor(self):
        """It should allow an org editor to update an org-owned visualization"""
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="editor")])
        visualization = ChartFactory(organization=org)

        response = self.patch(
            url_for("api.visualization", visualization=visualization),
            {"title": "Updated Title"},
        )
        assert response.status_code == 200
        assert response.json["title"] == "Updated Title"

    def test_visualization_api_update_requires_permission(self):
        """It should require permission to update"""
        self.login()
        other_user = UserFactory()
        visualization = ChartFactory(owner=other_user)

        response = self.patch(
            url_for("api.visualization", visualization=visualization),
            {"title": "Updated Title"},
        )
        assert response.status_code == 403

    def test_visualization_api_update_deleted(self):
        """It should return 410 when updating deleted visualization"""
        user = self.login()
        visualization = ChartFactory(owner=user, deleted_at=datetime.now(UTC))

        response = self.patch(
            url_for("api.visualization", visualization=visualization),
            {"title": "Updated Title"},
        )
        assert response.status_code == 410

    def test_visualization_api_delete(self):
        """It should soft delete a visualization"""
        user = self.login()
        visualization = ChartFactory(owner=user)

        response = self.delete(url_for("api.visualization", visualization=visualization))
        assert response.status_code == 204

        visualization.reload()
        assert visualization.deleted_at is not None

    def test_visualization_api_delete_emits_on_delete_only(self):
        # `deleted_at` is `auditable=False`, so the soft delete is not reported as an update.
        user = self.login()
        visualization = ChartFactory(owner=user)
        deleted = []
        updated = []

        with (
            Visualization.on_delete.connected_to(lambda sender, **kw: deleted.append(sender)),
            Visualization.on_update.connected_to(lambda sender, **kw: updated.append(sender)),
        ):
            response = self.delete(url_for("api.visualization", visualization=visualization))

        assert response.status_code == 204
        assert deleted == [visualization]
        assert updated == []

    def test_visualization_api_delete_requires_permission(self):
        """It should require permission to delete"""
        self.login()
        other_user = UserFactory()
        visualization = ChartFactory(owner=other_user)

        response = self.delete(url_for("api.visualization", visualization=visualization))
        assert response.status_code == 403

    def test_delete_a_chart_over_the_series_limit(self):
        user = self.login()
        chart = ChartFactory.build(
            owner=user,
            series=[DataSeriesFactory.build() for _ in range(MAX_CHART_SERIES + 1)],
        )
        # Raw insert: model validation refuses this chart, as it predates the limit
        inserted = get_db()["visualization"].insert_one(chart.to_mongo())

        response = self.delete(
            url_for("api.visualization", visualization=str(inserted.inserted_id))
        )

        assert response.status_code == 204
        raw = get_db()["visualization"].find_one({"_id": inserted.inserted_id})
        assert raw["deleted_at"] is not None

    def test_list_items_carry_their_class(self):
        ChartFactory()
        item = self.get(url_for("api.visualizations")).json["data"][0]
        assert item["class"] == "Chart"
        assert "x_axis" in item
        assert "series" in item

    def test_list_filter_on_class_skips_documents_of_another_class(self):
        chart = ChartFactory()
        # A registered non-chart document: MongoEngine already drops an unregistered `_cls`.
        get_db()["visualization"].insert_one(
            {"_cls": "Visualization", "title": "Autre", "description": "Autre", "slug": "autre"}
        )
        response = self.get(url_for("api.visualizations", **{"class": "Chart"}))
        assert [item["id"] for item in response.json["data"]] == [str(chart.id)]

    def test_list_filters_by_class_and_lists_every_class_without_filter(self):
        chart, indicator = ChartFactory(), IndicatorFactory()

        def by_class(name):
            response = self.get(url_for("api.visualizations", **{"class": name}))
            return [(item["id"], item["class"]) for item in response.json["data"]]

        assert by_class("Indicator") == [(str(indicator.id), "Indicator")]
        assert by_class("Chart") == [(str(chart.id), "Chart")]
        response = self.get(url_for("api.visualizations"))
        assert {item["class"] for item in response.json["data"]} == {"Chart", "Indicator"}

    @pytest.mark.parametrize("name", ["Nope", "chart", "Visualization"])
    def test_list_rejects_a_class_outside_the_enum(self, name):
        response = self.get(url_for("api.visualizations", **{"class": name}))
        assert response.status_code == 400
        assert response.json["errors"]["class"] == (
            f"Filter visualizations by class. The value '{name}' is not a valid choice for 'class'."
        )

    def test_get_carries_the_class(self):
        chart = ChartFactory()
        response = self.get(url_for("api.visualization", visualization=chart))
        assert response.json["class"] == "Chart"
        assert "series" in response.json

    def test_get_honours_the_fields_mask(self):
        chart = ChartFactory()
        response = self.get(
            url_for("api.visualization", visualization=chart), headers={"X-Fields": "title"}
        )
        assert response.json == {"title": chart.title}

    def chart_payload(self, **kwargs):
        user = self.login()
        chart = ChartFactory.build(owner=user)
        chart.owner = str(user.id)
        return {**chart.to_dict(), **kwargs}

    def test_create_without_class_makes_a_chart(self):
        response = self.post(url_for("api.visualizations"), self.chart_payload())
        assert response.status_code == 201
        assert response.json["class"] == "Chart"
        assert "series" in response.json
        raw = get_db()["visualization"].find_one({"title": response.json["title"]})
        assert raw["_cls"] == "Visualization.Chart"

    def test_create_with_chart_class(self):
        response = self.post(
            url_for("api.visualizations"), self.chart_payload(**{"class": "Chart"})
        )
        assert response.status_code == 201
        assert response.json["class"] == "Chart"

    @pytest.mark.parametrize("cls", ["Map", "Visualization", 3])
    def test_create_with_an_unknown_class_is_refused(self, cls):
        response = self.post(url_for("api.visualizations"), self.chart_payload(**{"class": cls}))
        assert response.status_code == 400
        assert response.json["errors"]["class"] == "`class` must be one of ['Chart', 'Indicator']"
        assert Visualization.objects.count() == 0

    def test_create_rejects_a_null_class(self):
        # `null` is not an absent field: only a missing `class` defaults to a chart
        response = self.post(url_for("api.visualizations"), self.chart_payload(**{"class": None}))
        assert response.status_code == 400
        assert "`class` must be one of" in response.json["errors"]["class"]
        assert Visualization.objects.count() == 0

    def test_patch_with_the_same_class(self):
        user = self.login()
        chart = ChartFactory(owner=user)
        response = self.patch(
            url_for("api.visualization", visualization=chart), {"class": "Chart", "title": "New"}
        )
        assert response.status_code == 200
        assert response.json["title"] == "New"

    def test_patch_with_another_class_is_refused(self):
        user = self.login()
        chart = ChartFactory(owner=user)
        response = self.patch(url_for("api.visualization", visualization=chart), {"class": "Map"})
        assert response.status_code == 400
        assert response.json["errors"]["class"] == "`class` cannot be changed"

    def test_visualization_api_delete_already_deleted(self):
        """It should return 410 when deleting already deleted chart"""
        user = self.login()
        visualization = ChartFactory(owner=user, deleted_at=datetime.now(UTC))

        response = self.delete(url_for("api.visualization", visualization=visualization))
        assert response.status_code == 410


class ChartAPITest(PytestOnlyAPITestCase):
    def test_chart_api_get(self):
        """It should fetch a chart"""
        chart = ChartFactory()
        response = self.get(url_for("api.visualization", visualization=chart))
        assert response.status_code == 200
        assert response.json["title"] == chart.title


def indicator_payload(**overrides) -> dict:
    """A sum with a filter, a unit and a prefix, so that every indicator field is sent."""
    indicator = IndicatorFactory.build(
        aggregate="sum",
        column="logements",
        filters=FilterFactory.build(),
        unit="€",
        unit_position="prefix",
    )
    return {**indicator.to_dict(), "class": "Indicator"} | overrides


class IndicatorAPITest(PytestOnlyAPITestCase):
    def test_indicator_api_create(self):
        user = self.login()
        response = self.post(url_for("api.visualizations"), indicator_payload())
        assert response.status_code == 201
        assert response.json["class"] == "Indicator"
        assert response.json["filters"]["_cls"] == "Filter"
        assert response.json["unit_position"] == "prefix"
        assert "x_axis" not in response.json
        assert Indicator.objects.get().owner == user

    def test_indicator_api_create_count_without_column_defaults_unit_position_to_suffix(self):
        self.login()
        payload = indicator_payload(aggregate="count")
        for key in "column", "unit_position", "filters":
            del payload[key]
        response = self.post(url_for("api.visualizations"), payload)
        assert response.status_code == 201
        assert response.json["column"] is None
        assert response.json["unit_position"] == "suffix"

    @pytest.mark.parametrize("aggregate", ["sum", "avg", "min", "max"])
    def test_indicator_api_rejects_aggregate_without_column(self, aggregate):
        self.login()
        response = self.post(
            url_for("api.visualizations"), indicator_payload(aggregate=aggregate, column=None)
        )
        assert response.status_code == 400
        assert response.json["errors"]["__all__"] == INDICATOR_COLUMN_REQUIRED
        assert Visualization.objects.count() == 0

    @pytest.mark.parametrize("column", [3, True, ["logements"], {"name": "logements"}])
    def test_indicator_api_rejects_a_non_string_column(self, column):
        self.login()
        response = self.post(url_for("api.visualizations"), indicator_payload(column=column))
        assert response.status_code == 400
        assert "column" in response.json["errors"]
        assert Visualization.objects.count() == 0

    def test_indicator_api_rejects_unknown_aggregate(self):
        self.login()
        response = self.post(url_for("api.visualizations"), indicator_payload(aggregate="median"))
        assert response.status_code == 400
        assert "aggregate" in response.json["errors"]

    def test_indicator_api_requires_resource_id(self):
        self.login()
        payload = indicator_payload()
        del payload["resource_id"]
        response = self.post(url_for("api.visualizations"), payload)
        assert response.status_code == 400
        assert "resource_id" in response.json["errors"]

    def test_indicator_api_get(self):
        indicator = IndicatorFactory()
        response = self.get(url_for("api.visualization", visualization=indicator))
        assert response.status_code == 200
        assert response.json["class"] == "Indicator"
        assert response.json["aggregate"] == "count"
        assert response.json["column"] is None

    def test_indicator_api_get_by_slug(self):
        IndicatorFactory(title="Taux")
        response = self.get(url_for("api.visualization", visualization="taux"))
        assert response.status_code == 200
        assert response.json["class"] == "Indicator"

    def test_indicator_api_update(self):
        user = self.login()
        indicator = IndicatorFactory(owner=user)
        response = self.patch(
            url_for("api.visualization", visualization=indicator),
            {"class": "Indicator", "unit": "%"},
        )
        assert response.status_code == 200
        assert response.json["unit"] == "%"

    def test_indicator_api_update_rejects_column_removal(self):
        user = self.login()
        indicator = IndicatorFactory(owner=user, aggregate="sum", column="logements")
        response = self.patch(
            url_for("api.visualization", visualization=indicator), {"column": None}
        )
        assert response.status_code == 400
        assert response.json["errors"]["__all__"] == INDICATOR_COLUMN_REQUIRED
        assert Indicator.objects.get(id=indicator.id).column == "logements"

    def test_indicator_api_cannot_become_a_chart(self):
        user = self.login()
        indicator = IndicatorFactory(owner=user)
        response = self.patch(
            url_for("api.visualization", visualization=indicator), {"class": "Chart"}
        )
        assert response.status_code == 400
        assert response.json["errors"]["class"] == "`class` cannot be changed"


class VisualizationActivityAPITest(PytestOnlyAPITestCase):
    def test_creating_then_updating_a_user_owned_indicator_records_both_activities(self):
        user = self.login()
        created = self.post(url_for("api.visualizations"), indicator_payload()).json
        self.patch(url_for("api.visualization", visualization=created["id"]), {"unit": "%"})

        creation = UserCreatedVisualization.objects.get(related_to=created["id"])
        update = UserUpdatedVisualization.objects.get(related_to=created["id"])
        assert (creation.actor, creation.organization) == (user, None)
        assert (update.actor, update.organization, update.changes) == (user, None, ["unit"])
        response = self.get(url_for("api.activity", related_to=created["id"]))
        assert response.status_code == 200
        assert sorted((item["key"], item["related_to_kind"]) for item in response.json["data"]) == [
            ("visualization:created", "Indicator"),
            ("visualization:updated", "Indicator"),
        ]

    def test_updating_an_org_chart_without_creation_activity_records_the_organization(self):
        user = UserFactory()
        org = OrganizationFactory(members=[Member(user=user, role="editor")])
        chart = ChartFactory(organization=org)  # nobody logged in: no actor, no activity
        self.login(user)

        response = self.patch(url_for("api.visualization", visualization=chart), {"title": "New"})

        assert response.status_code == 200
        assert not UserCreatedVisualization.objects(related_to=chart.id)
        update = UserUpdatedVisualization.objects.get(related_to=chart.id)
        assert (update.actor, update.organization, update.changes) == (user, org, ["title"])


class VisualizationImageAPITest(PytestOnlyAPITestCase):
    def test_upload_image_success(self):
        """It should upload an image to a visualization"""
        user = self.login()
        visualization = ChartFactory(owner=user)
        file = create_test_image()

        response = self.post(
            url_for("api.visualization_image", visualization=visualization),
            {"file": (file, "test.png")},
            json=False,
        )
        assert response.status_code == 200
        assert response.json["image"] is not None

    def test_upload_image_replaces_previous_files(self):
        """Re-uploading an image should delete the files it replaces"""
        user = self.login()
        visualization = ChartFactory(owner=user)

        def upload():
            return self.post(
                url_for("api.visualization_image", visualization=visualization),
                {"file": (create_test_image(), "test.png")},
                json=False,
            )

        assert upload().status_code == 200
        visualization.reload()
        previous = {visualization.image.filename, visualization.image.original}

        assert upload().status_code == 200
        visualization.reload()
        current = {visualization.image.filename, visualization.image.original}

        assert not previous & current, "the re-upload should store new files"
        assert not any(filename in storages.images for filename in previous), (
            "the replaced files should be removed from storage"
        )
        assert all(filename in storages.images for filename in current)

    def test_upload_image_permission_denied(self):
        """It should deny upload for non-owner"""
        self.login()
        other_user = UserFactory()
        visualization = ChartFactory(owner=other_user)
        file = create_test_image()

        response = self.post(
            url_for("api.visualization_image", visualization=visualization),
            {"file": (file, "test.png")},
            json=False,
        )
        assert response.status_code == 403

    def test_upload_image_invalid_format(self):
        """It should reject non-image files"""
        user = self.login()
        visualization = ChartFactory(owner=user)

        response = self.post(
            url_for("api.visualization_image", visualization=visualization),
            {"file": (BytesIO(b"not an image"), "test.txt")},
            json=False,
        )
        assert response.status_code == 400


VISUALIZATION_READ_REF = "#/definitions/Visualization%20%28read%29"


class VisualizationSwaggerTest(PytestOnlyAPITestCase):
    def specs(self):
        return self.get(url_for("api.specs")).json

    def test_detail_documents_the_base_model_and_names_each_class_model(self):
        specs = self.specs()
        detail = specs["paths"]["/visualizations/{visualization}/"]
        create = specs["paths"]["/visualizations/"]["post"]
        responses = [
            detail["get"]["responses"]["200"],
            detail["patch"]["responses"]["200"],
            create["responses"]["201"],
        ]
        for response in responses:
            assert response["schema"]["$ref"] == VISUALIZATION_READ_REF
            assert "`Chart (read)` for `Chart`" in response["description"]
            assert "`Indicator (read)` for `Indicator`" in response["description"]
        assert specs["definitions"]["Visualization (read)"]["discriminator"] == "class"

    def test_detail_documents_the_fields_mask(self):
        detail = self.specs()["paths"]["/visualizations/{visualization}/"]
        for method in "get", "patch":
            names = {param["name"] for param in detail[method]["parameters"]}
            assert "X-Fields" in names, method
        create = self.specs()["paths"]["/visualizations/"]["post"]
        assert "X-Fields" in {param["name"] for param in create["parameters"]}

    def test_series_document_their_limit(self):
        definitions = self.specs()["definitions"]
        for model in "Chart (read)", "Chart (write)":
            properties = (
                definitions[model].get("properties")
                or definitions[model]["allOf"][-1]["properties"]
            )
            assert properties["series"]["maxItems"] == MAX_CHART_SERIES

    def test_list_documents_the_class_filter_with_the_class_enum(self):
        operation = self.specs()["paths"]["/visualizations/"]["get"]
        params = {param["name"]: param for param in operation["parameters"]}
        assert "type" not in params
        assert params["class"]["enum"] == ["Chart", "Indicator"]
        assert params["class"]["description"] == "Filter visualizations by class."

    def test_creation_class_lists_the_decorated_subclasses(self):
        definitions = self.specs()["definitions"]
        properties = definitions["VisualizationCreate"]["allOf"][-1]["properties"]
        assert properties["class"]["enum"] == ["Chart", "Indicator"]
        assert properties["class"]["default"] == "Chart"

    def test_swagger_documents_every_visualization_model(self):
        specs = self.specs()
        assert {"Indicator (read)", "Indicator (write)", "Chart (write)"} <= set(
            specs["definitions"]
        )
        create = specs["paths"]["/visualizations/"]["post"]
        update = specs["paths"]["/visualizations/{visualization}/"]["patch"]

        def payload(operation):
            body = next(param for param in operation["parameters"] if param["in"] == "body")
            return body["schema"]["$ref"]

        assert payload(create) == "#/definitions/VisualizationCreate"
        assert payload(update) == "#/definitions/Chart%20%28write%29"
        for operation in create, update:
            assert "`Indicator (write)`" in operation["description"]
            assert "`Chart (write)`" in operation["description"]
