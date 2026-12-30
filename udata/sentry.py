import logging
import re
import warnings

from werkzeug.exceptions import HTTPException

from udata.core.storages.api import UploadProgress
from udata.utils import get_udata_version

from .app import UDataApp
from .auth import PermissionDenied

log = logging.getLogger(__name__)

RE_DSN = re.compile(
    r"(?P<scheme>https?)://(?P<client_id>[0-9a-f]+)(?::(?P<secret>[0-9a-f]+))?"
    r"@(?P<domain>.+)/(?P<site_id>\d+)"
)

SECRET_DSN_DEPRECATED_MSG = "DSN with secret is deprecated, use a public DSN instead"
ERROR_PARSE_DSN_MSG = "Unable to parse Sentry DSN"

# Controlled exceptions that Sentry should ignore
IGNORED_EXCEPTIONS = HTTPException, PermissionDenied, UploadProgress


def public_dsn(dsn: str) -> str | None:
    """Check if DSN is public or raise a warning and turn it into a public one"""
    m = RE_DSN.match(dsn)
    if not m:
        log.error(ERROR_PARSE_DSN_MSG)
        raise ValueError(ERROR_PARSE_DSN_MSG)

    if not m["secret"]:
        return dsn

    log.warning(SECRET_DSN_DEPRECATED_MSG)
    warnings.warn(SECRET_DSN_DEPRECATED_MSG, category=DeprecationWarning)

    public = "{scheme}://{client_id}@{domain}/{site_id}".format(**m.groupdict())
    return public


def init_app(app: UDataApp):
    if app.config["SENTRY_DSN"]:
        try:
            import sentry_sdk
            from sentry_sdk.integrations.boto3 import Boto3Integration
            from sentry_sdk.integrations.celery import CeleryIntegration
            from sentry_sdk.integrations.flask import FlaskIntegration
            from sentry_sdk.integrations.pymongo import PyMongoIntegration
            from sentry_sdk.integrations.redis import RedisIntegration
        except ImportError:
            log.error("sentry-sdk is required to use Sentry")
            return

        app.config["SENTRY_PUBLIC_DSN"] = public_dsn(app.config["SENTRY_DSN"])

        # Do not send HTTPExceptions
        exceptions = set(app.config["SENTRY_IGNORE_EXCEPTIONS"])
        for exception in IGNORED_EXCEPTIONS:
            exceptions.add(exception)

        sentry_sdk.init(
            dsn=app.config["SENTRY_PUBLIC_DSN"],
            # Listed by hand: to find the ones to enable, sentry-sdk imports every library it
            # supports, pydantic-ai and openai included, in every command and worker. To complete
            # when udata starts using another library that sentry-sdk supports.
            auto_enabling_integrations=False,
            integrations=[
                Boto3Integration(),
                CeleryIntegration(),
                FlaskIntegration(),
                PyMongoIntegration(),
                RedisIntegration(),
            ],
            ignore_errors=list(exceptions),
            release=f"udata@{get_udata_version()}",
            environment=app.config.get("SITE_ID", None),
            # Set traces_sample_rate to 1.0 to capture 100%
            # of transactions for performance monitoring.
            # Sentry recommends adjusting this value in production.
            traces_sample_rate=app.config.get("SENTRY_SAMPLE_RATE", None),
            profiles_sample_rate=app.config.get("SENTRY_SAMPLE_RATE", None),
        )

        # Set log level
        log_level_name = app.config["SENTRY_LOGGING"]
        if log_level_name:
            log_level = getattr(logging, log_level_name.upper())
            sentry_sdk.set_level(log_level)

        # Set sentry tags
        tags = app.config["SENTRY_TAGS"]
        for tag_key in tags:
            sentry_sdk.set_tag(tag_key, tags[tag_key])

        sentry_sdk.set_tag("udata", get_udata_version())


def enable_assistant_integrations():
    """Watch pydantic-ai and its HTTP client, httpx2, in the processes that load the assistant.

    `init_app` runs in every process, where enabling them would import both libraries.
    """
    import sentry_sdk

    client = sentry_sdk.get_client()
    if not client.is_active():
        return

    from sentry_sdk.integrations import setup_integrations
    from sentry_sdk.integrations.httpx2 import Httpx2Integration
    from sentry_sdk.integrations.pydantic_ai import PydanticAIIntegration

    client.integrations.update(
        setup_integrations([Httpx2Integration(), PydanticAIIntegration()], with_defaults=False)
    )
