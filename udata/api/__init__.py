import logging
from collections import ChainMap
from datetime import date
from functools import wraps
from typing import NamedTuple

import mongoengine
from babel import Locale, UnknownLocaleError
from bson import ObjectId
from flask import (
    Blueprint,
    current_app,
    g,
    json,
    make_response,
    redirect,
    request,
    url_for,
)
from flask_restx import Api, Model, Resource
from flask_restx.inputs import int_range, positive
from flask_restx.reqparse import RequestParser
from flask_storage import UnauthorizedFileType

from udata.app import csrf
from udata.auth import (
    Permission,
    PermissionDenied,
    RoleNeed,
    admin_permission,
    authenticate_request,
    current_user_or_none,
)
from udata.i18n import get_locale
from udata.mongo import db

from . import doc_merge, fields
from .deprecation import Deprecation, find_deprecation, mark_deprecated

log = logging.getLogger(__name__)

doc_merge.install()

apiv1_blueprint = Blueprint("api", __name__, url_prefix="/api/1")
apiv2_blueprint = Blueprint("apiv2", __name__, url_prefix="/api/2")

DEFAULT_PAGE_SIZE = 50
HEADER_API_KEY = "X-API-KEY"


def add_pagination_arguments(
    parser: RequestParser, *, page_size: int = 20, max_page_size: int | None = None
) -> RequestParser:
    """Add the standard ``page``/``page_size`` query arguments to ``parser``.

    Both are validated as strictly positive integers, so an out-of-range value
    (``0`` or negative) yields a clean 400 instead of failing deeper down — e.g.
    a negative length reaching a Mongo ``$slice`` aggregation, which is a 500.
    ``max_page_size`` bounds ``page_size`` the same way, for endpoints whose
    response cost grows too much with the page size.
    """
    parser.add_argument("page", type=positive, default=1, location="args", help="The page to fetch")
    parser.add_argument(
        "page_size",
        type=positive if max_page_size is None else int_range(1, max_page_size),
        default=page_size,
        location="args",
        help="The page size to fetch",
    )
    return parser


class PageModels(NamedTuple):
    page: Model
    search_page: Model


