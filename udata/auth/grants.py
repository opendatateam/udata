"""Stored grants are never generic API write fields."""

import logging
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache

from bson import ObjectId
from mongoengine import EmbeddedDocument, ValidationError
from mongoengine.fields import DateTimeField, EnumField, ListField, ObjectIdField

from udata.core.dataset.constants import DCAT_EXTRAS_KEY

log = logging.getLogger(__name__)


class Action(StrEnum):
    CREATE_DATASET = "dataset:create"
    UPDATE_DATASET = "dataset:update"
    DATASET_VISIBILITY = "dataset:change_visibility"
    ARCHIVE_DATASET = "dataset:archive"
    DELETE_DATASET = "dataset:delete"
    RESTORE_DATASET = "dataset:restore"
    REORDER_RESOURCES = "dataset:reorder_resources"
    CREATE_RESOURCE = "resource:create"
    UPDATE_RESOURCE = "resource:update_metadata"
    REPLACE_RESOURCE = "resource:replace"
    DELETE_RESOURCE = "resource:delete"
    RESOURCE_CHECKS = "resource:write_checks"
    RESOURCE_ANALYSIS = "resource:write_analysis"
    RESOURCE_EXPORT = "resource:write_csv_export"
    RESOURCE_VALIDATION = "resource:write_validation_report"
    RESOURCE_DCAT = "resource:write_dcat"
    DATASET_SPATIAL = "dataset:write_spatial_analysis"
    DATASET_TRANSPORT = "dataset:write_transport"
    DATASET_ECOLOGIE = "dataset:write_ecologie"
    DATASET_RECOMMENDATIONS = "dataset:write_recommendations"
    DATASET_DCAT = "dataset:write_dcat"
    SPEAK = "discussion:speak_as_organization"
    CLOSE = "discussion:close"
    DELETE_DISCUSSION = "discussion:delete"
    DELETE_MESSAGE = "discussion:delete_message"
    SEND_NOTICE = "legal:send_notice"
    READ_EMAIL = "user:read_email"
    REASSIGN = "ownership:reassign"
    COMMUNITY_EXTRAS = "communityresource:write_reserved_extras"
    CREATE_REUSE = "reuse:create"
    UPDATE_REUSE = "reuse:update"
    DELETE_REUSE = "reuse:delete"
    RESTORE_REUSE = "reuse:restore"
    REUSE_VISIBILITY = "reuse:change_visibility"
    ARCHIVE_REUSE = "reuse:archive"
    CREATE_DATASERVICE = "dataservice:create"
    UPDATE_DATASERVICE = "dataservice:update"
    DELETE_DATASERVICE = "dataservice:delete"
    RESTORE_DATASERVICE = "dataservice:restore"
    DATASERVICE_VISIBILITY = "dataservice:change_visibility"
    ARCHIVE_DATASERVICE = "dataservice:archive"
    CREATE_TOPIC = "topic:create"
    UPDATE_TOPIC = "topic:update"
    DELETE_TOPIC = "topic:delete"
    TOPIC_VISIBILITY = "topic:change_visibility"
    CREATE_VISUALIZATION = "visualization:create"
    UPDATE_VISUALIZATION = "visualization:update"
    DELETE_VISUALIZATION = "visualization:delete"
    VISUALIZATION_VISIBILITY = "visualization:change_visibility"
    CREATE_POST = "post:create"
    UPDATE_POST = "post:update"
    DELETE_POST = "post:delete"
    UPDATE_CONTACT = "contactpoint:update"
    DELETE_CONTACT = "contactpoint:delete"
    UPDATE_COMMUNITY = "communityresource:update"
    DELETE_COMMUNITY = "communityresource:delete"
    PREVIEW = "harvestsource:preview"
    RUN = "harvestsource:run"
    UPDATE_SOURCE = "harvestsource:update"
    DELETE_SOURCE = "harvestsource:delete"
    VALIDATE = "harvestsource:validate"
    TRANSFER = "transfer:request"
    RESPOND = "transfer:respond"
    MEMBERS = "organization:manage_members"
    ROLES = "organization:manage_roles"
    UPDATE_ORGANIZATION = "organization:update"
    DELETE_ORGANIZATION = "organization:delete"
    RESTORE_ORGANIZATION = "organization:restore"
    MANAGE_KEYS = "organization:manage_tokens"
    CREATE_SOURCE = "harvestsource:create"
    SCHEDULE = "harvestsource:schedule"
    FORCE_RUN = "harvestsource:force_run"
    READ_ERRORS = "harvest:read_errors"
    MINT_DOI = "dataset:mint_doi"
    ANALYZE = "resource:analyze"
    DATASET_BADGES = "dataset:manage_badges"
    REUSE_BADGES = "reuse:manage_badges"
    ORGANIZATION_BADGES = "organization:manage_badges"
    FEATURE_DATASET = "dataset:feature"
    FEATURE_REUSE = "reuse:feature"
    FEATURE_DATASERVICE = "dataservice:feature"
    FEATURE_TOPIC = "topic:feature"
    READ_REPORTS = "report:read"
    HANDLE_REPORTS = "report:handle"
    READ_JOBS = "job:read"
    MANAGE_JOBS = "job:manage"
    UPDATE_SITE = "site:update"
    CREATE_ARTICLE = "article:create"
    UPDATE_ARTICLE = "article:update"
    DELETE_ARTICLE = "article:delete"
    LIST_USERS = "user:list"
    CREATE_USER = "user:create"
    UPDATE_USER = "user:update"
    DELETE_USER = "user:delete"
    ROTATE_PASSWORD = "user:rotate_password"
    CHANGE_STATUS = "user:change_status"

    @classmethod
    @lru_cache
    def for_scope(cls, scope, verb):
        try:
            return cls(f"{scope}:{verb}")
        except ValueError:
            return None


