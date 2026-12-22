import secrets
from datetime import UTC, datetime

from flask import current_app
from mongoengine import ValidationError
from mongoengine.fields import EmbeddedDocumentListField

from udata.api import api
from udata.api_fields import field, generate_fields
from udata.auth import admin_permission
from udata.auth.access import Access
from udata.auth.grants import KEY_ACTIONS, Action, Grant, intersect, resolve, warn_retired_grant
from udata.core.api_token.hashing import hash_token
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
            admin_permission.can()
            or bool(token.user and Access(token.user).can())
            or bool(token.organization and Access(token.organization, Action.MANAGE_KEYS).can())
        ),
        show_as_ref=True,
        description="Label visible to the owner, organization key managers and sysadmins",
    )
    scopes = field(
        db.ListField(db.StringField(choices=["sysadmin"])),
        description="Token scopes: a sysadmin's token only has the sysadmin rights with `sysadmin`",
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
    restricted = db.BooleanField(default=False)
    issued_as_sysadmin = db.BooleanField(default=False)

    def clean(self):
        self._validated_rights()

    def _validated_rights(self):
        if (self.owner_type == "user") != bool(self.user) or (
            self.owner_type == "organization"
        ) != bool(self.organization):
            raise ValidationError("Token owner does not match its type")
        if self.restricted:
            for grant in self.grants:
                if grant.has_retired_values:
                    warn_retired_grant(
                        f"API key {self.id}",
                        grant.id,
                        grant.scope,
                        tuple(grant.roles),
                        tuple(grant.permissions),
                        reject_key=True,
                    )
                    raise ValidationError("API key contains retired permissions")
            if self.scopes or any(grant.roles for grant in self.grants):
                raise ValidationError("Restricted tokens accept explicit permissions only")
            if any(not KEY_ACTIONS.issuperset(grant.permissions) for grant in self.grants):
                raise ValidationError("Unsupported API key permission")
            return resolve(self.grants, self.organization.id if self.organization else None)
        if self.owner_type != "user" or self.grants:
            raise ValidationError("Unrestricted keys must be personal and have no grants")
        return set()

    @classmethod
    def generate(
        cls,
        user=None,
        name=None,
        expires_at=None,
        scopes=None,
        *,
        grants=None,
        organization=None,
        owner_type="user",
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
            user=user,
            organization=organization,
            owner_type=owner_type,
            created_by=created_by,
            restricted=grants is not None,
            issued_as_sysadmin=bool(grants and user and user.sysadmin),
            grants=grants or [],
            name=name,
            expires_at=expires_at,
            scopes=scopes or [],
        )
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

        requested = self._validated_rights()
        # A later promotion must not elevate an existing personal key.
        if self.user and not (self.issued_as_sysadmin and self.user.sysadmin):
            return set(intersect(requested, user_rights(self.user)))
        return requested

    def revoke(self):
        self.revoked_at = datetime.now(UTC)
        self.update(set__revoked_at=self.revoked_at)

    def update_usage(self, user_agent=None):
        update_kwargs = {"set__last_used_at": datetime.now(UTC)}
        agents = self.user_agents or []
        if user_agent and len(agents) < MAX_USER_AGENTS:
            update_kwargs["add_to_set__user_agents"] = user_agent
        type(self).objects(id=self.id).update_one(**update_kwargs)
