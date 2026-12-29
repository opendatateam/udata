from datetime import UTC, datetime
from io import BytesIO
from uuid import uuid4

import pytest
from flask import url_for

from udata.core import storages
from udata.core.organization.factories import OrganizationFactory
from udata.core.organization.models import Member
from udata.core.user.factories import AdminFactory, UserFactory
from udata.core.visualizations.constants import MAX_CHART_SERIES
from udata.core.visualizations.factories import (
    DataSeriesFactory,
    FilterFactory,
    IndicatorFactory,
    VisualizationFactory,
)
from udata.core.visualizations.models import (
    CIRCULAR_AGGREGATE,
    CIRCULAR_SINGLE_SERIES,
    INDICATOR_COLUMN_REQUIRED,
    VISUALIZATION_TYPES,
    AndFilters,
    Chart,
    DataSeries,
    Filter,
    Indicator,
    OrFilters,
    Visualization,
)
from udata.tests.helpers import create_test_image

from . import PytestOnlyAPITestCase

INDICATOR_CONTENT = {"class": "Indicator", "resource_id": str(uuid4()), "aggregate": "count"}


def payload(visualization):
    data = visualization.to_dict()
    data["content"]["class"] = data["content"].pop("_cls")
    return data


class VisualizationAPITest(PytestOnlyAPITestCase):
    def test_visualization_api_list(self):
        """It should list visualizations"""
        VisualizationFactory()
        response = self.get(url_for("api.visualizations"))
        assert response.status_code == 200
        assert len(response.json["data"]) == 1

    def test_visualization_api_suggest(self):
        """It should suggest visualizations as their title is typed"""
        matching = VisualizationFactory(title="Affaires traitées par les parquets")
        VisualizationFactory(title="Population carcérale")
        response = self.get(url_for("api.suggest_visualizations", q="PARQ"))
        assert response.status_code == 200
        assert [visualization["id"] for visualization in response.json] == [str(matching.id)]
        assert response.json[0]["content"]["class"] == "Chart"
        # What the card of the selector and the bloc read, not the rest of the visualization
        assert "owner" in response.json[0]
        for unread in ("extras", "permissions", "created_at", "slug"):
            assert unread not in response.json[0]

    def test_visualization_api_suggest_only_public(self):
        """A suggestion goes in a public page: never a private or deleted one, even to an admin"""
        public = VisualizationFactory(title="Budget public")
        VisualizationFactory(title="Budget privé", private=True)
        VisualizationFactory(title="Budget supprimé", deleted_at=datetime.now(UTC))
        self.login(AdminFactory())
        response = self.get(url_for("api.suggest_visualizations", q="budget"))
        assert response.status_code == 200
        assert [visualization["id"] for visualization in response.json] == [str(public.id)]

    def test_visualization_api_suggest_size(self):
        """The suggestions are a few: `size` is bounded, 0 would lift Mongo's limit"""
        VisualizationFactory.create_batch(3, title="Budget")
        response = self.get(url_for("api.suggest_visualizations", q="budget", size=2))
        assert response.status_code == 200
        assert len(response.json) == 2
        for size in (0, 21):
            response = self.get(url_for("api.suggest_visualizations", q="budget", size=size))
            assert response.status_code == 400

    def test_visualization_api_list_excludes_private(self):
        """It should not list private visualizations"""
        VisualizationFactory()
        VisualizationFactory(private=True)
        response = self.get(url_for("api.visualizations"))
        assert response.status_code == 200
        assert len(response.json["data"]) == 1

    def test_visualization_api_list_excludes_deleted(self):
        """It should not list deleted visualizations"""
        VisualizationFactory()
        VisualizationFactory(deleted_at=datetime.now(UTC))
        response = self.get(url_for("api.visualizations"))
        assert response.status_code == 200
        assert len(response.json["data"]) == 1

    def test_visualization_api_list_includes_own_private(self):
        """It should list private visualizations owned by the authenticated user"""
        user = self.login()
        VisualizationFactory()
        VisualizationFactory(owner=user, private=True)
        response = self.get(url_for("api.visualizations"))
        assert response.status_code == 200
        assert len(response.json["data"]) == 2

    def test_visualization_api_get(self):
        """It should fetch a visualization from the API"""
        visualization = VisualizationFactory()
        response = self.get(url_for("api.visualization", visualization=visualization))
        assert response.status_code == 200
        assert response.json["title"] == visualization.title

    def test_visualization_api_get_by_slug(self):
        """It should fetch a visualization by slug"""
        visualization = VisualizationFactory(title="My Test Visualization")
        response = self.get(url_for("api.visualization", visualization=visualization.slug))
        assert response.status_code == 200
        assert response.json["id"] == str(visualization.id)

    def test_visualization_api_get_deleted(self):
        """It should return 410 for deleted visualization"""
        visualization = VisualizationFactory(deleted_at=datetime.now(UTC))
        response = self.get(url_for("api.visualization", visualization=visualization))
        assert response.status_code == 410

    def test_visualization_api_get_deleted_but_authorized(self):
        """It should fetch deleted visualization if user is owner"""
        user = self.login()
        visualization = VisualizationFactory(deleted_at=datetime.now(UTC), owner=user)
        response = self.get(url_for("api.visualization", visualization=visualization))
        assert response.status_code == 200

    def test_visualization_api_get_private(self):
        """It should return 404 for private visualization"""
        visualization = VisualizationFactory(private=True)
        response = self.get(url_for("api.visualization", visualization=visualization))
        assert response.status_code == 404

    def test_visualization_api_get_private_but_authorized(self):
        """It should fetch private visualization if user is owner"""
        user = self.login()
        visualization = VisualizationFactory(owner=user, private=True)
        response = self.get(url_for("api.visualization", visualization=visualization))
        assert response.status_code == 200

    def test_visualization_api_create(self):
        """It should create a visualization"""
        user = self.login()
        chart = VisualizationFactory.build(owner=user)
        chart.owner = str(user.id)
        response = self.post(
            url_for("api.visualizations"),
            payload(chart),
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
        chart = VisualizationFactory.build(owner=user)
        chart.owner = str(user.id)
        data = payload(chart)
        data["content"]["x_axis"]["limit"] = limit
        response = self.post(url_for("api.visualizations"), data)
        assert response.status_code == 201

        visualization = Visualization.objects.first()
        assert visualization.content.x_axis.limit == limit

        response = self.get(url_for("api.visualization", visualization=visualization))
        assert response.status_code == 200
        assert response.json["content"]["x_axis"]["limit"] == limit

    def test_visualization_api_create_without_x_axis_limit(self):
        """It should create a visualization without an X axis value limit"""
        user = self.login()
        chart = VisualizationFactory.build(owner=user)
        chart.owner = str(user.id)
        response = self.post(url_for("api.visualizations"), payload(chart))
        assert response.status_code == 201

        visualization = Visualization.objects.first()
        assert visualization.content.x_axis.limit is None

        response = self.get(url_for("api.visualization", visualization=visualization))
        assert response.status_code == 200
        assert response.json["content"]["x_axis"]["limit"] is None

    @pytest.mark.parametrize("limit", [0, 51])
    def test_visualization_api_rejects_out_of_range_x_axis_limit(self, limit):
        user = self.login()
        chart = VisualizationFactory.build(owner=user)
        chart.owner = str(user.id)
        data = payload(chart)
        data["content"]["x_axis"]["limit"] = limit
        response = self.post(url_for("api.visualizations"), data)
        assert response.status_code == 400
        assert "limit" in response.json["errors"]["content"]["x_axis"]
        assert Visualization.objects.count() == 0

    def test_visualization_api_create_with_non_object_embedded_document(self):
        user = self.login()
        chart = VisualizationFactory.build(owner=user)
        chart.owner = str(user.id)

        serie = payload(chart)["content"]["series"][0]
        cases = [
            ("x_axis", [1, 2, 3], "x_axis"),
            ("series", 1, "series"),
            ("series", [[1, 2, 3]], "series"),
            ("series", [{**serie, "filters": [1]}], "filters"),
            ("series", [{**serie, "filters": {"column": "a"}}], "filters"),
            ("series", [{**serie, "filters": {"_cls": "Unknown"}}], "filters"),
            ("series", [{**serie, "filters": {"_cls": "AndFilters", "filters": 1}}], "filters"),
            ("series", [{**serie, "filters": {}}], "filters"),
        ]
        for key, value, error_field in cases:
            data = payload(chart)
            data["content"][key] = value
            response = self.post(url_for("api.visualizations"), data)
            assert response.status_code == 400, (key, value)
            assert error_field in response.json["errors"], (key, value)

        assert Visualization.objects.count() == 0

    def test_visualization_api_create_filter(self):
        """It should create a visualization"""
        user = self.login()
        filter = FilterFactory()
        chart = VisualizationFactory.build(owner=user, content__series__0__filters=filter)
        chart.owner = str(user.id)
        response = self.post(
            url_for("api.visualizations"),
            payload(chart),
        )
        assert response.status_code == 201
        assert Visualization.objects.count() == 1

        visualization = Visualization.objects.first()
        assert visualization.title == chart.title
        assert visualization.description == chart.description
        assert visualization.owner == user
        assert visualization.content.series[0].filters == filter

        # GET should serialize the filter fields, not return an empty dict
        response = self.get(url_for("api.visualization", visualization=visualization))
        assert response.status_code == 200
        filters_data = response.json["content"]["series"][0]["filters"]
        assert filters_data["column"] == filter.column
        assert filters_data["condition"] == filter.condition
        assert filters_data["value"] == filter.value

    def test_visualization_api_create_and_filter(self):
        """It should create a visualization"""
        user = self.login()
        filters = AndFilters(filters=[FilterFactory(), FilterFactory()])
        chart = VisualizationFactory.build(owner=user, content__series__0__filters=filters)
        chart.owner = str(user.id)
        response = self.post(
            url_for("api.visualizations"),
            payload(chart),
        )
        assert response.status_code == 201
        assert Visualization.objects.count() == 1

        visualization = Visualization.objects.first()
        assert visualization.title == chart.title
        assert visualization.description == chart.description
        assert visualization.owner == user
        assert visualization.content.series[0].filters == filters

    def test_visualization_api_create_or_filter(self):
        """It should create a visualization with an OrFilters group"""
        user = self.login()
        filters = OrFilters(filters=[FilterFactory(), FilterFactory()])
        chart = VisualizationFactory.build(owner=user, content__series__0__filters=filters)
        chart.owner = str(user.id)
        response = self.post(
            url_for("api.visualizations"),
            payload(chart),
        )
        assert response.status_code == 201
        assert Visualization.objects.count() == 1

        visualization = Visualization.objects.first()
        assert visualization.content.series[0].filters == filters

        # GET should serialize the nested filter fields, not return empty dicts
        response = self.get(url_for("api.visualization", visualization=visualization))
        assert response.status_code == 200
        filters_data = response.json["content"]["series"][0]["filters"]
        assert filters_data["_cls"] == "OrFilters"
        assert len(filters_data["filters"]) == 2
        assert filters_data["filters"][0]["column"] == filters.filters[0].column

    def test_visualization_api_create_nested_group_filters(self):
        """AndFilters can contain OrFilters groups and vice versa"""
        user = self.login()

        def check_nested(filters, outer_type, inner_type):
            chart = VisualizationFactory.build(owner=user, content__series__0__filters=filters)
            chart.owner = str(user.id)
            response = self.post(
                url_for("api.visualizations"),
                payload(chart),
            )
            assert response.status_code == 201

            visualization = Visualization.objects.get(title=chart.title)
            stored = visualization.content.series[0].filters
            assert isinstance(stored, outer_type)
            assert isinstance(stored.filters[0], Filter)
            assert isinstance(stored.filters[1], inner_type)
            assert len(stored.filters[1].filters) == 2

            response = self.get(url_for("api.visualization", visualization=visualization))
            assert response.status_code == 200
            filters_data = response.json["content"]["series"][0]["filters"]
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
        chart = VisualizationFactory.build(owner=user)
        chart.owner = str(user.id)
        data = payload(chart)
        data["content"]["series"][0]["filters"] = filters
        response = self.post(url_for("api.visualizations"), data)
        assert response.status_code == 400
        assert Visualization.objects.count() == 0

    def test_visualization_api_create_for_org(self):
        """It should create a visualization for an organization"""
        user = self.login()
        org = OrganizationFactory()
        org.members.append(Member(user=user, role="admin"))
        org.save()
        chart = VisualizationFactory.build(organization=org)
        chart.organization = str(org.id)
        response = self.post(
            url_for("api.visualizations"),
            payload(chart),
        )
        assert response.status_code == 201

        visualization = Visualization.objects.first()
        assert visualization.organization == org

    def test_visualization_api_create_assigns_current_user_as_owner(self):
        """It should assign current user as owner when no owner or org is provided"""
        user = self.login()
        chart = VisualizationFactory.build()
        data = payload(chart)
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
        visualization = VisualizationFactory(owner=user)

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
        visualization = VisualizationFactory(organization=org)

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
        visualization = VisualizationFactory(owner=other_user)

        response = self.patch(
            url_for("api.visualization", visualization=visualization),
            {"title": "Updated Title"},
        )
        assert response.status_code == 403

    def test_visualization_api_update_deleted(self):
        """It should return 410 when updating deleted visualization"""
        user = self.login()
        visualization = VisualizationFactory(owner=user, deleted_at=datetime.now(UTC))

        response = self.patch(
            url_for("api.visualization", visualization=visualization),
            {"title": "Updated Title"},
        )
        assert response.status_code == 410

    def test_visualization_api_delete(self):
        """It should soft delete a visualization"""
        user = self.login()
        visualization = VisualizationFactory(owner=user)

        response = self.delete(url_for("api.visualization", visualization=visualization))
        assert response.status_code == 204

        visualization.reload()
        assert visualization.deleted_at is not None

    def test_visualization_api_delete_requires_permission(self):
        """It should require permission to delete"""
        self.login()
        other_user = UserFactory()
        visualization = VisualizationFactory(owner=other_user)

        response = self.delete(url_for("api.visualization", visualization=visualization))
        assert response.status_code == 403

    def test_visualization_api_delete_already_deleted(self):
        """It should return 410 when deleting already deleted chart"""
        user = self.login()
        visualization = VisualizationFactory(owner=user, deleted_at=datetime.now(UTC))

        response = self.delete(url_for("api.visualization", visualization=visualization))
        assert response.status_code == 410


class ChartAPITest(PytestOnlyAPITestCase):
    def test_chart_api_get(self):
        """It should fetch a chart, its type under `content.class`"""
        chart = VisualizationFactory()
        response = self.get(url_for("api.visualization", visualization=chart))
        assert response.status_code == 200
        assert response.json["title"] == chart.title
        assert response.json["content"]["class"] == "Chart"

    @pytest.mark.parametrize("typeless", [{}, {"type": None}], ids=["missing", "null"])
    def test_the_api_refuses_a_series_without_type(self, typeless):
        user = self.login()
        chart = VisualizationFactory.build(owner=user)
        chart.owner = str(user.id)
        data = payload(chart)
        del data["content"]["series"][0]["type"]
        data["content"]["series"][0].update(typeless)

        response = self.post(url_for("api.visualizations"), data)

        assert response.status_code == 400
        assert "type" in str(response.json["errors"]["content"]["series"])
        assert Visualization.objects.count() == 0

    def test_the_api_creates_and_reads_back_a_pie_chart(self):
        user = self.login()
        chart = VisualizationFactory.build(
            owner=user, content__series__0__type="pie", content__x_axis__type="discrete"
        )
        chart.owner = str(user.id)

        response = self.post(url_for("api.visualizations"), payload(chart))

        assert response.status_code == 201, response.json
        assert response.json["content"]["series"][0]["type"] == "pie"
        response = self.get(url_for("api.visualization", visualization=Visualization.objects.get()))
        assert response.json["content"]["series"][0]["type"] == "pie"

    def test_the_api_makes_the_x_axis_of_a_pie_discrete(self):
        user = self.login()
        chart = VisualizationFactory.build(
            owner=user, content__series__0__type="pie", content__x_axis__type="continuous"
        )
        chart.owner = str(user.id)

        response = self.post(url_for("api.visualizations"), payload(chart))

        assert response.status_code == 201, response.json
        assert response.json["content"]["x_axis"]["type"] == "discrete"
        assert Visualization.objects.get().content.x_axis.type == "discrete"

    def test_the_api_reports_the_missing_x_axis_of_a_pie(self):
        user = self.login()
        chart = VisualizationFactory.build(owner=user, content__series__0__type="pie")
        chart.owner = str(user.id)
        data = payload(chart)
        del data["content"]["x_axis"]

        response = self.post(url_for("api.visualizations"), data)

        assert response.status_code == 400
        assert response.json["errors"] == {"content": {"x_axis": "Field is required"}}
        assert Visualization.objects.count() == 0

    @pytest.mark.parametrize("series", [0, False])
    def test_the_api_reports_series_that_are_not_a_list(self, series):
        user = self.login()
        chart = VisualizationFactory.build(owner=user)
        chart.owner = str(user.id)
        data = payload(chart)
        data["content"]["series"] = series

        response = self.post(url_for("api.visualizations"), data)

        assert response.status_code == 400, response.json
        assert response.json["errors"]["content"] == {
            "series": "Only lists and tuples may be used in a list field"
        }
        assert Visualization.objects.count() == 0

    def test_the_api_refuses_a_pie_mixed_with_a_line(self):
        user = self.login()
        chart = VisualizationFactory.build(
            owner=user,
            content__series=[DataSeriesFactory.build(type="pie"), DataSeriesFactory.build()],
            content__x_axis__type="discrete",
        )
        chart.owner = str(user.id)

        response = self.post(url_for("api.visualizations"), payload(chart))

        assert response.status_code == 400
        assert CIRCULAR_SINGLE_SERIES in str(response.json)
        assert Visualization.objects.count() == 0

    def test_the_api_refuses_a_pie_of_averages(self):
        user = self.login()
        chart = VisualizationFactory.build(
            owner=user,
            content__series__0__type="pie",
            content__series__0__aggregate_y="avg",
            content__x_axis__type="discrete",
        )
        chart.owner = str(user.id)

        response = self.post(url_for("api.visualizations"), payload(chart))

        assert response.status_code == 400
        assert CIRCULAR_AGGREGATE in str(response.json)
        assert Visualization.objects.count() == 0

    def test_the_api_refuses_a_patch_that_gives_a_donut_a_second_series(self):
        visualization = VisualizationFactory(
            owner=self.login(), content__series__0__type="donut", content__x_axis__type="discrete"
        )
        content = payload(visualization)["content"]
        content["series"] *= 2

        response = self.patch(
            url_for("api.visualization", visualization=visualization), {"content": content}
        )

        assert response.status_code == 400
        assert CIRCULAR_SINGLE_SERIES in str(response.json)
        assert len(visualization.reload().content.series) == 1

    def test_the_api_turns_a_line_chart_into_an_area_chart(self):
        visualization = VisualizationFactory(
            owner=self.login(), content__series=[DataSeriesFactory(), DataSeriesFactory()]
        )
        content = payload(visualization)["content"]
        for series in content["series"]:
            series["type"] = "area"

        response = self.patch(
            url_for("api.visualization", visualization=visualization), {"content": content}
        )

        assert response.status_code == 200, response.json
        assert [s.type for s in visualization.reload().content.series] == ["area", "area"]


class VisualizationTypeAPITest(PytestOnlyAPITestCase):
    def test_list_filter_on_type(self):
        chart = VisualizationFactory()
        indicator = VisualizationFactory(content=IndicatorFactory())

        for type_, expected in (("Chart", chart), ("Indicator", indicator)):
            response = self.get(url_for("api.visualizations", type=type_))
            assert response.status_code == 200
            assert [v["id"] for v in response.json["data"]] == [str(expected.id)]
            assert response.json["data"][0]["content"]["class"] == type_

    def test_list_rejects_an_unknown_type(self):
        response = self.get(url_for("api.visualizations", type="Map"))
        assert response.status_code == 400

    @pytest.mark.parametrize("content_class", [None, "Unknown", "Filter", "VisualizationContent"])
    def test_create_rejects_a_content_without_a_valid_class(self, content_class):
        self.login()
        data = payload(VisualizationFactory.build())
        data["content"]["class"] = content_class
        response = self.post(url_for("api.visualizations"), data)
        assert response.status_code == 400
        assert Visualization.objects.count() == 0

    def test_patch_rejects_an_empty_content(self):
        user = self.login()
        visualization = VisualizationFactory(owner=user)

        response = self.patch(
            url_for("api.visualization", visualization=visualization), {"content": {}}
        )

        assert response.status_code == 400
        assert isinstance(visualization.reload().content, Chart)


class VisualizationImageOnTypeChangeAPITest(PytestOnlyAPITestCase):
    def visualization_with_an_image(self, **kwargs):
        visualization = VisualizationFactory(owner=self.login(), **kwargs)
        visualization.image.save(create_test_image(), filename="visualization.png")
        visualization.save()
        return visualization

    def patch_visualization(self, visualization, data):
        return self.patch(url_for("api.visualization", visualization=visualization), data)

    def test_changing_the_type_deletes_the_image_and_keeps_id_and_slug(self):
        """The content is replaced whole; the image of the previous type goes."""
        visualization = self.visualization_with_an_image(title="Logements")
        filenames = [visualization.image.filename, visualization.image.original]
        assert all(filename in storages.images for filename in filenames)

        response = self.patch_visualization(visualization, {"content": INDICATOR_CONTENT})

        assert response.status_code == 200, response.json
        assert response.json["content"]["class"] == "Indicator"
        assert response.json["image"] is None
        assert (response.json["id"], response.json["slug"]) == (str(visualization.id), "logements")
        assert isinstance(visualization.reload().content, Indicator)
        assert not visualization.image
        assert not any(filename in storages.images for filename in filenames)

    def test_a_missing_image_file_does_not_fail_the_type_change(self):
        visualization = self.visualization_with_an_image()
        storages.images.delete(visualization.image.filename)

        response = self.patch_visualization(visualization, {"content": INDICATOR_CONTENT})

        assert response.status_code == 200, response.json
        assert not visualization.reload().image

    def test_an_invalid_type_change_keeps_the_image(self):
        visualization = self.visualization_with_an_image()
        filename = visualization.image.filename

        response = self.patch_visualization(
            visualization, {"content": {**INDICATOR_CONTENT, "aggregate": "sum"}}
        )

        assert response.status_code == 400
        assert storages.images.exists(filename)
        assert visualization.reload().image.filename == filename

    def test_an_image_uploaded_after_a_type_change_survives_another_patch(self):
        visualization = VisualizationFactory(owner=self.login())
        assert (
            self.patch_visualization(visualization, {"content": INDICATOR_CONTENT}).status_code
            == 200
        )
        response = self.post(
            url_for("api.visualization_image", visualization=visualization),
            {"file": (create_test_image(), "visualization.png")},
            json=False,
        )
        assert response.status_code == 200
        filename = visualization.reload().image.filename

        assert (
            self.patch_visualization(visualization, {"title": "Another title"}).status_code == 200
        )

        assert storages.images.exists(filename)
        assert visualization.reload().image.filename == filename

    def test_replacing_the_content_by_one_of_the_same_type_keeps_the_image(self):
        visualization = self.visualization_with_an_image()
        filename = visualization.image.filename

        response = self.patch_visualization(
            visualization, {"content": payload(VisualizationFactory.build())["content"]}
        )

        assert response.status_code == 200, response.json
        assert storages.images.exists(filename)
        assert visualization.reload().image.filename == filename

    def test_changing_another_field_keeps_the_image(self):
        visualization = self.visualization_with_an_image()
        filename = visualization.image.filename

        response = self.patch_visualization(visualization, {"title": "Another title"})

        assert response.status_code == 200, response.json
        assert storages.images.exists(filename)
        assert visualization.reload().image.filename == filename


class IndicatorAPITest(PytestOnlyAPITestCase):
    def indicator_payload(self, **content):
        return {
            "title": "Indicator",
            "description": "One value",
            "content": {"class": "Indicator", "resource_id": str(uuid4()), **content},
        }

    def test_create_a_count(self):
        self.login()
        response = self.post(
            url_for("api.visualizations"), self.indicator_payload(aggregate="count")
        )
        assert response.status_code == 201, response.json
        assert response.json["content"]["class"] == "Indicator"
        assert response.json["content"]["column"] is None

    def test_create_a_sum_with_filters_and_unit(self):
        self.login()
        data = self.indicator_payload(
            aggregate="sum",
            column="amount",
            unit="€",
            unit_position="prefix",
            filters={"_cls": "Filter", "column": "dep", "condition": "exact", "value": "75"},
        )
        response = self.post(url_for("api.visualizations"), data)
        assert response.status_code == 201, response.json
        content = Visualization.objects.get().content
        assert (content.aggregate, content.column, content.unit) == ("sum", "amount", "€")
        assert content.filters.column == "dep"

    @pytest.mark.parametrize("column", [None, "", "  "])
    def test_a_column_aggregate_needs_a_column(self, column):
        self.login()
        response = self.post(
            url_for("api.visualizations"), self.indicator_payload(aggregate="avg", column=column)
        )
        assert response.status_code == 400
        assert INDICATOR_COLUMN_REQUIRED in str(response.json)
        assert Visualization.objects.count() == 0

    @pytest.mark.parametrize("column", [" ", "amount"])
    def test_a_count_is_stored_without_its_column(self, column):
        self.login()
        response = self.post(
            url_for("api.visualizations"), self.indicator_payload(aggregate="count", column=column)
        )
        assert response.status_code == 201
        assert response.json["content"]["column"] is None
        assert Visualization.objects.get().content.column is None

    def test_a_sum_changed_to_a_count_drops_its_column(self):
        visualization = VisualizationFactory(
            owner=self.login(), content=IndicatorFactory(aggregate="sum", column="amount")
        )
        content = self.indicator_payload(aggregate="count", column="amount")["content"]
        response = self.patch(
            url_for("api.visualization", visualization=visualization), {"content": content}
        )
        assert response.status_code == 200, response.json
        assert visualization.reload().content.column is None

    def test_a_non_string_column_is_a_400(self):
        self.login()
        response = self.post(
            url_for("api.visualizations"), self.indicator_payload(aggregate="sum", column=3)
        )
        assert response.status_code == 400


class VisualizationImageAPITest(PytestOnlyAPITestCase):
    def test_upload_image_success(self):
        """It should upload an image to a visualization"""
        user = self.login()
        visualization = VisualizationFactory(owner=user)
        file = create_test_image()

        response = self.post(
            url_for("api.visualization_image", visualization=visualization),
            {"file": (file, "test.png")},
            json=False,
        )
        assert response.status_code == 200
        visualization.reload()
        assert response.json["image"] == storages.images.url(
            visualization.image.filename, external=True
        )

    def test_upload_image_replaces_previous_files(self):
        """Re-uploading an image should delete the files it replaces"""
        user = self.login()
        visualization = VisualizationFactory(owner=user)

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
        visualization = VisualizationFactory(owner=other_user)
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
        visualization = VisualizationFactory(owner=user)

        response = self.post(
            url_for("api.visualization_image", visualization=visualization),
            {"file": (BytesIO(b"not an image"), "test.txt")},
            json=False,
        )
        assert response.status_code == 400


class VisualizationSwaggerTest(PytestOnlyAPITestCase):
    def specs(self):
        return self.get(url_for("api.specs")).json

    def test_content_models_are_registered_and_named_by_the_content_description(self):
        definitions = self.specs()["definitions"]
        description = definitions["Visualization (read)"]["properties"]["content"]["description"]
        for name, cls in VISUALIZATION_TYPES.items():
            for model in cls.__read_fields__, cls.__write_fields__:
                assert model.name in definitions
                assert f"`{model.name}`" in description
            assert f"`{name}`" in description

    def test_chart_series_document_their_cap(self):
        definitions = self.specs()["definitions"]
        for model in Chart.__read_fields__, Chart.__write_fields__:
            series = definitions[model.name]["properties"]["series"]
            assert series["maxItems"] == MAX_CHART_SERIES

    def test_chart_series_document_their_type_as_required(self):
        definitions = self.specs()["definitions"]
        for model in DataSeries.__read_fields__, DataSeries.__write_fields__:
            assert "type" in definitions[model.name]["required"]

    def test_type_filter_documents_its_enum(self):
        operation = self.specs()["paths"]["/visualizations/"]["get"]
        params = {param["name"]: param for param in operation["parameters"]}
        assert params["type"]["enum"] == list(VISUALIZATION_TYPES)

    def test_detail_documents_the_fields_mask(self):
        detail = self.specs()["paths"]["/visualizations/{visualization}/"]
        for method in "get", "patch":
            assert "X-Fields" in {param["name"] for param in detail[method]["parameters"]}

    def test_get_honours_the_fields_mask(self):
        visualization = VisualizationFactory()

        response = self.get(
            url_for("api.visualization", visualization=visualization),
            headers={"X-Fields": "id,title"},
        )

        assert response.status_code == 200
        assert response.json == {"id": str(visualization.id), "title": visualization.title}
