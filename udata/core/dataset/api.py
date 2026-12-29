"""
TODO: We need to cleanup and give more coherence to these APIs
- upload enpoints should be singular instead of plural
- community resource APIs should be consistent
    (single root instead of the current state splitted
    between /dataset/<id>/community and /community_resource/)
- Swagger operation IDs needs to be explicits
- make use of latest RESTPlus decorator:
  - @api.expect
  - @api.param
- permissions needs to be more comprehensible
- some mutualizations may be removed (common_doc ?)
- some API need to renaming (ie. featured vs moderated...)

These changes might lead to backward compatibility breakage meaning:
- new API version
- admin changes
"""

import json
import logging
import os
from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import UUID, uuid4

import mongoengine
import requests
from bson.objectid import ObjectId
from feedgenerator.django.utils.feedgenerator import Atom1Feed
from flask import abort, current_app, make_response, redirect, request, url_for
from flask_restx.inputs import boolean
from mongoengine.queryset.visitor import Q
from wtforms import validators

from udata.api import API, add_pagination_arguments, api, errors
from udata.api.parsers import ModelApiParser
from udata.api_fields import patch
from udata.auth import current_api_key, current_user, current_user_or_none, require_user_or_key
from udata.auth.access import Access
from udata.auth.grants import Action, resolve
from udata.core import storages
from udata.core.access_type.constants import AccessType
from udata.core.badges import api as badges_api
from udata.core.badges.models import Badge
from udata.core.dataservices.models import Dataservice
from udata.core.dataset.access import check_dataset_change, check_resource_change
from udata.core.followers.api import FollowAPI
from udata.core.followers.models import Follow
from udata.core.legal.mails import add_send_legal_notice_argument, send_legal_notice_on_deletion
from udata.core.organization.models import Organization
from udata.core.owned import new_content
from udata.core.reuse.models import Reuse
from udata.core.storages.api import handle_upload, upload_parser
from udata.core.storages.utils import CHECKSUM_TYPE
from udata.core.topic.models import Topic
from udata.forms.fields import ExtrasField as FormExtrasField
from udata.forms.fields import field_parse
from udata.frontend.markdown import md
from udata.http import http_session
from udata.i18n import gettext as _
from udata.mongo.errors import FieldValidationError
from udata.mongo.extras_fields import ExtrasField as MongoExtrasField
from udata.rdf import RDF_EXTENSIONS, graph_response, negociate_content
from udata.utils import get_by, get_rss_feed_list

from .api_fields import (
    catalog_schema_fields,
    dataset_suggestion_fields,
    resource_type_fields,
    upload_community_fields,
    upload_fields,
)
from .constants import DEFAULT_CHECKSUM_TYPE, RESOURCE_TYPES, UpdateFrequency
from .doi import create_doi
from .events import analyser_enabled, analyser_headers
from .exceptions import (
    SchemasCacheUnavailableException,
    SchemasCatalogNotFoundException,
)
from .models import (
    HOSTED_RESOURCE_PROTECTED_FIELDS,
    Checksum,
    CommunityResource,
    Dataset,
    License,
    Resource,
    ResourceSchema,
    frequency_fields,
    get_resource,
    license_fields,
)
from .rdf import dataset_to_rdf

DEFAULT_SORTING = "-created_at_internal"
SUGGEST_SORTING = "-metrics.followers"


