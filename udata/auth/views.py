from flask import current_app, jsonify, redirect, request, url_for
from flask_login import login_required
from flask_security.utils import (
    base_render_json,
    check_and_get_token_status,
    hash_data,
    login_user,
    logout_user,
    verify_hash,
)
from flask_security.views import (
    change_password,
    confirm_email,
    forgot_password,
    login,
    logout,
    register,
    reset_password,
    send_confirmation,
    send_login,
    token_login,
    two_factor_rescue,
    two_factor_setup,
    two_factor_token_validation,
    verify,
)
from flask_wtf.csrf import generate_csrf
from werkzeug.local import LocalProxy

from udata.auth import current_user, current_user_or_none, fresh_session_required
from udata.auth.proconnect import get_logout_url
from udata.core.user.tasks import notify_email_changed
from udata.uris import homepage_url
from udata.utils import wants_json

from . import mails
from .forms import ChangeEmailForm

_security = LocalProxy(lambda: current_app.extensions["security"])
_datastore = LocalProxy(lambda: _security.datastore)


def slash_url_suffix(url, suffix):
    """Adds a slash either to the beginning or the end of a suffix
    (which is to be appended to a URL), depending on whether or not
    the URL ends with a slash.
    """

    return f"{suffix}/" if url.endswith("/") else f"/{suffix}"


def send_change_email_confirmation_instructions(user, new_email):
    data = [str(user.fs_uniquifier), hash_data(user.email), new_email]
    token = _security.confirm_serializer.dumps(data)

    mails.confirmation_instructions(
        confirmation_link=url_for("security.confirm_change_email", token=token, _external=True)
    ).send(new_email)


def confirm_change_email_token_status(token):
    expired, invalid, token_data = check_and_get_token_status(
        token, "confirm", current_app.config["SECURITY_CONFIRM_EMAIL_WITHIN"]
    )
    new_email = None
    user = None

    if not invalid and token_data:
        user_uniquifier, token_email_hash, new_email = token_data
        user = _datastore.find_user(fs_uniquifier=user_uniquifier)
        if user is None:
            invalid = True
        else:
            invalid = not verify_hash(token_email_hash, user.email)

    return expired, invalid, user, new_email


def confirm_change_email(token):
    expired, invalid, user, new_email = confirm_change_email_token_status(token)

    flash = None
    # No new link for an expired one: it would go to the very address whose consent is in
    # question, so the owner asks again from their profile, with a fresh session.
    if expired:
        flash = "change_email_expired"
    elif not user or invalid:
        flash = "change_email_invalid"

    if flash:
        return redirect(homepage_url(flash=flash))

    # Check if the new email is already taken by another user
    existing_user = _datastore.find_user(email=new_email)
    if existing_user and existing_user.id != user.id:
        return redirect(homepage_url(flash="change_email_already_taken"))

    if user != current_user_or_none():
        logout_user()
        login_user(user)

    previous_email = user.email
    user.email = new_email
    _datastore.put(user)
    # The new address confirmed the change: only the previous one can tell its holder, should
    # someone else have moved the account away.
    notify_email_changed.delay(str(user.id), previous_email, new_email)

    return redirect(homepage_url(flash="change_email_confirmed"))


def get_csrf():
    # We need to have a public endpoint for getting a CSRF token.
    # In Flask, we can query the form with an Accept:application/json,
    # for example: GET `/login` to get a JSON with the CSRF token.
    # It's not working in our implementation because GET `/login` is routed to
    # cdata and not udata. So we need to have an endpoint existing only on udata
    # so we can fetch a valid CSRF token.
    return jsonify({"response": {"csrf_token": generate_csrf()}})


# Whoever got hold of a session would otherwise move the account to an address of theirs,
# then reset its password.
@login_required
@fresh_session_required
def change_email():
    """Change email page."""

    form = ChangeEmailForm()

    if form.validate_on_submit():
        new_email = form.new_email.data
        send_change_email_confirmation_instructions(current_user(), new_email)

        if wants_json():
            return jsonify({})

        return redirect(
            homepage_url(
                flash="change_email",
                flash_data={
                    "email": new_email,
                },
            )
        )

    if wants_json():
        # Like the flask-security views: a 400 with the errors of a refused form, or the CSRF
        # token on a GET.
        return base_render_json(form, include_user=False)

    return _security.render_template("security/change_email.html", change_email_form=form)


