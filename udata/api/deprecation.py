"""The deprecated routes, declared with `@api.deprecated_route(…)` on the method of a resource."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time

from flask import current_app
from werkzeug.http import http_date
from werkzeug.routing import Rule

# The listings which duplicate `/datasets/`, `/reuses/`, `/discussions/` or `/topics/` with a
# filter, each with its own rules: https://github.com/datagouv/data.gouv.fr/issues/2171
DUPLICATED_LISTINGS_DEPRECATED_SINCE = date(2026, 12, 30)


@dataclass(frozen=True)
class Deprecation:
    # What to call instead, for the documentation and the mails: it can take several calls.
    replacement: str
    since: date
    # When the route is removed, once decided.
    sunset: date | None = None

    @property
    def headers(self) -> dict[str, str]:
        """`Deprecation` is defined by the RFC 9745 and `Sunset` by the RFC 8594, each with its
        own date format."""
        headers = {"Deprecation": f"@{int(midnight(self.since).timestamp())}"}
        if self.sunset:
            headers["Sunset"] = http_date(midnight(self.sunset))
        return headers


def midnight(day: date) -> datetime:
    return datetime.combine(day, time(), tzinfo=UTC)


def mark_deprecated(func: Callable, deprecation: Deprecation) -> Callable:
    # Carried by the method rather than set on `g` when it runs: the response has to say the
    # route is deprecated even when the request is refused before reaching it.
    func.deprecation = deprecation
    return func


def find_deprecation(rule: Rule, method: str) -> Deprecation | None:
    resource = getattr(current_app.view_functions.get(rule.endpoint), "view_class", None)
    # Flask answers HEAD with the `get` method.
    handler = getattr(resource, "get" if method == "HEAD" else method.lower(), None)
    return getattr(handler, "deprecation", None)


def documented_route(rule: Rule) -> str:
    """The route as the documentation writes it: `<dataset:dataset>` is how we resolve the
    parameter, not its name."""
    return re.sub(r"<[^<>]+:([^<>:]+)>", r"<\1>", rule.rule)


def deprecated_routes() -> dict[tuple[str, str], Deprecation]:
    """All of them, by method and documented route."""
    return {
        (method, documented_route(rule)): deprecation
        for rule in current_app.url_map.iter_rules()
        for method in rule.methods or ()
        if (deprecation := find_deprecation(rule, method))
    }
