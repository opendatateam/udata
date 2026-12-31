import logging
from copy import copy
from datetime import UTC, datetime
from itertools import chain

from blinker import Signal
from flask import current_app, request, url_for
from flask_security import MongoEngineUserDatastore, RoleMixin, UserMixin
from flask_storage.mongo import ImageField
from mongoengine import EmbeddedDocument
from mongoengine.fields import (
    BooleanField,
    DateTimeField,
    EmbeddedDocumentField,
    EnumField,
    GenericEmbeddedDocumentField,
    IntField,
    ListField,
    MapField,
    ReferenceField,
    StringField,
)
from mongoengine.signals import post_save, pre_save
from werkzeug.utils import cached_property

from udata.api import api, fields
from udata.api_fields import field, generate_fields
from udata.auth.helpers import current_user_is_admin_or_self
from udata.core import storages
from udata.core.checks import check_is_email, check_no_urls, only_creation
from udata.core.linkable import Linkable
from udata.core.metrics.models import WithMetrics
from udata.core.organization.constants import CERTIFIED
from udata.core.spam.models import SpamMixin
from udata.core.storages import avatars, default_image_basename
from udata.features.notifications.constants import MailCadence
from udata.frontend.markdown import mdstrip
from udata.i18n import lazy_gettext as _
from udata.mongo import db
from udata.mongo.document import UDataDocument as Document
from udata.mongo.extras_fields import ExtrasField
from udata.mongo.slug_fields import SlugField
from udata.mongo.url_field import URLField
from udata.uris import cdata_url

from . import mails
from .constants import AVATAR_SIZES, BIGGEST_AVATAR_SIZE

__all__ = ("Role", "User", "datastore")

log = logging.getLogger(__name__)


def _is_org_private_context():
    """Check if the current request is an org endpoint where the user has private access."""
    if request.endpoint == "api.request_membership":
        return True
    if request.endpoint != "api.organization":
        return False
    org = request.view_args.get("org")
    return org is not None and org.permissions["private"].can()


def _visible_email(user):
    """Return user email with appropriate visibility level.

    - sysadmin or /me endpoint → full email
    - org member context with private access → partially obfuscated
    - otherwise → domain only
    """
    if current_user_is_admin_or_self():
        return user.email
    if not user.email:
        return None
    name, domain = user.email.split("@")
    if _is_org_private_context():
        name = name[:2] + "*" * (len(name) - 2)
        return f"{name}@{domain}"
    return f"***@{domain}"


def _admin_or_self(_user) -> bool:
    """A `visible_if` for the fields only a sysadmin or the user themselves may read."""
    return current_user_is_admin_or_self()


# TODO: use simple text for role
class Role(Document, RoleMixin):
    ADMIN = "admin"
    name = StringField(max_length=80, unique=True)
    description = StringField(max_length=255)
    permissions = ListField()

    def __str__(self):
        return self.name


class UserSettings(EmbeddedDocument):
    prefered_language = StringField()


@generate_fields()
class ProConnectIdentity(EmbeddedDocument):
    """The ProConnect identity this account signs in with."""

    sub = field(
        StringField(required=True),
        description="The ProConnect identifier (`sub`) of the identity",
    )
    second_factor = field(
        BooleanField(default=False),
        description="Whether the last login with this identity presented a second factor "
        "held by the agent (key, passkey, authenticator app)",
    )
    # A second factor at ProConnect only stands for the udata one once we know whose it
    # is: seen with the udata 2FA, or as the first second factor of an account without one.
    verified_at = field(
        DateTimeField(),
        description="When this identity was trusted as the account holder's, null until then",
    )


def search_users(users, text):
    """Search the users having any of the words, the ones having the most of them first.

    Unlike a `searchable` model, which wants all of them.
    """
    return users.search_text(text).order_by("$text_score")