# Declares filters by hand, in parallel with the generic system that derives them
# from the model's `filterable=` fields. `owner` and `organization` (from `Owned`)
# and `access_type` (from `WithAccessType`) are declared in both places and must be
# kept in sync, or a filter silently works on one path only; the others have no
# `filterable=` counterpart yet. Meant to disappear once the callers use
# `Dataset.apply_sort_filters()`.
class DatasetApiParser(ModelApiParser):
    sorts = {
        "title": "title",
        "created": "created_at_internal",
        "last_update": "last_update",
        "reuses": "metrics.reuses",
        "followers": "metrics.followers",
        "views": "metrics.views",
    }

    def __init__(self, *, page_size: int = 20, max_page_size: int | None = None):
        super().__init__(page_size=page_size, max_page_size=max_page_size)
        self.parser.add_argument("tag", type=str, location="args", action="append")
        self.parser.add_argument("license", type=str, location="args")
        self.parser.add_argument(
            "featured",
            type=boolean,
            location="args",
            help="If set to true, it will filter on featured datasets only. If set to false, it will exclude featured datasets.",
        )
        self.parser.add_argument("geozone", type=str, location="args")
        self.parser.add_argument("granularity", type=str, location="args")
        self.parser.add_argument("temporal_coverage", type=str, location="args")
        self.parser.add_argument("access_type", type=str, choices=list(AccessType), location="args")
        self.parser.add_argument("organization", type=str, location="args")
        # Uses __badges__ (not available_badges) so that users can still filter
        # by any existing badge, even hidden ones.
        self.parser.add_argument(
            "badge",
            type=str,
            choices=list(Dataset.__badges__),
            location="args",
        )
        self.parser.add_argument(
            "organization_badge",
            type=str,
            choices=list(Organization.__badges__),
            location="args",
        )
        self.parser.add_argument("owner", type=str, location="args")
        self.parser.add_argument(
            "followed_by",
            type=str,
            location="args",
            help="(beta, subject to change/be removed)",
        )
        self.parser.add_argument("format", type=str, location="args")
        self.parser.add_argument("schema", type=str, location="args")
        self.parser.add_argument("schema_version", type=str, location="args")
        self.parser.add_argument(
            "access_type", choices=[elem.value for elem in AccessType], location="args"
        )
        self.parser.add_argument("topic", type=str, location="args")
        self.parser.add_argument("credit", type=str, location="args")
        self.parser.add_argument("parent", type=str, location="args")
        self.parser.add_argument("dataservice", type=str, location="args")
        self.parser.add_argument("reuse", type=str, location="args")
        self.parser.add_argument(
            "archived",
            type=boolean,
            location="args",
            help="If set to true, it will filter on archived datasets only. If set to false, it will exclude archived datasets. User must be authenticated and results are limited to user visibility",
        )
        self.parser.add_argument(
            "deleted",
            type=boolean,
            location="args",
            help="If set to true, it will filter on deleted datasets only. If set to false, it will exclude deleted datasets. User must be authenticated and results are limited to user visibility",
        )
        self.parser.add_argument(
            "private",
            type=boolean,
            location="args",
            help="If set to true, it will filter on private datasets only. If set to false, it will exclude private datasets. User must be authenticated and results are limited to user visibility",
        )

    @staticmethod
    def parse_filters(datasets, args):
        if args.get("q"):
            # Following code splits the 'q' argument by spaces to surround
            # every word in it with quotes before rebuild it.
            # This allows the search_text method to tokenise with an AND
            # between tokens whereas an OR is used without it.
            phrase_query = " ".join([f'"{elem}"' for elem in args["q"].split(" ")])
            datasets = datasets.search_text(phrase_query)
        if args.get("tag"):
            datasets = datasets.filter(tags__all=args["tag"])
        if args.get("license"):
            datasets = datasets.filter(license__in=License.objects.filter(id=args["license"]))
        if args.get("geozone"):
            datasets = datasets.filter(spatial__zones=args["geozone"])
        if args.get("granularity"):
            datasets = datasets.filter(spatial__granularity=args["granularity"])
        if args.get("temporal_coverage"):
            datasets = datasets.filter(
                temporal_coverage__start__gte=args["temporal_coverage"][:9],
                temporal_coverage__start__lte=args["temporal_coverage"][11:],
            )
        if args.get("access_type"):
            datasets = datasets.filter(access_type=args["access_type"])
        if args.get("featured") is not None:
            datasets = datasets.filter(featured=args["featured"])
        if args.get("badge"):
            datasets = datasets.with_badge(args["badge"])
        if args.get("organization"):
            if not ObjectId.is_valid(args["organization"]):
                api.abort(400, "Organization arg must be an identifier")
            datasets = datasets.filter(organization=args["organization"])
        if args.get("organization_badge"):
            orgs = Organization.objects.with_badge(args["organization_badge"]).only("id")
            datasets = datasets.filter(organization__in=orgs)
        if args.get("owner"):
            if not ObjectId.is_valid(args["owner"]):
                api.abort(400, "Owner arg must be an identifier")
            datasets = datasets.filter(owner=args["owner"])
        if args.get("followed_by"):
            if not ObjectId.is_valid(args["followed_by"]):
                api.abort(400, "`followed_by` arg must be an identifier")
            ids = [
                f.following.id
                for f in Follow.objects(follower=args["followed_by"]).filter(
                    __raw__={"following._cls": Dataset._class_name}
                )
            ]
            datasets = datasets.filter(id__in=ids)
        if args.get("format"):
            datasets = datasets.filter(resources__format=args["format"])
        if args.get("schema"):
            datasets = datasets.filter(resources__schema__name=args["schema"])
        if args.get("schema_version"):
            datasets = datasets.filter(resources__schema__version=args["schema_version"])
        if args.get("access_type"):
            datasets = datasets.filter(access_type=args["access_type"])
        if parent_id := args.get("parent"):
            if not ObjectId.is_valid(parent_id):
                api.abort(400, "Parent arg must be an identifier")
            datasets = datasets.filter(parent=parent_id)
        if args.get("topic"):
            if not ObjectId.is_valid(args["topic"]):
                api.abort(400, "Topic arg must be an identifier")
            try:
                topic = Topic.objects.get(id=args["topic"])
            except Topic.DoesNotExist:
                pass
            else:
                datasets = datasets.filter(id__in=topic.get_nested_elements_ids("Dataset"))
        if args.get("dataservice"):
            if not ObjectId.is_valid(args["dataservice"]):
                api.abort(400, "Dataservice arg must be an identifier")
            try:
                # no_dereference: we only need the referenced ObjectIds, not the full
                # Dataset documents (dereferencing would load their embedded resources).
                dataservice = (
                    Dataservice.objects(id=args["dataservice"])
                    .only("datasets")
                    .no_dereference()
                    .get()
                )
            except Dataservice.DoesNotExist:
                pass
            else:
                datasets = datasets.filter(id__in=[ref.id for ref in dataservice.datasets])
        if args.get("reuse"):
            if not ObjectId.is_valid(args["reuse"]):
                api.abort(400, "Reuse arg must be an identifier")
            try:
                # no_dereference: we only need the referenced ObjectIds, not the full
                # Dataset documents (dereferencing would load their embedded resources,
                # which can be megabytes for a dataset with thousands of resources).
                reuse = Reuse.objects(id=args["reuse"]).only("datasets").no_dereference().get()
            except Reuse.DoesNotExist:
                pass
            else:
                datasets = datasets.filter(id__in=[ref.id for ref in reuse.datasets])
        if args.get("archived") is not None:
            require_user_or_key()
            if args["archived"] is True:
                datasets = datasets.filter(archived__exists=True)
            else:
                datasets = datasets.filter(archived=None)
        if args.get("deleted") is not None:
            require_user_or_key()
            if args["deleted"] is True:
                datasets = datasets.filter(deleted__exists=True)
            else:
                datasets = datasets.filter(deleted=None)
        if args.get("private") is not None:
            require_user_or_key()
            datasets = datasets.filter(private=args["private"])
        return datasets


log = logging.getLogger(__name__)

ns = api.namespace("datasets", "Dataset related operations")

dataset_parser = DatasetApiParser()

community_parser = api.parser()
community_parser.add_argument(
    "sort", type=str, default="-created_at_internal", location="args", help="The sorting attribute"
)
add_pagination_arguments(community_parser)
community_parser.add_argument(
    "organization",
    type=str,
    help="Filter activities for that particular organization",
    location="args",
)
community_parser.add_argument(
    "dataset", type=str, help="Filter activities for that particular dataset", location="args"
)
community_parser.add_argument(
    "owner", type=str, help="Filter activities for that particular user", location="args"
)

common_doc = {"params": {"dataset": "The dataset ID or slug"}}

# The whole RDF graph of a catalog page is built in memory: an unbounded page size
# exhausts the worker memory.
CATALOG_MAX_PAGE_SIZE = 1000

catalog_parser = DatasetApiParser(page_size=100, max_page_size=CATALOG_MAX_PAGE_SIZE).parser


