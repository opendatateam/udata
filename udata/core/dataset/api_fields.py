from udata.api import api, fields
from udata.core.organization.constants import BIGGEST_LOGO_SIZE

from .models import CommunityResource, Resource

upload_fields = api.inherit(
    "UploadedResource",
    Resource.__read_fields__,
    {
        "success": fields.Boolean(
            description="Whether the upload succeeded or not.", readonly=True, default=True
        ),
    },
)

resources_order = api.as_list(fields.String(description="Resource ID"))

upload_community_fields = api.inherit(
    "UploadedCommunityResource",
    CommunityResource.__read_fields__,
    {
        "success": fields.Boolean(
            description="Whether the upload succeeded or not.", readonly=True, default=True
        ),
    },
)

dataset_suggestion_fields = api.model(
    "DatasetSuggestion",
    {
        "id": fields.String(description="The dataset identifier"),
        "title": fields.String(description="The dataset title"),
        "acronym": fields.String(description="An optional dataset acronym"),
        "slug": fields.String(description="The dataset permalink string"),
        "image_url": fields.ImageField(
            size=BIGGEST_LOGO_SIZE, description="The dataset (organization) logo URL", readonly=True
        ),
        "page": fields.String(description="The dataset web page URL", readonly=True),
    },
)


resource_type_fields = api.model(
    "ResourceType",
    {
        "id": fields.String(description="The resource type identifier"),
        "label": fields.String(description="The resource type display name"),
    },
)

# follow the specification of https://schema.data.gouv.fr/schemas/schemas.json
catalog_schema_fields = api.model(
    "CatalogSchema",
    {
        "name": fields.String(),
        "title": fields.String(),
        "description": fields.String(),
        "schema_url": fields.String(description="Often the link to the latest version"),
        "schema_type": fields.String(enum=["tableschema", "datapackage", "jsonschema", "other"]),
        "contact": fields.String(),
        "examples": fields.List(
            fields.Nested(
                api.model(
                    "CatalogSchemaExample",
                    {
                        "title": fields.String(),
                        "path": fields.String(),
                    },
                )
            )
        ),
        "labels": fields.List(fields.String()),
        "consolidation_dataset_id": fields.String(),
        "versions": fields.List(
            fields.Nested(
                api.model(
                    "CatalogSchemaVersion",
                    {
                        "version_name": fields.String(),
                        "schema_url": fields.String(),
                    },
                )
            )
        ),
        "external_doc": fields.String(),
        "external_tool": fields.String(
            description="Link to tools to create a file with this schema"
        ),
        "homepage": fields.String(),
        "datapackage_title": fields.String(
            description="Only present if the schema is inside a datapackage"
        ),
        "datapackage_name": fields.String(
            description="Only present if the schema is inside a datapackage"
        ),
        "datapackage_description": fields.String(
            description="Only present if the schema is inside a datapackage"
        ),
    },
)
