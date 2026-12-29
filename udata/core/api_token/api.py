from flask import request

from udata.api import API, api, fields
from udata.auth import current_user, current_user_or_none, fresh_session_required
from udata.auth.access import Access
from udata.auth.grant_api import (
    describe_grants,
    load_target,
    new_grant_fields,
    parse_key_grants,
    parse_scope,
)
from udata.auth.grants import Action, Scope
from udata.core.user.activities import ServiceKeyCreated, ServiceKeyRevoked
from udata.core.user.models import User
from udata.core.user.tasks import notify_api_token_created

from .models import ApiToken, parse_future_datetime

OWNER_DESCRIPTION = "me, organization:<id> or platform"

personal_token_input = api.model(
    "PersonalTokenInput",
    {
        **ApiToken.__write_fields__,
        "grants": fields.List(
            fields.Nested(new_grant_fields),
            min_items=1,
            description=(
                "Required for organization and platform keys. "
                "Omit for a personal key that inherits permissions."
            ),
        ),
    },
)
token_input = api.model(
    "ApiTokenInput",
    {
        **personal_token_input,
        "owner": fields.String(required=True, description=OWNER_DESCRIPTION),
    },
)

managed_token_fields = api.model(
    "ManagedApiToken",
    {
        **ApiToken.__read_fields__,
        "name": fields.String(),
        "inherit_permissions": fields.Boolean(),
        "created_by": fields.Nested(User.__ref_fields__, allow_null=True),
        "grants": fields.List(
            fields.Nested(new_grant_fields, skip_none=True),
            attribute=lambda token: describe_grants(token.grants),
        ),
    },
)

apitoken_created_fields = api.inherit(
    "ApiTokenCreated",
    managed_token_fields,
    {
        "token": fields.String(
            attribute="_plaintext",
            readonly=True,
            description="The plaintext token (shown only once at creation)",
        ),
    },
)


ns = api.namespace("api_tokens", "Personal, organization and platform API keys")


def token_payload(schema):
    data = api.json_payload()
    if unknown := data.keys() - schema.keys():
        api.abort(400, f"Unknown API key field {min(unknown)[:80]}")
    return data


def check_manager(owner):
    Access(owner, Action.MANAGE_KEYS).test()
    if owner is not Scope.PLATFORM and owner.deleted:
        api.abort(410)


def resolve_token_owner(value):
    if value == "me":
        if not (user := current_user_or_none()):
            api.abort(403, "A personal key requires a user")
        return user
    if not isinstance(value, str) or not value:
        api.abort(400, f"Expected owner to be {OWNER_DESCRIPTION}")
    scope, target = parse_scope(value)
    if scope not in (Scope.ORGANIZATION, Scope.PLATFORM):
        api.abort(400, f"Invalid API key owner {value[:80]}")
    owner = load_target(scope, target)
    check_manager(owner)
    return owner


def list_tokens(value):
    owner = resolve_token_owner(value)
    if isinstance(owner, User):
        Access(owner, Action.READ_TOKENS).test()
        return list(ApiToken.objects(user=owner, revoked_at=None))
    if owner is Scope.PLATFORM:
        return list(ApiToken.objects(owner_type="platform", revoked_at=None))
    return list(ApiToken.objects(owner_type="organization", organization=owner, revoked_at=None))


def create_token(owner, data):
    personal = isinstance(owner, User)
    token, secret = ApiToken.generate(
        owner,
        name=data.get("name"),
        created_by=None if personal else current_user(),
        expires_at=parse_future_datetime(data["expires_at"]) if data.get("expires_at") else None,
        grants=None if personal and "grants" not in data else parse_key_grants(data, owner),
    )
    token._plaintext = secret
    if not personal:
        ServiceKeyCreated.emit(
            current_user(),
            token.organization,
            extras={"token_id": str(token.id), "grants": describe_grants(token.grants)},
        )
    # Queued: should SMTP fail, the plaintext, returned only once, would be lost.
    notify_api_token_created.delay(str(token.id))
    return token, 201


def revoke_token(token):
    if token.owner_type == "user":
        if token.user != current_user():
            api.abort(404, "Token not found")
    else:
        check_manager(Scope.PLATFORM if token.owner_type == "platform" else token.organization)
    if token.revoked_at:
        api.abort(410, "Token already revoked")
    token.revoke()
    if token.owner_type != "user":
        ServiceKeyRevoked.emit(
            token.organization or current_user(),
            token.organization,
            extras={"token_id": str(token.id)},
        )
    return "", 204


@ns.route("/", endpoint="api_tokens")
class Tokens(API):
    @api.secure
    @api.doc(params={"owner": {"description": OWNER_DESCRIPTION, "required": True}})
    @api.marshal_list_with(managed_token_fields)
    def get(self):
        """List unrevoked API keys for one owner."""
        return list_tokens(request.args.get("owner"))

    @api.secure
    @fresh_session_required
    @api.expect(token_input)
    @api.marshal_with(apitoken_created_fields, code=201)
    def post(self):
        """Create an API key and return its secret once."""
        data = token_payload(token_input)
        return create_token(resolve_token_owner(data.get("owner")), data)


@ns.route("/<api_token:api_token>/", endpoint="api_token")
class Token(API):
    @api.secure
    @fresh_session_required
    @api.response(204, "Token revoked")
    def delete(self, api_token):
        """Revoke an API key."""
        return revoke_token(api_token)
