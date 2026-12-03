from datetime import UTC, datetime
from types import SimpleNamespace

from flask import current_app, make_response, redirect, request, url_for
from mongoengine.queryset.visitor import Q
from werkzeug.datastructures import MultiDict

from udata.api import API, api, errors
from udata.api_fields import patch, patch_and_save
from udata.auth import admin_permission, current_user
from udata.core import csv
from udata.core.badges import api as badges_api
from udata.core.badges.models import Badge
from udata.core.contact_point.models import ContactPoint
from udata.core.dataservices.csv import DataserviceCsvAdapter
from udata.core.dataservices.models import Dataservice
from udata.core.dataservices.search import parse_dataservice_filters
from udata.core.dataset.api import DatasetApiParser, catalog_parser
from udata.core.dataset.api_fields import dataset_page_fields
from udata.core.dataset.csv import DatasetCsvAdapter, ResourcesCsvAdapter
from udata.core.dataset.models import Dataset
from udata.core.discussions.csv import DiscussionCsvAdapter
from udata.core.discussions.models import Discussion
from udata.core.followers.api import FollowAPI
from udata.core.legal.mails import add_send_legal_notice_argument, send_legal_notice_on_deletion
from udata.core.reuse.models import Reuse
from udata.core.storages import images
from udata.core.storages.api import (
    get_file_size,
    image_parser,
    parse_uploaded_image,
    uploaded_image_fields,
)
from udata.core.topic.models import Topic
from udata.mongo import db
from udata.mongo.errors import FieldValidationError
from udata.rdf import RDF_EXTENSIONS, graph_response, negociate_content
from udata.search import adapter_for, get_elastic_client

from .api_fields import (
    invite_fields,
    org_role_fields,
    org_suggestion_fields,
    refuse_membership_fields,
    request_fields,
)
from .assignment import Assignment
from .constants import (
    ASSIGNABLE_OBJECT_TYPES,
    BANNER_MAX_SIZE,
    DEFAULT_ROLE,
    ORG_ROLES,
)
from .models import Member, MembershipRequest, Organization
from .rdf import build_org_catalog
from .tasks import (
    notify_membership_invitation_canceled,
    notify_membership_request,
    notify_membership_response,
)

SUGGEST_SORTING = "-metrics.followers"


def resolve_assignment_subjects(raw_assignments, org):
    """Resolve raw {class, id} dicts into model instances belonging to org."""
    if not isinstance(raw_assignments, list) or not all(
        isinstance(raw, dict) for raw in raw_assignments
    ):
        raise FieldValidationError(
            field="assignments",
            message="Expected a list of {class, id} objects",
        )

    subjects = []
    for raw in raw_assignments:
        cls_name = raw.get("class")
        obj_id = raw.get("id")
        if cls_name not in ASSIGNABLE_OBJECT_TYPES:
            raise FieldValidationError(
                field="assignments", message=f"Invalid object class '{cls_name}'"
            )
        model_cls = db.resolve_model(cls_name)
        obj = model_cls.objects(id=obj_id).first()
        if not obj:
            raise FieldValidationError(
                field="assignments", message=f"{cls_name} '{obj_id}' not found"
            )
        if not hasattr(obj, "organization") or obj.organization != org:
            raise FieldValidationError(
                field="assignments",
                message=f"{cls_name} '{obj_id}' does not belong to this organization",
            )
        subjects.append(obj)
    return subjects


ns = api.namespace("organizations", "Organization related operations")

common_doc = {"params": {"org": "The organization ID or slug"}}


@ns.route("/", endpoint="organizations")
class OrganizationListAPI(API):
    """Organizations collection endpoint"""

    @api.doc("list_organizations")
    @api.expect(Organization.__index_parser__)
    @api.marshal_with(Organization.__page_fields__)
    def get(self):
        """List or search all organizations"""
        organizations = Organization.objects(deleted=None)
        return Organization.apply_pagination(Organization.apply_sort_filters(organizations))

    @api.secure
    @api.doc("create_organization", responses={400: "Validation error"})
    @api.expect(Organization.__write_fields__)
    @api.marshal_with(Organization.__read_fields__, code=201)
    def post(self):
        """Create a new organization"""
        organization = patch(Organization(), request)
        user = current_user._get_current_object()
        member = Member(user=user, role="admin")
        organization.members.append(member)
        organization.count_members()
        organization.save()
        return organization, 201


