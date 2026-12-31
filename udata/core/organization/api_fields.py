from udata.api import api, fields

from .constants import BIGGEST_LOGO_SIZE, DEFAULT_ROLE, ORG_ROLES
from .models import MembershipRequest, Organization

invite_fields = api.model(
    "MembershipInvite",
    {
        "user": fields.String(description="User ID to invite"),
        "email": fields.String(description="Email to invite (if user not registered)"),
        "role": fields.String(
            description="The role to assign", enum=list(ORG_ROLES), default=DEFAULT_ROLE
        ),
        "comment": fields.String(description="Invitation message"),
        "assignments": fields.List(
            fields.Nested(api.model_reference),
            description="Objects to assign on acceptance (for partial_editor invitations)",
        ),
    },
)

# A request is embedded in its organization and has no reference to it, so `organization` is
# added here. `user` is left out: it is always the user reading their own invitations.
pending_invitation_fields = api.model(
    "PendingInvitation",
    {
        "organization": fields.Nested(Organization.__ref_fields__),
        **{
            key: MembershipRequest.__read_fields__[key]
            for key in ("id", "role", "comment", "created", "assignments")
        },
    },
)

refuse_membership_fields = api.model(
    "RefuseMembership",
    {
        "comment": fields.String(description="The refusal comment."),
    },
)


org_role_fields = api.model(
    "OrganizationRole",
    {
        "id": fields.String(description="The role identifier"),
        "label": fields.String(description="The role label"),
        "description": fields.String(description="What the role allows, for display in the UI"),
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
        "matching_count": fields.Integer(
            description=(
                "Number of objects (set by the `count_for` param) owned by this "
                "organization and matching the `count_filter.*` search. Null unless "
                "`count_for` was requested."
            ),
            readonly=True,
        ),
    },
)
