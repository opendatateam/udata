import logging
import re

import mongoengine
from flask import abort, request, url_for
from flask_restx import marshal

from udata import search
from udata.api import API, add_pagination_arguments, apiv2, fields, geojson
from udata.auth import admin_permission
from udata.core.access_type.models import AccessAudience
from udata.core.badges.models import Badge
from udata.core.contact_point.models import ContactPoint
from udata.core.dataset.api_fields import license_fields
from udata.core.organization.models import Member, Organization
from udata.core.spatial.api_fields import granularity_fields
from udata.core.spatial.models import GeoZone, SpatialCoverage
from udata.core.user.models import User
from udata.geopf.models import GeopfResourceMetadata
from udata.mongo.queryset import paginate_embedded_list

from .api import DEFAULT_SORTING, DatasetApiParser, ResourceMixin
from .api_fields import (
    catalog_schema_fields,
    dataset_geopf_fields,
    dataset_harvest_fields,
    dataset_internal_fields,
    dataset_permissions_fields,
)
from .constants import DEFAULT_LICENSE, FULL_OBJECTS_HEADER, UpdateFrequency
from .models import (
    Checksum,
    CommunityResource,
    Dataset,
    HarvestResourceMetadata,
    Resource,
    Schema,
    get_dataset_and_resource_by_id,
    resource_internal_fields,
    temporal_coverage_fields,
)
from .search import DatasetSearch

DEFAULT_PAGE_SIZE = 50

#: Default mask to make it lightweight by default
DEFAULT_MASK_APIV2 = ",".join(
    (
        "id",
        "title",
        "acronym",
        "slug",
        "description",
        "description_short",
        "created_at",
        "last_modified",
        "deleted",
        "private",
        "tags",
        "badges",
        "resources",
        "community_resources",
        "frequency",
        "frequency_date",
        "extras",
        "metrics",
        "organization",
        "owner",
        "temporal_coverage",
        "spatial",
        "license",
        "access_type",
        "access_audiences",
        "access_type_reason_category",
        "access_type_reason",
        "authorization_request_url",
        "uri",
        "page",
        "last_update",
        "archived",
        "doi",
        "quality",
        "harvest",
        "geopf",
        "internal",
        "contact_points",
        "featured",
        "permissions",
    )
)

HIERARCHY_MASK_APIV2 = f"{DEFAULT_MASK_APIV2},parent,children"

VISIBLE_Q = mongoengine.Q(private=False, archived=None, deleted=None)

log = logging.getLogger(__name__)

ns = apiv2.namespace("datasets", "Dataset related operations")

search_parser = DatasetSearch.as_request_parser(store_missing=False)

resources_parser = apiv2.parser()
add_pagination_arguments(resources_parser, page_size=DEFAULT_PAGE_SIZE)
resources_parser.add_argument(
    "type", type=str, location="args", help="The type of resources to fetch"
)
resources_parser.add_argument(
    "q", type=str, location="args", help="query string to search through resources titles"
)

children_parser = apiv2.parser()
add_pagination_arguments(children_parser, page_size=DEFAULT_PAGE_SIZE)

common_doc = {"params": {"dataset": "The dataset ID or slug"}}


def _parent_link(dataset):
    return (
        {
            "rel": "up",
            "href": url_for("apiv2.dataset", dataset=parent.id, _external=True),
            "type": "GET",
        }
        if dataset.parent
        and (
            parent := Dataset.objects(id=dataset.parent.id)
            .visible_by_current_user(VISIBLE_Q)
            .only("id")
            .first()
        )
        else None
    )


def _children_link(dataset):
    return (
        {
            "rel": "subsection",
            "href": url_for(
                "apiv2.dataset_children",
                dataset=dataset.id,
                page=1,
                page_size=DEFAULT_PAGE_SIZE,
                _external=True,
            ),
            "type": "GET",
            "total": count,
        }
        if (count := dataset.children.visible_by_current_user(VISIBLE_Q).count())
        else None
    )