org_delete_parser = add_send_legal_notice_argument(api.parser())


@ns.route("/<org:org>/", endpoint="organization", doc=common_doc)
@api.response(404, "Organization not found")
@api.response(410, "Organization has been deleted")
class OrganizationAPI(API):
    @api.doc("get_organization")
    @api.marshal_with(Organization.__read_fields__)
    def get(self, org):
        """Get a organization given its identifier"""
        if org.deleted and not org.permissions["private"].can():
            api.abort(410, "Organization has been deleted")
        return org

    @api.secure
    @api.doc("update_organization")
    @api.expect(Organization.__write_fields__)
    @api.marshal_with(Organization.__read_fields__)
    @api.response(400, errors.VALIDATION_ERROR)
    @api.response(410, "Organization has been deleted")
    def put(self, org):
        """
        Update a organization given its identifier

        :raises PermissionDenied:
        """
        request_deleted = api.json_payload().get("deleted", True)
        if org.deleted and request_deleted is not None:
            api.abort(410, "Organization has been deleted")
        org.permissions["edit"].test()
        return patch_and_save(org, request)

    @api.secure
    @api.doc("delete_organization")
    @api.expect(org_delete_parser)
    @api.response(204, "Organization deleted")
    def delete(self, org):
        """Delete a organization given its identifier"""
        args = org_delete_parser.parse_args()
        if org.deleted:
            api.abort(410, "Organization has been deleted")
        org.permissions["delete"].test()
        send_legal_notice_on_deletion(org, args)

        org.deleted = datetime.now(UTC)
        org.save()
        return "", 204


@ns.route("/<org:org>/datasets.csv", endpoint="organization_datasets_csv", doc=common_doc)
@api.response(404, "Organization not found")
@api.response(410, "Organization has been deleted")
class DatasetsCsvAPI(API):
    def get(self, org):
        datasets = Dataset.objects(organization=str(org.id)).visible()
        adapter = DatasetCsvAdapter(datasets)
        return csv.stream(adapter, f"{org.slug}-datasets")


@ns.route("/<org:org>/dataservices.csv", endpoint="organization_dataservices_csv")
@api.response(404, "Organization not found")
@api.response(410, "Organization has been deleted")
class DataservicesCsv(API):
    def get(self, org):
        dataservices = Dataservice.objects(organization=str(org.id)).visible()
        adapter = DataserviceCsvAdapter(dataservices)
        return csv.stream(adapter, f"{org.slug}-dataservices")


@ns.route("/<org:org>/discussions.csv", endpoint="organization_discussions_csv", doc=common_doc)
@api.response(404, "Organization not found")
@api.response(410, "Organization has been deleted")
class DiscussionsCsvAPI(API):
    def get(self, org):
        datasets = Dataset.objects.filter(organization=str(org.id))
        # select_related allows us to dereference subject Referencefield  as efficiently as possible
        discussions = Discussion.objects.filter(subject__in=datasets).select_related()
        adapter = DiscussionCsvAdapter(discussions)
        return csv.stream(adapter, f"{org.slug}-discussions")


@ns.route(
    "/<org:org>/datasets-resources.csv",
    endpoint="organization_datasets_resources_csv",
    doc=common_doc,
)
@api.response(404, "Organization not found")
@api.response(410, "Organization has been deleted")
class DatasetsResourcesCsvAPI(API):
    def get(self, org):
        datasets = Dataset.objects(organization=str(org.id)).visible()
        adapter = ResourcesCsvAdapter(datasets)
        return csv.stream(adapter, f"{org.slug}-datasets-resources")


