from dataclasses import dataclass

from flask import current_app
from flask_babel import LazyString

from udata.api.deprecation import Deprecation
from udata.core.api_token.models import ApiToken
from udata.i18n import lazy_gettext as _
from udata.mail import MailCTA, MailMessage
from udata.uris import cdata_url


@dataclass
class DeprecatedCalls:
    """The calls of a token to a deprecated route over the period of the mail."""

    token: ApiToken
    method: str
    route: str
    deprecation: Deprecation
    count: int = 0

    @property
    def paragraph(self) -> LazyString:
        params = {
            "key": self.token.name or self.token.token_prefix,
            "route": f"{self.method} {self.route}",
            "count": self.count,
            # The backquotes are for the API documentation, which is in Markdown.
            "replacement": self.deprecation.replacement.replace("`", ""),
        }
        if self.deprecation.sunset is None:
            return _(
                "The key %(key)s called %(route)s (calls: %(count)d). "
                "To replace it, use %(replacement)s.",
                **params,
            )
        return _(
            "The key %(key)s called %(route)s (calls: %(count)d), which will be removed on "
            "%(sunset)s. To replace it, use %(replacement)s.",
            sunset=self.deprecation.sunset.isoformat(),
            **params,
        )


def deprecated_routes_called(calls: list[DeprecatedCalls]) -> MailMessage:
    return MailMessage(
        subject=_("Your API keys call routes which will be removed"),
        paragraphs=[
            _(
                "In the last 7 days, your API keys called routes of the %(site)s API which are "
                "deprecated. Your scripts still work, but they will stop once these routes are "
                "removed.",
                site=current_app.config["SITE_TITLE"],
            ),
            *[call.paragraph for call in calls],
            _("You will receive this mail every week as long as these routes are called."),
            MailCTA(_("Manage your API keys"), cdata_url("/admin/me/profile")),
        ],
    )
