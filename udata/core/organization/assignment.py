"""The assignments API presents targeted editor roles held by members."""

from mongoengine.signals import post_delete, post_save

from udata.api_fields import field, generate_fields
from udata.auth import current_user_or_none
from udata.auth.grant_api import grant_targets
from udata.auth.grants import Grant, Role, Scope
from udata.core.api_token.models import ApiToken
from udata.core.organization.models import Organization
from udata.core.owned import Owned
from udata.core.user.models import User
from udata.models import (
    ContactPoint,
    Dataservice,
    Dataset,
    Harvest,
    Post,
    Reuse,
    Topic,
    Visualization,
)
from udata.mongo import db

from .constants import ASSIGNABLE_OBJECT_TYPES


@generate_fields()
class Assignment(db.EmbeddedDocument):
    """API representation of a member's editor grant, never persisted separately."""

    id = field(db.ObjectIdField(), readonly=True)
    user = field(db.ReferenceField("User", required=True))
    organization = field(db.ReferenceField("Organization", required=True), readonly=True)
    subject = field(db.GenericReferenceField(choices=ASSIGNABLE_OBJECT_TYPES, required=True))
    created_at = field(db.DateTimeField(), readonly=True)


def assign(user, organization, subject):
    grant = Grant.editor(subject)
    # The member may have become an editor since the object was created.
    editors = {"scope": Scope.ORGANIZATION, "role": {"$in": [Role.ADMIN, Role.EDITOR]}}
    recipient = {
        "user": user.id,
        "grants": {"$not": {"$elemMatch": {"$or": [editors, grant.identity]}}},
    }
    Organization.objects(
        id=organization.id, __raw__={"members": {"$elemMatch": recipient}}
    ).update_one(push__members__S__grants=grant)


def assignments_for(organization, user=None):
    entries = [
        (member.user, grant)
        for member in organization.members
        if user is None or member.user == user
        for grant in member.grants
        if grant.is_assignment
    ]
    subjects = grant_targets((grant for _, grant in entries), organization)
    for recipient, grant in entries:
        if subject := subjects.get((grant.scope, grant.target)):
            yield Assignment(
                id=grant.id,
                user=recipient,
                organization=organization,
                subject=subject,
                created_at=grant.created_at,
            )


@post_save.connect
def auto_assign(sender, document, created=False, **kwargs):
    if not created or sender.__name__ not in ASSIGNABLE_OBJECT_TYPES or not document.organization:
        return
    user = current_user_or_none()
    if user and (member := document.organization.member(user)) and not member.edits_all:
        assign(user, document.organization, document)


@Owned.on_owner_change.connect
def revoke_on_transfer(document, previous, **kwargs):
    if not isinstance(previous, Organization) or not (scope := Scope.for_model(type(document))):
        return
    target = {"scope": scope.value, "target": document.id}
    Organization.objects(id=previous.id, members__grants__target=document.id).update_one(
        __raw__={"$pull": {"members.$[].grants": target}}
    )
    ApiToken.objects(organization=previous, grants__target=document.id).update(
        __raw__={"$pull": {"grants": target}}
    )


def revoke_on_purge(sender, document, **kwargs):
    target = {"scope": Scope.of(document).value, "target": document.id}
    Organization.objects(members__grants__target=document.id).update(
        __raw__={"$pull": {"members.$[].grants": target}}
    )
    for model in (ApiToken, User):
        model.objects(grants__target=document.id).update(__raw__={"$pull": {"grants": target}})


# A global receiver disables MongoEngine bulk deletion even for unrelated models.
for model in (
    ContactPoint,
    Dataset,
    Dataservice,
    Harvest,
    Organization,
    Post,
    Reuse,
    Topic,
    User,
    Visualization,
):
    post_delete.connect(revoke_on_purge, sender=model)
