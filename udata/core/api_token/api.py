from bson import ObjectId
from flask import request

from udata.api import API, api, fields
from udata.auth import current_user, current_user_or_none, fresh_session_required
from udata.auth.access import Access
from udata.auth.grant_api import (
    describe_grants,
    load_target,
    new_grant_fields,
    parse_key_grants,
)
from udata.auth.grants import Action, Scope
from udata.core.user.activities import ServiceKeyCreated, ServiceKeyRevoked
from udata.core.user.models import User
from udata.core.user.tasks import notify_api_token_created

from .models import ApiToken, parse_future_datetime

owner_fields = {
    "owner": fields.String(description="Your own user ID"),
    "organization": fields.String(description="Organization ID"),
    "platform": fields.Boolean(description="Set to true for platform keys"),
}

token_input = api.model(
    "ApiTokenInput",
    {
        **ApiToken.__write_fields__,
        **owner_fields,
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


def resolve_token_owner(data):
    selectors = owner_fields.keys() & data.keys()
    if len(selectors) != 1:
        api.abort(400, "Provide exactly one of owner, organization or platform")
    field = selectors.pop()
    value = data[field]
    if field == "platform":
        if request.method != "POST":
            value = value.lower() == "true"
        if value is not True:
            api.abort(400, "Expected platform to be true")
        Access(Scope.PLATFORM, Action.MANAGE_KEYS).test()
        return Scope.PLATFORM
    if not ObjectId.is_valid(value):
        api.abort(400, f"Invalid {field} ID")
    if field == "owner":
        user = current_user_or_none()
        if not user or user.id != ObjectId(value):
            api.abort(403, "You can only manage your own personal API keys")
        return user
    owner = load_target(Scope.ORGANIZATION, ObjectId(value))
    Access(owner, Action.MANAGE_KEYS).test()
    return owner


@ns.route("/", endpoint="api_tokens")
class Tokens(API):
    @api.secure
    @api.doc(
        "list_api_tokens", params={name: field.description for name, field in owner_fields.items()}
    )
    @api.marshal_list_with(managed_token_fields)
    def get(self):
        """List unrevoked API keys using exactly one of owner, organization or platform."""
        owner = resolve_token_owner(request.args)
        keys = ApiToken.objects(revoked_at=None)
        if isinstance(owner, User):
            Access(owner, Action.READ_TOKENS).test()
            return list(keys(user=owner))
        if owner is Scope.PLATFORM:
            return list(keys(owner_type="platform"))
        return list(keys(owner_type="organization", organization=owner))

    @api.secure
    @fresh_session_required
    @api.doc("create_api_token")
    @api.expect(token_input)
    @api.marshal_with(apitoken_created_fields, code=201)
    @api.response(401, "The session must be reauthenticated")
    @api.response(403, "The requested grants exceed the holder's permissions")
    @api.response(410, "Organization has been deleted")
    def post(self):
        """Create a key using exactly one of owner, organization or platform."""
        data = api.json_payload()
        if unknown := data.keys() - token_input.keys():
            api.abort(400, f"Unknown API key field {min(unknown)[:80]}")
        owner = resolve_token_owner(data)
        if "organization" in data and owner.deleted:
            api.abort(410, "Organization has been deleted")
        personal = isinstance(owner, User)
        token, secret = ApiToken.generate(
            owner,
            name=data.get("name"),
            created_by=None if personal else current_user(),
            expires_at=parse_future_datetime(data["expires_at"])
            if data.get("expires_at")
            else None,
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


@ns.route("/<api_token:api_token>/", endpoint="api_token")
class Token(API):
    @api.secure
    @fresh_session_required
    @api.doc("revoke_api_token")
    @api.response(204, "Token revoked")
    @api.response(404, "Token not found")
    @api.response(410, "Token already revoked")
    def delete(self, api_token):
        """Revoke an API key."""
        personal = api_token.owner_type == "user"
        if personal:
            if api_token.user != current_user():
                api.abort(404, "Token not found")
        else:
            Access(api_token.organization or Scope.PLATFORM, Action.MANAGE_KEYS).test()
        if api_token.revoked_at:
            api.abort(410, "Token already revoked")
        api_token.revoke()
        if not personal:
            ServiceKeyRevoked.emit(
                api_token.organization or current_user(),
                api_token.organization,
                extras={"token_id": str(api_token.id)},
            )
        return "", 204
