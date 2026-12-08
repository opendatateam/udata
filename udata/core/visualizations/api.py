from datetime import UTC, datetime

import mongoengine
from flask import request
from flask_login import current_user
from flask_restx.inputs import int_range

from udata.api import API, api, fields
from udata.api_fields import patch
from udata.core.storages import images
from udata.core.storages.api import (
    image_parser,
    parse_uploaded_image,
    uploaded_image_fields,
)

from .models import VISUALIZATION_TYPES, Visualization

ns = api.namespace("visualizations", "Visualizations related operations")

common_doc = {"params": {"visualization": "The visualization ID or slug"}}

# Swagger only: `content` marshals its `class` itself, and `patch()` must not take it for a field.
for name, cls in VISUALIZATION_TYPES.items():
    for model in (cls.__read_fields__, cls.__write_fields__):
        api.clone(model.name, model, {"class": fields.String(required=True, enum=[name])})

# Swagger registers each model, the body is the last; validating would check the body against all
expected_models = [
    *(
        model
        for cls in VISUALIZATION_TYPES.values()
        for model in (cls.__read_fields__, cls.__write_fields__)
    ),
    Visualization.__write_fields__,
]


@ns.route("/", endpoint="visualizations")
class VisualizationsAPI(API):
    """Visualizations collection endpoint"""

    @api.doc("list_visualizations")
    @api.expect(Visualization.__index_parser__)
    @api.marshal_with(Visualization.__page_fields__)
    def get(self):
        """List or search all visualizations"""
        query = Visualization.objects.visible_by_current_user(
            mongoengine.Q(private__ne=True, deleted_at=None)
        )

        return Visualization.apply_pagination(Visualization.apply_sort_filters(query))

    @api.secure
    @api.doc("create_visualization", responses={400: "Validation error"})
    @api.expect(*expected_models, validate=False)
    @api.marshal_with(Visualization.__read_fields__, code=201)
    def post(self):
        """Create a new visualization, of the type named by `content.class`"""
        visualization = patch(Visualization(), request)
        if not visualization.owner and not visualization.organization:
            visualization.owner = current_user._get_current_object()
        visualization.save()
        return visualization, 201


suggest_parser = api.parser()
suggest_parser.add_argument(
    "q", help="The string to autocomplete/suggest", location="args", required=True
)
suggest_parser.add_argument(
    "size",
    type=int_range(1, 20),
    help="The amount of suggestion to fetch",
    location="args",
    default=10,
)


# What the card of the selector shows, and what the bloc built from it draws
VISUALIZATION_SUGGESTION_MASK = (
    "{id,title,description,content,image,owner,organization,last_modified,metrics,"
    "private,deleted_at}"
)
visualization_suggestion_fields = api.model(
    "Visualization (suggestion)",
    dict(Visualization.__read_fields__),
    mask=VISUALIZATION_SUGGESTION_MASK,
)


@ns.route("/suggest/", endpoint="suggest_visualizations")
class VisualizationsSuggestAPI(API):
    @api.doc("suggest_visualizations")
    @api.expect(suggest_parser)
    @api.marshal_list_with(visualization_suggestion_fields)
    def get(self):
        """Public visualizations whose title holds the query, to show them in a page"""
        args = suggest_parser.parse_args()
        return list(
            Visualization.objects.visible().filter(title__icontains=args["q"]).limit(args["size"])
        )


@ns.route("/<visualization:visualization>/", endpoint="visualization", doc=common_doc)
class VisualizationAPI(API):
    @api.doc("get_visualization")
    @api.marshal_with(Visualization.__read_fields__)
    def get(self, visualization):
        """Get a visualization given its identifier"""
        if not visualization.permissions["read"].can():
            if not visualization.private and visualization.deleted_at:
                api.abort(410, "Visualization has been deleted")
            api.abort(404)
        return visualization

    @api.secure
    @api.doc("update_visualization", responses={400: "Validation error"})
    @api.expect(*expected_models, validate=False)
    @api.marshal_with(Visualization.__read_fields__)
    def patch(self, visualization):
        """Update a visualization given its identifier"""
        if visualization.deleted_at:
            api.abort(410, "Visualization has been deleted")

        visualization.permissions["edit"].test()

        patch(visualization, request)
        visualization.save()
        return visualization

    @api.secure
    @api.doc("delete_visualization")
    @api.response(204, "Visualization deleted")
    def delete(self, visualization):
        """Delete a visualization given its identifier"""
        if visualization.deleted_at:
            api.abort(410, "Visualization has been deleted")

        visualization.permissions["delete"].test()

        visualization.deleted_at = datetime.now(UTC)
        visualization.save()
        return "", 204


@ns.route("/<visualization:visualization>/image/", endpoint="visualization_image")
@api.doc(**common_doc)
class VisualizationImageAPI(API):
    @api.secure
    @api.doc("visualization_image")
    @api.expect(image_parser)  # Swagger 2.0 does not support formData at path level
    @api.marshal_with(uploaded_image_fields)
    def post(self, visualization):
        """Upload a new visualization image"""
        if visualization.deleted_at:
            api.abort(410, "Visualization has been deleted")

        visualization.permissions["edit"].test()
        # Capture the stored files to delete the superseded ones
        previous = (
            {visualization.image.filename, visualization.image.original}
            if visualization.image
            else set()
        )
        parse_uploaded_image(visualization.image)
        visualization.save()
        current = {visualization.image.filename, visualization.image.original}
        for filename in previous - current:
            if filename in images:
                images.delete(filename)

        return visualization