@ns.route("/<org:org>/catalog", endpoint="organization_rdf", doc=common_doc)
@api.response(404, "Organization not found")
@api.response(410, "Organization has been deleted")
class OrganizationRdfAPI(API):
    @api.doc("rdf_organization")
    @api.expect(catalog_parser)
    def get(self, org):
        _format = RDF_EXTENSIONS[negociate_content()]
        # We sanitize the args used as kwargs in url_for
        params = catalog_parser.parse_args()
        url = url_for("api.organization_rdf_format", org=org.id, _format=_format, **params)
        return redirect(url)


@ns.route("/<org:org>/catalog.<_format>", endpoint="organization_rdf_format", doc=common_doc)
@api.response(404, "Organization not found")
@api.response(410, "Organization has been deleted")
class OrganizationRdfFormatAPI(API):
    @api.doc("rdf_organization_format")
    @api.expect(catalog_parser)
    def get(self, org, _format):
        if org.deleted:
            api.abort(410)
        params = catalog_parser.parse_args()
        datasets = DatasetApiParser.parse_filters(
            Dataset.objects(organization=org).visible(), params
        )
        datasets = datasets.paginate(params["page"], params["page_size"])
        dataservices = parse_dataservice_filters(
            Dataservice.objects(organization=org).visible(), params
        )
        dataservices = dataservices.filter_by_dataset_pagination(datasets, params["page"])
        catalog = build_org_catalog(org, datasets, dataservices, _format=_format, **params)
        # bypass flask-restplus make_response, since graph_response
        # is handling the content negociation directly
        return make_response(*graph_response(catalog, _format))


@ns.route("/badges/", endpoint="available_organization_badges")
class AvailableOrganizationBadgesAPI(API):
    @api.doc("available_organization_badges")
    def get(self):
        """List all available organization badges and their labels"""
        return Organization.available_badges()


@ns.route("/<org:org>/badges/", endpoint="organization_badges")
class OrganizationBadgesAPI(API):
    @api.doc("add_organization_badge", **common_doc)
    @api.expect(Badge.__write_fields__)
    @api.marshal_with(Badge.__read_fields__)
    @api.secure(admin_permission)
    def post(self, org):
        """Create a new badge for a given organization"""
        return badges_api.add(org)


@ns.route("/<org:org>/badges/<badge_kind>/", endpoint="organization_badge")
class OrganizationBadgeAPI(API):
    @api.doc("delete_organization_badge", **common_doc)
    @api.secure(admin_permission)
    def delete(self, org, badge_kind):
        """Delete a badge for a given organization"""
        return badges_api.remove(org, badge_kind)


contact_point_parser = ContactPoint.__index_parser__


@ns.route("/<org:org>/contacts/", endpoint="org_contact_points")
class OrgContactAPI(API):
    @api.doc("get_organization_contact_point")
    @api.expect(contact_point_parser)
    @api.marshal_with(ContactPoint.__page_fields__)
    def get(self, org):
        """List all organization contact points"""
        args = contact_point_parser.parse_args()
        contact_points = ContactPoint.objects.owned_by(org)
        return contact_points.paginate(args["page"], args["page_size"])


suggest_parser = api.parser()
suggest_parser.add_argument(
    "q", help="The string to autocomplete/suggest", location="args", required=True
)
suggest_parser.add_argument(
    "size", type=int, help="The amount of suggestion to fetch", location="args", default=10
)


@ns.route("/<org:org>/contacts/suggest/", endpoint="suggest_org_contact_points")
class ContactPointSuggestAPI(API):
    @api.doc("suggest_org_contact_points")
    @api.expect(suggest_parser)
    @api.marshal_list_with(ContactPoint.__read_fields__)
    def get(self, org):
        """Contact points suggest endpoint using mongoDB contains"""
        args = suggest_parser.parse_args()
        contact_points = ContactPoint.objects(
            Q(name__icontains=args["q"])
            | Q(email__icontains=args["q"])
            | Q(contact_form__icontains=args["q"])
        ).owned_by(org)
        return list(contact_points.limit(args["size"]))


