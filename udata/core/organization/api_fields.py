from udata.api import api, fields
from udata.auth.grant_api import new_grant_fields

from .constants import BIGGEST_LOGO_SIZE
from .models import MembershipRequest, Organization

invite_fields = api.model(
    "MembershipInvite",
    {
        "user": fields.String(description="User ID to invite"),
        "email": fields.String(description="Email to invite (if user not registered)"),
        "comment": fields.String(description="Invitation message"),
        "grants": fields.List(fields.Nested(new_grant_fields)),
    },
)

# A request is embedded in its organization and has no reference to it, so `organization` is
# added here. `user` is left out: it is always the user reading their own invitations.
pending_invitation_fields = api.model(
    "PendingInvitation",
    {
        "organization": fields.Nested(Organization.__ref_fields__),
        "grants": fields.List(fields.Nested(new_grant_fields, skip_none=True)),
        **{key: MembershipRequest.__read_fields__[key] for key in ("id", "comment", "created")},
    },
)

accept_membership_fields = api.model(
    "AcceptMembership", {"grants": fields.List(fields.Nested(new_grant_fields))}
)

refuse_membership_fields = api.model(
    "RefuseMembership",
    {
        "comment": fields.String(description="The refusal comment."),
    },
)


org_suggestion_fields = api.model(
    "OrganizationSuggestion",
    {
        "id": fields.String(description="The organization identifier", readonly=True),
        "name": fields.String(description="The organization name", readonly=True),
        "acronym": fields.String(description="The organization acronym", readonly=True),
        "slug": fields.String(description="The organization permalink string", readonly=True),
        "image_url": fields.ImageField(
            size=BIGGEST_LOGO_SIZE, description="The organization logo URL", readonly=True
        ),
        "page": fields.String(description="The organization web page URL", readonly=True),
    },
)