dataset_fields = apiv2.model(
    "Dataset",
    {
        "id": fields.String(description="The dataset identifier", readonly=True),
        "title": fields.String(description="The dataset title", required=True),
        "acronym": fields.String(description="An optional dataset acronym"),
        "slug": fields.String(description="The dataset permalink string", readonly=True),
        "description": fields.Markdown(
            description="The dataset description in markdown", required=True
        ),
        "description_short": fields.String(
            description="The dataset short description", required=False
        ),
        "created_at": fields.ISODateTime(
            description="The dataset creation date", required=True, readonly=True
        ),
        "last_modified": fields.ISODateTime(
            description="The dataset last modification date", required=True, readonly=True
        ),
        "deleted": fields.ISODateTime(description="The deletion date if deleted", readonly=True),
        "archived": fields.ISODateTime(description="The archival date if archived"),
        "doi": fields.String(description="The DOI minted for this dataset", readonly=True),
        "featured": fields.Boolean(description="Is the dataset featured"),
        "private": fields.Boolean(
            description="Is the dataset private to the owner or the organization"
        ),
        "tags": fields.List(fields.String),
        "badges": fields.List(
            fields.Nested(Badge.__read_fields__), description="The dataset badges", readonly=True
        ),
        "resources": fields.Raw(
            attribute=lambda o: {
                "rel": "subsection",
                "href": url_for(
                    "apiv2.resources",
                    dataset=o.id,
                    page=1,
                    page_size=DEFAULT_PAGE_SIZE,
                    _external=True,
                ),
                "type": "GET",
                "total": o.resources_len,  # :ResourcesLengthProperty may call MongoDB to fetch the length if resources were not fetched
            },
            description="Link to the dataset resources",
        ),
        "community_resources": fields.Raw(
            attribute=lambda o: {
                "rel": "subsection",
                "href": url_for(
                    "api.community_resources",
                    dataset=o.id,
                    page=1,
                    page_size=DEFAULT_PAGE_SIZE,
                    _external=True,
                ),
                "type": "GET",
                "total": len(o.community_resources),
            },
            description="Link to the dataset community resources",
        ),
        "frequency": fields.Raw(
            attribute=lambda d: (
                {
                    "id": (d.frequency or UpdateFrequency.UNKNOWN).id,
                    "label": (d.frequency or UpdateFrequency.UNKNOWN).label,
                }
                if request.headers.get(FULL_OBJECTS_HEADER, False, bool)
                else (d.frequency or UpdateFrequency.UNKNOWN)
            ),
            enum=list(UpdateFrequency),
            default=UpdateFrequency.UNKNOWN,
            required=True,
            description="The update frequency (full Frequency object if `X-Get-Datasets-Full-Objects` is set, ID of the frequency otherwise)",
        ),
        "frequency_date": fields.ISODateTime(
            description=(
                "Next expected update date, you will be notified once that date is reached."
            )
        ),
        "harvest": fields.Nested(
            dataset_harvest_fields,
            readonly=True,
            allow_null=True,
            description="Dataset harvest metadata attributes",
            skip_none=True,
        ),
        "geopf": fields.Nested(
            dataset_geopf_fields,
            readonly=True,
            allow_null=True,
            description="Géoplateforme sync status metadata",
            skip_none=True,
        ),
        "extras": fields.Raw(description="Extras attributes as key-value pairs"),
        "metrics": fields.Raw(
            attribute=lambda o: o.get_metrics(), description="The dataset metrics"
        ),
        "organization": fields.Nested(
            Organization.__ref_fields__, allow_null=True, description="The producer organization"
        ),
        "owner": fields.Nested(
            User.__ref_fields__, allow_null=True, description="The user information"
        ),
        "temporal_coverage": fields.Nested(
            temporal_coverage_fields, allow_null=True, description="The temporal coverage"
        ),
        "spatial": fields.Nested(
            SpatialCoverage.__read_fields__, allow_null=True, description="The spatial coverage"
        ),
        "license": fields.Raw(
            attribute=lambda d: (
                marshal(d.license or DEFAULT_LICENSE, license_fields)
                if request.headers.get(FULL_OBJECTS_HEADER, False, bool)
                else (d.license.id if d.license is not None else None)
            ),
            default=DEFAULT_LICENSE["id"],
            description="The dataset license (full License object if `X-Get-Datasets-Full-Objects` is set, ID of the license otherwise)",
        ),
        "access_type": fields.String(allow_null=True),
        "access_audiences": fields.Nested(AccessAudience.__read_fields__),
        "authorization_request_url": fields.String(allow_null=True),
        "access_type_reason_category": fields.String(allow_null=True),
        "access_type_reason": fields.String(allow_null=True),
        "uri": fields.String(
            attribute=lambda d: d.self_api_url(),
            description="The API URI for this dataset",
            readonly=True,
        ),
        "page": fields.String(
            attribute=lambda d: d.self_web_url(),
            description="The dataset web page URL",
            readonly=True,
        ),
        "quality": fields.Raw(description="The dataset quality", readonly=True),
        "last_update": fields.ISODateTime(
            description="The resources last modification date", required=True
        ),
        "internal": fields.Nested(
            dataset_internal_fields,
            readonly=True,
            description="Site internal and specific object's data",
        ),
        "contact_points": fields.List(
            fields.Nested(ContactPoint.__read_fields__),
            required=False,
            description="The dataset contact points",
        ),
        "permissions": fields.Nested(dataset_permissions_fields),
        "parent": fields.Raw(
            attribute=_parent_link,
            readonly=True,
            description="Link to the parent dataset",
        ),
        "children": fields.Raw(
            attribute=_children_link,
            readonly=True,
            description="Link to the children datasets",
        ),
    },
    mask=DEFAULT_MASK_APIV2,
)