class UDataApi(Api):
    def __init__(self, app=None, **kwargs):
        decorators = kwargs.pop("decorators", []) or []
        kwargs["decorators"] = [self.authentify] + decorators
        super().__init__(app, **kwargs)
        self.authorizations = {"apikey": {"type": "apiKey", "in": "header", "name": HEADER_API_KEY}}

    def secure(self, func):
        """Enforce authentication on a given method/verb
        and optionally check a given permission
        """
        if isinstance(func, str):
            return self._apply_permission(Permission(RoleNeed(func)))
        elif isinstance(func, Permission):
            return self._apply_permission(func)
        else:
            return self._apply_secure(func)

    def _apply_permission(self, permission):
        def wrapper(func):
            return self._apply_secure(func, permission)

        return wrapper

    def _apply_secure(self, func, permission=None):
        """Enforce authentication on a given method/verb"""
        self._build_doc(func, {"security": "apikey"})

        @wraps(func)
        def wrapper(*args, **kwargs):
            user = current_user_or_none()
            if (
                user is not None
                and not admin_permission.can()
                and current_app.config["READ_ONLY_MODE"]
                and any(ext in str(func) for ext in current_app.config["METHOD_BLOCKLIST"])
            ):
                self.abort(
                    423,
                    "Due to security reasons, the creation of new content is currently disabled.",
                )

            if user is None or user.deleted:
                self.abort(401)

            if permission is not None:
                with permission.require():
                    return func(*args, **kwargs)
            else:
                return func(*args, **kwargs)

        return wrapper

    def deprecated_route(self, *, replacement: str, since: date, sunset: date | None = None):
        """Announce that a method of a resource is going away: in the documentation, in the
        headers of its responses, and by mail to the owners of the API tokens calling it (see
        the `notify-deprecated-calls` job)."""
        deprecation = Deprecation(replacement=replacement, since=since, sunset=sunset)

        def wrapper(func):
            func = self.doc(deprecated=True, description=f"Deprecated, use {replacement}.")(func)
            return mark_deprecated(func, deprecation)

        return wrapper

    def authentify(self, func):
        """Authentify the user if credentials are given"""

        @wraps(func)
        def wrapper(*args, **kwargs):
            from udata.api.oauth2 import check_credentials

            if current_user_or_none() is not None:
                return func(*args, **kwargs)

            apikey = request.headers.get(HEADER_API_KEY)
            if apikey:
                from udata.core.api_token.models import ApiToken

                api_token, error = ApiToken.authenticate(apikey)
                if api_token is None:
                    if error == "revoked":
                        self.abort(401, "Revoked API token")
                    elif error == "expired":
                        self.abort(401, "Expired API token")
                    self.abort(401, "Invalid API token")

                drop_sysadmin_permission = "sysadmin" not in api_token.scopes
                if not authenticate_request(
                    api_token.user, drop_sysadmin_permission=drop_sysadmin_permission
                ):
                    self.abort(401, "Inactive user")
                # Authenticating the owner is what grants the token their rights; the
                # token itself is kept so that what it does is attributed to it.
                g.api_credential = api_token
                api_token.update_usage(request.headers.get("User-Agent"))
            else:
                check_credentials()
            return func(*args, **kwargs)

        return wrapper

    def json_payload(self) -> dict:
        """Return the request body as a dict, rejecting any other JSON shape.

        A JSON body can decode to a string, a number or a list, none of which the
        handlers can consume: without this check they raise an `AttributeError` and
        the client gets a 500 instead of a 400.
        """
        data = request.json
        if data is None:
            return {}
        if not isinstance(data, dict):
            self.abort(400, errors={"request": "expecting a JSON object"})
        return data

    def resolve_reference(self, reference, field_name: str, allowed_classes):
        """Resolve a `{"class": …, "id": …}` reference into a document, errors reported on
        `field_name`.

        Both parts come straight from the request, and both are checked before anything
        reaches MongoDB. `class` is matched against `allowed_classes` rather than resolved
        against the whole document registry, because a generic reference only validates its
        choices on save — long after the lookup below has run. And `id` has to be an object
        id: a dict reaches MongoDB as a set of operators (`{"$regex": …}`) selecting an
        arbitrary document, which MongoEngine rejects on an `ObjectId` primary key but not on
        a `StringField` one.
        """
        if not isinstance(reference, dict):
            self.abort(400, errors={field_name: "Expected an object with `class` and `id` keys"})

        class_name = reference.get("class")
        if class_name not in allowed_classes:
            expected = ", ".join(allowed_classes)
            self.abort(400, errors={field_name: f"`class` must be one of: {expected}"})

        object_id = reference.get("id")
        if not ObjectId.is_valid(object_id):
            self.abort(400, errors={field_name: "`id` must be an identifier"})

        model = db.resolve_model(class_name)
        try:
            return model.objects.get(id=object_id)
        except model.DoesNotExist:
            self.abort(400, errors={field_name: f'Unknown {field_name} id "{object_id}"'})

    def render_ui(self):
        return redirect(current_app.config["API_DOC_EXTERNAL_LINK"])

    def unauthorized(self, response):
        """Override to change the WWW-Authenticate challenge"""
        realm = current_app.config.get("HTTP_OAUTH_REALM", "uData")
        challenge = f'Bearer realm="{realm}"'

        response.headers["WWW-Authenticate"] = challenge
        return response

    def page_parser(self) -> RequestParser:
        return add_pagination_arguments(self.parser())

    def page_models(self, name: str, item_fields: Model, **kwargs) -> PageModels:
        """The models of a listing and of a search returning `item_fields`."""
        return PageModels(
            page=self.model(f"{name}Page", fields.pager(item_fields), **kwargs),
            search_page=self.model(f"{name}SearchPage", fields.search_pager(item_fields), **kwargs),
        )

    @property
    def __schema__(self) -> dict:
        """Add the `schemes` flask-restx never emits to the generated specifications.

        Swagger 2.0 falls back to the scheme the specifications were served with when
        `schemes` is missing, but documentation renderers and generated clients default
        to `http` instead. The API only answers in HTTPS: a plain HTTP call is answered
        with a redirection, which turns a documented POST into a bodyless GET.
        """
        schema = super().__schema__
        schema["schemes"] = ["https"]
        return schema


