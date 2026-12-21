from flask import abort, g
from flask_principal import Permission, RoleNeed
from mongoengine import Q

from udata.auth import admin_permission, current_user_or_none
from udata.auth.grants import Action, Entitlement
from udata.core.organization.permissions import OrganizationNeed


def rights(identity):
    return (right for right in identity.provides if isinstance(right, Entitlement))


def authorizes(identity, action, organization=None, dataset=None, owner=None):
    if RoleNeed("admin") in identity.provides:
        return True
    return any(
        action in r.actions and r.covers(organization, dataset, owner) for r in rights(identity)
    )


class DatasetPermission(Permission):
    """Adapter for RESTX permission fields and off-request notification recipients."""

    def __init__(self, dataset, action=None):
        super().__init__()
        self.dataset = dataset
        self.action = action

    def allows(self, identity):
        obj = self.dataset
        organization = obj.organization.id if obj.organization else None
        owner = obj.owner.id if obj.owner else None
        if isinstance(self.action, tuple):
            return all(
                authorizes(identity, action, organization, obj.id, owner) for action in self.action
            )
        if self.action:
            return authorizes(identity, self.action, organization, obj.id, owner)
        if not obj.private and not obj.deleted:
            return True
        if RoleNeed("admin") in identity.provides:
            return True
        if organization and any(
            isinstance(need, OrganizationNeed) and need.value == organization
            for need in identity.provides
        ):
            return True
        return any(
            readable(r, obj.deleted) and r.covers(organization, obj.id, owner)
            for r in rights(identity)
        )


class CloseDiscussionPermission(DatasetPermission):
    def __init__(self, dataset, author):
        super().__init__(dataset, Action.CLOSE)
        self.author = author

    def allows(self, identity):
        return self.author.allows(identity) or super().allows(identity)


def readable(right, deleted):
    if deleted:
        return Action.RESTORE in right.actions
    return bool(right.actions - {Action.CREATE, Action.SPEAK})


def visible_datasets(visible_query):
    identity = g.identity
    if RoleNeed("admin") in identity.provides:
        return Q()
    if user := current_user_or_none():
        visible_query |= Q(organization__in=user.organizations.only("id"))
    for right in rights(identity):
        if not readable(right, False):
            continue
        filters = Q()
        if right.organization:
            filters &= Q(organization=right.organization)
        if right.owner:
            filters &= Q(owner=right.owner)
        if right.dataset:
            filters &= Q(id=right.dataset)
        if not readable(right, True):
            filters &= Q(deleted=None)
        if not filters:
            return Q()
        visible_query |= filters
    return visible_query


CAPABILITIES = {
    "edit": Action.UPDATE,
    "delete": Action.DELETE,
    "archive": Action.ARCHIVE,
    "restore": Action.RESTORE,
    "change_visibility": Action.VISIBILITY,
    "reorder_resources": Action.REORDER,
    "edit_resources": (
        Action.UPDATE_RESOURCE,
        Action.CREATE_RESOURCE,
        Action.REPLACE,
        Action.DELETE_RESOURCE,
        Action.REORDER,
    ),
    "update_resource_metadata": Action.UPDATE_RESOURCE,
    "create_resource": Action.CREATE_RESOURCE,
    "replace_resource": Action.REPLACE,
    "delete_resource": Action.DELETE_RESOURCE,
}


def changed_fields(before, after):
    return {k for k in before.keys() | after.keys() if before.get(k) != after.get(k)}


def check_resource_change(dataset, before, after):
    changed = changed_fields(before, after)
    if "url" in changed:
        dataset.permissions["replace_resource"].test()
    if changed - {"url"}:
        dataset.permissions["update_resource_metadata"].test()


def check_dataset_change(dataset, before):
    after = dataset.to_mongo()
    changed = changed_fields(before, after)
    if changed & {"owner", "organization"}:
        admin_permission.test()
    if "private" in changed:
        dataset.permissions["change_visibility"].test()
    if "archived" in changed:
        dataset.permissions["archive"].test()
    if "deleted" in changed:
        dataset.permissions["delete" if dataset.deleted else "restore"].test()
        if dataset.deleted and dataset.doi:
            abort(409)
    if changed - {"resources", "private", "archived", "deleted"}:
        dataset.permissions["edit"].test()
    if "resources" not in changed:
        return
    old = {item["_id"]: item for item in before.get("resources", [])}
    new = {item["_id"]: item for item in after.get("resources", [])}
    if len(new) != len(dataset.resources):
        abort(400, "Duplicate resource ids")
    if old.keys() - new.keys():
        dataset.permissions["delete_resource"].test()
    if new.keys() - old.keys():
        dataset.permissions["create_resource"].test()
    if [i for i in old if i in new] != [i for i in new if i in old]:
        dataset.permissions["reorder_resources"].test()
    for rid in old.keys() & new.keys():
        check_resource_change(dataset, old[rid], new[rid])