SUBJECT_ACTIONS = frozenset(
    {
        Action.SPEAK,
        Action.CLOSE,
        Action.DELETE_DISCUSSION,
        Action.DELETE_MESSAGE,
        Action.TRANSFER,
    }
)


class Role(StrEnum):
    EDITOR = "editor"
    MODERATOR = "moderator"


class Scope(StrEnum):
    PLATFORM = "platform"
    ORGANIZATION = "organization"
    DATASET = "dataset"
    REUSE = "reuse"
    DATASERVICE = "dataservice"
    TOPIC = "topic"
    VISUALIZATION = "visualization"
    POST = "post"
    CONTACT = "contactpoint"
    COMMUNITY = "communityresource"
    HARVEST = "harvestsource"

    @classmethod
    def of(cls, obj):
        return cls(type(obj).__name__.lower())

    @classmethod
    def for_model(cls, model):
        return next((scope for scope in cls if scope == model.__name__.lower()), None)

    @property
    def model_name(self):
        return {
            Scope.CONTACT: "ContactPoint",
            Scope.HARVEST: "HarvestSource",
            Scope.COMMUNITY: "CommunityResource",
        }.get(self, self.capitalize())

    @property
    def targeted(self):
        return self not in (Scope.PLATFORM, Scope.ORGANIZATION)

    def accepts(self, action):
        if self == Scope.PLATFORM:
            return True
        prefix, verb = action.split(":")
        if self == Scope.ORGANIZATION:
            return prefix in ORGANIZATION_PREFIXES
        if prefix == "resource":
            return self == Scope.DATASET
        return (prefix == self and verb != "create") or action in SUBJECT_ACTIONS