requests_parser = api.parser()
requests_parser.add_argument(
    "status", type=str, help="If provided, only return requests in a given status", location="args"
)
requests_parser.add_argument(
    "user", type=str, help="If provided, only return requests for this user", location="args"
)


@ns.route("/<org:org>/membership/", endpoint="request_membership", doc=common_doc)
class MembershipRequestAPI(API):
    @api.secure
    @api.doc("list_membership_requests")
    @api.expect(requests_parser)
    @api.response(403, "Not Authorized")
    @api.marshal_list_with(request_fields)
    def get(self, org):
        """List membership requests for a given organization"""
        args = requests_parser.parse_args()
        if args["user"]:
            if not current_user.is_authenticated or (
                str(current_user.id) != args["user"] and not org.permissions["members"].can()
            ):
                api.abort(
                    403,
                    "You can only access your own membership requests or the one of your organizations.",
                )
            # Email invitations have no user attached, hence the `is not None` guard.
            requests = [
                r for r in org.requests if r.user is not None and str(r.user.id) == args["user"]
            ]
            if args["status"]:
                return [r for r in requests if r.status == args["status"]]
            return requests
        org.permissions["members"].test()
        if args["status"]:
            return [r for r in org.requests if r.status == args["status"]]
        else:
            return org.requests

    @api.secure
    @api.response(400, "Already a member of or invited to this organization")
    @api.expect(MembershipRequest.__write_fields__)
    @api.marshal_with(request_fields)
    def post(self, org):
        """Apply for membership to a given organization."""
        user = current_user._get_current_object()
        if org.is_member(user):
            api.abort(400, "You are already a member of this organization")
        membership_request = org.pending_request(user)
        if membership_request and membership_request.kind == "invitation":
            api.abort(400, "You are already invited to this organization, accept the invitation")
        code = 200 if membership_request else 201

        if membership_request:
            patch(membership_request, request)
        else:
            membership_request = patch(MembershipRequest(user=user), request)

        if code == 200:
            org.save()
            # Updating a pending request creates nothing, so `after_create` does not
            # fire: the admins are pinged from here instead.
            notify_membership_request.delay(str(org.id), str(membership_request.id))
        else:
            org.add_membership_request(membership_request)

        return membership_request, code


class MembershipAPI(API):
    def get_or_404(self, org, id):
        for membership_request in org.requests:
            if membership_request.id == id:
                return membership_request
        api.abort(404, "Unknown membership request id")


@ns.route("/<org:org>/membership/<uuid:id>/accept/", endpoint="accept_membership")
class MembershipAcceptAPI(MembershipAPI):
    @api.secure
    @api.doc("accept_membership", **common_doc)
    @api.marshal_with(Member.__read_fields__)
    def post(self, org, id):
        """Accept user membership to a given organization."""
        org.permissions["members"].test()
        membership_request = self.get_or_404(org, id)

        if membership_request.kind == "invitation":
            api.abort(400, "Use the cancel endpoint for invitations")

        if org.is_member(membership_request.user):
            return org.member(membership_request.user), 409

        member = org.accept_membership_request(
            membership_request, handled_by=current_user._get_current_object()
        )

        notify_membership_response.delay(str(org.id), str(membership_request.id))

        return member


@ns.route("/<org:org>/membership/<uuid:id>/refuse/", endpoint="refuse_membership")
class MembershipRefuseAPI(MembershipAPI):
    @api.secure
    @api.expect(refuse_membership_fields)
    @api.doc("refuse_membership", **common_doc)
    def post(self, org, id):
        """Refuse user membership to a given organization."""
        org.permissions["members"].test()
        membership_request = self.get_or_404(org, id)

        if membership_request.kind == "invitation":
            api.abort(400, "Use the cancel endpoint for invitations")

        # TODO: use patch() here. Currently blocked because the API payload uses
        # "comment" but the model field is "refusal_comment" — patch() would set
        # the wrong field. Requires changing the API contract to use "refusal_comment".
        comment = api.json_payload().get("comment")

        membership_request.status = "refused"
        membership_request.handled_by = current_user._get_current_object()
        membership_request.handled_on = datetime.now(UTC)
        membership_request.refusal_comment = comment or None

        org.save()
        MembershipRequest.after_handle.send(membership_request, org=org)

        notify_membership_response.delay(str(org.id), str(membership_request.id))

        return {}, 200