@ns.route("/", endpoint="datasets")
class DatasetListAPI(API):
    """Datasets collection endpoint"""

    @api.doc("list_datasets")
    @api.expect(dataset_parser.parser)
    @api.marshal_with(Dataset.__page_fields__)
    def get(self):
        """List or search all datasets"""
        args = dataset_parser.parse()
        datasets = Dataset.objects.visible_by_current_user(
            mongoengine.Q(private=False, archived=None, deleted=None)
        )
        datasets = dataset_parser.parse_filters(datasets, args)
        sort = args["sort"] or ("$text_score" if args["q"] else None) or DEFAULT_SORTING
        return datasets.order_by(sort).paginate(args["page"], args["page_size"])

    @api.secure
    @api.doc("create_dataset", responses={400: "Validation error"})
    @api.expect(Dataset.__write_fields__)
    @api.marshal_with(Dataset.__read_fields__, code=201)
    def post(self):
        """Create a new dataset"""
        payload = api.json_payload()
        # Written last: the reserved extras the client may write depend on the producer.
        last = {key: payload[key] for key in ("extras", "resources") if key in payload}
        first = {key: value for key, value in payload.items() if key not in last}
        dataset = Dataset()
        new_content(dataset, dataset_input(dataset, first))
        patch(dataset, dataset_input(dataset, last))
        if dataset.resources and not Access(dataset, Action.CREATE_RESOURCE).can():
            # Keep in sync with personal key issuance in check_grants_change: partial editors
            # acquire rights on this dataset at the first save.
            key = current_api_key()
            user = current_user_or_none()
            org = dataset.organization
            if not (org and user and org.is_partial_editor(user)):
                api.abort(403, f"Requires {Action.CREATE_RESOURCE}")
            if (
                key
                and not key.inherit_permissions
                and not any(
                    Action.CREATE_RESOURCE in right.actions and right.covers(org.id)
                    for right in resolve(key.grants)
                )
            ):
                api.abort(
                    403, f"API key requires {Action.CREATE_RESOURCE} on organization:{org.id}"
                )
        # The dataset form defaulted to it, and the search index and the exports tell it
        # apart from a missing frequency.
        dataset.frequency = dataset.frequency or UpdateFrequency.UNKNOWN
        dataset.save()
        return dataset, 201


@ns.route("/recent.atom", endpoint="recent_datasets_atom_feed")
class DatasetsAtomFeedAPI(API):
    @api.doc("recent_datasets_atom_feed")
    @api.expect(dataset_parser.parser)
    def get(self):
        args = dataset_parser.parse()
        queryset = Dataset.objects.visible()
        queryset = DatasetApiParser.parse_filters(queryset, args)

        q = args.get("q").strip() if args.get("q") else ""

        has_filters = any(
            value for key, value in args.items() if key not in ["page", "page_size", "sort"]
        )

        if q:
            title = _("Datasets search: {q}").format(q=q)
        elif has_filters:
            title = _("Filtered datasets")
        else:
            title = _("Latest datasets")

        feed = Atom1Feed(
            title,
            description=None,
            feed_url=request.url,
            link=request.url_root,
        )

        # Map sort parameter to a date field for RSS ordering
        # Only date fields make sense for chronological feeds
        sort_field = DEFAULT_SORTING.lstrip("-")
        if args.get("sort"):
            sort_value = args["sort"].lstrip("-")
            if sort_value in ("last_update", "created_at_internal"):
                sort_field = sort_value

        datasets: list[Dataset] = get_rss_feed_list(queryset, sort_field)

        for dataset in datasets:
            author_name = None
            author_uri = None
            if dataset.organization:
                author_name = dataset.organization.name
                author_uri = dataset.organization.url_for()
            elif dataset.owner:
                author_name = dataset.owner.fullname
                author_uri = dataset.owner.url_for()
            feed.add_item(
                dataset.title,
                unique_id=dataset.url_for(_useId=True),
                description=dataset.description,
                content=str(md(dataset.description)),
                author_name=author_name,
                author_link=author_uri,
                link=dataset.url_for(),
                updateddate=dataset.last_modified,
                pubdate=dataset.created_at,
            )
        response = make_response(feed.writeString("utf-8"))
        response.headers["Content-Type"] = "application/atom+xml"
        return response


dataset_delete_parser = add_send_legal_notice_argument(api.parser())


@ns.route("/<dataset:dataset>/", endpoint="dataset", doc=common_doc)
@api.response(404, "Dataset not found")
@api.response(410, "Dataset has been deleted")
class DatasetAPI(API):
    @api.doc("get_dataset")
    @api.marshal_with(Dataset.__read_fields__)
    def get(self, dataset: Dataset):
        """Get a dataset given its identifier"""
        if not dataset.permissions["read"].can():
            if not dataset.private and dataset.deleted:
                api.abort(410, "Dataset has been deleted")
            api.abort(404)
        return dataset

    @api.require(
        "dataset",
        Action.UPDATE_DATASET,
        Action.ARCHIVE_DATASET,
        Action.DATASET_VISIBILITY,
        Action.RESTORE_DATASET,
        Action.DELETE_DATASET,
        Action.UPDATE_RESOURCE,
        Action.CREATE_RESOURCE,
        Action.REPLACE_RESOURCE,
        Action.DELETE_RESOURCE,
        Action.REORDER_RESOURCES,
    )
    @api.doc("update_dataset")
    @api.expect(Dataset.__write_fields__)
    @api.marshal_with(Dataset.__read_fields__)
    @api.response(400, errors.VALIDATION_ERROR)
    def put(self, dataset: Dataset):
        """Update a dataset given its identifier"""
        payload = api.json_payload()
        if dataset.deleted and payload.get("deleted", True) is not None:
            api.abort(410, "Dataset has been deleted")
        before = dataset.to_mongo()
        patch(dataset, dataset_input(dataset, payload))
        check_dataset_change(dataset, before)
        dataset.last_modified_internal = datetime.now(UTC)
        dataset.save()
        return dataset

    @api.secure
    @api.doc("delete_dataset")
    @api.expect(dataset_delete_parser)
    @api.response(204, "Dataset deleted")
    def delete(self, dataset):
        """Delete a dataset given its identifier"""
        args = dataset_delete_parser.parse_args()
        if dataset.deleted:
            api.abort(410, "Dataset has been deleted")
        dataset.permissions["delete"].test()
        if dataset.doi:
            # A DOI is permanent and has to keep resolving, so the dataset page must survive.
            api.abort(409, "Dataset has a DOI and can only be archived, not deleted")
        send_legal_notice_on_deletion(dataset, args)

        dataset.deleted = datetime.now(UTC)
        dataset.last_modified_internal = datetime.now(UTC)
        dataset.save()
        return "", 204


