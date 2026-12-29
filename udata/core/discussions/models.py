import fnmatch
import logging
from datetime import UTC, datetime
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from bson import ObjectId
from flask import current_app, g, url_for
from flask_restx.inputs import boolean
from mongoengine import EmbeddedDocument
from mongoengine.errors import ValidationError
from mongoengine.fields import (
    DateTimeField,
    EmbeddedDocumentField,
    GenericReferenceField,
    ListField,
    ReferenceField,
    StringField,
)
from mongoengine.signals import post_save

from udata import uris
from udata.api import api
from udata.api_fields import field, generate_fields
from udata.auth import current_user_or_none
from udata.auth.access import Access
from udata.auth.grants import Action, Scope
from udata.core.linkable import Linkable
from udata.core.organization.models import Organization
from udata.core.owned import check_producer_change
from udata.core.spam.models import SpamMixin, spam_protected
from udata.i18n import lazy_gettext as _
from udata.mongo.document import UDataDocument as Document
from udata.mongo.errors import FieldValidationError
from udata.mongo.extras_fields import ExtrasField
from udata.mongo.uuid_fields import AutoUUIDField

from .constants import COMMENT_SIZE_LIMIT, DISCUSSION_SUBJECTS
from .signals import (
    on_discussion_closed,
    on_discussion_deleted,
    on_discussion_message_deleted,
    on_new_discussion,
    on_new_discussion_comment,
)

log = logging.getLogger(__name__)


# Editing is reserved for the author. These actions cannot be granted to a moderator.
UPDATE_DISCUSSION = "discussion:update"
UPDATE_MESSAGE = "discussion:update_message"


def speak_as(organization, subject) -> Access:
    """A grant on the subject only allows speaking for its producer."""
    target = subject if subject is None or subject.organization == organization else organization
    return Access(target, Action.SPEAK)


def can_edit(subject, user, organization):
    if organization:
        return speak_as(organization, subject).can()
    return Access(user, Action.PARTICIPATE).can()


@generate_fields()
class Message(SpamMixin, EmbeddedDocument):
    verbose_name = _("message")

    id = field(AutoUUIDField(), readonly=True, description="The message identifier")
    content = field(
        StringField(required=True, max_length=COMMENT_SIZE_LIMIT),
        description="The message body",
    )
    posted_on = field(
        DateTimeField(default=lambda: datetime.now(UTC), required=True),
        readonly=True,
        description="The message posting date",
    )
    posted_by = field(
        ReferenceField("User"),
        readonly=True,
        allow_null=True,
        description="The message author",
    )
    posted_by_organization = field(
        ReferenceField("Organization"),
        readonly=True,
        allow_null=True,
        description="The organization to show to users",
    )
    last_modified_at = field(
        DateTimeField(),
        readonly=True,
        allow_null=True,
        description="The message last edit date",
    )

    @property
    def is_reply(self) -> bool:
        messages = getattr(self._instance, "discussion", None)
        return bool(messages) and messages[0].id != self.id

    @property
    @field(description="Actions the current credential may perform on this message")
    def permissions(self) -> list[str]:
        subject = getattr(self._instance, "subject", None)
        author = can_edit(subject, self.posted_by, self.posted_by_organization)
        actions = []
        if self.is_reply and (author or Access(subject, Action.DELETE_MESSAGE).can()):
            actions.append(Action.DELETE_MESSAGE)
        if author:
            actions.append(UPDATE_MESSAGE)
        return actions

    @property
    def posted_by_name(self):
        return (
            self.posted_by_organization.name
            if self.posted_by_organization
            else self.posted_by.fullname
        )

    @property
    def posted_by_org_or_user(self):
        return self.posted_by_organization or self.posted_by

    def fields_to_check_for_spam(self):
        return {"content": self.content}

    def spam_report_message(self, breadcrumb):
        message = "Spam potentiel dans le message"
        if self.posted_by_org_or_user:
            message += f" de [{self.posted_by_name}]({self.posted_by_org_or_user.url_for()})"

        if len(breadcrumb) != 2:
            log.warning(
                f"`spam_report_message` called on message with a breadcrumb of {len(breadcrumb)} elements.",
                extra={"breadcrumb": breadcrumb},
            )
            return message

        discussion = breadcrumb[0]
        if not isinstance(discussion, Discussion):
            log.warning(
                "`spam_report_message` called on message with a breadcrumb not containing a Discussion at index 0.",
                extra={"breadcrumb": breadcrumb},
            )
            return message

        message += f" sur la discussion « [{discussion.title}]({discussion.url_for()}) »"
        return message


