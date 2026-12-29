"""Stored grants are never generic API write fields."""

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from functools import lru_cache

from bson import ObjectId
from mongoengine import EmbeddedDocument, ValidationError
from mongoengine.fields import DateTimeField, EnumField, ObjectIdField

from udata.core.dataset.constants import DCAT_EXTRAS_KEY
from udata.i18n import lazy_gettext as _
from udata.utils import camel_to_lodash


class Action(StrEnum):
    READ_PROFILE = "me:read"
    UPDATE_PROFILE = "me:update"
    DELETE_PROFILE = "me:delete"
    READ_TOKENS = "me:read_tokens"
    MANAGE_MEMBERSHIPS = "me:manage_memberships"
    CREATE_ORGANIZATION = "organization:create"
    CREATE_COMMUNITY = "community_resource:create"
    MANAGE_FOLLOWS = "follow:manage"
    PARTICIPATE = "discussion:participate"
    READ_NOTIFICATIONS = "notification:read"
    MANAGE_NOTIFICATIONS = "notification:manage"
    UPLOAD_IMAGE = "image:upload"
    USE_ASSISTANT = "assistant:use"
    USE_GEOPF = "geopf:use"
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
    COMMUNITY_EXTRAS = "community_resource:write_reserved_extras"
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
    CREATE_CONTACT = "contact_point:create"
    UPDATE_CONTACT = "contact_point:update"
    DELETE_CONTACT = "contact_point:delete"
    UPDATE_COMMUNITY = "community_resource:update"
    DELETE_COMMUNITY = "community_resource:delete"
    PREVIEW = "harvest_source:preview"
    RUN = "harvest_source:run"
    UPDATE_SOURCE = "harvest_source:update"
    DELETE_SOURCE = "harvest_source:delete"
    VALIDATE = "harvest_source:validate"
    TRANSFER = "transfer:request"
    RESPOND = "transfer:respond"
    MEMBERS = "organization:manage_members"
    ROLES = "organization:manage_roles"
    UPDATE_ORGANIZATION = "organization:update"
    DELETE_ORGANIZATION = "organization:delete"
    RESTORE_ORGANIZATION = "organization:restore"
    MANAGE_KEYS = "api_token:manage"
    CREATE_SOURCE = "harvest_source:create"
    SCHEDULE = "harvest_source:schedule"
    FORCE_RUN = "harvest_source:force_run"
    READ_HARVEST_ERROR_DETAILS = "harvest_error:read_details"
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
    BYPASS_READ_ONLY = "site:bypass_read_only"
    READ_AUDIT = "site:read_audit"
    MANAGE_PERMISSIONS = "user:manage_permissions"
    LIST_USERS = "user:list"
    READ_PRIVATE_USER = "user:read_private"
    CREATE_USER = "user:create"
    UPDATE_USER = "user:update"
    CHANGE_EMAIL_WITHOUT_VERIFICATION = "user:change_email_without_verification"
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


PERSONAL_ACTIONS = frozenset(
    {
        Action.READ_PROFILE,
        Action.UPDATE_PROFILE,
        Action.DELETE_PROFILE,
        Action.READ_TOKENS,
        Action.MANAGE_MEMBERSHIPS,
        Action.CREATE_ORGANIZATION,
        Action.CREATE_COMMUNITY,
        Action.MANAGE_FOLLOWS,
        Action.PARTICIPATE,
        Action.READ_NOTIFICATIONS,
        Action.MANAGE_NOTIFICATIONS,
        Action.UPLOAD_IMAGE,
        Action.USE_ASSISTANT,
        Action.USE_GEOPF,
    }
)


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
    SYSADMIN = "sysadmin"
    ADMIN = "admin"
    CONTRIBUTOR = "contributor"
    EDITOR = "editor"
    MODERATOR = "moderator"


class Scope(StrEnum):
    PLATFORM = "platform"
    USER = "user"
    ORGANIZATION = "organization"
    DATASET = "dataset"
    REUSE = "reuse"
    DATASERVICE = "dataservice"
    TOPIC = "topic"
    VISUALIZATION = "visualization"
    POST = "post"
    CONTACT = "contact_point"
    COMMUNITY = "community_resource"
    HARVEST = "harvest_source"

    @classmethod
    def of(cls, obj):
        return cls(camel_to_lodash(type(obj).__name__))

    @classmethod
    def for_model(cls, model):
        try:
            return cls(camel_to_lodash(model.__name__))
        except ValueError:
            return None

    @property
    def model_name(self):
        return self.title().replace("_", "")

    @property
    def targeted(self):
        """Whether grants can target one object of this type."""
        return self not in (Scope.PLATFORM, Scope.ORGANIZATION, Scope.USER, Scope.COMMUNITY)

    def accepts(self, action):
        if self == Scope.PLATFORM:
            return True
        if action in PERSONAL_ACTIONS:
            return False
        prefix, verb = action.split(":")
        if self == Scope.USER:
            return prefix in CONTENT_PREFIXES and action != Action.SPEAK
        if self == Scope.ORGANIZATION:
            return prefix in {"organization", "api_token"} or prefix in CONTENT_PREFIXES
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
        Action.CREATE_CONTACT,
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
EDITOR = CONTENT_ACTIONS | CREATE | {Action.SPEAK}
ORGANIZATION_ACTIONS = EDITOR | ADMIN
GRANT_SCOPES = tuple(scope for scope in Scope if scope != Scope.COMMUNITY)


