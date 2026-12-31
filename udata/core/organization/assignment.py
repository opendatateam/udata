"""Grant editor rights on creation and revoke grants on purge.

A transfer leaves the grants of the previous organization in place: they only apply
while the object belongs to it.
"""

from mongoengine.signals import post_delete, post_save

from udata.auth import current_user_or_none
from udata.auth.grants import Grant, Scope
from udata.core.api_token.models import ApiToken
from udata.core.organization.models import Organization
from udata.core.user.models import User
from udata.mongo import db

from .constants import ASSIGNABLE_OBJECT_TYPES


@post_save.connect
def auto_assign(sender, document, created=False, **kwargs):
    if not created or sender.__name__ not in ASSIGNABLE_OBJECT_TYPES or not document.organization:
        return
    user = current_user_or_none()
    if user and (member := document.organization.member(user)) and not member.edits_all:
        document.organization.add_member_grant(user, Grant.editor(document), automatic=True)


def revoke_on_purge(sender, document, **kwargs):
    target = {"scope": Scope.of(document).value, "target": Grant.target.to_mongo(document.id)}
    Organization.objects(members__grants__target=document.id).update(
        __raw__={"$pull": {"members.$[].grants": target}}
    )
    Organization.objects(requests__grants__target=document.id).update(
        __raw__={"$pull": {"requests.$[].grants": target}}
    )
    for model in (ApiToken, User):
        model.objects(grants__target=document.id).update(__raw__={"$pull": {"grants": target}})


# A global receiver disables MongoEngine bulk deletion even for unrelated models.
for scope in Scope:
    if scope != Scope.PLATFORM:
        post_delete.connect(revoke_on_purge, sender=db.resolve_model(scope.model_name))
