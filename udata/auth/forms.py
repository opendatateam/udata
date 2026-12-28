import logging
from datetime import UTC, datetime

import requests
from flask import current_app, session
from flask_security.forms import (
    ChangePasswordForm,
    ForgotPasswordForm,
    Form,
    LoginForm,
    RegisterFormV2,
    ResetPasswordForm,
    TwoFactorSetupForm,
    VerifyForm,
)
from wtforms import BooleanField, StringField, SubmitField
from wtforms.validators import DataRequired, Email, EqualTo, StopValidation, ValidationError

from udata.auth import current_user
from udata.auth.proconnect import LOGIN_KEY, PENDING_LOGIN_KEY, session_login
from udata.core.captchetat import bearer_token
from udata.core.checks import check_no_urls
from udata.http import http_session
from udata.i18n import lazy_gettext as _
from udata.mongo.errors import FieldValidationError

log = logging.getLogger(__name__)


# WTForms alone reads a JSON `null` as a checked box.
FALSE_VALUES = (*BooleanField.false_values, None)


def is_string(form, field):
    # A JSON body can hold any type, which WTForms leaves as is and the next validators
    # would crash on.
    if field.data is not None and not isinstance(field.data, str):
        raise StopValidation(_("Expected a string"))


def no_urls(form, field):
    """`check_no_urls` as a WTForms validator, for the forms flask-security imposes."""
    try:
        check_no_urls(field.data, field=field.name)
    except FieldValidationError as e:
        raise ValidationError(e.raw_message)


class WithCaptcha:
    captcha_code = StringField(_("Captcha code"))
    captcha_uuid = StringField(_("Captcha ID"))

    def validate_captcha(self):
        if check_captchetat(self.captcha_uuid.data, self.captcha_code.data):
            return True

        self.captcha_code.errors = [_("Invalid Captcha")]
        return False


class WithStringNext:
    def validate_next(self, field):
        # flask-security leaves this field without a type check, and crashes on a JSON number.
        is_string(self, field)
        super().validate_next(field)


class ExtendedRegisterForm(WithCaptcha, WithStringNext, RegisterFormV2):
    first_name = StringField(
        _("First name"), [DataRequired(_("First name is required")), is_string, no_urls]
    )
    last_name = StringField(
        _("Last name"), [DataRequired(_("Last name is required")), is_string, no_urls]
    )
    accept_conditions = BooleanField(
        _("J'accepte les conditions générales d'utilisation"),
        [DataRequired(_("You must accept the terms of use to continue."))],
        false_values=FALSE_VALUES,
    )

    def validate(self, **kwargs):
        if current_app.config.get("READ_ONLY_MODE"):
            return False

        if not self.validate_captcha():
            return False

        return super().validate(**kwargs)


# Giving a password to an account that signs in with ProConnect only, through a reset that only
# takes reading the mailbox, would open a second way in without its ProConnect second factor.
PROCONNECT_ONLY = _("This account signs in with ProConnect only.")


class ExtendedLoginForm(WithStringNext, LoginForm):
    remember = BooleanField(
        *LoginForm.remember.args, **LoginForm.remember.kwargs, false_values=FALSE_VALUES
    )

    def validate(self, **kwargs):
        # A password login: a ProConnect login left in this browser, waiting for its udata
        # 2FA or not, says nothing of this one.
        session.pop(PENDING_LOGIN_KEY, None)
        session.pop(LOGIN_KEY, None)
        if not super().validate(**kwargs):
            return False

        if self.user.password_rotation_demanded:
            self.password.errors.append(_("Password must be changed for security reasons"))
            return False

        return True


class ExtendedResetPasswordForm(ResetPasswordForm):
    def validate(self, **kwargs):
        if not super().validate(**kwargs):
            return False

        if self.user.signs_in_with_proconnect_only:
            self.password.errors.append(PROCONNECT_ONLY)
            return False

        if self.user.password_rotation_demanded:
            self.user.password_rotation_demanded = None
            self.user.password_rotation_performed = datetime.now(UTC)
            self.user.save()

        return True


class ExtendedChangePasswordForm(ChangePasswordForm):
    def validate_password(self, field):
        # The only password field flask-security leaves without a type check: it would crash
        # on a JSON number.
        is_string(self, field)

    def validate(self, **kwargs):
        # flask-security lets an account without a password set one with a fresh session.
        if current_user().signs_in_with_proconnect_only:
            self.new_password.errors = [PROCONNECT_ONLY]
            return False

        return super().validate(**kwargs)


class ExtendedForgotPasswordForm(WithCaptcha, ForgotPasswordForm):
    def validate(self, **kwargs):
        if not self.validate_captcha():
            return False

        return super().validate(**kwargs)


class ExtendedTwoFactorSetupForm(TwoFactorSetupForm):
    def validate(self, **kwargs):
        if not super().validate(**kwargs):
            return False
        if self.setup.data == "disable" or not self.user.second_factor_at_proconnect_only:
            return True
        # The ProConnect identity is the account's second factor: whoever sets up the
        # udata one must present it, or a stolen password would take the account over.
        login = session_login(LOGIN_KEY)
        if login is not None and login.presents_trusted_second_factor(self.user):
            return True
        self.setup.errors.append(
            _(
                "Your account is protected by the two-factor authentication of ProConnect: "
                "sign in with ProConnect to set up another one."
            )
        )
        return False


class ExtendedVerifyForm(WithStringNext, VerifyForm):
    def validate(self, **kwargs):
        if not self.user.password:
            # passlib raises on a null hash: answer before flask-security compares to it.
            self.password.errors = [_("This account has no password.")]
            return False

        return super().validate(**kwargs)


class ChangeEmailForm(Form):
    new_email = StringField(_("New email"), [DataRequired(), is_string, Email()])
    new_email_confirm = StringField(
        _("Retype email"),
        [is_string, EqualTo("new_email", message=_("Email does not match")), Email()],
    )
    submit = SubmitField(_("Change email"))

    def validate(self, **kwargs):
        if not super().validate(**kwargs):
            return False

        self.user = current_user()

        if self.user.email.strip() == self.new_email.data.strip():
            self.new_email.errors.append(
                "Your new email must be different than your previous email"
            )
            return False
        return True


def check_captchetat(id: str, code: str) -> bool:
    captchetat_url = current_app.config.get("CAPTCHETAT_BASE_URL")
    if not captchetat_url:
        return True

    # They come from a JSON body: only strings are sent to CaptchEtat.
    if not all(value and isinstance(value, str) for value in (id, code)):
        return False

    headers = {"Authorization": "Bearer " + bearer_token()}
    try:
        resp = http_session().post(
            f"{captchetat_url}/valider-captcha",
            headers=headers,
            json={
                "uuid": id,
                "code": code,
            },
        )
        return resp.text == "true"
    except requests.exceptions.RequestException as err:
        log.error(f"Failed to query CaptchEtat: {err}")
        return True