api = UDataApi(
    apiv1_blueprint,
    decorators=[csrf.exempt],
    version="1.0",
    title="uData API",
    description="uData API",
    default="site",
    default_label="Site global namespace",
)

apiv2 = UDataApi(
    apiv2_blueprint,
    decorators=[csrf.exempt],
    version="2.0",
    title="uData API",
    description="udata API v2",
    default="site",
    default_label="Site global namespace",
)

# flask-restx refuses to document a model its API doesn't know, and most models of the API v2
# are the ones of the v1. Its own models come first and are written there only: `DatasetPage`
# doesn't describe the same page in both. The lookup is by name, so a v2 endpoint returning the
# `DatasetPage` of the v1 would be documented with the one of the v2, without any error.
apiv2.models = ChainMap(apiv2.models, api.models)


api.model_reference = api.model(
    "ModelReference",
    {
        "class": fields.ClassName(description="The model class", required=True),
        "id": fields.String(description="The object identifier", required=True),
    },
)


@api.representation("application/json")
def output_json(data, code, headers=None):
    """Use Flask JSON to serialize"""
    resp = make_response(json.dumps(data), code)
    resp.headers.extend(headers or {})
    return resp


@apiv1_blueprint.before_request
@apiv2_blueprint.before_request
def set_api_language():
    lang = request.args.get("lang")
    if lang is not None:
        try:
            # Validate here what Babel would parse later: an invalid value would otherwise
            # raise on the first translation, far from the request parsing.
            Locale.parse(lang)
        except (ValueError, UnknownLocaleError):
            log.warning("Ignoring unknown `lang` query parameter: %r", lang)
            lang = None
    g.lang_code = lang or get_locale()


@apiv1_blueprint.after_request
@apiv2_blueprint.after_request
def record_api_token_call(response):
    """Keep the calls of an API token its owner has to know about: the errors, since many
    scripts only log the status and not the response explaining it, and the calls to a
    deprecated route.

    An unknown route or method isn't recorded: it belongs to no blueprint."""
    from udata.core.api_token.models import ApiToken, ApiTokenCall

    deprecation = find_deprecation(request.url_rule, request.method)
    if deprecation:
        response.headers.update(deprecation.headers)

    # A redirection is followed by the call itself, which would be counted twice.
    succeeded = 200 <= response.status_code < 300
    if not (response.status_code >= 400 or (deprecation and succeeded)):
        return response
    try:
        token = g.get("api_credential")
        apikey = request.headers.get(HEADER_API_KEY)
        if token is None and apikey and current_user_or_none() is None:
            # `authentify` didn't keep the token: it is expired or revoked, or the object in
            # the URL doesn't exist, which is answered before the view.
            token = ApiToken.find(apikey)
        if isinstance(token, ApiToken):
            ApiTokenCall.record(token, request, response)
    except Exception:
        # The client must get the response to their request, not our error.
        log.exception("Unable to record the call of an API token")
    return response


default_error = api.model("Error", {"message": fields.String})


@api.errorhandler(PermissionDenied)
@api.marshal_with(default_error, code=403)
def handle_permission_denied(error):
    """Error occuring when the user does not have the required permissions"""
    message = "You do not have the permission to modify that object."
    return {"message": message}, 403


@api.errorhandler(ValueError)
@api.marshal_with(default_error, code=400)
def handle_value_error(error):
    """A generic value error"""
    return {"message": str(error)}, 400


@api.errorhandler(UnauthorizedFileType)
@api.marshal_with(default_error, code=400)
def handle_unauthorized_file_type(error):
    """Error occuring when the user try to upload a non-allowed file type"""
    url = url_for("api.allowed_extensions", _external=True)
    msg = f"This file type is not allowed.The allowed file type list is available at {url}"
    return {"message": msg}, 400


