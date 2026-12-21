"""Scoped dataset rights. Stored grants are never generic API write fields."""

from dataclasses import dataclass
from enum import StrEnum

from bson import ObjectId
from mongoengine import EmbeddedDocument, ValidationError
from mongoengine.fields import EnumField, ListField, ObjectIdField


class Action(StrEnum):
    CREATE = "dataset:create"
    UPDATE = "dataset:update"
    VISIBILITY = "dataset:change_visibility"
    ARCHIVE = "dataset:archive"
    DELETE = "dataset:delete"
    RESTORE = "dataset:restore"
    REORDER = "dataset:reorder_resources"
    CREATE_RESOURCE = "resource:create"
    UPDATE_RESOURCE = "resource:update_metadata"
    REPLACE = "resource:replace"
    DELETE_RESOURCE = "resource:delete"
    RESOURCE_EXTRAS = "resource:write_reserved_extras"
    DATASET_EXTRAS = "dataset:write_reserved_extras"
    SPEAK = "discussion:speak_as_organization"
    CLOSE = "discussion:close"


class Role(StrEnum):
    EDITOR = "editor"
    MODERATOR = "moderator"


class Scope(StrEnum):
    PLATFORM = "platform"
    ORGANIZATION = "organization"
    DATASET = "dataset"


EDITOR = frozenset(
    {
        Action.UPDATE,
        Action.VISIBILITY,
        Action.ARCHIVE,
        Action.DELETE,
        Action.RESTORE,
        Action.REORDER,
        Action.CREATE_RESOURCE,
        Action.UPDATE_RESOURCE,
        Action.REPLACE,
        Action.DELETE_RESOURCE,
        Action.CLOSE,
    }
)
ROLES = {
    Role.EDITOR: EDITOR | {Action.CREATE, Action.SPEAK},
    Role.MODERATOR: frozenset({Action.UPDATE}),
}
RESERVED = {Action.DATASET_EXTRAS, Action.RESOURCE_EXTRAS}


class Grant(EmbeddedDocument):
    scope = EnumField(Scope, required=True)
    target = ObjectIdField()
    roles = ListField(EnumField(Role))
    permissions = ListField(EnumField(Action))

    def clean(self):
        if (self.scope == Scope.PLATFORM) != (self.target is None):
            raise ValidationError("Only platform grants have no target")
        if not self.roles and not self.permissions:
            raise ValidationError("A grant needs at least one role or permission")
        if self.scope == Scope.DATASET and Action.CREATE in self.permissions:
            raise ValidationError("A dataset cannot be created inside another dataset")

    @property
    def actions(self):
        return frozenset(self.permissions).union(*(ROLES[role] for role in self.roles))

    @property
    def is_dataset_assignment(self):
        return self.scope == Scope.DATASET and Role.EDITOR in self.roles


@dataclass(frozen=True)
class Entitlement:
    """The issuing organization remains a constraint even on individual datasets."""

    actions: frozenset[Action]
    organization: ObjectId | None = None
    dataset: ObjectId | None = None
    owner: ObjectId | None = None

    def covers(self, organization, dataset=None, owner=None):
        return (
            (self.organization is None or self.organization == organization)
            and (self.dataset is None or self.dataset == dataset)
            and (self.owner is None or self.owner == owner)
        )


def resolve(grants, organization=None):
    rights = set()
    for grant in grants:
        grant.clean()
        if organization is not None and (
            grant.scope == Scope.PLATFORM
            or (grant.scope == Scope.ORGANIZATION and grant.target != organization)
            or grant.actions & RESERVED
        ):
            raise ValidationError("Grant outside the issuing organization")
        actions = grant.actions
        if grant.scope == Scope.DATASET:
            actions = actions - {Action.CREATE}
        if organization is None:
            actions = actions - {Action.SPEAK}
        rights.add(
            Entitlement(
                actions,
                organization=grant.target if grant.scope == Scope.ORGANIZATION else organization,
                dataset=grant.target if grant.scope == Scope.DATASET else None,
            )
        )
    return rights


def intersect(requested, available):
    for limit in requested:
        for right in available:
            actions = limit.actions & right.actions
            if not actions:
                continue
            if (
                limit.organization
                and right.organization
                and limit.organization != right.organization
            ):
                continue
            if limit.dataset and right.dataset and limit.dataset != right.dataset:
                continue
            yield Entitlement(
                actions,
                limit.organization or right.organization,
                limit.dataset or right.dataset,
                right.owner,
            )
