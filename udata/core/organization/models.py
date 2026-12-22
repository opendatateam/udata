from datetime import UTC, datetime
from itertools import chain

from blinker import Signal
from flask import current_app, url_for
from flask_babel import LazyString
from flask_storage.mongo import ImageField
from mongoengine import EmbeddedDocument
from mongoengine.errors import ValidationError
from mongoengine.fields import (
    DateTimeField,
    EmbeddedDocumentField,
    EmbeddedDocumentListField,
    GenericEmbeddedDocumentField,
    GenericReferenceField,
    IntField,
    ListField,
    MapField,
    ReferenceField,
    StringField,
)
from mongoengine.signals import post_save, pre_save
from werkzeug.exceptions import Conflict
from werkzeug.utils import cached_property

from udata.api import api
from udata.api import fields as api_fields
from udata.api_fields import field, generate_fields, required_if
from udata.auth.access import Access
from udata.auth.grants import Action, Grant, Scope, resolve
from udata.core.auditable import Auditable
from udata.core.badges.models import Badge, BadgeMixin, BadgesList
from udata.core.checks import check_is_email
from udata.core.edito_blocs.base import Bloc, check_blocs_layout, check_no_colored_sections
from udata.core.linkable import Linkable
from udata.core.metrics.helpers import get_stock_metrics
from udata.core.metrics.models import WithMetrics
from udata.core.spam.models import SpamMixin
from udata.core.storages import avatars, default_image_basename, images
from udata.core.user.models import User, user_with_email_ref_fields
from udata.frontend.markdown import mdstrip
from udata.i18n import lazy_gettext as _
from udata.mongo.datetime_fields import Datetimed
from udata.mongo.document import UDataDocument as Document
from udata.mongo.errors import FieldValidationError
from udata.mongo.extras_fields import OrganizationExtrasField
from udata.mongo.queryset import UDataQuerySet
from udata.mongo.slug_fields import SlugField
from udata.mongo.url_field import URLField
from udata.mongo.uuid_fields import AutoUUIDField
from udata.uris import cdata_url

from .constants import (
    ASSIGNABLE_OBJECT_TYPES,
    ASSOCIATION,
    BIGGEST_LOGO_SIZE,
    CERTIFIED,
    COMPANY,
    DEFAULT_ROLE,
    LOCAL_AUTHORITY,
    LOGO_MAX_SIZE,
    LOGO_SIZES,
    MEMBERSHIP_STATUS,
    ORG_BID_SIZE_LIMIT,
    ORG_ROLES,
    PUBLIC_SERVICE,
    REQUEST_TYPES,
)

__all__ = ("Member", "MembershipRequest", "Organization", "Team")


def check_siret(value, field, **_kwargs):
    if not value:
        return
    if current_app.config.get("ORG_BID_FORMAT") != "siret":
        return
    siret_number = str(value)
    if len(siret_number) != 14:
        raise FieldValidationError(_("A siret number is made of 14 digits"), field=field)
    # Exception for the french postal service.
    if siret_number == "35600000000048":
        return
    try:
        chiffres = [int(chiffre) for chiffre in siret_number[:9]]
        chiffres[1::2] = [chiffre * 2 for chiffre in chiffres[1::2]]
        chiffres = [chiffre - 9 if chiffre > 9 else chiffre for chiffre in chiffres]
        total = sum(chiffres)
    except ValueError:
        raise FieldValidationError(_("A siret number is only made of digits"), field=field)
    if total % 10 != 0:
        raise FieldValidationError(_("Invalid Siret number"), field=field)


BADGES: dict[str, LazyString] = {
    PUBLIC_SERVICE: _("Public Service"),
    CERTIFIED: _("Certified"),
    ASSOCIATION: _("Association"),
    COMPANY: _("Company"),
    LOCAL_AUTHORITY: _("Local authority"),
}