@ns.route("/<dataset:dataset>/doi/", endpoint="dataset_doi")
@api.doc(**common_doc)
class DatasetDoiAPI(API):
    @api.require("dataset", Action.MINT_DOI)
    @api.doc("mint_dataset_doi")
    @api.response(409, "Dataset already has a DOI")
    @api.marshal_with(Dataset.__read_fields__)
    def post(self, dataset):
        """Mint a DOI for the dataset and attach it"""
        if dataset.doi:
            api.abort(409, "Dataset already has a DOI")
        if dataset.harvest and dataset.harvest.doi:
            # A second DOI would split citations of the same dataset between two identifiers.
            api.abort(409, "Dataset already has a DOI declared by its harvest source")
        dataset.doi = create_doi(dataset)
        dataset.save()
        return dataset


@ns.route("/<dataset:dataset>/featured/", endpoint="dataset_featured")
@api.doc(**common_doc)
class DatasetFeaturedAPI(API):
    @api.require("dataset", Action.FEATURE_DATASET)
    @api.doc("feature_dataset")
    @api.marshal_with(Dataset.__read_fields__)
    def post(self, dataset):
        """Mark the dataset as featured"""
        dataset.featured = True
        dataset.save()
        return dataset

    @api.require("dataset", Action.FEATURE_DATASET)
    @api.doc("unfeature_dataset")
    @api.marshal_with(Dataset.__read_fields__)
    def delete(self, dataset):
        """Unmark the dataset as featured"""
        dataset.featured = False
        dataset.save()
        return dataset


@ns.route("/<dataset:dataset>/rdf", endpoint="dataset_rdf", doc=common_doc)
@api.response(404, "Dataset not found")
@api.response(410, "Dataset has been deleted")
class DatasetRdfAPI(API):
    @api.doc("rdf_dataset")
    def get(self, dataset):
        _format = RDF_EXTENSIONS[negociate_content()]
        url = url_for("api.dataset_rdf_format", dataset=dataset.id, _format=_format)
        return redirect(url)


@ns.route("/<dataset:dataset>/rdf.<_format>", endpoint="dataset_rdf_format", doc=common_doc)
@api.response(404, "Dataset not found")
@api.response(410, "Dataset has been deleted")
class DatasetRdfFormatAPI(API):
    @api.doc("rdf_dataset_format")
    def get(self, dataset, _format):
        if not dataset.permissions["read"].can():
            if not dataset.private and dataset.deleted:
                api.abort(410)
            api.abort(404)

        resource = dataset_to_rdf(dataset)
        # bypass flask-restplus make_response, since graph_response
        # is handling the content negociation directly
        return make_response(*graph_response(resource, _format))


@ns.route("/badges/", endpoint="available_dataset_badges")
class AvailableDatasetBadgesAPI(API):
    @api.doc("available_dataset_badges")
    def get(self):
        """List all available dataset badges and their labels"""
        return Dataset.available_badges()


@ns.route("/<dataset:dataset>/badges/", endpoint="dataset_badges")
class DatasetBadgesAPI(API):
    @api.doc("add_dataset_badge", **common_doc)
    @api.expect(Badge.__write_fields__)
    @api.marshal_with(Badge.__read_fields__)
    @api.require("dataset", Action.DATASET_BADGES)
    def post(self, dataset):
        """Create a new badge for a given dataset"""
        return badges_api.add(dataset)


@ns.route("/<dataset:dataset>/badges/<badge_kind>/", endpoint="dataset_badge")
class DatasetBadgeAPI(API):
    @api.doc("delete_dataset_badge", **common_doc)
    @api.require("dataset", Action.DATASET_BADGES)
    def delete(self, dataset, badge_kind):
        """Delete a badge for a given dataset"""
        return badges_api.remove(dataset, badge_kind)


@ns.route("/r/<uuid:id>", endpoint="resource_redirect")
class ResourceRedirectAPI(API):
    @api.doc("redirect_resource", **common_doc)
    def get(self, id):
        """
        Redirect to the latest version of a resource given its identifier.
        """
        resource = get_resource(id)
        return redirect(resource.url.strip()) if resource else abort(404, "Resource not found")


def resource_input(
    resource: Resource | CommunityResource, data: dict, *, dataset: Dataset | None
) -> dict:
    """The part of a client payload that may be written on `resource`.

    Clients send back the resource they read: the upload-computed fields of a hosted
    file and the platform-reserved extras they cannot write stay as stored.
    """
    if resource.has_hosted_file:
        data = {
            key: value for key, value in data.items() if key not in HOSTED_RESOURCE_PROTECTED_FIELDS
        }
    # The resource forms read an empty object as `null`, for the schema and the checksum:
    # clients remove them with `{}` as well, which `patch()` would validate instead.
    # Whether to keep accepting it: https://github.com/datagouv/data.gouv.fr/issues/2162
    for key in ("schema", "checksum"):
        if data.get(key) == {}:
            data = {**data, key: None}
    # Like the resource forms, a checksum sent without its type keeps the stored one, or
    # is a sha1. A `null` type stays refused.
    if isinstance(data.get("checksum"), dict) and "type" not in data["checksum"]:
        stored_type = resource.checksum.type if resource.checksum else None
        checksum_type = stored_type or DEFAULT_CHECKSUM_TYPE
        data = {**data, "checksum": {**data["checksum"], "type": checksum_type}}
    return extras_input(resource, data, dataset=dataset)


def dataset_input(dataset: Dataset, data: dict) -> dict:
    """The part of a client payload that `patch()` writes on `dataset`.

    The resources it carries are written here, on `dataset.resources`: they are matched to
    the existing ones by id, and the ones left out are removed.
    """
    data = extras_input(dataset, data, dataset=dataset)
    # The dataset form read an empty object as `null`, as the resource forms did for the
    # schema and the checksum (see `resource_input`).
    if data.get("temporal_coverage") == {}:
        data = {**data, "temporal_coverage": None}
    # On datasets only, an empty list leaves the zones untouched. Null clears them.
    spatial = data.get("spatial")
    if isinstance(spatial, dict) and spatial.get("zones") == []:
        data = {**data, "spatial": {key: value for key, value in spatial.items() if key != "zones"}}
    # The dataset form ignored a null or empty owner, and an empty organization: clients send
    # the owner they read, `null` on an organization dataset. A null organization still
    # moves the dataset out of its organization.
    if "owner" in data and data["owner"] in (None, ""):
        data = {key: value for key, value in data.items() if key != "owner"}
    if data.get("organization") == "":
        data = {key: value for key, value in data.items() if key != "organization"}
    # The dataset form read an empty license as none, which API clients relied on to remove
    # it, where `patch()` refuses a blank reference.
    if data.get("license") == "":
        data = {**data, "license": None}
    # The dataset form left the resources as they were for an empty list: cdata publishes a
    # new dataset by sending back its creation response, read before its files were uploaded.
    if "resources" not in data or data["resources"] == []:
        return {key: value for key, value in data.items() if key != "resources"}
    items = data["resources"]
    if not isinstance(items, list):
        raise FieldValidationError(_("Expected a list"), field="resources")
    existing = {resource.id: resource for resource in dataset.resources}
    resources = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise mongoengine.errors.ValidationError(
                f"Invalid resource at index {index}",
                errors={"resources": {str(index): _("Expected an object")}},
            )
        try:
            resources.append(nested_resource(dataset, existing, item))
        except mongoengine.errors.ValidationError as error:
            # Says which resource of the payload is invalid.
            raise mongoengine.errors.ValidationError(
                f"Invalid resource at index {index}",
                errors={"resources": {str(index): error.errors}},
            )
    dataset.resources = resources
    return {key: value for key, value in data.items() if key != "resources"}


