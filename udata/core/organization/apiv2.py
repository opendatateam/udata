from flask import request

from udata import search
from udata.api import API, apiv2
from udata.auth.grant_api import grant_fields, new_grant_fields
from udata.auth.grants import Action
from udata.core.contact_point.models import ContactPoint
from udata.core.user.models import user_with_email_ref_fields

from .models import Member, Organization, Team
from .search import OrganizationSearch

apiv2.inherit("UserReferenceWithEmail", user_with_email_ref_fields)
apiv2.inherit("Organization (read)", Organization.__read_fields__)
apiv2.inherit("OrganizationPage", Organization.__page_fields__)
apiv2.inherit("Team (read)", Team.__read_fields__)
apiv2.inherit("Member (read)", Member.__read_fields__)
apiv2.inherit("NewGrant", new_grant_fields)
apiv2.inherit("DirectGrant", grant_fields)
apiv2.inherit("ContactPoint (read)", ContactPoint.__read_fields__)
apiv2.inherit("OrganizationSearchPage", Organization.__search_page_fields__)


ns = apiv2.namespace("organizations", "Organization related operations")
search_parser = OrganizationSearch.as_request_parser(store_missing=False)

DEFAULT_SORTING = "-created_at"


@ns.route("/search/", endpoint="organization_search")
class OrganizationSearchAPI(API):
    """Organizations collection search endpoint"""

    @apiv2.doc("search_organizations")
    @apiv2.expect(search_parser)
    @apiv2.marshal_with(Organization.__search_page_fields__)
    def get(self):
        """Search all organizations"""
        args = search_parser.parse_args()
        return search.query(OrganizationSearch, **args)


@ns.route("/<org:org>/extras/", endpoint="organization_extras")
@apiv2.response(400, "Wrong payload format, dict expected")
@apiv2.response(400, "Wrong payload format, list expected")
@apiv2.response(404, "Organization not found")
@apiv2.response(410, "Organization has been deleted")
class OrganizationExtrasAPI(API):
    @apiv2.doc("get_organization_extras")
    def get(self, org):
        """Get an organization extras given its identifier"""
        if org.deleted:
            apiv2.abort(410, "Organization has been deleted")
        return org.extras

    @apiv2.require("org", Action.UPDATE_ORGANIZATION)
    @apiv2.doc("update_organization_extras")
    def put(self, org):
        """Update a given organization extras"""
        data = request.json
        if not isinstance(data, dict):
            apiv2.abort(400, "Wrong payload format, dict expected")
        if org.deleted:
            apiv2.abort(410, "Organization has been deleted")
        # first remove extras key associated to a None value in payload
        for key in [k for k in data if data[k] is None]:
            org.extras.pop(key, None)
            data.pop(key)

        # then update the extras with the remaining payload
        org.extras.update(data)
        org.save()
        return org.extras

    @apiv2.require("org", Action.UPDATE_ORGANIZATION)
    @apiv2.doc("delete_organization_extras")
    def delete(self, org):
        """Delete a given organization extras key on a given organization"""
        data = request.json
        if not isinstance(data, list):
            apiv2.abort(400, "Wrong payload format, list expected")
        if org.deleted:
            apiv2.abort(410, "Organization has been deleted")
        for key in data:
            try:
                del org.extras[key]
            except KeyError:
                pass
        org.save()
        return org.extras, 204