@generate_fields()
class Team(EmbeddedDocument):
    name = StringField(required=True)
    slug = SlugField(max_length=255, required=True, populate_from="name", update=True, unique=False)
    description = StringField()

    members = ListField(ReferenceField(User))


@generate_fields()
class Member(EmbeddedDocument):
    grants = EmbeddedDocumentListField(Grant)
    user = field(
        ReferenceField(User),
        nested_fields=user_with_email_ref_fields,
        readonly=True,
    )
    role = field(StringField(choices=list(ORG_ROLES), default=DEFAULT_ROLE))
    since = field(DateTimeField(default=lambda: datetime.now(UTC), required=True), readonly=True)

    def set_assignments(self, subjects):
        existing = {
            (grant.scope, grant.target): grant for grant in self.grants if grant.is_assignment
        }
        desired = {(Scope.of(subject), subject.id): subject for subject in subjects}
        self.grants = [grant for grant in self.grants if not grant.is_assignment] + [
            existing.get(key) or Grant.editor(subject) for key, subject in desired.items()
        ]

    @property
    @field(readonly=True)
    def label(self):
        return ORG_ROLES[self.role].label


@generate_fields()
class MembershipRequest(EmbeddedDocument):
    """
    Pending organization membership requests or invitations.

    For requests (user asks to join):
        - kind = "request"
        - user = the requesting user
        - created_by = None

    For invitations (org invites user):
        - kind = "invitation"
        - user = the invited user (or None if email invitation)
        - email = email for non-registered users
        - created_by = admin who created the invitation
    """

    id = field(AutoUUIDField(), readonly=True)
    user = field(
        ReferenceField(User),
        nested_fields=user_with_email_ref_fields,
        allow_null=True,
        readonly=True,
    )
    status = field(StringField(choices=list(MEMBERSHIP_STATUS), default="pending"), readonly=True)

    created = field(DateTimeField(default=lambda: datetime.now(UTC), required=True), readonly=True)

    handled_on = field(DateTimeField(), readonly=True)
    handled_by = field(ReferenceField(User), allow_null=True, readonly=True)

    comment = field(StringField(), checks=[required_if(kind="request")])
    refusal_comment = field(StringField(), readonly=True)

    kind = field(
        StringField(choices=list(REQUEST_TYPES), default="request"),
        readonly=True,
    )
    email = field(StringField(), readonly=True)
    created_by = field(ReferenceField(User), allow_null=True, readonly=True)
    role = field(StringField(choices=list(ORG_ROLES), default=DEFAULT_ROLE), readonly=True)
    # Not wrapped with field() because GenericReferenceField choices (ASSIGNABLE_OBJECT_TYPES)
    # are not yet registered at import time. Serialized via manual request_fields in api_fields.py.
    assignments = ListField(GenericReferenceField(choices=ASSIGNABLE_OBJECT_TYPES))

    after_create = Signal()
    after_handle = Signal()

    @property
    def status_label(self):
        return MEMBERSHIP_STATUS[self.status]


class OrganizationQuerySet(UDataQuerySet):
    def visible(self):
        return self(deleted=None)

    def hidden(self):
        return self(deleted__ne=None)

    def get_by_id_or_slug(self, id_or_slug):
        return self(slug=id_or_slug).first() or self(id=id_or_slug).first()

    def with_badge(self, kind):
        return self(badges__kind=kind)


# Uses __badges__ (not available_badges) so that existing badges in DB
# remain valid even if they are hidden via settings.
# Uses a standalone function (not a model method) because OrganizationBadge is
# defined before Organization in the file — Organization is resolved lazily at call time.
def validate_badge(value):
    if value not in Organization.__badges__:
        raise ValidationError("Unknown badge type")


class OrganizationBadge(Badge):
    kind = StringField(required=True, validation=validate_badge)