def nested_resource(dataset: Dataset, existing: dict[UUID, Resource], item: dict) -> Resource:
    """The resource a dataset payload item describes, updated or created from it.

    The submitted id is only read, to find the existing resource: a new resource always
    gets a server-generated id. Resource ids are resolved globally by `/datasets/r/<id>`,
    so honouring a client-chosen one would let anyone squat another dataset's permalink.
    """
    submitted_id = item.get("id")
    # The dataset form read a JSON list holding the id as its first value, as WTForms reads
    # a multi-valued form field.
    if isinstance(submitted_id, list):
        submitted_id = submitted_id[0] if submitted_id else None
    resource = None
    if submitted_id is not None:
        try:
            resource = existing.get(UUID(str(submitted_id)))
        except ValueError:
            raise FieldValidationError(_("Invalid resource identifier"), field="id")
    if resource is None:
        # Created as by the resources endpoint, which only creates links.
        resource = Resource(type="other")
        patch(resource, resource_input(resource, item, dataset=dataset))
        if resource.filetype != "remote":
            raise FieldValidationError(
                _("Only remote resources can be created without an upload"), field="filetype"
            )
    else:
        patch(resource, resource_input(resource, item, dataset=dataset))
    resource.validate()
    return resource


def extras_input(
    document: Dataset | Resource | CommunityResource, data: dict, *, dataset: Dataset | None
) -> dict:
    """The payload with the extras that may be written on `document`.

    Clients send back the extras they read: the platform-reserved ones they cannot write
    are dropped from their payload, and the stored ones kept. The rights on the extras of a
    dataset and its resources come from `dataset`, None for a community resource.
    """
    if "extras" not in data:
        return data
    if data["extras"] is not None and not isinstance(data["extras"], dict):
        raise FieldValidationError(_("Expected an object"), field="extras")
    # A null `extras` clears the extras the client may write, not the reserved ones.
    payload = data["extras"] or {}

    def can_write(pattern):
        if dataset is None:
            return Access(document, Action.COMMUNITY_EXTRAS).can()
        return Access(dataset, type(document).extras.reserved[pattern]).can()

    merged = type(document).extras.merge_input(document.extras or {}, payload, can_write)
    # Only the values the caller sent are parsed: the stored ones are already typed.
    sent = {key: value for key, value in merged.items() if value is payload.get(key)}
    return {**data, "extras": merged | parse_extras(type(document).extras, sent)}


def parse_extras(extras_field: MongoExtrasField, extras: dict) -> dict:
    """Read the registered extras of a JSON payload as the resource forms did.

    A string is parsed as the registered type, as WTForms reads a form value: `"false"`
    is `False`, `"200"` is `200`, a date string is a datetime.
    """
    parsed = {}
    errors = {}
    for key, value in extras.items():
        form_field = FormExtrasField.KNOWN_TYPES.get(extras_field.registered.get(key))
        if form_field is None:
            parsed[key] = value
            continue
        try:
            parsed[key] = field_parse(form_field, value)
        except (validators.ValidationError, ValueError) as e:
            errors[key] = f'{getattr(e, "message", str(e))} ("{value}")'
    if errors:
        raise mongoengine.errors.ValidationError("Invalid extras", errors={"extras": errors})
    return parsed


def assign_community_owner(community: CommunityResource) -> None:
    if community.organization:
        # Both fields end up written when an organization is given: an upload first makes
        # the uploading user the owner, and a client moving the resource to an
        # organization echoes back the user it read (see
        # `only_creation_or_first_organization`). `Owned.clean` only clears a field
        # left unwritten.
        community.owner = None


def check_created_without_upload(resource: Resource | CommunityResource) -> None:
    # Only an upload makes a hosted file: a resource created from a payload is a link.
    if resource.filetype != "remote":
        api.abort(
            400, errors={"filetype": _("Only remote resources can be created without an upload")}
        )


@ns.route("/<dataset:dataset>/resources/", endpoint="resources")
class ResourcesAPI(API):
    @api.require("dataset", Action.CREATE_RESOURCE)
    @api.doc("create_resource", **common_doc, responses={400: "Validation error"})
    @api.expect(Resource.__write_fields__)
    @api.marshal_with(Resource.__read_fields__, code=201)
    def post(self, dataset):
        """Create a new resource for a given dataset"""
        # Resources created through the API are of type "other" unless told otherwise,
        # unlike the "main" default of the model that harvesters rely on.
        resource = Resource(type="other")
        patch(resource, resource_input(resource, api.json_payload(), dataset=dataset))
        check_created_without_upload(resource)
        dataset.add_resource(resource)
        return resource, 201

    @api.require("dataset", Action.REORDER_RESOURCES)
    @api.doc("update_resources", **common_doc, responses={400: "Validation error"})
    # The read model documents the `id` each resource must carry to be reordered.
    @api.expect([Resource.__read_fields__])
    @api.marshal_list_with(Resource.__read_fields__)
    def put(self, dataset):
        """Reorder resources"""
        resources = request.json
        if len(dataset.resources) != len(resources):
            api.abort(
                400,
                f"All resources must be reordered, you provided {len(resources)} "
                f"out of {len(dataset.resources)}",
            )
        if any(isinstance(r, dict) and "id" not in r for r in resources):
            api.abort(400, "Each resource must have an 'id' field")
        existing = {str(resource.id): resource for resource in dataset.resources}
        if {r["id"] if isinstance(r, dict) else r for r in resources} != existing.keys():
            api.abort(400, f"Resource ids must match existing ones in dataset, ie: {set(existing)}")
        reordered = []
        for index, item in enumerate(resources):
            if isinstance(item, dict):
                resource = existing[item["id"]]
                try:
                    before = resource.to_mongo()
                    patch(resource, resource_input(resource, item, dataset=dataset))
                    check_resource_change(dataset, before, resource.to_mongo())
                    resource.validate()
                except mongoengine.errors.ValidationError as error:
                    # Says which resource of the payload is invalid.
                    raise mongoengine.errors.ValidationError(
                        f"Invalid resource at index {index}",
                        errors={"resources": {str(index): error.errors}},
                    )
            else:
                resource = existing[item]
            reordered.append(resource)
        dataset.resources = reordered
        dataset.save()
        return dataset.resources, 200