resource_page_fields = apiv2.model(
    "ResourcePage",
    {
        "data": fields.List(
            fields.Nested(Resource.__read_fields__, description="The dataset resources")
        ),
        "next_page": fields.String(),
        "previous_page": fields.String(),
        "page": fields.Integer(),
        "page_size": fields.Integer(),
        "total": fields.Integer(),
    },
)

dataset_page_fields = apiv2.model(
    "DatasetPage", fields.pager(dataset_fields), mask=f"data{{{DEFAULT_MASK_APIV2}}},*"
)
dataset_search_page_fields = apiv2.model(
    "DatasetSearchPage",
    fields.search_pager(dataset_fields),
    mask=f"data{{{DEFAULT_MASK_APIV2}}},*",
)

specific_resource_fields = apiv2.model(
    "SpecificResource",
    {
        "resource": fields.Nested(Resource.__read_fields__, description="The dataset resources"),
        "dataset_id": fields.String(),
    },
)

apiv2.inherit("Badge (read)", Badge.__read_fields__)
apiv2.inherit("OrganizationReference", Organization.__ref_fields__)
apiv2.inherit("UserReference", User.__ref_fields__)
apiv2.inherit("MemberUserWithEmail", Member.__read_fields__)
apiv2.inherit("Resource (read)", Resource.__read_fields__)
apiv2.inherit("SpatialCoverage (read)", SpatialCoverage.__read_fields__)
apiv2.inherit("SpatialCoverage (write)", SpatialCoverage.__write_fields__)
apiv2.inherit("GeoZoneReference", GeoZone.__ref_fields__)
apiv2.inherit("GeoGranularity", granularity_fields)
apiv2.inherit("TemporalCoverage", temporal_coverage_fields)
apiv2.inherit("GeoJSON", geojson)
apiv2.inherit("Checksum (read)", Checksum.__read_fields__)
apiv2.inherit("HarvestDatasetMetadata", dataset_harvest_fields)
apiv2.inherit("HarvestResourceMetadata (read)", HarvestResourceMetadata.__read_fields__)
apiv2.inherit("GeopfDatasetMetadata", dataset_geopf_fields)
apiv2.inherit("GeopfResourceMetadata (read)", GeopfResourceMetadata.__read_fields__)
apiv2.inherit("DatasetInternals", dataset_internal_fields)
apiv2.inherit("ResourceInternals", resource_internal_fields)
apiv2.inherit("ContactPoint (read)", ContactPoint.__read_fields__)
apiv2.inherit("Schema (read)", Schema.__read_fields__)
apiv2.inherit("CatalogSchema", catalog_schema_fields)
apiv2.inherit("DatasetPermissions", dataset_permissions_fields)