def create_security_blueprint(app, state, import_name):
    from udata.i18n import I18nBlueprint

    """
    Creates the security extension blueprint
    This creates an I18nBlueprint to use as a base.
    """
    bp = I18nBlueprint(
        "security",
        import_name,
        template_folder="templates",
    )

    bp.route(app.config["SECURITY_LOGOUT_URL"], methods=["GET", "POST"], endpoint="logout")(
        logout_with_proconnect_url
    )

    if state.passwordless:
        bp.route(app.config["SECURITY_LOGIN_URL"], methods=["GET", "POST"], endpoint="login")(
            send_login
        )
        bp.route(
            app.config["SECURITY_LOGIN_URL"]
            + slash_url_suffix(app.config["SECURITY_LOGIN_URL"], "<token>"),
            endpoint="token_login",
        )(token_login)
    else:
        bp.route(app.config["SECURITY_LOGIN_URL"], methods=["GET", "POST"], endpoint="login")(login)

    if state.registerable:
        bp.route(app.config["SECURITY_REGISTER_URL"], methods=["GET", "POST"], endpoint="register")(
            register
        )

    if state.recoverable:
        bp.route(
            app.config["SECURITY_RESET_URL"], methods=["GET", "POST"], endpoint="forgot_password"
        )(forgot_password)
        bp.route(
            app.config["SECURITY_RESET_URL"]
            + slash_url_suffix(app.config["SECURITY_RESET_URL"], "<token>"),
            methods=["GET", "POST"],
            endpoint="reset_password",
        )(reset_password)

    if state.changeable:
        bp.route(
            app.config["SECURITY_CHANGE_URL"], methods=["GET", "POST"], endpoint="change_password"
        )(change_password)

    if state.confirmable:
        bp.route(
            app.config["SECURITY_CONFIRM_URL"],
            methods=["GET", "POST"],
            endpoint="send_confirmation",
        )(send_confirmation)
        bp.route(
            app.config["SECURITY_CONFIRM_URL"]
            + slash_url_suffix(app.config["SECURITY_CONFIRM_URL"], "<token>"),
            methods=["GET", "POST"],
            endpoint="confirm_email",
        )(confirm_email)

    bp.route(
        "/confirm-change-email/<token>", methods=["GET", "POST"], endpoint="confirm_change_email"
    )(confirm_change_email)

    bp.route(
        app.config["SECURITY_CHANGE_EMAIL_URL"], methods=["GET", "POST"], endpoint="change_email"
    )(change_email)
    bp.route(app.config["SECURITY_GET_CSRF"], methods=["GET"], endpoint="get_csrf")(get_csrf)

    if state.two_factor:
        bp.route(
            app.config["SECURITY_TWO_FACTOR_SETUP_URL"],
            methods=["GET", "POST"],
            endpoint="two_factor_setup",
        )(two_factor_setup)
        bp.route(
            app.config["SECURITY_TWO_FACTOR_TOKEN_VALIDATION_URL"],
            methods=["GET", "POST"],
            endpoint="two_factor_token_validation",
        )(two_factor_token_validation)
        bp.route(
            app.config["SECURITY_TWO_FACTOR_RESCUE_URL"],
            methods=["GET", "POST"],
            endpoint="two_factor_rescue",
        )(two_factor_rescue)

    if app.config["SECURITY_FRESHNESS"].total_seconds() >= 0:
        bp.route(app.config["SECURITY_VERIFY_URL"], methods=["GET", "POST"], endpoint="verify")(
            verify
        )

    return bp


def logout_with_proconnect_url():
    """
    Extends the flask-security `logout` by returning the ProConnect logout URL (if any)
    so `cdata` can redirect to it if the user was connected via ProConnect.
    """
    # after the redirection to ProConnect logout, the user will be redirected
    # to our logout again with ProconnectLogoutAPI.
    if request.method == "POST" and wants_json():
        proconnect_logout_url = get_logout_url()

        if proconnect_logout_url:
            return jsonify(
                {
                    "proconnect_logout_url": get_logout_url(),
                }
            )

    # Calling the flask-security logout endpoint
    logout()

    # But rewriting the response since we want to redirect with a flash
    # query param for cdata. Flask-Security redirects to the homepage without
    # any information.
    # PS: in a normal logout it's a JSON request, but after logout from ProConnect
    # the user is redirected to this endpoint as a normal HTTP request, so we must
    # manage the basic redirection in this case.
    if request.method == "POST" and wants_json():
        return jsonify({})

    return redirect(homepage_url(flash="logout"))