CONTENT_ACTIONS = frozenset(
    {
        Action.UPDATE_DATASET,
        Action.DATASET_VISIBILITY,
        Action.ARCHIVE_DATASET,
        Action.DELETE_DATASET,
        Action.RESTORE_DATASET,
        Action.REORDER_RESOURCES,
        Action.CREATE_RESOURCE,
        Action.UPDATE_RESOURCE,
        Action.REPLACE_RESOURCE,
        Action.DELETE_RESOURCE,
        Action.CLOSE,
        Action.UPDATE_REUSE,
        Action.DELETE_REUSE,
        Action.RESTORE_REUSE,
        Action.REUSE_VISIBILITY,
        Action.ARCHIVE_REUSE,
        Action.ARCHIVE_DATASERVICE,
        Action.UPDATE_DATASERVICE,
        Action.DELETE_DATASERVICE,
        Action.RESTORE_DATASERVICE,
        Action.DATASERVICE_VISIBILITY,
        Action.UPDATE_TOPIC,
        Action.DELETE_TOPIC,
        Action.TOPIC_VISIBILITY,
        Action.UPDATE_VISUALIZATION,
        Action.DELETE_VISUALIZATION,
        Action.VISUALIZATION_VISIBILITY,
        Action.UPDATE_POST,
        Action.DELETE_POST,
        Action.PREVIEW,
        Action.UPDATE_CONTACT,
        Action.DELETE_CONTACT,
        Action.UPDATE_COMMUNITY,
        Action.DELETE_COMMUNITY,
    }
)
CREATE = frozenset(
    {
        Action.CREATE_DATASET,
        Action.CREATE_REUSE,
        Action.CREATE_DATASERVICE,
        Action.CREATE_TOPIC,
        Action.CREATE_VISUALIZATION,
        Action.CREATE_POST,
    }
)
PRODUCER = frozenset(
    {Action.TRANSFER, Action.RESPOND, Action.RUN, Action.UPDATE_SOURCE, Action.DELETE_SOURCE}
)
ADMIN = PRODUCER | {
    Action.MEMBERS,
    Action.ROLES,
    Action.MANAGE_KEYS,
    Action.UPDATE_ORGANIZATION,
    Action.DELETE_ORGANIZATION,
    Action.RESTORE_ORGANIZATION,
    Action.CREATE_SOURCE,
}
ROLES = {
    Role.EDITOR: CONTENT_ACTIONS | CREATE | {Action.SPEAK},
    Role.MODERATOR: frozenset(
        {
            Action.UPDATE_DATASET,
            Action.UPDATE_REUSE,
            Action.UPDATE_DATASERVICE,
            Action.UPDATE_TOPIC,
            Action.PREVIEW,
            Action.VALIDATE,
        }
    ),
}
ORGANIZATION_PREFIXES = set(Scope) | {"resource", "transfer", "discussion"}
ORGANIZATION_ACTIONS = ROLES[Role.EDITOR] | ADMIN
ASSIGNABLE = {Scope.DATASET, Scope.REUSE, Scope.DATASERVICE, Scope.POST}
KEY_TARGETS = ASSIGNABLE | {Scope.VISUALIZATION, Scope.TOPIC}
RESOURCE_EXTRAS = {
    "analysis:*": Action.RESOURCE_ANALYSIS,
    "check:*": Action.RESOURCE_CHECKS,
    "csv-export:*": Action.RESOURCE_EXPORT,
    "validation-report:*": Action.RESOURCE_VALIDATION,
    DCAT_EXTRAS_KEY: Action.RESOURCE_DCAT,
}
DATASET_EXTRAS = {
    "analysis:spatial:*": Action.DATASET_SPATIAL,
    "transport:*": Action.DATASET_TRANSPORT,
    "ecologie:*": Action.DATASET_ECOLOGIE,
    "recommendations*": Action.DATASET_RECOMMENDATIONS,
    DCAT_EXTRAS_KEY: Action.DATASET_DCAT,
}
KEY_ACTIONS = frozenset(
    a
    for a in CONTENT_ACTIONS | CREATE | {*DATASET_EXTRAS.values(), *RESOURCE_EXTRAS.values()}
    if a.split(":")[0] in KEY_TARGETS | {"resource"}
)