@ns.route("/<org:org>/membership/<uuid:id>/cancel/", endpoint="cancel_membership")
class MembershipCancelAPI(MembershipAPI):
    @api.secure
    @api.doc("cancel_membership", **common_doc)
    @api.response(400, "Membership request is not pending")
    def post(self, org, id):
        """Cancel a pending invitation for a given organization."""
        org.permissions["members"].test()
        membership_request = self.get_or_404(org, id)

        if membership_request.kind != "invitation":
            api.abort(400, "Only invitations can be canceled")

        if membership_request.status != "pending":
            api.abort(400, "Only pending invitations can be canceled")

        membership_request.status = "canceled"
        membership_request.handled_by = current_user._get_current_object()
        membership_request.handled_on = datetime.now(UTC)

        org.save()
        MembershipRequest.after_handle.send(membership_request, org=org)

        notify_membership_invitation_canceled.delay(str(org.id), str(membership_request.id))

        return {}, 200


@ns.route("/<org:org>/member/", endpoint="invite_member", doc=common_doc)
class MemberInviteAPI(API):
    @api.secure
    @api.expect(invite_fields)
    @api.marshal_with(request_fields, code=201)
    @api.doc("invite_organization_member")
    @api.response(403, "Not Authorized")
    @api.response(400, "Bad Request")
    def post(self, org):
        """Invite a user or email to join the organization."""
        from udata.core.user.models import User

        org.permissions["members"].test()
        data = api.json_payload()

        user_id = data.get("user")
        user = None
        if user_id:
            user = User.objects(id=user_id).first()
            if not user:
                raise FieldValidationError(field="user", message=f"Unknown user '{user_id}'")

        # Resolve assignment references from request payload
        raw_assignments = data.get("assignments") or []
        assignment_subjects = resolve_assignment_subjects(raw_assignments, org)

        invitation = org.create_invitation(
            invited_by=current_user._get_current_object(),
            user=user,
            email=data.get("email"),
            role=data.get("role") or DEFAULT_ROLE,
            comment=data.get("comment"),
            assignment_subjects=assignment_subjects,
        )

        return invitation, 201


@ns.route("/<org:org>/member/<user:user>/", endpoint="member", doc=common_doc)
class MemberAPI(API):
    @api.secure
    @api.expect(Member.__write_fields__)
    @api.marshal_with(Member.__read_fields__)
    @api.doc("update_organization_member", responses={403: "Not Authorized"})
    def put(self, org, user):
        """Update member status into a given organization."""
        org.permissions["members"].test()
        member = org.member(user)
        if not member:
            api.abort(404)
        old_role = member.role
        patch(member, request)
        org.save()

        if old_role == "partial_editor" and member.role != "partial_editor":
            Assignment.objects(user=user, organization=org).delete()

        return member

    @api.secure
    @api.doc("delete_organization_member", responses={403: "Not Authorized"})
    def delete(self, org, user):
        """Delete member from an organization"""
        org.permissions["members"].test()
        member = org.member(user)
        if member:
            Organization.objects(id=org.id).update_one(pull__members=member)
            Assignment.objects(user=user, organization=org).delete()
            org.reload()
            org.count_members()
            return "", 204
        else:
            api.abort(404)


@ns.route("/<org:org>/assignments/", endpoint="organization_assignments", doc=common_doc)
class AssignmentListAPI(API):
    @api.secure
    @api.doc("list_organization_assignments")
    @api.marshal_list_with(Assignment.__read_fields__)
    def get(self, org):
        """List assignments for this organization"""
        org.permissions["members"].test()
        return list(Assignment.objects(organization=org))


