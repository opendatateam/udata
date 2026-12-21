"""The assignments API presents targeted editor roles held by members."""

from collections import defaultdict

from flask import g, has_request_context
from mongoengine.signals import post_delete, post_save

from udata.api_fields import field, generate_fields
from udata.auth import current_user_or_none
from udata.auth.grants import Grant, Scope
from udata.core.organization.models import Organization
from udata.core.owned import Owned
from udata.models import (
    ContactPoint,
    Dataset,
    Dataservice,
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
            for s in db.resolve_model(scope.capitalize()).objects(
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
    key = getattr(g, "scoped_key", None) if has_request_context() else None
    user = key.user if key else current_user_or_none()
    if user and (member := document.organization.member(user)) and member.role == "partial_editor":
        assign(user, document.organization, document)


@Owned.on_owner_change.connect
def revoke_targeted_grants(document, previous, **kwargs):
    from udata.core.api_token.models import ApiToken
    from udata.core.user.models import User

    scope = Scope.for_model(type(document))
    if not scope or scope == Scope.COMMUNITY:
        return
    target = {"scope": scope.value, "target": document.id}
    if isinstance(previous, Organization):
        Organization.objects(id=previous.id).update_one(
            __raw__={"$pull": {"members.$[].grants": target}}
        )
    for model in (ApiToken, User):
        model.objects(grants__target=document.id).update(__raw__={"$pull": {"grants": target}})


def revoke_on_purge(sender, document, **kwargs):
    revoke_targeted_grants(document, document.organization)


# A global receiver disables MongoEngine bulk deletion even for unrelated models.
for model in (ContactPoint, Dataset, Dataservice, Harvest, Post, Reuse, Topic, Visualization):
    post_delete.connect(revoke_on_purge, sender=model)
