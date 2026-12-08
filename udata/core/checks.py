from email_validator import EmailNotValidError, validate_email
from flask import current_app
from urlextract import URLExtract

from udata.i18n import lazy_gettext as _
from udata.mongo.errors import FieldValidationError

_url_extractor = URLExtract()


def check_no_urls(value, field, **_kwargs):
    if value and _url_extractor.find_urls(value):
        raise FieldValidationError(_("URLs not allowed in this field"), field=field)


def max_length(limit: int):
    """Limit the length of a value written through the API.

    A check rather than the model's `max_length`, so that documents written by other
    paths (harvesting, imports) with longer values can still be saved.
    """

    def check(value, field, **_kwargs):
        # Checks run before the model validates the type: a value that is not a string is
        # left to that validation, which rejects it.
        if isinstance(value, str) and len(value) > limit:
            raise FieldValidationError(
                _("Field cannot be longer than {limit} characters").format(limit=limit),
                field=field,
            )

    return check


def only_creation(_value, is_update, field, **_kwargs):
    from udata.auth import admin_permission, current_user

    # Super-admins can modify only creation fields
    if current_user.is_authenticated and admin_permission:
        return

    if is_update:
        raise FieldValidationError(
            _("Cannot modify %(field)s after creation", field=field), field=field
        )


def check_is_email(value, field, **_kwargs):
    if value:
        try:
            kwargs = current_app.config.get("SECURITY_EMAIL_VALIDATOR_ARGS", {}) or {}
            validate_email(value, **kwargs)
        except EmailNotValidError:
            raise FieldValidationError(_("Invalid email address"), field=field)