@ns.route(
    "/<org:org>/member/<user:user>/assignments/",
    endpoint="member_assignments",
    doc=common_doc,
)
class MemberAssignmentsAPI(API):
    @api.secure
    @api.doc("sync_member_assignments", responses={403: "Not Authorized"})
    @api.marshal_list_with(Assignment.__read_fields__)
    def put(self, org, user):
        """Sync assignments for a partial_editor member.

        Replaces all current assignments with the provided list.
        """
        org.permissions["members"].test()

        member = org.member(user)
        if not member or member.role != "partial_editor":
            api.abort(400, "User must be a partial_editor member of this organization")

        desired_subjects = resolve_assignment_subjects(request.json or [], org)

        current = list(Assignment.objects(user=user, organization=org))
        current_by_subject = {(a.subject.__class__.__name__, str(a.subject.id)): a for a in current}
        desired_keys = {(s.__class__.__name__, str(s.id)) for s in desired_subjects}

        # Delete removed
        for key, assignment in current_by_subject.items():
            if key not in desired_keys:
                assignment.delete()

        # Create new
        for subject in desired_subjects:
            key = (subject.__class__.__name__, str(subject.id))
            if key not in current_by_subject:
                Assignment(user=user, organization=org, subject=subject).save()

        return list(Assignment.objects(user=user, organization=org))


@ns.route("/<id>/followers/", endpoint="organization_followers")
@ns.doc(
    get={"id": "list_organization_followers"},
    post={"id": "follow_organization"},
    delete={"id": "unfollow_organization"},
)
class FollowOrgAPI(FollowAPI):
    model = Organization


# Models whose search index can back an organization suggest count (count_for=...).
COUNT_FOR_MODELS = {"dataset": Dataset, "reuse": Reuse, "dataservice": Dataservice}
# Prefix namespacing the count-context filters from the suggest's own params: the suggest
# `q` is an organization name, while `count_filter.q` is the dataset/reuse/... full-text
# query the count is scoped to (e.g. count_filter.tag=transport).
COUNT_FILTER_PREFIX = "count_filter."


def org_suggestion(org):
    return {
        "id": org.id,
        "name": org.name,
        "acronym": org.acronym,
        "slug": org.slug,
        "image_url": org.logo,
        "page": org.self_web_url(),
    }


org_suggest_parser = suggest_parser.copy()
org_suggest_parser.add_argument(
    "count_for",
    type=str,
    choices=list(COUNT_FOR_MODELS),
    location="args",
    help=(
        "Annotate each suggestion with the number of matching objects of this kind "
        "(dataset, reuse or dataservice), counted in the search index and scoped by the "
        f"`{COUNT_FILTER_PREFIX}*` params (e.g. {COUNT_FILTER_PREFIX}tag=transport). "
        "Empty organizations are pushed to the end, the follower ranking is kept."
    ),
)
org_suggest_parser.add_argument(
    "topic",
    type=str,
    location="args",
    help=(
        "Restrict suggestions to organizations owning an object in this topic (an object "
        "of `count_for`'s kind when set, any kind otherwise). Usable without `count_for`."
    ),
)
org_suggest_parser.add_argument(
    "count_facet_ids",
    action="split",
    location="args",
    help=(
        "Organization ids of the current search facet. They are always kept as candidates "
        "so the organizations that actually have results show up even when they are not "
        "the most followed."
    ),
)


def topic_organization_ids(topic, count_for=None):
    """Ids of organizations owning an element of this topic (its universe).

    With ``count_for`` the universe is restricted to that element type; otherwise every
    element type is considered. `distinct` on the `organization` reference returns
    Organization documents, hence the mapping to their ids for an `id__in` filter.
    """
    models = [COUNT_FOR_MODELS[count_for]] if count_for else list(COUNT_FOR_MODELS.values())
    org_ids = set()
    for model in models:
        element_ids = topic.get_nested_elements_ids(model.__name__)
        org_ids.update(
            org.id for org in model.objects(id__in=element_ids).distinct("organization") if org
        )
    return list(org_ids)