resource_upload_parser = upload_parser.copy()
resource_upload_parser.add_argument(
    "metadata",
    type=str,
    location="form",
    help="The resource fields as a JSON object, as the resource update takes them, saved "
    "with the file in the same request. A chunked upload sends them with the request "
    "assembling the parts. The fields describing the file "
    f"({', '.join(HOSTED_RESOURCE_PROTECTED_FIELDS)}) are computed from it: values sent "
    "for them are ignored, and the filetype can only be 'file'. Without a title key, a "
    "new resource takes the file name and a re-uploaded one keeps its title (a re-upload "
    "without metadata titles it with the file name); an empty title is refused.",
)


def delete_stored_file(fs_filename: str) -> None:
    """Delete a file no resource references, without changing what the request answers"""
    try:
        storages.resources.delete(fs_filename)
    except Exception:
        log.exception(f"Could not delete the unreferenced stored file {fs_filename}")


class UploadMixin:
    def parse_metadata(self) -> dict | None:
        """The resource fields sent with the file, parsed before the file is stored"""
        # The parser only reads form fields: metadata sent as a file part (a browser Blob,
        # `curl -F metadata=@…`) would be dropped without a word.
        if "metadata" in request.files:
            api.abort(400, errors={"metadata": _("Expecting a form field, not a file")})
        raw = request.form.get("metadata")
        if raw is None:
            return None
        try:
            metadata = json.loads(raw)
        except (ValueError, RecursionError):
            metadata = None
        if not isinstance(metadata, dict):
            api.abort(400, errors={"metadata": _("Expecting a JSON object")})
        # `only_creation` only rejects updates: on a new resource, this is
        # what keeps a hosted file from being recorded as a link. On a re-upload, it
        # would answer that the filetype cannot change, while turning a link into a
        # hosted file is precisely what the upload does.
        if metadata.get("filetype", "file") != "file":
            api.abort(
                400,
                errors={
                    "filetype": _(
                        "An upload always makes a hosted file: filetype can only be 'file'"
                    )
                },
            )
        return metadata

    @contextmanager
    def dropping_file_on_error(self, fs_filename: str):
        """Delete the file just stored when building what will reference it fails.

        Only wraps what runs before the resource is written: once written, it references
        the file, and a later failure (a signal receiver, the task broker) must not leave
        it pointing at a deleted one.
        """
        try:
            yield
        except Exception:
            delete_stored_file(fs_filename)
            raise

    def handle_upload(self, dataset, resource_id):
        # The resource id keeps apart two uploads of the same file name in the same
        # dataset at the same second, which would otherwise share their key.
        prefix = "/".join(
            (dataset.slug, str(resource_id), datetime.now(UTC).strftime("%Y%m%d-%H%M%S"))
        )
        infos = handle_upload(storages.resources, prefix)
        if "html" in infos["mime"]:
            delete_stored_file(infos["fs_filename"])
            api.abort(415, "Incorrect file content type: HTML")
        infos["title"] = os.path.basename(infos["filename"])
        infos["checksum"] = Checksum(type=CHECKSUM_TYPE, value=infos.pop(CHECKSUM_TYPE))
        infos["filesize"] = infos.pop("size")
        # Uploading onto a remote resource is how it becomes a hosted file: the
        # filetype cannot be changed by any metadata update.
        infos["filetype"] = "file"
        del infos["filename"]
        return infos


@ns.route("/<dataset:dataset>/upload/", endpoint="upload_new_dataset_resource")
@api.doc(**common_doc)
class UploadNewDatasetResource(UploadMixin, API):
    @api.require("dataset", Action.CREATE_RESOURCE)
    @api.doc(
        "upload_new_dataset_resource",
        responses={415: "Incorrect file content type", 400: "Upload error"},
    )
    @api.expect(resource_upload_parser)
    @api.marshal_with(upload_fields, code=201)
    def post(self, dataset):
        """Upload a file for a new dataset resource"""
        metadata = self.parse_metadata()
        resource_id = uuid4()
        infos = self.handle_upload(dataset, resource_id)
        with self.dropping_file_on_error(infos["fs_filename"]):
            resource = Resource(id=resource_id, **infos)
            if metadata is not None:
                patch(resource, resource_input(resource, metadata, dataset=dataset))
            resource.validate()
        dataset.add_resource(resource)
        return resource, 201


@ns.route("/<dataset:dataset>/upload/community/", endpoint="upload_new_community_resource")
@api.doc(**common_doc)
class UploadNewCommunityResources(UploadMixin, API):
    @api.require(current_user, Action.CREATE_COMMUNITY)
    @api.doc(
        "upload_new_community_resource",
        responses={415: "Incorrect file content type", 400: "Upload error"},
    )
    @api.expect(resource_upload_parser)
    @api.marshal_with(upload_community_fields, code=201)
    def post(self, dataset):
        """Upload a new community resource"""
        metadata = self.parse_metadata()
        community_resource_id = uuid4()
        infos = self.handle_upload(dataset, community_resource_id)
        infos["dataset"] = dataset
        with self.dropping_file_on_error(infos["fs_filename"]):
            community_resource = CommunityResource(id=community_resource_id, **infos)
            if metadata is not None:
                patch(
                    community_resource, resource_input(community_resource, metadata, dataset=None)
                )
                if community_resource.dataset != dataset:
                    api.abort(
                        400, errors={"dataset": _("The dataset must be the one of the upload URL")}
                    )
            community_resource.owner = None if community_resource.organization else current_user()
            community_resource.validate()
        community_resource.save(force_insert=True)
        return community_resource, 201


class ResourceMixin:
    def get_resource_or_404(self, dataset, id):
        resource = get_by(dataset.resources, id=id)
        if not resource:
            api.abort(404, "Resource does not exist")
        return resource


