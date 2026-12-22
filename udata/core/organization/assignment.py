"""The assignments API presents targeted editor roles held by members."""

from collections import defaultdict

from mongoengine.signals import post_delete, post_save

from udata.api_fields import field, generate_fields
from udata.auth import acting_user
from udata.auth.grants import Grant, Scope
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
    Organization.objects(
        id=organization.id, members__match={"user": user, "role": "partial_editor"}
    ).update_one(push__members__S__grants=grant)


def assignments_for(organization, user=None):
    by_type = defaultdict(list)
    for member in organization.members:
        if user is None or member.user == user:
            for grant in member.grants:
                if grant.is_assignment:
                    by_type[grant.scope].append((member.user, grant))
    for scope, entries in by_type.items():
        subjects = {
            s.id: s
            for s in db.resolve_model(scope.model_name).objects(
                organization=organization, id__in=[grant.target for _, grant in entries]
            )
        }
        for recipient, grant in entries:
            if grant.target in subjects:
                yield Assignment(
                    id=grant.id,
                    user=recipient,
                    organization=organization,
                    subject=subjects[grant.target],
                    created_at=grant.created_at or grant.id.generation_time,
                )


@post_save.connect
def auto_assign(sender, document, created=False, **kwargs):
    if not created or sender.__name__ not in ASSIGNABLE_OBJECT_TYPES or not document.organization:
        return
    user = acting_user()
    if user and document.organization.is_partial_editor(user):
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
    Visualization,
):
    post_delete.connect(revoke_on_purge, sender=model)
