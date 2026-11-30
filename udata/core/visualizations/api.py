from collections.abc import Callable
from datetime import UTC, datetime

import mongoengine
from flask import request
from flask_login import current_user
from flask_restx.model import Model

from udata.api import API, api, fields
from udata.api_fields import (
    DEFAULT_GENERIC_KEY,
    get_polymorphic_class,
    marshal_polymorphic,
    patch,
    polymorphic_subclasses,
)
from udata.core.storages import images
from udata.core.storages.api import (
    image_parser,
    parse_uploaded_image,
    uploaded_image_fields,
)

from .constants import DEFAULT_VISUALIZATION_CLASS
from .models import Visualization

ns = api.namespace("visualizations", "Visualizations related operations")

common_doc = {"params": {"visualization": "The visualization ID or slug"}}

default_class = get_polymorphic_class(Visualization, DEFAULT_VISUALIZATION_CLASS)


# Swagger 2, flask-restx's only version, has no `oneOf`: the base model, then each class's in text.
def models_description(subject: str, models_of: Callable[[type], Model]) -> str:
    """Name, for each visualization class, the model `subject` follows, given by `models_of`."""
    models = ", ".join(
        f"`{models_of(cls).name}` for `{cls.__name__}`"
        for cls in polymorphic_subclasses(Visualization)
    )
    return f"The {subject} follows the model of the visualization class: {models}."


read_models_description = models_description("response", lambda cls: cls.__read_fields__)
write_models_description = models_description("body", lambda cls: cls.__write_fields__)

# flask-restx documents the last expected model as the body and only registers the others.
other_write_models = [
    cls.__write_fields__
    for cls in polymorphic_subclasses(Visualization)
    if cls is not default_class
]

# The write model has no `class`: the creation picks the subclass with it.
visualization_create_fields = api.inherit(
    "VisualizationCreate",
    default_class.__write_fields__,
    {
        DEFAULT_GENERIC_KEY: fields.String(
            # The creatable classes, as listed for the read `class` by `rebuild_polymorphic_page`
            enum=Visualization.__read_fields__[DEFAULT_GENERIC_KEY].enum,
            default=DEFAULT_VISUALIZATION_CLASS,
            description="The type of visualization to create",
        )
    },
)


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
    @api.doc(
        "create_visualization",
        responses={400: "Validation error"},
        description=write_models_description,
    )
    @api.expect(*other_write_models, visualization_create_fields)
    @marshal_polymorphic(
        Visualization.__read_fields__, code=201, description=read_models_description
    )
    def post(self):
        """Create a new visualization, a chart unless `class` names another type"""
        data = api.json_payload()
        visualization_class = get_polymorphic_class(
            Visualization, data.get(DEFAULT_GENERIC_KEY, DEFAULT_VISUALIZATION_CLASS)
        )
        visualization = patch(visualization_class(), data)
        if not visualization.owner and not visualization.organization:
            visualization.owner = current_user._get_current_object()
        visualization.save()
        return visualization, 201


@ns.route("/<visualization:visualization>/", endpoint="visualization", doc=common_doc)
class VisualizationAPI(API):
    @api.doc("get_visualization")
    @marshal_polymorphic(Visualization.__read_fields__, description=read_models_description)
    def get(self, visualization):
        """Get a visualization given its identifier"""
        if not visualization.permissions["read"].can():
            if not visualization.private and visualization.deleted_at:
                api.abort(410, "Visualization has been deleted")
            api.abort(404)
        return visualization

    @api.secure
    @api.doc(
        "update_visualization",
        responses={400: "Validation error"},
        description=write_models_description,
    )
    @api.expect(*other_write_models, default_class.__write_fields__)
    @marshal_polymorphic(Visualization.__read_fields__, description=read_models_description)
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
        # A chart stored before the series limit must stay deletable.
        visualization.save(validate=False)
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
