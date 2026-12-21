from collections import namedtuple
from functools import partial

from flask import g

from udata.auth import Permission, current_user_or_none, identity_loaded
from udata.auth.grants import EDITOR, Action, Entitlement, resolve
from udata.core.organization.models import Organization
from udata.utils import get_by

OrganizationNeed = namedtuple("organization", ("role", "value"))
OrganizationAdminNeed = partial(OrganizationNeed, "admin")
OrganizationEditorNeed = partial(OrganizationNeed, "editor")
OrganizationPartialEditorNeed = partial(OrganizationNeed, "partial_editor")

AssignmentNeed = namedtuple("assignment", ("object_class", "object_id"))
VoiceNeed = namedtuple("voice", ("organization", "dataset"))


class EditOrganizationPermission(Permission):
    """Permissions to edit organization assets"""

    def __init__(self, org):
        need = OrganizationAdminNeed(org.id)
        super().__init__(need)


class OrganizationPrivatePermission(Permission):
    """Permission to see organization private assets"""

    def __init__(self, org):
        super().__init__(
            OrganizationAdminNeed(org.id),
            OrganizationEditorNeed(org.id),
            OrganizationPartialEditorNeed(org.id),
        )


def organization_needs(user, *, legacy_key=False) -> set:
    """What `user` may do as a member of organizations: a role in each, and the objects
    assigned to them as a partial editor."""
    from udata.core.organization.assignment import Assignment

    needs = set() if legacy_key else resolve(user.grants)
    needs.add(Entitlement(EDITOR | {Action.CREATE}, owner=user.id))
    for org in Organization.objects(members__user=user.id).only("members"):
        membership = get_by(org.members, user=user)
        needs.add(OrganizationNeed(membership.role, org.id))
        for right in resolve(membership.grants, org.id):
            needs.add(right)
            if Action.SPEAK in right.actions:
                needs.add(VoiceNeed(org.id, right.dataset))
        actions = {Action.CREATE}
        if membership.role in ("admin", "editor"):
            actions.update(EDITOR)
        needs.add(Entitlement(frozenset(actions), organization=org.id))
    for raw in (
        Assignment.objects(user=user.id)
        .only("subject", "organization")
        .no_dereference()
        .as_pymongo()
    ):
        subject = raw["subject"]
        if subject["_cls"] == "Dataset":
            needs.add(
                Entitlement(EDITOR, organization=raw["organization"], dataset=subject["_ref"].id)
            )
        needs.add(AssignmentNeed(subject["_cls"], subject["_ref"].id))
    return needs


@identity_loaded.connect
def inject_organization_needs(sender, identity, **kwargs):
    if user := current_user_or_none():
        identity.provides.update(
            organization_needs(user, legacy_key=getattr(g, "legacy_key", False))
        )
