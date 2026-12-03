import secrets
from datetime import UTC, datetime

from flask import current_app

from udata.api import api
from udata.api_fields import field, generate_fields
from udata.core.api_token.hashing import hash_token
from udata.core.user.permissions import UserEditPermission
from udata.models import db

TOKEN_BYTE_LENGTH = 48
PREFIX_DISPLAY_LENGTH = 8
MAX_USER_AGENTS = 20
MAX_ERRORS = 20
MAX_ERROR_BODY_LENGTH = 1000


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
class ApiTokenError(db.EmbeddedDocument):
    """Store an error response returned to a token."""

    created_at = field(
        db.DateTimeField(default=lambda: datetime.now(UTC), required=True),
        readonly=True,
        description="When the error was returned",
    )
    status = field(
        db.IntField(required=True),
        readonly=True,
        description="The HTTP status code of the response",
    )
    method = field(
        db.StringField(required=True),
        readonly=True,
        description="The HTTP method of the request",
    )
    path = field(
        db.StringField(required=True),
        readonly=True,
        description="The path of the request, query string included",
    )
    body = field(
        db.StringField(),
        readonly=True,
        description="The response body returned to the client",
    )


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
        db.ReferenceField("User", required=True, reverse_delete_rule=db.CASCADE),
        readonly=True,
        show_as_ref=True,
        rename="owner",
        description="On whose behalf the token acts",
    )
    name = field(
        db.StringField(max_length=255),
        # The reference is public, as an activity actor, while the label is the owner's
        # own wording, e.g. which machine or script the token is for.
        visible_if=lambda token: UserEditPermission(token.user).can(),
        show_as_ref=True,
        description="User-given label for this token, only visible to its owner and sysadmins",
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
    errors = field(
        db.ListField(db.EmbeddedDocumentField(ApiTokenError)),
        readonly=True,
        description=f"The last {MAX_ERRORS} error responses returned to this token, oldest first",
    )

    meta = {
        "collection": "api_token",
        "indexes": [
            "token_hash",
            "user",
            ("user", "-created_at"),
        ],
        "ordering": ["-created_at"],
    }

    @classmethod
    def generate(cls, user, name=None, expires_at=None, scopes=None):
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

    def revoke(self):
        self.revoked_at = datetime.now(UTC)
        self.save()

    def record_error(self, status, method, path, body):
        """Keep the last error responses returned to this token.

        API clients calling us from a batch have nobody reading the response body:
        without this, an occasional rejection is only visible in their own logs, if
        they log it at all.
        """
        error = ApiTokenError(
            status=status, method=method, path=path, body=body[:MAX_ERROR_BODY_LENGTH]
        )
        type(self).objects(id=self.id).update_one(
            __raw__={"$push": {"errors": {"$each": [error.to_mongo()], "$slice": -MAX_ERRORS}}}
        )

    def update_usage(self, user_agent=None):
        update_kwargs = {"set__last_used_at": datetime.now(UTC)}
        agents = self.user_agents or []
        if user_agent and len(agents) < MAX_USER_AGENTS:
            update_kwargs["add_to_set__user_agents"] = user_agent
        type(self).objects(id=self.id).update_one(**update_kwargs)
