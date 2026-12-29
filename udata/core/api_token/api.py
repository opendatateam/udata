from udata.api import API, api, fields
from udata.auth import current_user, fresh_session_required
from udata.auth.access import Access
from udata.auth.grant_api import check_grants_change, describe_grants, parse_key_grants
from udata.auth.grants import Action, Scope
from udata.core.user.activities import ServiceKeyCreated, ServiceKeyRevoked
from udata.core.user.models import User
from udata.core.user.tasks import notify_api_token_created

from .models import ApiToken, parse_future_datetime

grant_fields = api.model(
    "TokenGrant",
    {
        "permission": fields.String(required=True, example="dataset:update"),
        "scope": fields.String(required=True, example="organization:507f1f77bcf86cd799439011"),
    },
)
personal_token_input = api.model(
    "PersonalTokenInput",
    {
        **ApiToken.__write_fields__,
        "grants": fields.List(fields.Nested(grant_fields), min_items=1),
    },
)
service_token_input = api.model(
    "ServiceTokenInput",
    {
        "name": ApiToken.__write_fields__["name"],
        "expires_at": ApiToken.__write_fields__["expires_at"],
        "grants": fields.List(fields.Nested(grant_fields), required=True, min_items=1),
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
            fields.Nested(grant_fields), attribute=lambda token: describe_grants(token.grants)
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


ns = api.namespace("api_tokens", "Organization and platform API keys")


def token_payload(schema):
    data = api.json_payload()
    if unknown := data.keys() - schema.keys():
        api.abort(400, f"Unknown API key field {min(unknown)[:80]}")
    return data


def check_manager(org):
    if org is None:
        Access(Scope.PLATFORM, Action.MANAGE_PLATFORM_KEYS).test()
    else:
        Access(org, Action.MANAGE_KEYS).test()
        if org.deleted:
            api.abort(410)


@ns.route("/platform/", endpoint="platform_tokens")
@ns.route("/organizations/<org:org>/", endpoint="organization_tokens")
class ServiceTokens(API):
    @api.authenticated_or_scoped
    @api.marshal_list_with(managed_token_fields)
    def get(self, org=None):
        """List active API keys for the organization or platform."""
        check_manager(org)
        return list(
            ApiToken.objects(
                owner_type="organization" if org else "platform", organization=org, revoked_at=None
            )
        )

    @api.secure
    @fresh_session_required
    @api.expect(service_token_input)
    @api.marshal_with(apitoken_created_fields, code=201)
    def post(self, org=None):
        """Create an organization or platform API key and return its secret once."""
        check_manager(org)
        data = token_payload(service_token_input)
        owner_type = "organization" if org else "platform"
        token, secret = ApiToken.generate(
            name=data.get("name"),
            owner_type=owner_type,
            organization=org,
            created_by=current_user(),
            expires_at=parse_future_datetime(data["expires_at"])
            if data.get("expires_at")
            else None,
            grants=parse_key_grants(data, organization=org, owner_type=owner_type),
        )
        token._plaintext = secret
        ServiceKeyCreated.emit(
            current_user(),
            org,
            extras={"token_id": str(token.id), "grants": describe_grants(token.grants)},
        )
        notify_api_token_created.delay(str(token.id))
        return token, 201


@ns.route("/platform/<api_token:api_token>/", endpoint="platform_token")
@ns.route("/organizations/<org:org>/<api_token:api_token>/", endpoint="organization_token")
class ServiceToken(API):
    @api.secure
    @fresh_session_required
    def delete(self, api_token, org=None):
        """Revoke an organization or platform API key."""
        check_manager(org)
        if api_token.user or api_token.organization != org:
            api.abort(404)
        if api_token.revoked_at:
            api.abort(410)
        if org is None:
            check_grants_change(api_token.grants, None, removed=True)
        api_token.revoke()
        ServiceKeyRevoked.emit(org or current_user(), org, extras={"token_id": str(api_token.id)})
        return "", 204