@ns.route(
    "/<dataset:dataset>/resources/<uuid:rid>/upload/",
    endpoint="upload_dataset_resource",
    doc=common_doc,
)
@api.param("rid", "The resource unique identifier")
class UploadDatasetResource(ResourceMixin, UploadMixin, API):
    @api.require("dataset", Action.REPLACE_RESOURCE)
    @api.doc(
        "upload_dataset_resource",
        responses={415: "Incorrect file content type", 400: "Upload error"},
    )
    @api.expect(resource_upload_parser)
    @api.marshal_with(upload_fields)
    def post(self, dataset, rid):
        """Upload a file related to a given resource on a given dataset"""
        resource = self.get_resource_or_404(dataset, rid)
        metadata = self.parse_metadata()
        if metadata:
            dataset.permissions["update_resource_metadata"].test()
        fs_filename_to_remove = resource.fs_filename
        infos = self.handle_upload(dataset, resource.id)
        if metadata is not None or not dataset.permissions["update_resource_metadata"].can():
            # A filename can supply a title only for uploaders allowed to edit metadata.
            # With explicit metadata the caller controls whether the title changes.
            del infos["title"]
        with self.dropping_file_on_error(infos["fs_filename"]):
            for k, v in infos.items():
                resource[k] = v
            if metadata is not None:
                patch(resource, resource_input(resource, metadata, dataset=dataset))
            resource.validate()
        dataset.update_resource(resource)
        if fs_filename_to_remove is not None:
            delete_stored_file(fs_filename_to_remove)
        return resource


@ns.route(
    "/community_resources/<crid:community>/upload/",
    endpoint="upload_community_resource",
    doc=common_doc,
)
@api.param("community", "The community resource unique identifier")
class ReuploadCommunityResource(ResourceMixin, UploadMixin, API):
    @api.require("community", Action.UPDATE_COMMUNITY)
    @api.doc(
        "upload_community_resource",
        responses={415: "Incorrect file content type", 400: "Upload error"},
    )
    @api.expect(resource_upload_parser)
    @api.marshal_with(upload_community_fields)
    def post(self, community):
        """Update the file related to a given community resource"""
        metadata = self.parse_metadata()
        fs_filename_to_remove = community.fs_filename
        infos = self.handle_upload(community.dataset, community.id)
        if metadata is not None:
            # Same as the re-upload of a dataset resource.
            del infos["title"]
        with self.dropping_file_on_error(infos["fs_filename"]):
            for k, v in infos.items():
                community[k] = v
            if metadata is not None:
                patch(community, resource_input(community, metadata, dataset=None))
                assign_community_owner(community)
            community.validate()
        try:
            # Without a condition, save() upserts: a community resource deleted during
            # its upload would come back as a document holding only the new file.
            community.save(save_condition={"id": community.id})
        except mongoengine.errors.SaveConditionError:
            delete_stored_file(infos["fs_filename"])
            api.abort(404, "Community resource does not exist")
        if fs_filename_to_remove is not None:
            delete_stored_file(fs_filename_to_remove)
        return community


@ns.route("/<dataset:dataset>/resources/<uuid:rid>/", endpoint="resource", doc=common_doc)
@api.param("rid", "The resource unique identifier")
class ResourceAPI(ResourceMixin, API):
    @api.doc("get_resource")
    @api.marshal_with(Resource.__read_fields__)
    def get(self, dataset, rid):
        """Get a resource given its identifier"""
        if not dataset.permissions["read"].can():
            if not dataset.private and dataset.deleted:
                api.abort(410, "Dataset has been deleted")
            api.abort(404)
        resource = self.get_resource_or_404(dataset, rid)
        return resource

    @api.require("dataset", Action.UPDATE_RESOURCE, Action.REPLACE_RESOURCE)
    @api.doc("update_resource", responses={400: "Validation error"})
    @api.expect(Resource.__write_fields__)
    @api.marshal_with(Resource.__read_fields__)
    def put(self, dataset, rid):
        """Update a given resource on a given dataset"""
        resource = self.get_resource_or_404(dataset, rid)
        before = resource.to_mongo()
        patch(resource, resource_input(resource, api.json_payload(), dataset=dataset))
        check_resource_change(dataset, before, resource.to_mongo())
        resource.last_modified_internal = datetime.now(UTC)
        resource.validate()
        dataset.update_resource(resource)
        return resource

    @api.require("dataset", Action.DELETE_RESOURCE)
    @api.doc("delete_resource")
    def delete(self, dataset, rid):
        """Delete a given resource on a given dataset"""
        resource = self.get_resource_or_404(dataset, rid)
        dataset.remove_resource(resource)
        return "", 204


@ns.route(
    "/<dataset:dataset>/resources/<uuid:rid>/analysis/",
    endpoint="resource_analysis",
    doc=common_doc,
)
@api.param("rid", "The resource unique identifier")
class ResourceAnalysisAPI(ResourceMixin, API):
    @api.require("dataset", Action.ANALYZE)
    @api.doc("force_resource_analysis")
    @api.response(202, "Analysis queued")
    @api.response(502, "The analyser failed or could not reach the resource")
    @api.response(503, "No resources analyser configured")
    def post(self, dataset, rid):
        """Force the resources analyser to check and analyse a resource again"""
        resource = self.get_resource_or_404(dataset, rid)
        if not analyser_enabled():
            api.abort(503, "No resources analyser configured")
        try:
            # Hydra only probes the resource (HEAD, GET and CORS requests, 5 s each) before
            # answering, the download and the analysis itself are queued on its side.
            r = http_session().post(
                f"{current_app.config['RESOURCES_ANALYSER_URI']}/api/checks",
                json={"resource_id": str(resource.id), "force_analysis": True},
                headers=analyser_headers(),
                timeout=20,
            )
            r.raise_for_status()
        except requests.RequestException as e:
            api.abort(502, f"The resources analyser failed: {e}")
        # Hydra answers with the check it just made, and only queues the analysis when
        # the resource answered: a timeout or an error means nothing will be analysed.
        check = r.json()
        if check["timeout"]:
            api.abort(502, "The resource did not answer in time, it will not be analysed")
        if check["error"]:
            api.abort(
                502, f"The resource could not be reached, it will not be analysed: {check['error']}"
            )
        return "", 202