def is_valid_notification_external_url(url) -> bool:
    """True if `url` is an http(s) URL whose host is in the allow-list.

    Used both as the write-time validator (via `NotificationExtra`) and the
    read-time filter (in `Discussion.notification_url`). Keeping a single
    source of truth means a config change is reflected on both sides.
    """
    if not url or not isinstance(url, str):
        return False
    try:
        # Delegate scheme, credentials and well-formedness checks to the
        # shared URL validator instead of reimplementing them. It also rejects
        # malformed URLs (no `ValueError` from `urlparse` bubbles up), userinfo
        # (a `attacker.com\@host` phishing vector) and dangerous schemes such
        # as `javascript:`. The extra local/private/TLD checks it performs are
        # safe here: the URL is only ever shown in a mail, never fetched.
        uris.validate(url, schemes=("http", "https"), credentials=False)
    except uris.ValidationError:
        return False
    host = urlparse(url).hostname or ""
    allowed = current_app.config.get("DISCUSSION_ALLOWED_EXTERNAL_DOMAINS", [])
    # `fnmatchcase` keeps the match deterministic across OSes (`fnmatch` is
    # case-insensitive on Windows). `hostname` is already lowercased by Python.
    return any(fnmatch.fnmatchcase(host, pattern) for pattern in allowed)


def _validate_notification_external_url(value):
    if not is_valid_notification_external_url(value):
        raise ValidationError("Invalid or disallowed notification.external_url")


class NotificationExtra(EmbeddedDocument):
    """Typed sub-document of `Discussion.extras["notification"]`.

    `external_url` lets a third-party frontend (e.g. Ecosphères) override the
    URL pointed to in notification emails; it is validated here against the
    `DISCUSSION_ALLOWED_EXTERNAL_DOMAINS` allow-list.
    """

    external_url = StringField(validation=_validate_notification_external_url)


def filter_by_organization(base_query, filter_value):
    # Deferred: `Dataservice` imports `Discussion` at module level, so importing the subject
    # models here would load `Reuse` — which declares a delete rule on `Dataservice` — before
    # `Dataservice` itself is registered.
    from udata.core.dataservices.models import Dataservice
    from udata.core.dataset.models import Dataset
    from udata.core.post.models import Post
    from udata.core.reuse.models import Reuse

    org = Organization.objects.get_or_404(id=filter_value)
    subjects = (
        list(Reuse.objects(organization=org).only("id"))
        + list(Dataset.objects(organization=org).only("id"))
        + list(Dataservice.objects(organization=org).only("id"))
        + list(Post.objects(organization=org).only("id"))
    )
    return base_query(subject__in=subjects)


def filter_by_user(base_query, filter_value):
    return base_query(discussion__posted_by=ObjectId(filter_value))


def filter_by_closed(base_query, filter_value):
    if filter_value:
        return base_query(closed__ne=None)
    return base_query(closed=None)


def subject_read_permission(subject) -> Access | None:
    """Organizations are public and topic drafts can be shared by link."""
    if subject is None or Scope.of(subject) in {Scope.TOPIC, Scope.ORGANIZATION}:
        return None
    return Access(subject)


def subject_is_readable(subject) -> bool:
    read = subject_read_permission(subject)
    return read is None or read.can()


