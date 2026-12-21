import logging
from datetime import UTC, datetime

from udata.auth import current_user, login_required
from udata.auth.access import Access
from udata.auth.grants import Action
from udata.models import Organization, User

from .models import Transfer

log = logging.getLogger(__name__)


@login_required
def request_transfer(subject, recipient, comment):
    """Initiate a transfer request"""
    Access(subject, Action.TRANSFER).test()
    if recipient == (subject.organization or subject.owner):
        raise ValueError("Recipient should be different than the current owner")
    if Transfer.objects(subject=subject, status="pending").count():
        raise ValueError("A transfer of this object is already pending")
    transfer = Transfer.objects.create(
        user=current_user(),
        owner=subject.organization or subject.owner,
        recipient=recipient,
        subject=subject,
        comment=comment,
    )
    return transfer


@login_required
def accept_transfer(transfer, comment=None):
    """Accept an incoming a transfer request"""
    Access(transfer.recipient, Action.RESPOND).test()

    subject = transfer.subject
    recipient = transfer.recipient

    # Contact points belong to an owner, so they cannot follow the subject as-is: each one
    # is replaced by its equivalent under the recipient. Reuses have no contact points at
    # all, hence the `getattr`. Resolved before the transfer is marked accepted because
    # `for_owner` writes to the database and can fail, and a transfer that has already
    # responded is refused by the API, leaving no way to retry.
    contact_points = [
        contact_point.for_owner(recipient)
        for contact_point in getattr(subject, "contact_points", None) or []
    ]

    transfer.responded = datetime.now(UTC)
    transfer.responder = current_user()
    transfer.status = "accepted"
    transfer.response_comment = comment
    transfer.save()
    Transfer.after_handle.send(transfer)

    if isinstance(recipient, Organization):
        subject.organization = recipient
    elif isinstance(recipient, User):
        subject.owner = recipient
    if contact_points:
        subject.contact_points = contact_points

    subject.save()

    return transfer


@login_required
def refuse_transfer(transfer, comment=None):
    """Refuse an incoming a transfer request"""
    Access(transfer.recipient, Action.RESPOND).test()

    transfer.responded = datetime.now(UTC)
    transfer.responder = current_user()
    transfer.status = "refused"
    transfer.response_comment = comment
    transfer.save()
    Transfer.after_handle.send(transfer)

    return transfer