def organization_match_counts(count_for, organizations):
    """Return {organization_id: matching_count} for the given candidate organizations.

    Counts come from the search index of ``count_for`` (datasets/reuses/dataservices) —
    the only place a search-scoped per-organization count exists — via an exact ES
    `include` of the candidates. Returns an empty mapping when search is disabled.
    """
    if not organizations or not current_app.config["ELASTICSEARCH_URL"]:
        return {}

    adapter = adapter_for(COUNT_FOR_MODELS[count_for])

    # Parse the count_filter.* params through the target model's own request parser so
    # filters are validated/typed exactly like a real search on that model.
    stripped = MultiDict()
    for key in request.args:
        if key.startswith(COUNT_FILTER_PREFIX):
            for value in request.args.getlist(key):
                stripped.add(key[len(COUNT_FILTER_PREFIX) :], value)
    parser = adapter.as_request_parser(paginate=False, store_missing=False)
    params = dict(parser.parse_args(req=SimpleNamespace(args=stripped)))

    params.setdefault("q", "")
    params["page"] = 1
    # Ignored: count-only mode forces ES `size: 0`, so no hits are ever fetched.
    params["page_size"] = 1
    # The search layer owns how organizations are indexed; we only pass ids and get back
    # a {organization_id: count} mapping.
    params["count_organizations"] = [str(org.id) for org in organizations]

    service = adapter.service_class(get_elastic_client())
    _, _, _, facets = service.search(params)
    return facets.get("organization_counts", {})


@ns.route("/suggest/", endpoint="suggest_organizations")
class OrganizationSuggestAPI(API):
    @api.doc("suggest_organizations")
    @api.expect(org_suggest_parser)
    @api.marshal_list_with(org_suggestion_fields)
    def get(self):
        """Organizations suggest endpoint using mongoDB contains"""
        args = org_suggest_parser.parse_args()
        orgs = Organization.objects(
            Q(name__icontains=args["q"]) | Q(acronym__icontains=args["q"]), deleted=None
        )
        # `topic` restricts to the organizations of that universe. Usable on its own (a
        # plain name suggest scoped to a topic) or together with `count_for`.
        if args["topic"]:
            topic = Topic.objects.get_or_404(pk=args["topic"])
            orgs = orgs.filter(id__in=topic_organization_ids(topic, args["count_for"]))

        if not args["count_for"]:
            return [
                org_suggestion(org) for org in orgs.order_by(SUGGEST_SORTING).limit(args["size"])
            ]

        # A — most followed organizations of the (optionally topic-restricted) universe.
        candidates = list(orgs.order_by(SUGGEST_SORTING).limit(args["size"]))

        # B — organizations from the front's current facet (those that actually have
        # results), kept as candidates so the most relevant ones show up even when they are
        # not the most followed. Same universe + name constraints as A.
        if args["count_facet_ids"]:
            seen = {org.id for org in candidates}
            candidates += [
                org for org in orgs.filter(id__in=args["count_facet_ids"]) if org.id not in seen
            ]

        counts = organization_match_counts(args["count_for"], candidates)
        # Organizations with results first (by followers), empty ones pushed to the end. We
        # never sort by count: a huge low-quality org must not outrank a well-followed one.
        candidates.sort(
            key=lambda org: (
                counts.get(str(org.id), 0) == 0,
                -(org.metrics or {}).get("followers", 0),
            )
        )
        return [
            {**org_suggestion(org), "matching_count": counts.get(str(org.id), 0)}
            for org in candidates[: args["size"]]
        ]


