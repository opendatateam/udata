import secrets
from datetime import UTC, datetime
from typing import Literal

from flask import current_app
from mongoengine import ValidationError
from mongoengine.fields import EmbeddedDocumentListField

from udata.api import api
from udata.api_fields import field, generate_fields
from udata.auth.access import Access
from udata.auth.grants import Action, Grant, Scope, intersect, resolve
from udata.core.api_token.hashing import hash_token
from udata.core.organization.models import Organization
from udata.core.user.models import User
from udata.models import db

TOKEN_BYTE_LENGTH = 48
PREFIX_DISPLAY_LENGTH = 8
MAX_USER_AGENTS = 20


def parse_future_datetime(value):
    """Parse an ISO 8601 string into a tz-aware datetime that must be in the future.
    Aborts with 400 on invalid format or past date."""
    try:
        dt = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        api.abort(400, "Invalid expires_at format")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    if dt < datetime.now(UTC):
        api.abort(400, "expires_at must be in the future")
    return dt


@generate_fields()
class ApiToken(db.Document):
    token_hash = db.StringField(required=True, unique=True)
    token_prefix = field(
        db.StringField(required=True),
        readonly=True,
        description="First characters of the token for identification",
    )
    # Exposed as `owner` rather than `user`: the API does not promise that a token
    # always belongs to a person.
    user = field(
        db.ReferenceField("User", reverse_delete_rule=db.CASCADE),
        readonly=True,
        show_as_ref=True,
        rename="owner",
        allow_null=True,
        description="On whose behalf the token acts",
    )
    name = field(
        db.StringField(max_length=255),
        # The reference is public, as an activity actor, while the label is the owner's
        # own wording, e.g. which machine or script the token is for.
        visible_if=lambda token: (
            (
                token.user
                and (
                    Access(token.user, Action.READ_TOKENS).can()
                    or Access(Scope.PLATFORM, Action.READ_PRIVATE_USER).can()
                )
            )
            or (token.organization and Access(token.organization, Action.MANAGE_KEYS).can())
            or (token.owner_type == "platform" and Access(Scope.PLATFORM, Action.MANAGE_KEYS).can())
        ),
        show_as_ref=True,
        description="Label visible to the owner, private account readers or service key managers",
    )
    kind = field(
        db.StringField(choices=["api_key"], default="api_key"),
        readonly=True,
        description="Token type",
    )
    created_at = field(
        db.DateTimeField(default=lambda: datetime.now(UTC), required=True),
        readonly=True,
        description="Token creation date",
    )
    last_used_at = field(
        db.DateTimeField(),
        readonly=True,
        description="Last time this token was used",
    )
    user_agents = field(
        db.ListField(db.StringField()),
        readonly=True,
        description="User agents that have used this token",
    )
    revoked_at = field(
        db.DateTimeField(),
        readonly=True,
        description="When this token was revoked",
    )
    expires_at = field(
        db.DateTimeField(),
        description="When this token expires",
    )

    meta = {
        "collection": "api_token",
        "indexes": [
            "token_hash",
            "user",
            ("user", "-created_at"),
            {"fields": ["grants.target"], "sparse": True},
        ],
        "ordering": ["-created_at"],
    }

    owner_type = field(
        db.StringField(choices=("user", "organization", "platform"), default="user", required=True),
        readonly=True,
        show_as_ref=True,
    )
    organization = field(
        db.ReferenceField("Organization", reverse_delete_rule=db.CASCADE),
        readonly=True,
        show_as_ref=True,
        allow_null=True,
    )
    created_by = db.ReferenceField("User", reverse_delete_rule=db.NULLIFY)
    grants = EmbeddedDocumentListField(Grant)
    # Purging the last target must never turn a restricted key into an unrestricted key.
    inherit_permissions = db.BooleanField(default=False)

    def clean(self):
        organization = self._validated_organization_id()
        for grant in self.grants:
            grant.clean(organization)

    def _validated_organization_id(self):
        if (self.owner_type == "user") != bool(self.user) or (
            self.owner_type == "organization"
        ) != bool(self.organization):
            raise ValidationError("Token owner does not match its type")
        if self.inherit_permissions and (self.owner_type != "user" or self.grants):
            raise ValidationError("Only personal keys without grants can inherit permissions")
        return self.organization.id if self.organization else None

    @classmethod
    def generate(
        cls,
        owner: User | Organization | Literal[Scope.PLATFORM],
        name=None,
        expires_at=None,
        *,
        grants=None,
        created_by=None,
    ):
        """Create a new token. Returns (ApiToken, plaintext_token)."""
        prefix = current_app.config.get("API_TOKEN_PREFIX", "udata_")
        raw = secrets.token_urlsafe(TOKEN_BYTE_LENGTH)
        plaintext = f"{prefix}{raw}"
        token_hash = hash_token(plaintext)
        display_prefix = plaintext[: len(prefix) + PREFIX_DISPLAY_LENGTH]
        token = cls(
            token_hash=token_hash,
            token_prefix=display_prefix,
            created_by=created_by,
            inherit_permissions=grants is None,
            grants=grants or [],
            name=name,
            expires_at=expires_at,
        )
        if isinstance(owner, User):
            token.user = owner
        elif isinstance(owner, Organization):
            token.owner_type = "organization"
            token.organization = owner
        elif owner is Scope.PLATFORM:
            token.owner_type = "platform"
        else:
            raise TypeError("Expected a user, an organization or Scope.PLATFORM")
        token.save()
        return token, plaintext

    @classmethod
    def authenticate(cls, plaintext_token):
        """Lookup a token by hashing the plaintext.

        Returns (ApiToken, None) on success, or (None, error_reason) on failure.
        error_reason is one of: "invalid", "revoked", "expired".
        """
        token_hash = hash_token(plaintext_token)
        token = cls.objects(token_hash=token_hash).first()
        if token is None:
            return None, "invalid"
        if token.revoked_at is not None:
            return None, "revoked"
        if token.expires_at:
            expires_at = token.expires_at
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=UTC)
            if expires_at < datetime.now(UTC):
                return None, "expired"
        return token, None

    def effective_rights(self):
        from udata.core.organization.permissions import user_rights

        organization = self._validated_organization_id()
        if self.inherit_permissions:
            return user_rights(self.user, grants=())
        requested = resolve(self.grants, organization)
        if self.user:
            return set(intersect(requested, user_rights(self.user)))
        return requested

    def revoke(self):
        self.revoked_at = datetime.now(UTC)
        # Not `save()`, so that a key whose grants no longer validate can still be revoked.
        self.update(set__revoked_at=self.revoked_at)

    def update_usage(self, user_agent=None):
        update_kwargs = {"set__last_used_at": datetime.now(UTC)}
        agents = self.user_agents or []
        if user_agent and len(agents) < MAX_USER_AGENTS:
            update_kwargs["add_to_set__user_agents"] = user_agent
        type(self).objects(id=self.id).update_one(**update_kwargs)