@ns.route("/community_resources/", endpoint="community_resources")
class CommunityResourcesAPI(API):
    @api.doc("list_community_resources")
    @api.expect(community_parser)
    @api.marshal_with(CommunityResource.__page_fields__)
    def get(self):
        """List all community resources"""
        args = community_parser.parse_args()
        community_resources = CommunityResource.objects
        if args["owner"]:
            community_resources = community_resources(owner=args["owner"])
        if args["dataset"]:
            community_resources = community_resources(dataset=args["dataset"])
        if args["organization"]:
            community_resources = community_resources(organization=args["organization"])
        return community_resources.order_by(args["sort"], "id").paginate(
            args["page"], args["page_size"]
        )

    @api.require(current_user, Action.CREATE_COMMUNITY)
    @api.doc("create_community_resource", responses={400: "Validation error"})
    @api.expect(CommunityResource.__write_fields__)
    @api.marshal_with(CommunityResource.__read_fields__, code=201)
    def post(self):
        """Create a new community resource"""
        # Same "other" default as the resources of a dataset created through the API.
        resource = CommunityResource(type="other")
        patch(resource, resource_input(resource, api.json_payload(), dataset=None))
        check_created_without_upload(resource)
        if not resource.organization:
            resource.owner = current_user()
        resource.last_modified_internal = datetime.now(UTC)
        resource.save()
        return resource, 201


@ns.route("/community_resources/<crid:community>/", endpoint="community_resource", doc=common_doc)
@api.param("community", "The community resource unique identifier")
class CommunityResourceAPI(API):
    @api.doc("retrieve_community_resource")
    @api.marshal_with(CommunityResource.__read_fields__)
    def get(self, community):
        """Retrieve a community resource given its identifier"""
        return community

    @api.require("community", Action.UPDATE_COMMUNITY)
    @api.doc("update_community_resource", responses={400: "Validation error"})
    @api.expect(CommunityResource.__write_fields__)
    @api.marshal_with(CommunityResource.__read_fields__)
    def put(self, community):
        """Update a given community resource"""
        patch(community, resource_input(community, api.json_payload(), dataset=None))
        assign_community_owner(community)
        community.last_modified_internal = datetime.now(UTC)
        community.save()
        return community

    @api.require("community", Action.DELETE_COMMUNITY)
    @api.doc("delete_community_resource")
    def delete(self, community):
        """Delete a given community resource"""
        # Deletes community resource's file from file storage
        if community.fs_filename is not None:
            storages.resources.delete(community.fs_filename)
        community.delete()
        return "", 204


@ns.route("/<id>/followers/", endpoint="dataset_followers")
@ns.doc(
    get={"id": "list_dataset_followers"},
    post={"id": "follow_dataset"},
    delete={"id": "unfollow_dataset"},
)
class DatasetFollowersAPI(FollowAPI):
    model = Dataset


suggest_parser = api.parser()
suggest_parser.add_argument(
    "q", help="The string to autocomplete/suggest", location="args", required=True
)
suggest_parser.add_argument(
    "size", type=int, help="The amount of suggestion to fetch", location="args", default=10
)


@ns.route("/suggest/", endpoint="suggest_datasets")
class DatasetSuggestAPI(API):
    @api.doc("suggest_datasets")
    @api.expect(suggest_parser)
    @api.marshal_with(dataset_suggestion_fields)
    def get(self):
        """Datasets suggest endpoint using mongoDB contains"""
        args = suggest_parser.parse_args()
        datasets_query = Dataset.objects(archived=None, deleted=None, private=False)
        datasets = datasets_query.filter(
            Q(title__icontains=args["q"]) | Q(acronym__icontains=args["q"])
        )
        return [
            {
                "id": dataset.id,
                "title": dataset.title,
                "acronym": dataset.acronym,
                "slug": dataset.slug,
                "image_url": (
                    dataset.organization.logo
                    if dataset.organization
                    else dataset.owner.avatar
                    if dataset.owner
                    else None
                ),
                "page": dataset.self_web_url(),
            }
            for dataset in datasets.order_by(SUGGEST_SORTING).limit(args["size"])
        ]


@ns.route("/suggest/formats/", endpoint="suggest_formats")
class FormatsSuggestAPI(API):
    @api.doc("suggest_formats")
    @api.expect(suggest_parser)
    def get(self):
        """Suggest file formats"""
        args = suggest_parser.parse_args()
        results = [
            {"text": i}
            for i in current_app.config["ALLOWED_RESOURCES_EXTENSIONS"]
            if args["q"] in i
        ]
        results = results[: args["size"]]
        return sorted(results, key=lambda o: len(o["text"]))


@ns.route("/suggest/mime/", endpoint="suggest_mime")
class MimesSuggestAPI(API):
    @api.doc("suggest_mime")
    @api.expect(suggest_parser)
    def get(self):
        """Suggest mime types"""
        args = suggest_parser.parse_args()
        results = [
            {"text": i} for i in current_app.config["ALLOWED_RESOURCES_MIMES"] if args["q"] in i
        ]
        results = results[: args["size"]]
        return sorted(results, key=lambda o: len(o["text"]))


@ns.route("/licenses/", endpoint="licenses")
class LicensesAPI(API):
    @api.doc("list_licenses")
    @api.marshal_list_with(license_fields)
    def get(self):
        """List all available licenses"""
        return list(License.objects)


@ns.route("/frequencies/", endpoint="dataset_frequencies")
class FrequenciesAPI(API):
    @api.doc("list_frequencies")
    @api.marshal_list_with(frequency_fields)
    def get(self):
        """List all available frequencies"""
        return [{"id": f.id, "label": f.label} for f in UpdateFrequency]


@ns.route("/extensions/", endpoint="allowed_extensions")
class AllowedExtensionsAPI(API):
    @api.doc("allowed_extensions")
    @api.response(200, "Success", [str])
    def get(self):
        """List all allowed resources extensions"""
        return sorted(current_app.config["ALLOWED_RESOURCES_EXTENSIONS"])


@ns.route("/resource_types/", endpoint="resource_types")
class ResourceTypesAPI(API):
    @api.doc("resource_types")
    @api.marshal_list_with(resource_type_fields)
    def get(self):
        """List all resource types"""
        return [{"id": id, "label": label} for id, label in RESOURCE_TYPES.items()]


@ns.route("/schemas/", endpoint="schemas")
class SchemasAPI(API):
    @api.doc("schemas")
    @api.marshal_list_with(catalog_schema_fields)
    def get(self):
        """List all available schemas"""
        try:
            # This method call is cached as it makes HTTP requests
            return ResourceSchema.assignable_schemas()
        except SchemasCacheUnavailableException:
            abort(503, description="No schemas in cache and endpoint unavailable")
        except SchemasCatalogNotFoundException:
            abort(404, description="Schema catalog endpoint was not found")