@ns.route("/<org:org>/logo/", endpoint="organization_logo")
@api.doc(**common_doc)
class AvatarAPI(API):
    @api.secure
    @api.doc("organization_logo")
    @api.expect(image_parser)  # Swagger 2.0 does not support formData at path level
    @api.marshal_with(uploaded_image_fields)
    def post(self, org):
        """Upload a new logo"""
        org.permissions["edit"].test()
        parse_uploaded_image(org.logo)
        org.save()
        return {"image": org.logo}

    @api.secure
    @api.doc("resize_organization_logo")
    @api.expect(image_parser)  # Swagger 2.0 does not support formData at path level
    @api.marshal_with(uploaded_image_fields)
    def put(self, org):
        """Set the logo BBox"""
        org.permissions["edit"].test()
        parse_uploaded_image(org.logo)
        return {"image": org.logo}


@ns.route("/<org:org>/banner/", endpoint="organization_banner")
@api.doc(**common_doc)
class OrganizationBannerAPI(API):
    @api.secure
    @api.doc("organization_banner_upload")
    @api.expect(image_parser)  # Swagger 2.0 does not support formData at path level
    @api.marshal_with(uploaded_image_fields)
    def post(self, org):
        """Upload a new banner image"""
        org.permissions["edit"].test()
        if get_file_size(image_parser.parse_args()["file"]) > BANNER_MAX_SIZE:
            api.abort(413, "Image exceeds the maximum allowed size")
        # Capture the stored files to delete the superseded ones
        previous = (
            {org.banner_image.filename, org.banner_image.original} if org.banner_image else set()
        )
        parse_uploaded_image(org.banner_image)
        org.banner_image_position = 50
        org.save()
        current = {org.banner_image.filename, org.banner_image.original}
        for filename in previous - current:
            if filename in images:
                images.delete(filename)
        return {"image": org.banner_image}

    @api.secure
    @api.doc("organization_banner_delete")
    @api.response(204, "Banner image deleted")
    def delete(self, org):
        """Delete the custom banner image"""
        org.permissions["edit"].test()
        # `original` may equal `filename` (unresized upload): dedupe and skip missing files
        filenames = (
            {org.banner_image.filename, org.banner_image.original} if org.banner_image else set()
        )
        org.banner_image = None
        org.banner_image_position = 50
        org.save()
        for filename in filenames:
            if filename in images:
                images.delete(filename)
        return "", 204


dataset_parser = DatasetApiParser()


@ns.route("/<org:org>/datasets/", endpoint="org_datasets")
class OrgDatasetsAPI(API):
    @api.doc("list_organization_datasets")
    @api.expect(dataset_parser.parser)
    @api.marshal_with(dataset_page_fields)
    def get(self, org):
        """List organization datasets (including private ones when member)"""
        args = dataset_parser.parse()
        qs = Dataset.objects.owned_by(org)
        if not org.permissions["private"].can():
            qs = qs(private__ne=True)
        return qs.order_by(args["sort"]).paginate(args["page"], args["page_size"])


@ns.route("/<org:org>/reuses/", endpoint="org_reuses")
class OrgReusesAPI(API):
    @api.doc("list_organization_reuses")
    @api.marshal_list_with(Reuse.__read_fields__)
    def get(self, org):
        """List organization reuses (including private ones when member)"""
        qs = Reuse.objects.owned_by(org)
        if not org.permissions["private"].can():
            qs = qs(private__ne=True)
        return list(qs)


@ns.route("/<org:org>/discussions/", endpoint="org_discussions")
class OrgDiscussionsAPI(API):
    @api.doc("list_organization_discussions")
    @api.marshal_list_with(Discussion.__read_fields__)
    def get(self, org):
        """List organization discussions"""
        reuses = Reuse.objects(organization=org).only("id")
        datasets = Dataset.objects(organization=org).only("id")
        subjects = list(reuses) + list(datasets)
        qs = Discussion.objects(subject__in=subjects).order_by("-created")
        return list(qs)


@ns.route("/roles/", endpoint="org_roles")
class OrgRolesAPI(API):
    @api.doc("org_roles")
    @api.marshal_list_with(org_role_fields)
    def get(self):
        """List all possible organization roles"""
        return [
            {"id": key, "label": role.label, "description": role.description}
            for (key, role) in ORG_ROLES.items()
        ]
