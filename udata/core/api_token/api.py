from bson import ObjectId
from flask import g

from udata.api import API, api, fields
from udata.auth import admin_permission, current_user, fresh_session_required
from udata.auth.access import Access, authorizes
from udata.auth.grants import KEY_SCOPES, Action, Grant, Scope
from udata.mongo import db

from .models import ApiToken, parse_future_datetime


def describe_grants(token):
    return [
        {
            "scope": f"{grant.scope}:{grant.target}" if grant.target else grant.scope,
            "permission": permission,
        }
        for grant in token.grants
        for permission in grant.permissions
    ]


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
        "restricted": fields.Boolean(),
        "grants": fields.List(fields.Nested(grant_fields), attribute=describe_grants),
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


def parse_grants(data, *, organization=None, personal=False):
    items = data.get("grants")
    if not isinstance(items, list) or not items or data.get("scopes"):
        api.abort(400, "Provide explicit grants without legacy scopes")
    grants = []
    for item in items:
        if not isinstance(item, dict) or item.keys() != {"permission", "scope"}:
            api.abort(400, "Each grant requires a permission and a scope")
        if not isinstance(item["scope"], str):
            api.abort(400, "Expected a scope string")
        kind, separator, identifier = item["scope"].partition(":")
        try:
            scope = Scope(kind)
            action = Action(item["permission"])
        except ValueError:
            api.abort(400, "Unknown permission or scope")
        if scope == Scope.PLATFORM:
            if separator:
                api.abort(400, "A platform scope has no target")
            target = None
        elif ObjectId.is_valid(identifier):
            target = ObjectId(identifier)
        else:
            api.abort(400, "Expected a target id")
        if scope.targeted:
            if scope not in KEY_SCOPES:
                api.abort(400, "Unsupported API key target")
            subject = db.resolve_model(scope.capitalize()).objects(id=target).first()
            if not subject or (organization and subject.organization != organization):
                api.abort(400, "Invalid target")
            if personal:
                Access(subject, action).test()
        elif personal and not authorizes(g.identity, action, organization=target):
            api.abort(403)
        grants.append(Grant(scope=scope, target=target, permissions=[action]))
    return grants


ns = api.namespace("api_tokens", "Organization and platform API keys")


def check_manager(org):
    if org is None:
        admin_permission.test()
    else:
        Access(org, Action.MANAGE_KEYS).test()
        if org.deleted:
            api.abort(410)


@ns.route("/platform/", endpoint="platform_tokens")
@ns.route("/organizations/<org:org>/", endpoint="organization_tokens")
class ServiceTokens(API):
    @api.secure
    @api.marshal_list_with(managed_token_fields)
    def get(self, org=None):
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
        check_manager(org)
        data = api.json_payload()
        token, secret = ApiToken.generate(
            name=data.get("name"),
            owner_type="organization" if org else "platform",
            organization=org,
            created_by=current_user(),
            expires_at=parse_future_datetime(data["expires_at"])
            if data.get("expires_at")
            else None,
            grants=parse_grants(data, organization=org),
        )
        token._plaintext = secret
        return token, 201


@ns.route("/platform/<api_token:api_token>/", endpoint="platform_token")
@ns.route("/organizations/<org:org>/<api_token:api_token>/", endpoint="organization_token")
class ServiceToken(API):
    @api.secure
    def delete(self, api_token, org=None):
        check_manager(org)
        if api_token.user or api_token.organization != org:
            api.abort(404)
        if api_token.revoked_at:
            api.abort(410)
        api_token.revoke()
        return "", 204
