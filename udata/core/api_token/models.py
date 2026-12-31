import re
import secrets
from datetime import UTC, datetime
from typing import Self

from flask import Request, Response, current_app

from udata.api import api
from udata.api_fields import field, generate_fields
from udata.core.api_token.hashing import hash_token
from udata.core.user.permissions import UserEditPermission
from udata.models import db
from udata.mongo.document import UDataDocument

TOKEN_BYTE_LENGTH = 48
PREFIX_DISPLAY_LENGTH = 8
MAX_USER_AGENTS = 20
MAX_RECORDED_URL_LENGTH = 1000
# Validation errors listing the allowed values go over 1000 characters.
MAX_RECORDED_RESPONSE_LENGTH = 5000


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
    def find(cls, plaintext_token) -> Self | None:
        """The token, even revoked or expired: it doesn't authenticate its holder."""
        return cls.objects(token_hash=hash_token(plaintext_token)).first()

    @classmethod
    def authenticate(cls, plaintext_token):
        """Lookup a token by hashing the plaintext.

        Returns (ApiToken, None) on success, or (None, error_reason) on failure.
        error_reason is one of: "invalid", "revoked", "expired".
        """
        token = cls.find(plaintext_token)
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

    def update_usage(self, user_agent=None):
        update_kwargs = {"set__last_used_at": datetime.now(UTC)}
        agents = self.user_agents or []
        if user_agent and len(agents) < MAX_USER_AGENTS:
            update_kwargs["add_to_set__user_agents"] = user_agent
        type(self).objects(id=self.id).update_one(**update_kwargs)


@generate_fields()
class ApiTokenCall(UDataDocument):
    """The calls a token made in a day to the same route, with the same status.

    Counted rather than stored one by one: a client retrying the same failing request in a
    loop takes a single document. Only the errors are recorded for now.

    The responses repeat the values sent, personal data included: only the token's owner
    reads them, and `purge-api-token-calls` deletes them after API_TOKEN_CALLS_RETENTION_DAYS.
    """

    token = db.ReferenceField(ApiToken, required=True, reverse_delete_rule=db.CASCADE)
    day = field(
        db.DateTimeField(required=True),
        readonly=True,
        description="The day of the calls, at midnight UTC",
    )
    method = field(
        db.StringField(required=True),
        readonly=True,
        description="The HTTP method of the calls",
    )
    route = field(
        db.StringField(required=True),
        readonly=True,
        description="The route called, e.g. `/api/1/datasets/<dataset>/`",
    )
    status = field(
        db.IntField(required=True),
        readonly=True,
        description="The HTTP status code returned",
    )
    count = field(
        db.IntField(required=True),
        readonly=True,
        description="How many of these calls were made that day",
    )
    last_called_at = field(
        db.DateTimeField(required=True),
        readonly=True,
        description="When the last of these calls was made",
    )
    last_url = field(
        db.StringField(required=True),
        readonly=True,
        description="The path of the last of these calls and the names of its query parameters",
    )
    last_response = field(
        db.StringField(),
        readonly=True,
        description=(
            f"The first {MAX_RECORDED_RESPONSE_LENGTH} characters of the last response, "
            "for the 4xx only"
        ),
    )

    meta = {
        "collection": "api_token_call",
        "indexes": [
            # MongoDB retries by itself an upsert losing the race to create the document, as
            # long as this index is unique on exactly the fields `record` filters on.
            {"fields": ["token", "day", "method", "route", "status"], "unique": True},
            "day",
        ],
        "ordering": ["-last_called_at"],
    }

    @classmethod
    def record(cls, token: ApiToken, request: Request, response: Response):
        now = datetime.now(UTC)
        url = request.path
        if request.args:
            # Without the values, which can be personal data (a name in `q`).
            url += "?" + "&".join(f"{name}=…" for name in request.args)

        last_response = None
        if 400 <= response.status_code < 500:
            last_response = response.get_data(as_text=True)[:MAX_RECORDED_RESPONSE_LENGTH]

        cls.objects(
            token=token,
            day=now.replace(hour=0, minute=0, second=0, microsecond=0),
            method=request.method,
            # `<dataset:dataset>` is how we resolve the parameter, not its name.
            route=re.sub(r"<[^<>]+:([^<>:]+)>", r"<\1>", request.url_rule.rule),
            status=response.status_code,
        ).update_one(
            upsert=True,
            inc__count=1,
            set__last_called_at=now,
            set__last_url=url[:MAX_RECORDED_URL_LENGTH],
            set__last_response=last_response,
        )