@ns.route("/search/", endpoint="dataset_search")
class DatasetSearchAPI(API):
    """Datasets collection search endpoint"""

    @apiv2.doc("search_datasets")
    @apiv2.expect(search_parser)
    @apiv2.marshal_with(dataset_search_page_fields)
    def get(self):
        """List or search all datasets"""
        args = search_parser.parse_args()
        try:
            return search.query(Dataset, **args)
        except NotImplementedError:
            abort(501, "Search endpoint not enabled")
        except RuntimeError:
            abort(500, "Internal search service error")


dataset_parser = DatasetApiParser()


@ns.route("/", endpoint="datasets")
class DatasetListAPI(API):
    """Datasets collection endpoint"""

    @apiv2.doc("list_datasets")
    @apiv2.expect(dataset_parser.parser)
    @apiv2.marshal_with(dataset_page_fields)
    def get(self):
        """List or search all datasets"""
        args = dataset_parser.parse()
        datasets = Dataset.objects.exclude("resources").visible_by_current_user(VISIBLE_Q)
        datasets = dataset_parser.parse_filters(datasets, args)
        sort = args["sort"] or ("$text_score" if args["q"] else None) or DEFAULT_SORTING
        return datasets.order_by(sort).paginate(args["page"], args["page_size"])


@ns.route("/<dataset_without_resources:dataset>/", endpoint="dataset", doc=common_doc)
@apiv2.response(404, "Dataset not found")
@apiv2.response(410, "Dataset has been deleted")
class DatasetAPI(API):
    @apiv2.doc("get_dataset")
    @apiv2.marshal_with(dataset_fields, mask=HIERARCHY_MASK_APIV2)
    def get(self, dataset):
        """Get a dataset given its identifier"""
        if not dataset.permissions["read"].can():
            if not dataset.private and dataset.deleted:
                apiv2.abort(410, "Dataset has been deleted")
            apiv2.abort(404)
        return dataset


def check_extras_are_writable(extras_field, keys) -> None:
    """Reject a payload carrying a platform-reserved extra, never ignore it.

    These endpoints write exactly the keys they are given — a partial merge for the
    PUTs, a list of keys to drop for the DELETEs — so every key is an explicit write
    intent. Silently dropping one would answer 200/204 to a caller whose write was
    discarded, unlike the form path where a full-object update echoes what it read.
    """
    if admin_permission.can():
        return
    reserved = [key for key in keys if extras_field.is_reserved(key)]
    if reserved:
        apiv2.abort(400, f"Extras keys reserved to platform services: {', '.join(reserved)}")


@ns.route("/<dataset:dataset>/extras/", endpoint="dataset_extras", doc=common_doc)
@apiv2.response(400, "Wrong payload format, dict expected")
@apiv2.response(400, "Wrong payload format, list expected")
@apiv2.response(404, "Dataset not found")
@apiv2.response(410, "Dataset has been deleted")
class DatasetExtrasAPI(API):
    @apiv2.doc("get_dataset_extras")
    def get(self, dataset):
        """Get a dataset extras given its identifier"""
        if not dataset.permissions["read"].can():
            if not dataset.private and dataset.deleted:
                apiv2.abort(410, "Dataset has been deleted")
            apiv2.abort(404)
        return dataset.extras

    @apiv2.secure
    @apiv2.doc("update_dataset_extras")
    def put(self, dataset):
        """Update a given dataset extras"""
        data = request.json
        if not isinstance(data, dict):
            apiv2.abort(400, "Wrong payload format, dict expected")
        if dataset.deleted:
            apiv2.abort(410, "Dataset has been deleted")
        dataset.permissions["edit"].test()
        check_extras_are_writable(Dataset.extras, data)
        # first remove extras key associated to a None value in payload
        for key in [k for k in data if data[k] is None]:
            dataset.extras.pop(key, None)
            data.pop(key)
        # then update the extras with the remaining payload
        dataset.extras.update(data)
        # Deliberately a full save here, unlike the resource extras endpoints below,
        # which go through the targeted Dataset.update_resource_extras(). A save is
        # O(N) in the number of embedded resources (~3.4s on a 10k-resources dataset),
        # but this endpoint sees 2 real calls per 50 days in production against 2.7M
        # for the resource one: the cost is never paid in practice, and save() keeps
        # the full extras validation and the search reindexing without us restating
        # them by hand.
        dataset.save(signal_kwargs={"ignores": ["post_save"]})
        return dataset.extras

    @apiv2.secure
    @apiv2.doc("delete_dataset_extras")
    def delete(self, dataset):
        """Delete a given dataset extras key on a given dataset"""
        data = request.json
        if not isinstance(data, list):
            apiv2.abort(400, "Wrong payload format, list expected")
        if not all(isinstance(key, str) for key in data):
            apiv2.abort(400, "Wrong payload format, extras keys must be strings")
        if dataset.deleted:
            apiv2.abort(410, "Dataset has been deleted")
        dataset.permissions["delete"].test()
        check_extras_are_writable(Dataset.extras, data)
        for key in data:
            try:
                del dataset.extras[key]
            except KeyError:
                pass
        dataset.save(signal_kwargs={"ignores": ["post_save"]})
        return dataset.extras, 204