class OrganizationBadgeMixin(BadgeMixin):
    badges = field(
        BadgesList(OrganizationBadge),
        show_as_ref=True,
        filterable={"key": "badge"},
        **BadgeMixin.default_badges_list_params,
    )
    __badges__ = BADGES


org_permissions_fields = api.model(
    "OrganizationPermissions",
    {
        "edit": api_fields.Permission(),
        "delete": api_fields.Permission(),
        "restore": api_fields.Permission(),
        "members": api_fields.Permission(),
        "roles": api_fields.Permission(),
        "manage_tokens": api_fields.Permission(),
        "harvest": api_fields.Permission(),
        "private": api_fields.Permission(),
    },
)


def filter_by_name(base_query, value):
    # Case-insensitive so that the uniqueness check on organization creation
    # catches names differing only by case.
    return base_query.filter(name__iexact=value)


@generate_fields(
    searchable=True,
    additional_sorts=[
        {"key": "reuses", "value": "metrics.reuses"},
        {"key": "datasets", "value": "metrics.datasets"},
        {"key": "followers", "value": "metrics.followers"},
        {"key": "views", "value": "metrics.views"},
    ],
    read_mask_exclude=["presentation_blocs"],
)
class Organization(
    Auditable,
    SpamMixin,
    WithMetrics,
    OrganizationBadgeMixin,
    Linkable,
    Datetimed,
    Document[OrganizationQuerySet],
):
    name = field(
        StringField(required=True),
        show_as_ref=True,
        sortable=True,
        filterable={"query": filter_by_name},
    )
    acronym = field(StringField(max_length=128), show_as_ref=True)
    slug = field(
        SlugField(max_length=255, required=True, populate_from="name", update=True, follow=True),
        auditable=False,
        show_as_ref=True,
        readonly=True,
    )
    description = field(
        StringField(required=True),
        markdown=True,
    )
    url = field(URLField())
    image_url = field(StringField())
    logo = field(
        ImageField(
            fs=avatars,
            basename=default_image_basename,
            max_size=LOGO_MAX_SIZE,
            thumbnails=LOGO_SIZES,
        ),
        # Read-only: the logo is managed through the dedicated upload endpoint
        # (POST /organizations/<id>/logo/). Left writable, patch() would set it
        # from the raw URL echoed back by clients, wiping thumbnails/original.
        readonly=True,
        show_as_ref=True,
        thumbnail_info={
            "size": BIGGEST_LOGO_SIZE,
        },
    )
    banner_color = field(
        StringField(regex=r"^#[0-9a-fA-F]{6}$"),
        description="Hex color code (e.g. #000091) for the organization page banner",
    )
    banner_image = field(
        ImageField(
            fs=images,
            basename=default_image_basename,
            # No thumbnails: they are square center-crops, wrong for a banner.
        ),
        # Read-only: managed through the dedicated upload endpoint
        readonly=True,
        description="The organization page banner image URL",
    )
    banner_image_position = field(
        IntField(min_value=0, max_value=100, default=50),
        description=(
            "Vertical position of the banner image, as a percentage matching "
            "CSS background-position-y (0 = top, 50 = centered, 100 = bottom)"
        ),
    )
    business_number_id = field(
        StringField(max_length=ORG_BID_SIZE_LIMIT), checks=[check_siret], filterable={}
    )

    members = field(ListField(EmbeddedDocumentField(Member)), readonly=True)
    teams = field(ListField(EmbeddedDocumentField(Team)), readonly=True)
    # Deliberately not wrapped with `field()`: membership requests and invitations carry
    # the identity of the applicants and free-text comments about them, so they are never
    # part of the organization API payload. They are served by the dedicated, permission
    # checked `/organizations/<org>/membership/` endpoint.
    requests = ListField(EmbeddedDocumentField(MembershipRequest))

    ext = field(MapField(GenericEmbeddedDocumentField()), readonly=True)
    zone = field(StringField(), readonly=True)
    extras = field(OrganizationExtrasField(), auditable=False)

    presentation_blocs = field(
        EmbeddedDocumentListField(Bloc),
        generic=True,
        checks=[check_blocs_layout, check_no_colored_sections],
        # Read through `public_presentation_blocs` so the API hides unpublished blocs from
        # the public. Writes still target the real `presentation_blocs` attribute (patch()
        # addresses fields by key).
        attribute="public_presentation_blocs",
    )
    presentation_blocs_published_at = field(
        DateTimeField(),
        description=(
            "Publication date of the organization presentation blocs. Set it to make the "
            "blocs publicly visible; leave it empty to keep them hidden (draft). "
            "Organization administrators always see the blocs regardless of this date."
        ),
    )

    deleted = field(DateTimeField())

    meta = {
        "indexes": [
            "$name",
            {"fields": ["members.grants.target"], "sparse": True},
            "created_at",
            "slug",
            "metrics.reuses",
            "metrics.datasets",
            "metrics.followers",
            "metrics.views",
            "last_modified",
        ],
        "ordering": ["-created_at"],
        "queryset_class": OrganizationQuerySet,
        "auto_create_index_on_save": True,
    }

    verbose_name = _("organization")

    def __str__(self):
        return self.name or ""

    @property
    def public_presentation_blocs(self):
        """Presentation blocs as exposed through the API.

        Hidden from the public until they are published (`presentation_blocs_published_at` is
        set); organization administrators always see them so they can prepare the edito
        before it goes live.
        """
        if self.presentation_blocs_published_at is not None or self.permissions["edit"].can():
            return self.presentation_blocs
        return []

    @property
    @field(nested_fields=org_permissions_fields, show_as_ref=True)
    def permissions(self):
        return {
            "edit": Access(self, Action.UPDATE_ORGANIZATION),
            "delete": Access(self, Action.DELETE_ORGANIZATION),
            "restore": Access(self, Action.RESTORE_ORGANIZATION),
            "members": Access(self, Action.MEMBERS),
            "roles": Access(self, Action.ROLES),
            "manage_tokens": Access(self, Action.MANAGE_KEYS),
            "harvest": Access(self, Action.CREATE_SOURCE),
            "private": Access(self),
        }

    __metrics_keys__ = [
        "dataservices",
        "dataservices_by_months",
        "datasets",
        "datasets_by_months",
        "datasets_followers_by_months",
        "datasets_reuses_by_months",
        "members",
        "reuses",
        "reuses_by_months",
        "reuses_followers_by_months",
        "dataservices",
        "followers",
        "views",
    ]

    before_save = Signal()
    after_save = Signal()
    on_create = Signal()
    on_update = Signal()
    before_delete = Signal()
    after_delete = Signal()
    on_delete = Signal()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.compute_aggregate_metrics = True

    def fields_to_check_for_spam(self):
        return {"name": self.name, "description": self.description}

    def clean(self):
        super().clean()
        for member in self.members:
            if member.grants:
                if any(
                    grant.is_assignment and (grant.permissions or len(grant.roles) > 1)
                    for grant in member.grants
                ):
                    raise ValidationError("Keep assignments separate from individual permissions")
                resolve(member.grants, self.id, user_id=member.user.id)

    def spam_is_whitelisted(self) -> bool:
        return self.certified

    @classmethod
    def pre_save(cls, sender, document, **kwargs):
        cls.before_save.send(document)

    def self_web_url(self, **kwargs):
        return cdata_url(f"/organizations/{self._link_id(**kwargs)}", **kwargs)

    def self_api_url(self, **kwargs):
        return url_for(
            "api.organization", org=self._link_id(**kwargs), **self._self_api_url_kwargs(**kwargs)
        )

    @property
    def pending_requests(self):
        return [r for r in self.requests if r.status == "pending"]

    @property
    def refused_requests(self):
        return [r for r in self.requests if r.status == "refused"]

    @property
    def accepted_requests(self):
        return [r for r in self.requests if r.status == "accepted"]

    @property
    def certified(self):
        return any(b.kind == CERTIFIED for b in self.badges)

    @property
    def public_service(self):
        is_public_service = any(b.kind == PUBLIC_SERVICE for b in self.badges)
        return self.certified and is_public_service

    @property
    def company(self):
        return any(b.kind == COMPANY for b in self.badges)

    @property
    def association(self):
        return any(b.kind == ASSOCIATION for b in self.badges)

    @property
    def local_authority(self):
        return any(b.kind == LOCAL_AUTHORITY for b in self.badges)

    def member(self, user):
        for member in self.members:
            if member.user == user:
                return member
        return None

    def is_member(self, user):
        return self.member(user) is not None

    def is_admin(self, user):
        member = self.member(user)
        return member is not None and member.role == "admin"

    def is_partial_editor(self, user):
        member = self.member(user)
        return member is not None and member.role == "partial_editor"

    def pending_request(self, user):
        for request in self.requests:
            if request.user == user and request.status == "pending":
                return request
        return None

    @field(description="Link to the API endpoint for this organization", show_as_ref=True)
    def uri(self, *args, **kwargs):
        return self.self_api_url(*args, **kwargs)

    @field(description="Link to the udata web page for this organization", show_as_ref=True)
    def page(self, *args, **kwargs):
        return self.self_web_url(*args, **kwargs)

    @classmethod
    def get(cls, id_or_slug):
        obj = cls.objects(slug=id_or_slug).first()
        return obj or cls.objects.get_or_404(id=id_or_slug)

    def by_role(self, role):
        return filter(lambda m: m.role == role, self.members)

    def check_availability(self):
        from udata.models import Dataset  # Circular imports.

        # Performances: only check the first 20 datasets for now.
        return chain(
            *[
                dataset.check_availability()
                for dataset in Dataset.objects(organization=self).visible()[:20]
            ]
        )

    @cached_property
    def json_ld(self):
        type_ = "GovernmentOrganization" if self.public_service else "Organization"

        result = {
            "@context": "http://schema.org",
            "@type": type_,
            "@id": str(self.id),
            "alternateName": self.slug,
            "url": self.url_for(),
            "name": self.name,
            "dateCreated": self.created_at.isoformat(),
            "dateModified": self.last_modified.isoformat(),
        }

        if self.description:
            result["description"] = mdstrip(self.description)

        logo = self.logo(external=True)
        if logo:
            result["logo"] = logo

        return result

    @property
    def views_count(self):
        return self.metrics.get("views", 0)

    def accept_membership_request(self, membership_request, handled_by):
        membership_request.status = "accepted"
        membership_request.handled_by = handled_by
        membership_request.handled_on = datetime.now(UTC)
        member = Member(user=membership_request.user, role=membership_request.role)
        if membership_request.kind == "invitation" and member.role == "partial_editor":
            member.set_assignments(
                subject
                for subject in membership_request.assignments
                if getattr(subject, "organization", None) == self
            )
        accepted = Organization.objects(
            id=self.id,
            members__user__ne=member.user,
            requests__match={"id": membership_request.id, "status": "pending"},
        ).update_one(
            push__members=member,
            set__requests__S__status="accepted",
            set__requests__S__handled_by=handled_by,
            set__requests__S__handled_on=membership_request.handled_on,
        )
        if not accepted:
            raise Conflict("Membership changed. Reload the organization and try again.")
        self.reload().count_members()
        MembershipRequest.after_handle.send(membership_request, org=self)
        return member

    def add_membership_request(self, membership_request):
        self.requests.append(membership_request)
        self.save()
        MembershipRequest.after_create.send(membership_request, org=self)

    def create_invitation(
        self,
        invited_by,
        user=None,
        email=None,
        role=DEFAULT_ROLE,
        comment=None,
        assignment_subjects=None,
    ):
        """Create a membership invitation after validating constraints.

        Either user or email must be provided, not both.
        Raises FieldValidationError on validation failure.
        """
        if user and email:
            raise FieldValidationError(field="user", message="Cannot provide both user and email")
        if not user and not email:
            raise FieldValidationError(field="user", message="Either user or email is required")

        if email:
            check_is_email(email, field="email")

        if role not in ORG_ROLES:
            raise FieldValidationError(field="role", message=f"Invalid role '{role}'")

        # Resolve email to existing user
        if email and not user:
            # Accounts keep the case of their email as typed at registration.
            user = User.objects(email__iexact=email).first()
            if user:
                email = None

        # Check duplicates
        email_lower = email.lower() if email else None
        for member in self.members:
            if user and member.user == user:
                raise FieldValidationError(field="user", message="User is already a member")
        for req in self.requests:
            if req.status != "pending":
                continue
            if user and req.user == user:
                raise FieldValidationError(
                    field="user", message="A request or invitation is already pending for this user"
                )
            if email_lower and req.email and req.email.lower() == email_lower:
                raise FieldValidationError(
                    field="email", message="An invitation is already pending for this email"
                )

        # Validate assignments
        if assignment_subjects and role != "partial_editor":
            raise FieldValidationError(
                field="assignments",
                message="Assignments can only be set for partial_editor role",
            )

        invitation = MembershipRequest(
            kind="invitation",
            user=user,
            email=email_lower,
            created_by=invited_by,
            role=role,
            comment=comment,
            assignments=assignment_subjects or [],
        )
        self.requests.append(invitation)
        self.save()
        MembershipRequest.after_create.send(invitation, org=self)
        return invitation

    def count_members(self):
        self.metrics["members"] = len(self.members)
        self.save(signal_kwargs={"ignores": ["post_save"]})

    def count_datasets(self):
        from udata.models import Dataset, Follow, Reuse

        self.metrics["datasets"] = Dataset.objects(organization=self).visible().count()
        if self.compute_aggregate_metrics:
            self.metrics["datasets_by_months"] = get_stock_metrics(
                Dataset.objects(organization=self).visible(), date_label="created_at_internal"
            )
            self.metrics["datasets_followers_by_months"] = get_stock_metrics(
                Follow.objects(following__in=Dataset.objects(organization=self)), date_label="since"
            )
            self.metrics["datasets_reuses_by_months"] = get_stock_metrics(
                Reuse.objects(datasets__in=Dataset.objects(organization=self)).visible()
            )
        self.save(signal_kwargs={"ignores": ["post_save"]})

    def count_reuses(self):
        from udata.models import Follow, Reuse

        self.metrics["reuses"] = Reuse.objects(organization=self).visible().count()
        self.metrics["reuses_by_months"] = get_stock_metrics(
            Reuse.objects(organization=self).visible()
        )
        self.metrics["reuses_followers_by_months"] = get_stock_metrics(
            Follow.objects(following__in=Reuse.objects(organization=self)), date_label="since"
        )
        self.save(signal_kwargs={"ignores": ["post_save"]})

    def count_dataservices(self):
        from udata.models import Dataservice

        self.metrics["dataservices"] = Dataservice.objects(organization=self).visible().count()
        if self.compute_aggregate_metrics:
            self.metrics["dataservices_by_months"] = get_stock_metrics(
                Dataservice.objects(organization=self).visible(), date_label="created_at"
            )
        self.save(signal_kwargs={"ignores": ["post_save"]})

    def count_followers(self):
        from udata.models import Follow

        self.metrics["followers"] = Follow.objects(until=None).followers(self).count()
        self.save(signal_kwargs={"ignores": ["post_save"]})


pre_save.connect(Organization.pre_save, sender=Organization)
post_save.connect(Organization.post_save, sender=Organization)
post_save.connect(SpamMixin.post_save, sender=Organization)