class Grant(EmbeddedDocument):
    id = ObjectIdField(default=ObjectId)
    created_at = DateTimeField()
    scope = EnumField(Scope, required=True)
    target = ObjectIdField()
    roles = ListField(EnumField(Role))
    permissions = ListField(EnumField(Action))

    @property
    def has_retired_values(self):
        return (
            not isinstance(self.scope, Scope)
            or any(not isinstance(role, Role) for role in self.roles)
            or any(not isinstance(action, Action) for action in self.permissions)
        )

    def validate(self, clean=True):
        # Preserve unchanged stored values until migration without allowing new ones.
        if self.has_retired_values and not self._created and not self._get_changed_fields():
            return
        super().validate(clean=clean)

    def clean(self):
        if self.scope == Scope.COMMUNITY:
            raise ValidationError("Community resources use producer scopes only")
        if (self.scope == Scope.PLATFORM) != (self.target is None):
            raise ValidationError("Only platform grants have no target")
        if not self.roles and not self.permissions:
            raise ValidationError("A grant needs at least one role or permission")
        if not isinstance(self.scope, Scope):
            raise ValidationError(f"Unknown scope {self.scope}")
        for role in self.roles:
            if not isinstance(role, Role):
                raise ValidationError(f"Unknown role {role}")
        for action in self.permissions:
            if not isinstance(action, Action) or not self.scope.accepts(action):
                raise ValidationError(f"Invalid permission {action} for scope {self.scope}")

    @property
    def actions(self):
        return frozenset(self.permissions).union(*(ROLES[role] for role in self.roles))

    @property
    def is_assignment(self):
        return (
            self.scope in ASSIGNABLE and Role.EDITOR in self.roles and not self.has_retired_values
        )

    @classmethod
    def editor(cls, subject):
        return cls(scope=Scope.of(subject), target=subject.id, roles=[Role.EDITOR])


@dataclass(frozen=True)
class Entitlement:
    """Only ownership and membership include the producer's full draft history."""

    actions: frozenset[Action]
    organization: ObjectId | None = None
    subject: tuple[Scope, ObjectId] | None = None
    owner: ObjectId | None = None
    producer: bool = False

    def covers(self, organization, subject=None, owner=None):
        return (
            (self.organization is None or self.organization == organization)
            and (self.subject is None or self.subject == subject)
            and (self.owner is None or self.owner == owner)
        )


@lru_cache(maxsize=256)
def warn_retired_grant(holder, grant_id, scope, roles, permissions, *, reject_key=False):
    log.warning(
        "%s %s because grant %s on %s contains retired values (roles %s, permissions %s)",
        "Rejecting" if reject_key else "Ignoring grant for",
        holder,
        grant_id,
        scope,
        roles,
        permissions,
    )


def resolve(grants, organization=None, *, user_id=None):
    rights = set()
    for grant in grants:
        if grant.has_retired_values:
            holder = f"user {user_id}" if user_id else f"organization {organization}"
            if user_id and organization:
                holder += f" in organization {organization}"
            warn_retired_grant(
                holder,
                grant.id,
                grant.scope,
                tuple(grant.roles),
                tuple(grant.permissions),
            )
            continue
        grant.clean()
        actions = grant.actions
        if organization is not None:
            if grant.scope == Scope.PLATFORM or (
                grant.scope == Scope.ORGANIZATION and grant.target != organization
            ):
                raise ValidationError(f"Grant outside the issuing organization {organization}")
            if forbidden := actions - ORGANIZATION_ACTIONS:
                raise ValidationError(
                    f"Organization {organization} cannot grant {', '.join(sorted(forbidden))}"
                )
        if grant.scope.targeted:
            actions = frozenset(a for a in actions if grant.scope.accepts(a))
        if organization is None:
            actions = actions - {Action.SPEAK}
        rights.add(
            Entitlement(
                actions,
                organization=grant.target if grant.scope == Scope.ORGANIZATION else organization,
                subject=(grant.scope, grant.target) if grant.scope.targeted else None,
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
            if limit.subject and right.subject and limit.subject != right.subject:
                continue
            yield Entitlement(
                actions,
                limit.organization or right.organization,
                limit.subject or right.subject,
                right.owner,
            )
