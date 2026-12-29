import logging
from functools import wraps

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
from flask_restx import Api, Resource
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

from . import fields

log = logging.getLogger(__name__)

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

    def authenticated_or_scoped(self, func):
        """The endpoint checks actions itself after parsing the request."""
        return self._apply_secure(func, scoped=True)

    def require(self, target, action, *alternatives):
        """Require any listed action on a route parameter or on the platform (None)."""
        from udata.auth.grants import Scope

        actions = (action, *alternatives)

        def decorate(func):
            @wraps(func)
            def check(*args, **kwargs):
                from udata.auth.access import Access

                obj = kwargs[target] if target else Scope.PLATFORM
                checks = [Access(obj, candidate) for candidate in actions]
                if not any(check.can() for check in checks):
                    missing = ", ".join(check.action for check in checks)
                    self.abort(
                        403,
                        f"Requires {missing}" if len(checks) == 1 else f"Requires one of {missing}",
                    )
                return func(*args, **kwargs)

            return self.authenticated_or_scoped(check)

        return decorate

    def _apply_secure(self, func, permission=None, *, scoped=False):
        """Enforce authentication on a given method/verb"""
        self._build_doc(func, {"security": "apikey"})

        @wraps(func)
        def wrapper(*args, **kwargs):
            user = current_user_or_none()
            key = getattr(g, "scoped_key", None)
            if (
                (user is not None or key is not None)
                and not admin_permission.can()
                and current_app.config["READ_ONLY_MODE"]
                and any(ext in str(func) for ext in current_app.config["METHOD_BLOCKLIST"])
            ):
                self.abort(
                    423,
                    "Due to security reasons, the creation of new content is currently disabled.",
                )

            if key is not None and not scoped:
                self.abort(403, "This operation does not accept scoped API keys")
            if key is None and (user is None or user.deleted):
                self.abort(401)

            if permission is not None:
                with permission.require():
                    return func(*args, **kwargs)
            else:
                return func(*args, **kwargs)

        return wrapper

    def authentify(self, func):
        """Authentify the user if credentials are given"""

        @wraps(func)
        def wrapper(*args, **kwargs):
            from udata.api.oauth2 import check_credentials

            g.pop("scoped_key", None)
            g.pop("external_credential", None)
            if current_user_or_none() is not None and not request.headers.get(HEADER_API_KEY):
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

                if api_token.inherit_permissions:
                    if current_user_or_none() is not None:
                        return func(*args, **kwargs)
                    if not authenticate_request(
                        api_token.user, drop_sysadmin_permission="sysadmin" not in api_token.scopes
                    ):
                        self.abort(401, "Inactive user")
                else:
                    if current_user_or_none() is not None:
                        self.abort(400, "Use a scoped key without a login session")
                    if api_token.user and (not api_token.user.active or api_token.user.deleted):
                        self.abort(401, "Inactive API key holder")
                    if api_token.organization and api_token.organization.deleted:
                        self.abort(401, "Inactive API key organization")
                    try:
                        g.identity.provides = api_token.effective_rights()
                    except mongoengine.ValidationError:
                        self.abort(401, "Invalid API key permissions")
                    g.scoped_key = api_token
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

    def validate(self, form_cls, obj=None):
        """Validate a form from the request and handle errors"""
        if "application/json" not in request.headers.get("Content-Type", ""):
            errors = {"Content-Type": "expecting application/json"}
            self.abort(400, errors=errors)
        if not isinstance(request.json, dict):
            self.abort(400, errors={"request": "expecting a JSON object"})
        form = form_cls.from_json(request.json, obj=obj, instance=obj, meta={"csrf": False})
        if not form.validate():
            self.abort(400, errors=form.errors)
        return form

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


default_error = api.model("Error", {"message": fields.String})
default_error_v2 = apiv2.inherit("Error", default_error)


@api.errorhandler(PermissionDenied)
@api.marshal_with(default_error, code=403)
def handle_permission_denied(error):
    """Error occuring when the user does not have the required permissions"""
    from udata.auth.access import Access

    message = "You do not have the permission to modify that object."
    permission = error.args[0] if error.args else None
    if isinstance(permission, Access) and permission.action:
        action = permission.action
        message += f" Requires {', '.join(action) if isinstance(action, tuple) else action}"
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

validation_error_fields_v2 = apiv2.inherit("ValidationError", validation_error_fields)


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
@apiv2.marshal_with(default_error_v2, code=403)
def handle_permission_denied_v2(error):
    """Error occuring when the user does not have the required permissions"""
    return handle_permission_denied(error)


@apiv2.errorhandler(mongoengine.errors.ValidationError)
@apiv2.marshal_with(validation_error_fields_v2, code=400)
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


def marshal_page(page, page_fields):
    return api.marshal(page, fields.pager(page_fields))


def marshal_page_with(func):
    pass


def init_app(app):
    # Load all core APIs
    import udata.core.access_type.api  # noqa
    import udata.core.activity.api  # noqa
    import udata.core.spatial.api  # noqa
    import udata.core.user.api  # noqa
    import udata.core.user.apiv2  # noqa
    import udata.auth.permissions_api  # noqa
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
