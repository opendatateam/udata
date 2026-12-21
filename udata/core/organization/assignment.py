from datetime import UTC, datetime

from mongoengine import CASCADE
from mongoengine.signals import post_save

from udata.api_fields import field, generate_fields
from udata.auth.grants import Grant, Role, Scope
from udata.core.organization.models import Organization
from udata.core.owned import Owned
from udata.mongo import db

from .constants import ASSIGNABLE_OBJECT_TYPES


@generate_fields()
class Assignment(db.Document):
    user = field(
        db.ReferenceField("User", required=True, reverse_delete_rule=CASCADE),
    )
    organization = field(
        db.ReferenceField("Organization", required=True),
        readonly=True,
    )
    subject = field(
        db.GenericReferenceField(choices=ASSIGNABLE_OBJECT_TYPES, required=True),
    )
    created_at = field(db.DateTimeField(default=lambda: datetime.now(UTC)), readonly=True)

    meta = {
        "indexes": [
            {"fields": ["user", "organization"]},
            {"fields": ["user", "subject"], "unique": True},
        ],
    }


def assign(user, organization, subject):
    from udata.core.dataset.models import Dataset

    if not isinstance(subject, Dataset):
        Assignment(user=user, organization=organization, subject=subject).save()
        return
    grant = Grant(scope=Scope.DATASET, target=subject.id, roles=[Role.EDITOR])
    Organization.objects(
        id=organization.id, members__match={"user": user, "role": "partial_editor"}
    ).update_one(add_to_set__members__S__grants=grant)


def assignments_for(organization, user=None):
    """Keep the assignment API readable while other subjects still use Assignment."""
    from udata.core.dataset.models import Dataset

    legacy = Assignment.objects(organization=organization)
    if user:
        legacy = legacy(user=user)
    result = list(legacy)
    targets = [
        (member.user, grant.target)
        for member in organization.members
        if user is None or member.user == user
        for grant in member.grants
        if grant.is_dataset_assignment
    ]
    if targets:
        datasets = {
            d.id: d
            for d in Dataset.objects(
                organization=organization, id__in=[target for _, target in targets]
            )
        }
        result.extend(
            Assignment(user=recipient, organization=organization, subject=datasets[target])
            for recipient, target in targets
            if target in datasets
        )
    return result


def _auto_assign_on_create(sender, document, **kwargs):
    """Auto-assign an owned object to the current user if they are a partial editor."""
    if not kwargs.get("created"):
        return
    if not isinstance(document, Owned):
        return
    if document.__class__.__name__ not in ASSIGNABLE_OBJECT_TYPES:
        return

    from udata.auth import current_user_or_none

    user = current_user_or_none()
    if not document.organization or user is None:
        return
    member = document.organization.member(user)
    if member and member.role == "partial_editor":
        assign(user, document.organization, document)


post_save.connect(_auto_assign_on_create)


@Owned.on_owner_change.connect
def clean_assignments_on_owner_change(document, previous, **kwargs):
    """Remove all assignments for an object when its ownership changes (e.g. transfer)."""
    Assignment.objects(subject=document).delete()
    from udata.core.api_token.models import ApiToken
    from udata.core.dataset.models import Dataset
    from udata.core.user.models import User

    if not isinstance(document, Dataset):
        return
    target = {"scope": Scope.DATASET.value, "target": document.id}
    if isinstance(previous, Organization):
        Organization.objects(id=previous.id).update_one(
            __raw__={"$pull": {"members.$[].grants": target}}
        )
    for model in (ApiToken, User):
        model.objects(grants__target=document.id).update(__raw__={"$pull": {"grants": target}})