@ns.route("/<dataset_without_resources:dataset>/resources/", endpoint="resources")
class ResourcesAPI(API):
    @apiv2.doc("list_resources")
    @apiv2.expect(resources_parser)
    @apiv2.marshal_with(resource_page_fields)
    def get(self, dataset):
        """Get the given dataset resources, paginated."""
        if not dataset.permissions["read"].can():
            if not dataset.private and dataset.deleted:
                apiv2.abort(410, "Dataset has been deleted")
            apiv2.abort(404)
        args = resources_parser.parse_args()
        page = args["page"]
        page_size = args["page_size"]
        list_resources_url = url_for("apiv2.resources", dataset=dataset.id, _external=True)
        next_page = f"{list_resources_url}?page={page + 1}&page_size={page_size}"
        previous_page = f"{list_resources_url}?page={page - 1}&page_size={page_size}"

        # Filter the resources server-side so a dataset with many or heavy
        # resources isn't fully loaded just to serve a single page (the route
        # loads the dataset without its resources, see the converter).
        conditions = []
        if args["type"]:
            conditions.append({"$eq": ["$$item.type", args["type"]]})
            next_page += f"&type={args['type']}"
            previous_page += f"&type={args['type']}"
        if args["q"]:
            # re.escape to match the previous substring (not regex) behaviour
            conditions.append(
                {
                    "$regexMatch": {
                        "input": "$$item.title",
                        "regex": re.escape(args["q"]),
                        "options": "i",
                    }
                }
            )
            next_page += f"&q={args['q']}"
            previous_page += f"&q={args['q']}"

        paginated_result, total = paginate_embedded_list(
            Dataset,
            dataset.id,
            "resources",
            Resource,
            page=page,
            page_size=page_size,
            condition={"$and": conditions} if conditions else None,
        )
        return {
            "data": paginated_result,
            "next_page": next_page if page * page_size < total else None,
            "page": page,
            "page_size": page_size,
            "previous_page": previous_page if page > 1 else None,
            "total": total,
        }


@ns.route("/<dataset:dataset>/schemas/", endpoint="dataset_schemas", doc=common_doc)
@apiv2.response(404, "Dataset not found")
@apiv2.response(410, "Dataset has been deleted")
class DatasetSchemasAPI(API):
    @apiv2.doc("get_dataset_schemas")
    @apiv2.marshal_with(Schema.__read_fields__)
    def get(self, dataset):
        """Get a dataset schemas given its identifier"""
        if not dataset.permissions["read"].can():
            if not dataset.private and dataset.deleted:
                apiv2.abort(410, "Dataset has been deleted")
            apiv2.abort(404)

        pipeline = [
            {
                "$match": {"_id": dataset.id}  # Sélection du document
            },
            {
                "$project": {
                    "resources": {
                        "$filter": {
                            "input": "$resources",
                            "as": "res",
                            "cond": {"$ne": ["$$res.schema", None]},
                        }
                    }
                }
            },
        ]

        dataset = next(Dataset.objects.aggregate(*pipeline))
        return list(
            {
                (
                    r.get("schema").get("url"),
                    r.get("schema").get("name"),
                    r.get("schema").get("version"),
                ): r.get("schema")
                for r in dataset.get("resources", []) or []
                if r.get("schema")
            }.values()
        )