@dataclass(frozen=True)
class RoleDefinition:
    label: str
    description: str
    permissions: frozenset[Action]
    scopes: tuple[Scope, ...]


ROLES = {
    Role.SYSADMIN: RoleDefinition(
        _("Platform administrator"),
        _("Can manage the entire platform."),
        frozenset(Action),
        (Scope.PLATFORM,),
    ),
    Role.ADMIN: RoleDefinition(
        _("Administrator"),
        _("Can manage the organization, its members and all its content."),
        ORGANIZATION_ACTIONS,
        (Scope.ORGANIZATION,),
    ),
    Role.EDITOR: RoleDefinition(
        _("Editor"),
        _("Can create and edit content."),
        EDITOR,
        GRANT_SCOPES,
    ),
    Role.CONTRIBUTOR: RoleDefinition(
        _("Contributor"),
        _("Can create content."),
        CREATE - {Action.CREATE_POST},
        (Scope.ORGANIZATION, Scope.USER),
    ),
    Role.MODERATOR: RoleDefinition(
        _("Moderator"),
        _("Can edit catalogue metadata and review harvest sources."),
        frozenset(
            {
                Action.UPDATE_DATASET,
                Action.UPDATE_REUSE,
                Action.UPDATE_DATASERVICE,
                Action.UPDATE_TOPIC,
                Action.PREVIEW,
                Action.VALIDATE,
            }
        ),
        (Scope.PLATFORM,),
    ),
}
CONTENT_PREFIXES = {scope for scope in Scope if scope.targeted} | {
    Scope.COMMUNITY,
    "resource",
    "transfer",
    "discussion",
}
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


class Grant(EmbeddedDocument):
    id = ObjectIdField(default=ObjectId)
    created_at = DateTimeField(default=lambda: datetime.now(UTC), required=True)
    scope = EnumField(Scope, required=True)
    target = ObjectIdField()
    role = EnumField(Role)
    permission = EnumField(Action)

    @property
    def identity(self):
        """Concurrent requests for the same right differ only in their ID and timestamp."""
        return self.to_mongo(fields=("scope", "target", "permission", "role"))

    def clean(self, organization=None):
        if self.scope == Scope.COMMUNITY:
            raise ValidationError("Community resources use producer scopes only")
        if (self.scope == Scope.PLATFORM) != (self.target is None):
            raise ValidationError("Only platform grants have no target")
        if (self.role is None) == (self.permission is None):
            raise ValidationError("A grant needs exactly one role or permission")
        if (self.role and self.scope not in ROLES[self.role].scopes) or (
            self.permission and not self.scope.accepts(self.permission)
        ):
            raise ValidationError(
                f"Invalid grant {self.role or self.permission} for scope {self.scope}"
            )
        if organization is not None:
            if self.scope in (Scope.PLATFORM, Scope.USER) or (
                self.scope == Scope.ORGANIZATION and self.target != organization
            ):
                raise ValidationError(f"Grant outside the issuing organization {organization}")
            if self.permission and self.permission not in ORGANIZATION_ACTIONS:
                raise ValidationError(f"Organization {organization} cannot grant {self.permission}")

    @property
    def actions(self):
        if self.permission:
            return frozenset({self.permission})
        actions = ROLES[self.role].permissions
        return frozenset(action for action in actions if self.scope.accepts(action))

    @property
    def is_assignment(self):
        return self.scope.targeted and self.role == Role.EDITOR

    @classmethod
    def organization_role(cls, organization_id, role):
        return cls(scope=Scope.ORGANIZATION, target=organization_id, role=role)

    @classmethod
    def editor(cls, subject):
        return cls(scope=Scope.of(subject), target=subject.id, role=Role.EDITOR)

    def entitlement(self, organization=None):
        return Entitlement(
            self.actions,
            organization=self.target if self.scope == Scope.ORGANIZATION else organization,
            owner=self.target if self.scope == Scope.USER else None,
            subject=(self.scope, self.target) if self.scope.targeted else None,
        )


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


def resolve(grants, organization=None):
    rights = set()
    for grant in grants:
        grant.clean(organization)
        rights.add(grant.entitlement(organization))
    return rights


def intersect(requested, available):
    for limit in requested:
        for right in available:
            actions = limit.actions & right.actions
            if not actions:
                continue
            organization = limit.organization or right.organization
            owner = limit.owner or right.owner
            if organization and owner:
                continue
            subject = limit.subject or right.subject
            if limit.covers(organization, subject, owner) and right.covers(
                organization, subject, owner
            ):
                yield Entitlement(actions, organization, subject, owner)
