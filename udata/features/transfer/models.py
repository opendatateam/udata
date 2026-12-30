import logging
from datetime import UTC, datetime

from blinker import Signal
from mongoengine.fields import DateTimeField, GenericReferenceField, ReferenceField, StringField
from mongoengine.signals import post_save

from udata.api_fields import field, generate_fields
from udata.core.owned import Owned
from udata.i18n import lazy_gettext as _
from udata.mongo.document import UDataDocument as Document

log = logging.getLogger(__name__)

__all__ = ("Transfer",)


TRANSFER_STATUS = {
    "pending": _("Pending"),
    "accepted": _("Accepted"),
    "refused": _("Refused"),
}

# Class names rather than the classes themselves, to keep this module free of imports from
# every transferable model. These lists are the single source of truth for what a transfer
# accepts: the API reads them back to reject a class before it queries with it, because a
# generic reference is only validated on save, long after that lookup ran.
TRANSFERABLE_SUBJECTS = ["Dataset", "Reuse", "Dataservice", "Topic"]
TRANSFER_PERSONS = ["User", "Organization"]


def filter_by_subject_type(transfers, class_name):
    return transfers.filter(__raw__={"subject._cls": class_name})


# Every field is readonly: a transfer is only written by `request_transfer`, `accept_transfer`
# and `refuse_transfer`.
@generate_fields(
    paginable=False,
    standalone_filters=[
        {
            "key": "subject_type",
            "query": filter_by_subject_type,
            "type": str,
            "choices": TRANSFERABLE_SUBJECTS,
            "help": "Type of the transferred object",
        },
    ],
)
class Transfer(Document):
    user = field(
        ReferenceField("User"),
        readonly=True,
        allow_null=True,
        description="The user who requested the transfer",
    )
    owner = field(
        GenericReferenceField(required=True, choices=TRANSFER_PERSONS),
        readonly=True,
        description="The user or organization owning the object when the transfer was requested",
    )
    recipient = field(
        GenericReferenceField(required=True, choices=TRANSFER_PERSONS),
        readonly=True,
        filterable={"help": "ID of user or organization"},
        description="The user or organization receiving the transferred object",
    )
    subject = field(
        GenericReferenceField(required=True, choices=TRANSFERABLE_SUBJECTS),
        readonly=True,
        filterable={"help": "ID of dataset, dataservice, reuse…"},
        description="The transferred object",
    )
    comment = field(
        StringField(), readonly=True, description="A comment about the transfer request"
    )
    status = field(
        StringField(choices=list(TRANSFER_STATUS), default="pending"),
        readonly=True,
        filterable={"help": "Status of the transfer request"},
        description="The current transfer request status",
    )

    created = field(
        DateTimeField(default=lambda: datetime.now(UTC), required=True),
        readonly=True,
        description="The transfer request date",
    )

    responded = field(DateTimeField(), readonly=True, description="The transfer response date")
    responder = ReferenceField("User")
    response_comment = field(
        StringField(), readonly=True, description="A comment about the transfer response"
    )

    on_create = Signal()
    after_handle = Signal()

    meta = {
        "indexes": [
            "owner",
            "recipient",
            "created",
            "status",
        ]
    }

    @classmethod
    def post_save(cls, sender, document, **kwargs):
        """Handle post save signal for Transfer documents."""
        # Only trigger on_create signal on creation, not on every save
        if kwargs.get("created"):
            cls.on_create.send(document)


# Connect the post_save signal
post_save.connect(Transfer.post_save, sender=Transfer)


@Owned.on_owner_change.connect
def drop_pending_transfers_on_owner_change(document, previous, **kwargs):
    """A transfer is offered by the owner at the time of the request: once the subject has
    changed hands, accepting it would take the subject from its new owner without consent."""
    Transfer.objects(subject=document, status="pending").delete()