@ns.route("/resources/<uuid:rid>/", endpoint="resource")
class ResourceAPI(API):
    @apiv2.doc("get_resource")
    @apiv2.marshal_with(specific_resource_fields)
    def get(self, rid):
        dataset, resource = get_dataset_and_resource_by_id(rid)
        if dataset:
            if not dataset.permissions["read"].can():
                if not dataset.private and dataset.deleted:
                    apiv2.abort(410, "Dataset has been deleted")
                apiv2.abort(404)
        else:
            # `no_dereference` keeps `resource.dataset` a DBRef: the parent Dataset is
            # never fetched whole since only its id ends up in the response.
            resource = CommunityResource.objects(id=rid).no_dereference().first()
            if resource:
                dataset = resource.dataset
        if not resource:
            apiv2.abort(404, "Resource does not exist")

        return {"resource": resource, "dataset_id": dataset.id if dataset else None}


@ns.route(
    "/<dataset:dataset>/resources/<uuid:rid>/extras/", endpoint="resource_extras", doc=common_doc
)
@apiv2.param("rid", "The resource unique identifier")
@apiv2.response(400, "Wrong payload format, dict expected")
@apiv2.response(400, "Wrong payload format, list expected")
@apiv2.response(404, "Key not found in existing extras")
@apiv2.response(410, "Dataset has been deleted")
class ResourceExtrasAPI(ResourceMixin, API):
    @apiv2.doc("get_resource_extras")
    def get(self, dataset, rid):
        """Get a resource extras given its identifier"""
        if not dataset.permissions["read"].can():
            if not dataset.private and dataset.deleted:
                apiv2.abort(410, "Dataset has been deleted")
            apiv2.abort(404)
        resource = self.get_resource_or_404(dataset, rid)
        return resource.extras

    @apiv2.secure
    @apiv2.doc("update_resource_extras")
    def put(self, dataset, rid):
        """Update a given resource extras on a given dataset"""
        data = request.json
        if not isinstance(data, dict):
            apiv2.abort(400, "Wrong payload format, dict expected")
        if dataset.deleted:
            apiv2.abort(410, "Dataset has been deleted")
        dataset.permissions["edit_resources"].test()
        resource = self.get_resource_or_404(dataset, rid)
        check_extras_are_writable(Resource.extras, data)
        # first remove extras key associated to a None value in payload
        for key in [k for k in data if data[k] is None]:
            resource.extras.pop(key, None)
            data.pop(key)
        # then update the extras with the remaining payload
        resource.extras.update(data)
        dataset.update_resource_extras(resource)
        return resource.extras

    @apiv2.secure
    @apiv2.doc("delete_resource_extras")
    def delete(self, dataset, rid):
        """Delete a given resource extras key on a given dataset"""
        data = request.json
        if not isinstance(data, list):
            apiv2.abort(400, "Wrong payload format, list expected")
        if not all(isinstance(key, str) for key in data):
            apiv2.abort(400, "Wrong payload format, extras keys must be strings")
        if dataset.deleted:
            apiv2.abort(410, "Dataset has been deleted")
        dataset.permissions["edit_resources"].test()
        resource = self.get_resource_or_404(dataset, rid)
        check_extras_are_writable(Resource.extras, data)
        try:
            for key in data:
                del resource.extras[key]
        except KeyError:
            apiv2.abort(404, "Key not found in existing extras")
        dataset.update_resource_extras(resource)
        return resource.extras, 204


@ns.route(
    "/<dataset_without_resources:dataset>/children/", endpoint="dataset_children", doc=common_doc
)
@apiv2.response(404, "Dataset not found")
@apiv2.response(410, "Dataset has been deleted")
class DatasetChildrenAPI(API):
    @apiv2.doc("list_dataset_children")
    @apiv2.expect(children_parser)
    @apiv2.marshal_with(dataset_page_fields)
    def get(self, dataset):
        """Get the given dataset children, paginated."""
        if not dataset.permissions["read"].can():
            if not dataset.private and dataset.deleted:
                apiv2.abort(410, "Dataset has been deleted")
            apiv2.abort(404)
        args = children_parser.parse_args()
        return dataset.children.visible_by_current_user(VISIBLE_Q).paginate(
            args["page"], args["page_size"]
        )