@generate_fields(
    standalone_filters=[
        {"key": "q", "query": search_users, "type": str, "help": "The search query"},
    ],
    additional_sorts=[
        {"key": "datasets", "value": "metrics.datasets"},
        {"key": "reuses", "value": "metrics.reuses"},
        {"key": "followers", "value": "metrics.followers"},
        {"key": "views", "value": "metrics.views"},
    ],
)
class User(SpamMixin, WithMetrics, UserMixin, Linkable, Document):
    slug = field(
        SlugField(max_length=255, required=True, populate_from="fullname"),
        auditable=False,
        readonly=True,
        show_as_ref=True,
    )
    email = field(
        StringField(max_length=255, required=True, unique=True),
        # Stricter than `_visible_email`, which always yields at least a domain: the user
        # API (`/me`, `/users/`, `/users/<id>`) never hands a third party anything at all,
        # whereas `_visible_email` serves the org contexts where members may reach out.
        visible_if=_admin_or_self,
        # The address is an identity: `Organization.create_invitation` resolves one into
        # an existing account, and registration proves it (`SECURITY_CONFIRMABLE`). Only
        # the `/change-email` flow carries that proof over, by mailing a token to the new
        # address. A plain `PUT` would let anyone claim an address they cannot read, while
        # `confirmed_at` keeps saying it was verified.
        checks=[check_is_email, only_creation],
    )
    password = StringField()
    # Admin-only writable, handled manually in the admin endpoints.
    active = field(BooleanField(), readonly=True)
    fs_uniquifier = StringField(max_length=64, unique=True, sparse=True)
    # Admin-only writable, handled manually in the admin endpoints.
    roles = field(ListField(ReferenceField(Role), default=list), readonly=True)

    first_name = field(
        StringField(max_length=255, required=True),
        sortable=True,
        show_as_ref=True,
        checks=[check_no_urls],
    )
    last_name = field(
        StringField(max_length=255, required=True),
        sortable=True,
        show_as_ref=True,
        checks=[check_no_urls],
    )

    avatar_url = URLField()
    avatar = field(
        ImageField(fs=avatars, basename=default_image_basename, thumbnails=AVATAR_SIZES),
        # Read-only: the avatar is managed through the dedicated upload endpoint
        # (POST /me/avatar/). Consistent with the other ImageFields and guards
        # against patch() overwriting it with a raw URL, wiping thumbnails.
        readonly=True,
        show_as_ref=True,
        thumbnail_info={
            "size": BIGGEST_AVATAR_SIZE,
        },
    )
    website = field(URLField())
    about = field(
        StringField(),
        markdown=True,
    )

    prefered_language = StringField()

    created_at = field(
        DateTimeField(default=lambda: datetime.now(UTC), required=True),
        sortable="created",
        auditable=False,
        readonly=True,
        rename="since",
    )

    # Required for Flask-security when SECURITY_CONFIRMABLE is True.
    confirmed_at = DateTimeField()

    password_rotation_demanded = field(
        DateTimeField(),
        auditable=False,
        readonly=True,
        visible_if=_admin_or_self,
    )
    password_rotation_performed = field(
        DateTimeField(),
        auditable=False,
        readonly=True,
        visible_if=_admin_or_self,
    )

    # The 5 fields below are required for Flask-security when SECURITY_TRACKABLE is True.
    # Flask-Security's naming is counter-intuitive: `current_login_at` is the most recent
    # login and `last_login_at` is the *previous* one. We rename this in the public API:
    # the field exposed as `last_login_at` actually returns the value of `current_login_at`
    # (the most recent login), which is what "last login" naturally means to API consumers.
    last_login_at = field(
        DateTimeField(),
        auditable=False,
        readonly=True,
        attribute="current_login_at",
        visible_if=lambda _user: current_user_is_admin_or_self() or _is_org_private_context(),
    )
    current_login_at = DateTimeField()
    last_login_ip = StringField()
    current_login_ip = StringField()
    login_count = IntField()

    # Two-Factor authentification fields
    tf_primary_method = StringField()
    tf_totp_secret = StringField()

    # Written by the ProConnect login (`udata.auth.proconnect`), cleared by `udata user
    # unset-proconnect`.
    proconnect = field(
        EmbeddedDocumentField(ProConnectIdentity),
        allow_null=True,
        auditable=False,
        readonly=True,
        visible_if=_admin_or_self,
    )

    deleted = field(
        DateTimeField(),
        auditable=False,
        readonly=True,
        show_as_ref=True,
        description="The date the account was deleted, null for a live account",
    )
    ext = MapField(GenericEmbeddedDocumentField())
    extras = ExtrasField()

    # Used to track notification for automatic inactive users deletion
    # when YEARS_OF_INACTIVITY_BEFORE_DELETION is set
    inactive_deletion_notified_at = DateTimeField()

    # How often this user agrees to be mailed about what concerns them. What concerns
    # them is decided by their `NotificationSetting` rules; this is only the rhythm.
    mail_cadence = field(
        EnumField(MailCadence, default=MailCadence.IMMEDIATE, required=True),
        visible_if=_admin_or_self,
    )
    # "Turn everything off": nothing reaches the user but what asks for an action. A
    # field rather than a rule, so that no rule, however precise, can bring anything back.
    notifications_paused = field(
        BooleanField(default=False),
        visible_if=_admin_or_self,
    )

    before_save = Signal()
    after_save = Signal()
    on_create = Signal()
    on_update = Signal()
    before_delete = Signal()
    after_delete = Signal()
    on_delete = Signal()

    meta = {
        "indexes": [
            {
                "fields": ["$last_name", "$first_name", "$email"],
                "default_language": "french",
                "weights": {"last_name": 10, "email": 10, "first_name": 5},
            },
            "-created_at",
            "slug",
            # Every ProConnect login looks the trusted identity up.
            {"fields": ["proconnect.sub"], "sparse": True},
        ],
        "ordering": ["-created_at"],
        "auto_create_index_on_save": True,
    }

    verbose_name = _("account")

    def fields_to_check_for_spam(self):
        return {"about": self.about, "website": self.website}

    __metrics_keys__ = [
        "datasets",
        "reuses",
        "dataservices",
        "following",
        "followers",
    ]

    def __str__(self):
        return self.fullname

    @property
    def fullname(self):
        return " ".join((self.first_name or "", self.last_name or "")).strip()

    @cached_property
    def organizations(self):
        from udata.core.organization.models import Organization

        return Organization.objects(members__user=self, deleted__exists=False)

    @property
    def sysadmin(self):
        """Whether the user holds the role. What the current request may do as one is
        `admin_permission`: an API key can withhold the role."""
        return self.has_role("admin")

    @property
    def two_factor_required_by_policy(self) -> bool:
        """Whether the configuration requires a second factor from this account, set up or not."""
        config = current_app.config
        return (
            config["SECURITY_TWO_FACTOR_REQUIRED"]
            or (config["SECURITY_TWO_FACTOR_REQUIRED_FOR_ADMIN"] and self.sysadmin)
            or (
                config["SECURITY_TWO_FACTOR_REQUIRED_FOR_CERTIFIED_ORGS"]
                and self.organizations.filter(badges__kind=CERTIFIED).first() is not None
            )
        )

    @property
    def trusted_proconnect_sub(self) -> str | None:
        """The ProConnect identity trusted as the account holder's, if any."""
        identity = self.proconnect
        return identity.sub if identity is not None and identity.verified_at else None

    @property
    def second_factor_at_proconnect_only(self) -> bool:
        """Whether the account's only second factor is the one of its trusted ProConnect identity,
        which a login must then present as a udata one would be."""
        return self.trusted_proconnect_sub is not None and not self.tf_primary_method

    @property
    def signs_in_with_proconnect_only(self) -> bool:
        """Whether the account has no way in but its trusted ProConnect identity: no password to
        give it back, which a reset only takes reading the mailbox to do."""
        return not self.password and self.second_factor_at_proconnect_only

    @field(
        description="Whether this session may drop the password and the udata 2FA of the account",
        allow_null=True,
        visible_if=_admin_or_self,
    )
    def can_switch_to_proconnect_only(self) -> bool:
        # Circular import: the ProConnect login imports this model.
        from udata.auth.proconnect import can_switch_to_proconnect_only

        return not self.signs_in_with_proconnect_only and can_switch_to_proconnect_only(self)

    @field(
        description="Whether the account can sign in with a password",
        allow_null=True,
        visible_if=_admin_or_self,
    )
    def has_password(self) -> bool:
        return bool(self.password)

    @field(
        description="Whether the account has set up the udata 2FA",
        allow_null=True,
        visible_if=_admin_or_self,
    )
    def has_two_factor(self) -> bool:
        return bool(self.tf_primary_method)

    def check_tf_required(
        self, tf_setup_methods: list[tuple[str, str]], tf_fresh: bool
    ) -> tuple[bool, list[tuple[str, str]]]:
        """Check if current user requires two-factor authentication.

        :param tf_setup_methods: A tuple of (two_factor method, label) - methods
            the user has already set up (from all two-factor implementations)
        :param tf_fresh: if True then user has recently completed
            two-factor authentication on the requesting device
        :return: Whether TFA is required for this user and a possibly augmented
            list of allowable methods

        Overrides default implementation in Flask-Security to add configurable 2FA requirement for sysadmins.
        This is called AFTER the user has successfully authenticated.
        """
        if (self.two_factor_required_by_policy or len(tf_setup_methods) > 0) and (
            current_app.config["SECURITY_TWO_FACTOR_ALWAYS_VALIDATE"] or not tf_fresh
        ):
            return True, tf_setup_methods
        return False, tf_setup_methods

    def check_tf_required_setup(self) -> bool:
        """Check if current user requires two-factor authentication.
        This is called as part of two-factor setup to inform the caller

        N.B. this is only called from tf-setup - not from webauthn and
        is only used to improve UX - the above method check_tf_required is the
        definitive answer in the authentication path.
        Overrides default implementation in Flask-Security to add configurable 2FA requirement for sysadmins.
        """
        return self.two_factor_required_by_policy

    def self_web_url(self, **kwargs):
        return cdata_url(f"/users/{self._link_id(**kwargs)}", **kwargs)

    def self_api_url(self, **kwargs):
        return url_for(
            "api.user", user=self._link_id(**kwargs), **self._self_api_url_kwargs(**kwargs)
        )

    @property
    def visible(self):
        count = self.metrics.get("datasets", 0) + self.metrics.get("reuses", 0)
        return count > 0 and self.active

    @cached_property
    def resources_availability(self):
        """Return the percentage of availability for resources."""
        # Flatten the list.
        availabilities = list(chain(*[org.check_availability() for org in self.organizations]))
        # Filter out the unknown
        availabilities = [a for a in availabilities if type(a) is bool]
        if availabilities:
            # Trick will work because it's a sum() of booleans.
            return round(100.0 * sum(availabilities) / len(availabilities), 2)
        # if nothing is unavailable, everything is considered OK
        return 100

    @cached_property
    def datasets_org_count(self):
        """Return the number of datasets of user's organizations."""
        from udata.models import Dataset  # Circular imports.

        return sum(
            Dataset.objects(organization=org).visible().count() for org in self.organizations
        )

    @cached_property
    def followers_org_count(self):
        """Return the number of followers of user's organizations."""
        from udata.models import Follow  # Circular imports.

        return sum(Follow.objects(following=org).count() for org in self.organizations)

    @property
    def datasets_count(self):
        """Return the number of datasets of the user."""
        return self.metrics.get("datasets", 0)

    @property
    def followers_count(self):
        """Return the number of followers of the user."""
        return self.metrics.get("followers", 0)

    @field(description="Link to the API endpoint for this user", show_as_ref=True)
    def uri(self, *args, **kwargs):
        return self.self_api_url(*args, **kwargs)

    @field(description="Link to the udata web page for this user", show_as_ref=True)
    def page(self, *args, **kwargs):
        return self.self_web_url(*args, **kwargs)

    @classmethod
    def get(cls, id_or_slug):
        obj = cls.objects(slug=id_or_slug).first()
        return obj or cls.objects.get_or_404(id=id_or_slug)

    @classmethod
    def pre_save(cls, sender, document, **kwargs):
        cls.before_save.send(document)

    @classmethod
    def post_save(cls, sender, document, **kwargs):
        if "post_save" in kwargs.get("ignores", []):
            return
        cls.after_save.send(document)
        if kwargs.get("created"):
            cls.on_create.send(document)
        else:
            cls.on_update.send(document)

    @cached_property
    def json_ld(self):
        result = {
            "@type": "Person",
            "@context": "http://schema.org",
            "name": self.fullname,
        }

        if self.about:
            result["description"] = mdstrip(self.about)

        if self.avatar_url:
            result["image"] = self.avatar_url

        if self.website:
            result["url"] = self.website

        return result

    def _delete(self, *args, **kwargs):
        return Document.delete(self, *args, **kwargs)

    def delete(self, *args, **kwargs):
        raise NotImplementedError("""This method should not be using directly.
        Use `mark_as_deleted` (or `_delete` if you know what you're doing)""")

    def mark_as_deleted(self, notify: bool = True, delete_comments: bool = False):
        if self.avatar.filename is not None:
            try:
                storage = storages.avatars
                storage.delete(self.avatar.filename)
                storage.delete(self.avatar.original)
                for value in self.avatar.thumbnails.values():
                    storage.delete(value)
            except FileNotFoundError as e:
                log.error(f"File not found while deleting user #{self.id} avatar: {e}")

        copied_user = copy(self)
        self.email = f"{self.id}@deleted"
        self.slug = f"deleted-{self.id}"
        self.password = None
        self.active = False
        self.first_name = "DELETED"
        self.last_name = "DELETED"
        self.avatar = None
        self.avatar_url = None
        self.website = None
        self.about = None
        self.extras = None
        self.deleted = datetime.now(UTC)
        self.save()
        from udata.core.api_token.models import ApiToken

        ApiToken.objects(user=self, revoked_at=None).update(set__revoked_at=datetime.now(UTC))
        from udata.geopf.auth import revoke_token
        from udata.geopf.models import GeopfToken

        geopf_token = GeopfToken.objects(user=self).first()
        if geopf_token:
            revoke_token(geopf_token)
            geopf_token.delete()
        for organization in self.organizations:
            organization.members = [
                member for member in organization.members if member.user != self
            ]
            organization.save()
        # A deleted account must not leave pending requests or invitations behind in organizations.
        from udata.core.organization.models import Organization

        Organization.objects(requests__user=self).update(
            __raw__={"$pull": {"requests": {"user": self.id, "status": "pending"}}}
        )
        if delete_comments:
            from udata.core.discussions.models import Discussion

            for discussion in Discussion.objects(discussion__posted_by=self):
                # Remove all discussions with current user as only participant
                if all(message.posted_by == self for message in discussion.discussion):
                    discussion.delete()
                    continue

                for message in discussion.discussion:
                    if message.posted_by == self:
                        message.content = "DELETED"
                discussion.save()
        from udata.core.assistant.models import AssistantConversation

        AssistantConversation.objects(user=self).delete()
        from udata.models import Follow  # Circular imports.

        Follow.objects(follower=self).delete()
        Follow.objects(following=self).delete()
        # Remove related notifications
        from udata.features.notifications.models import Notification

        Notification.objects.with_user_in_details(self).delete()

        from udata.models import ContactPoint

        ContactPoint.objects(owner=self).delete()

        if notify:
            mails.account_deletion().send(copied_user)

    def request_password_rotation(self):
        """Mark the user for password rotation on next login and invalidate
        all ongoing sessions by changing its uniquifier."""
        self.password_rotation_demanded = datetime.now(UTC)
        self.save()
        datastore.set_uniquifier(self)

    def count_datasets(self):
        from udata.models import Dataset

        self.metrics["datasets"] = Dataset.objects(owner=self).visible().count()
        self.save(signal_kwargs={"ignores": ["post_save"]})

    def count_reuses(self):
        from udata.models import Reuse

        self.metrics["reuses"] = Reuse.objects(owner=self).visible().count()
        self.save(signal_kwargs={"ignores": ["post_save"]})

    def count_dataservices(self):
        from udata.core.dataservices.models import Dataservice

        self.metrics["dataservices"] = Dataservice.objects(owner=self).visible().count()
        self.save(signal_kwargs={"ignores": ["post_save"]})

    def count_followers(self):
        from udata.models import Follow

        self.metrics["followers"] = Follow.objects(until=None).followers(self).count()
        self.save(signal_kwargs={"ignores": ["post_save"]})

    def count_following(self):
        from udata.models import Follow

        self.metrics["following"] = Follow.objects.following(self).count()
        self.save(signal_kwargs={"ignores": ["post_save"]})