validation_error_fields = api.model(
    "ValidationError",
    {"errors": fields.Raw, "message": fields.String},
)


def convert_object_of_exceptions_to_object_of_strings(exceptions: dict):
    errors = {}

    for key, exception in exceptions.items():
        if isinstance(exception, Exception):
            errors[key] = str(exception)
        elif isinstance(exception, dict):
            errors[key] = convert_object_of_exceptions_to_object_of_strings(exception)
        elif isinstance(exception, str):
            errors[key] = exception
        else:
            log.warning(
                f"Unknown type in `convert_object_of_exceptions_to_object_of_strings`: {exception}"
            )
            errors[key] = str(exception)

    return errors


@api.errorhandler(mongoengine.errors.ValidationError)
@api.marshal_with(validation_error_fields, code=400)
def handle_validation_error(error: mongoengine.errors.ValidationError):
    """Error returned when validation failed."""
    return (
        {
            "errors": convert_object_of_exceptions_to_object_of_strings(error.errors)
            if error.errors
            else {},
            "message": str(error),
        },
        400,
    )


@apiv2.errorhandler(PermissionDenied)
@apiv2.marshal_with(default_error, code=403)
def handle_permission_denied_v2(error):
    """Error occuring when the user does not have the required permissions"""
    return handle_permission_denied(error)


@apiv2.errorhandler(mongoengine.errors.ValidationError)
@apiv2.marshal_with(validation_error_fields, code=400)
def handle_validation_error_v2(error: mongoengine.errors.ValidationError):
    """Error returned when validation failed."""
    return handle_validation_error(error)


class API(Resource):  # Avoid name collision as resource is a core model
    pass


base_reference = api.model(
    "BaseReference",
    {
        "id": fields.String(description="The object unique identifier", required=True),
        "class": fields.ClassName(
            description="The object class", discriminator=True, required=True
        ),
    },
    description="Base model for reference field, aka. inline model reference",
)

GEOM_TYPES = ("Point", "LineString", "Polygon", "MultiPoint", "MultiLineString", "MultiPolygon")

geojson = api.model(
    "GeoJSON",
    {
        "type": fields.String(description="The GeoJSON Type", required=True, enum=GEOM_TYPES),
        "coordinates": fields.List(
            fields.Raw(), description="The geometry as coordinates lists", required=True
        ),
    },
)


def init_app(app):
    # Load all core APIs
    import udata.core.access_type.api  # noqa
    import udata.core.activity.api  # noqa
    import udata.core.spatial.api  # noqa
    import udata.core.user.api  # noqa
    import udata.core.user.apiv2  # noqa
    import udata.core.dataset.api  # noqa
    import udata.core.dataset.apiv2  # noqa
    import udata.core.dataservices.api  # noqa
    import udata.core.dataservices.apiv2  # noqa
    import udata.core.visualizations.api  # noqa
    import udata.core.discussions.api  # noqa
    import udata.core.discussions.apiv2  # noqa
    import udata.core.reuse.api  # noqa
    import udata.core.reuse.apiv2  # noqa
    import udata.core.organization.api  # noqa
    import udata.core.organization.apiv2  # noqa
    import udata.core.followers.api  # noqa
    import udata.core.jobs.api  # noqa
    import udata.core.reports.api  # noqa
    import udata.core.assistant.api  # noqa
    import udata.core.site.api  # noqa
    import udata.core.tags.api  # noqa
    import udata.core.topic.apiv2  # noqa
    import udata.core.post.api  # noqa
    import udata.core.post.apiv2  # noqa
    import udata.core.storages.api  # noqa
    import udata.core.contact_point.api  # noqa
    import udata.features.transfer.api  # noqa
    import udata.features.notifications.api  # noqa
    import udata.core.avatars.api  # noqa
    import udata.geopf.api  # noqa
    import udata.harvest.api  # noqa

    # api.init_app(app)
    app.register_blueprint(apiv1_blueprint)
    app.register_blueprint(apiv2_blueprint)

    from udata.api.oauth2 import init_app as oauth2_init_app

    oauth2_init_app(app)
