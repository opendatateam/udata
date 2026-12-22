import logging
import typing as t
from functools import wraps

from flask import abort, current_app, g, has_request_context, render_template
from flask_mail import Message
from flask_principal import Identity, identity_changed
from flask_principal import Permission as BasePermission
from flask_principal import PermissionDenied as PermissionDenied
from flask_principal import RoleNeed as RoleNeed
from flask_principal import identity_loaded as identity_loaded
from flask_security import Security as Security
from flask_security import current_user as _current_user_proxy  # noqa: TID251
from flask_security import login_required as login_required
from flask_security import login_user as login_user
from flask_security import mail_util
from flask_security.utils import check_and_update_authn_fresh

from udata.mail import mail_sent

from . import mails

if t.TYPE_CHECKING:
    from udata.core.user.models import User

log = logging.getLogger(__name__)


# The only place reading flask-login's proxy, the rest of the code being kept off it by ruff's
# TID251: each caller says whether it needs a user or does without, so that a credential
# standing for no user can't be taken for one.
def current_user_or_none() -> "User | None":
    """The user behind the request, for code that also serves requests without one, or None:
    anonymous, or outside a request (a task, a command), where flask-login gives None instead of
    an anonymous user."""
    if not _current_user_proxy or not _current_user_proxy.is_authenticated:
        return None
    return _current_user_proxy._get_current_object()


def require_user_or_key():
    if current_user_or_none() is None and not hasattr(g, "scoped_key"):
        abort(401)


def acting_user() -> "User | None":
    """Include a personal key's holder for ownership and assignment, never for authorization."""
    key = getattr(g, "scoped_key", None) if has_request_context() else None
    return key.user if key else current_user_or_none()


def current_user() -> "User":
    """The user behind the request, for code that can't do without one, whether it reads, records
    or acts on their account. Refuses the request without one."""
    user = current_user_or_none()
    if user is None:
        abort(401)
    return user


def render_security_template(template_name_or_list, **kwargs):
    result = mails.render_mail_template(template_name_or_list, **kwargs)
    if result is not None:
        return result

    return render_template(template_name_or_list, **kwargs)


class Permission(BasePermission):
    def __init__(self, *needs):
        """Let administrator bypass all permissions"""
        super().__init__(RoleNeed("admin"), *needs)


admin_permission = Permission()


def authenticate_request(user, *, drop_sysadmin_permission: bool) -> bool:
    """Authenticate `user` for this request only.

    An API key or an OAuth2 token stands for its holder on the request it comes with. Unlike
    `login_user`, nothing goes in the session: its cookie would let whoever sent the
    credential in without it, after its revocation and fresh for the sensitive operations.
    Nor is it a login: `current_login_at` stays the date of the last one, the token records
    its own use.

    `drop_sysadmin_permission` withholds a sysadmin's rights from the request: a sysadmin can
    hand a script a key that does no more than what they could do as a plain user. It has
    no default so that each credential says whether it grants them.

    Flask-Security has no public API for this: these two calls are the ones its own basic auth
    makes (`flask_security.decorators._check_http_auth`).
    """
    if not user.active:
        return False
    current_app.extensions["security"].login_manager._update_request_context_with_user(user)
    # Identity loading is synchronous. Exclude direct grants before sending the signal
    # so OAuth clients and unrestricted keys cannot inherit later delegations.
    g.external_credential = True
    identity_changed.send(current_app._get_current_object(), identity=Identity(user.fs_uniquifier))
    if drop_sysadmin_permission:
        g.identity.provides.discard(RoleNeed("admin"))
    return True


def fresh_session_required(func):
    """Answer with flask-security's reauthentication request unless the user authenticated
    recently: the user must already be authenticated (`login_required` / `api.secure` first),
    this only checks how long ago.

    A request authenticated by an API key is never fresh: a key can't stand for a login."""

    @wraps(func)
    def wrapper(*args, **kwargs):
        within = current_app.config["SECURITY_FRESHNESS"]
        grace = current_app.config["SECURITY_FRESHNESS_GRACE_PERIOD"]
        if not check_and_update_authn_fresh(within, grace):
            return current_app.extensions["security"]._reauthn_handler(within, grace)
        return func(*args, **kwargs)

    return wrapper


class NoopMailUtil(mail_util.MailUtil):
    def send_mail(
        self,
        template: str,
        subject: str,
        recipient: str,
        sender: str | tuple,
        body: str,
        html: str | None,
        **kwargs: t.Any,
    ) -> None:
        log.debug(f"Sending mail {subject} to {recipient}")
        log.debug(body)
        log.debug(html)
        # As `udata.mail.send_mail` does when sending is disabled :DisableMail
        mail_sent.send(Message(subject=subject, body=body, html=html, recipients=[recipient]))


def init_app(app):
    from udata.errors import ConfigError
    from udata.models import datastore

    for key in ["SECRET_KEY", "API_TOKEN_SECRET"]:
        if not app.config.get(key):
            raise ConfigError(f"{key} must be set to a unique, random value.")

    from .forms import (
        ExtendedChangePasswordForm,
        ExtendedForgotPasswordForm,
        ExtendedLoginForm,
        ExtendedRegisterForm,
        ExtendedResetPasswordForm,
        ExtendedTwoFactorSetupForm,
        ExtendedVerifyForm,
    )
    from .password_validation import UdataPasswordUtil
    from .views import create_security_blueprint

    # We want to alias SECURITY_POST_CONFIRM_VIEW to the CDATA_BASE_URL (the homepage)
    # but can't do it in `settings.py` because it's not defined yet (`CDATA_BASE_URL` is set
    # in the env)
    # :SecurityPostConfirmViewAtRuntime
    if app.config["CDATA_BASE_URL"]:
        app.config.setdefault(
            "SECURITY_POST_CONFIRM_VIEW", app.config["CDATA_BASE_URL"] + "?flash=post_confirm"
        )
        app.config.setdefault(
            "SECURITY_CONFIRM_ERROR_VIEW",
            app.config["CDATA_BASE_URL"] + "?flash=confirm_error",
        )

    # Same logic as in our own mail system :DisableMail
    debug = app.config.get("DEBUG", False)
    send_mail = app.config.get("SEND_MAIL", not debug)
    mail_util_cls = mail_util.MailUtil if send_mail else NoopMailUtil

    security = Security(
        datastore,
        register_blueprint=False,
        render_template=render_security_template,
        login_form=ExtendedLoginForm,
        register_form=ExtendedRegisterForm,
        reset_password_form=ExtendedResetPasswordForm,
        forgot_password_form=ExtendedForgotPasswordForm,
        verify_form=ExtendedVerifyForm,
        two_factor_setup_form=ExtendedTwoFactorSetupForm,
        change_password_form=ExtendedChangePasswordForm,
        password_util_cls=UdataPasswordUtil,
        mail_util_cls=mail_util_cls,
    )

    security.init_app(app, datastore, register_blueprint=False)

    security_bp = create_security_blueprint(app, app.extensions["security"], "security_blueprint")

    app.register_blueprint(security_bp)