def check_subject_is_readable(subject, field, **_kwargs):
    # Same message as an unknown id, so the answer doesn't tell a hidden object exists.
    if not subject_is_readable(subject):
        raise FieldValidationError(field=field, message=f"Unknown reference '{subject.id}'")


def check_organization_voice(organization, obj, **_kwargs):
    """Check the current user may speak in the name of `organization` in the discussion `obj`.

    Also run on replies, whose organization is not a `Discussion` field.
    """
    if not organization:
        return
    organization = Organization.objects(id=organization.id).first()
    if not organization:
        raise FieldValidationError(_("Unknown organization"), field="organization")
    if not speak_as(organization, obj.subject).can():
        raise FieldValidationError(
            _("Permission denied for this organization"), field="organization"
        )


@generate_fields(
    searchable=True,
    default_sort="-created",
    additional_sorts=[{"key": "discussion.posted_on", "value": "discussion.posted_on"}],
    standalone_filters=[
        {
            "key": "closed",
            "type": boolean,
            "query": filter_by_closed,
            "help": "Filters discussions on their closed status if specified",
        },
        {
            "key": "org",
            "type": str,
            "constraints": ["objectid"],
            "query": filter_by_organization,
            "help": "Filter discussions for a given organization",
        },
        {
            "key": "user",
            "type": str,
            "constraints": ["objectid"],
            "query": filter_by_user,
            "help": "Filter discussions created by a user",
        },
    ],
)
class Discussion(SpamMixin, Linkable, Document):
    verbose_name = _("discussion")

    user = field(
        ReferenceField("User"),
        readonly=True,
        allow_null=True,
        description="The discussion author",
    )
    organization = field(
        ReferenceField("Organization"),
        allow_null=True,
        description="The organization to publish on behalf of",
        checks=[check_organization_voice, check_producer_change],
    )

    subject = field(
        GenericReferenceField(choices=DISCUSSION_SUBJECTS, required=True),
        nested_fields=api.model_reference,
        description="The discussion target object",
        checks=[check_subject_is_readable],
        filterable={
            "key": "for",
            "is_list": True,
            "help": "Filter discussions for a given subject",
        },
    )
    title = field(StringField(required=True), sortable=True, description="The discussion title")
    discussion = field(
        ListField(EmbeddedDocumentField(Message)),
        readonly=True,
        description="The list of messages in the discussion",
    )
    created = field(
        DateTimeField(default=lambda: datetime.now(UTC), required=True),
        readonly=True,
        sortable=True,
        description="The discussion creation date",
    )
    closed = field(
        DateTimeField(),
        readonly=True,
        sortable=True,
        allow_null=True,
        description="The discussion closing date",
    )
    closed_by = field(
        ReferenceField("User"),
        readonly=True,
        allow_null=True,
        description="The user who closed the discussion",
    )
    closed_by_organization = field(
        ReferenceField("Organization"),
        readonly=True,
        allow_null=True,
        description="The organization who closed the discussion",
    )
    extras = field(
        ExtrasField({"notification": NotificationExtra}),
        description="Extra attributes as key-value pairs",
    )

    meta = {
        "indexes": [
            {
                "fields": ["$title", "$discussion.content"],
                "default_language": "french",
                "weights": {"title": 10, "discussion.content": 5},
            },
            "user",
            "subject",
            "-created",
        ],
        "ordering": ["-created"],
        "auto_create_index_on_save": True,
    }

    @property
    @field(description="Actions the current credential may perform on this discussion")
    def permissions(self) -> list[str]:
        if can_edit(self.subject, self.user, self.organization):
            return [Action.CLOSE, Action.DELETE_DISCUSSION, UPDATE_DISCUSSION]
        return [
            action
            for action in (Action.CLOSE, Action.DELETE_DISCUSSION)
            if Access(self.subject, action).can()
        ]

    @property
    def closed_by_name(self):
        if self.closed_by_organization:
            return self.closed_by_organization.name

        if self.closed_by:
            return self.closed_by.fullname

        return None

    @property
    def closed_by_org_or_user(self):
        return self.closed_by_organization or self.closed_by

    def person_involved(self, person):
        """Return True if the given person has been involved in the

        discussion, False otherwise.
        """
        return any(message.posted_by == person for message in self.discussion)

    def fields_to_check_for_spam(self):
        fields = {"title": self.title}
        # Discussion should always have a first message but it's not the case in some tests…
        if len(self.discussion):
            fields["discussion.0.content"] = self.discussion[0].content
        return fields

    def embeds_to_check_for_spam(self):
        return self.discussion[1:]

    def spam_is_whitelisted(self) -> bool:
        if current_user_or_none() is None or not hasattr(g, "identity"):
            return False

        # On creation the subject may only carry its id.
        self.subject.reload()
        return Access(self.subject, Action(f"{Scope.of(self.subject)}:update")).can()

    def __str__(self):
        return self.title or ""

    @field(description="The discussion web URL")
    def self_web_url(self, **kwargs):
        return self.subject.self_web_url(append="/discussions", discussion_id=self.id, **kwargs)

    @field(rename="url", description="The discussion API URI")
    def self_api_url(self, **kwargs):
        return url_for("api.discussion", id=self.id, **self._self_api_url_kwargs(**kwargs))

    @property
    def notification_url(self):
        """URL to point to in notification emails.

        Returns the allow-listed `extras.notification.external_url` when present
        and valid (e.g. a Topic displayed on a third-party platform such as
        Ecosphères), otherwise the subject's canonical page via `url_for()`.

        Defense in depth: re-validate the stored `external_url` at read-time.
        Data written before the validator existed, raw DB writes (imports,
        migrations), or a config change tightening the allow-list could all
        leave an unsafe URL in storage.
        """
        external_url = self._notification_external_url()
        if external_url:
            parts = urlparse(external_url)
            query = urlencode(
                [*parse_qsl(parts.query, keep_blank_values=True), ("discussion_id", str(self.id))]
            )
            return urlunparse(parts._replace(query=query))
        return self.url_for()

    @property
    def subject_notification_url(self):
        """URL to point to in a notification about the discussions of the subject as a
        whole, such as a digest line: the same platform as `notification_url`, without
        pointing at this thread."""
        return self._notification_external_url() or self.subject.self_web_url(append="/discussions")

    def _notification_external_url(self) -> str | None:
        # Raw DB writes (imports, migrations) bypassing mongoengine validation
        # can leave `notification` set to `None`, hence the `or {}` coercion.
        notification = (self.extras or {}).get("notification") or {}
        meta_url = notification.get("external_url")
        return meta_url if is_valid_notification_external_url(meta_url) else None

    def spam_report_message(self, breadcrumb):
        message = f"Spam potentiel sur la discussion « [{self.title}]({self.url_for()}) »"
        if self.user:
            message += f" de [{self.user.fullname}]({self.user.url_for()})"

        return message

    @spam_protected()
    def signal_new(self):
        on_new_discussion.send(self)

    @spam_protected(lambda discussion, message: discussion.discussion[message] if message else None)
    def signal_close(self, message):
        on_discussion_closed.send(self, message=message)

    @spam_protected(lambda discussion, message: discussion.discussion[message])
    def signal_comment(self, message):
        on_new_discussion_comment.send(self, message=message)

    def delete(self, *args, **kwargs):
        """Delete the discussion and send deletion signal"""
        result = super().delete(*args, **kwargs)
        on_discussion_deleted.send(self)
        return result

    def remove_message(self, message_id):
        """Remove a message by its UUID and trigger deletion signal"""
        for i, message in enumerate(self.discussion):
            if message.id == message_id:
                self.discussion.pop(i)
                self.save()

                from udata.core.reports.models import Report

                Report.mark_subject_deleted_by_embed_id(self, message.id)

                on_discussion_message_deleted.send(self, message=message)
                return


post_save.connect(Discussion.post_save, sender=Discussion)