datastore = MongoEngineUserDatastore(db, User, Role)


# Extended User reference exposing `email` and `last_login_at`, for the contexts where
# org admins/editors are allowed to see member contact info — organization `members` and
# `requests`. Both are kept off the default `__ref_fields__` so they don't leak in
# activity/follow/post nested user references.
#
# `email` is declared here rather than reused from `__read_fields__` because the two
# obey different rules: `_visible_email` grants org members a partial address, while the
# user API hands third parties nothing (see `User.email`).
user_with_email_ref_fields = api.inherit(
    "UserReferenceWithEmail",
    User.__ref_fields__,
    {
        "email": fields.String(
            attribute=_visible_email,
            description="The user email, obfuscated unless the caller may see it",
            readonly=True,
        ),
        "last_login_at": User.__read_fields__["last_login_at"],
    },
)


pre_save.connect(User.pre_save, sender=User)
post_save.connect(User.post_save, sender=User)
post_save.connect(SpamMixin.post_save, sender=User)


def match_email_invitations(sender, **kwargs):
    """Link pending email invitations to the user owning their address.

    Runs on registration and on email change, keeping a single pending entry per organization.
    An organization the user already belongs to, or is already invited to, keeps that state: the
    email invitation is dropped. A pending request gives way to the invitation instead, since the
    invitation carries the role and assignments an admin chose.
    """
    from udata.core.organization.models import Organization
    from udata.core.organization.notifications import MembershipInvitationMatched
    from udata.features.notifications.constants import NotificationType
    from udata.features.notifications.models import Notification

    user = sender
    email = user.email.lower()
    for org in Organization.objects(
        requests__match={"kind": "invitation", "email": email, "status": "pending"}
    ):
        pending = org.pending_request(user)
        matched_requests = [
            r for r in org.pending_requests if r.kind == "invitation" and r.email == email
        ]
        if org.is_member(user) or (pending is not None and pending.kind == "invitation"):
            matched_ids = {r.id for r in matched_requests}
            org.requests = [r for r in org.requests if r.id not in matched_ids]
            org.save()
            continue
        if pending is not None:
            org.requests = [r for r in org.requests if r.id != pending.id]
            Notification.objects(
                type=NotificationType.ORGANIZATION_MEMBERSHIP_REQUESTED,
                details__request_organization=org,
                details__request_user=user,
                handled_at=None,
            ).mark_handled()
        for req in matched_requests:
            req.user = user
            req.email = None
        org.save()
        for req in matched_requests:
            MembershipInvitationMatched(org, req).dispatch()


User.on_create.connect(match_email_invitations)


@User.on_update.connect
def match_email_invitations_on_email_change(user, **kwargs):
    # Covers `/change-email` as well as sysadmins editing an address through the API.
    if "email" in user._get_changed_fields():
        match_email_invitations(user)
