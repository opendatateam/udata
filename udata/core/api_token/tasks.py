import logging
from collections import defaultdict
from datetime import UTC, datetime, timedelta

from flask import current_app

from udata.api.deprecation import deprecated_routes
from udata.core.api_token import mails
from udata.core.api_token.models import ApiTokenCall
from udata.tasks import job

log = logging.getLogger(__name__)

# The mail says so, and that it comes every week.
DEPRECATED_CALLS_PERIOD_DAYS = 7


def today() -> datetime:
    return datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)


@job("purge-api-token-calls")
def purge_api_token_calls(self):
    """Delete the recorded calls past their retention: their responses can repeat personal data"""
    retention_days = current_app.config["API_TOKEN_CALLS_RETENTION_DAYS"]
    deleted = ApiTokenCall.objects(day__lt=today() - timedelta(days=retention_days)).delete()
    log.info(f"Purged {deleted} API token calls older than {retention_days} days")


@job("notify-deprecated-calls")
def notify_deprecated_calls(self):
    """Tell the owners of the API tokens which deprecated routes they still call.

    To schedule once a week: nobody is marked as notified, the mails stop with the calls."""
    routes = deprecated_routes()
    calls_by_user = defaultdict(dict)
    # Whole days only: the calls of today will be in the next mail.
    recorded_calls = ApiTokenCall.objects(
        status__lt=400,
        day__gte=today() - timedelta(days=DEPRECATED_CALLS_PERIOD_DAYS),
        day__lt=today(),
    ).order_by("route", "method")
    for call in recorded_calls:
        deprecation = routes.get((call.method, call.route))
        # The route may not be deprecated anymore, or be removed since the call.
        if deprecation is None or call.token.revoked_at or not call.token.user.active:
            continue
        # By id: each call has its own instance of its token's user, not equal as a key.
        calls = calls_by_user[call.token.user.id].setdefault(
            (call.token.id, call.method, call.route),
            mails.DeprecatedCalls(
                token=call.token,
                method=call.method,
                route=call.route,
                deprecation=deprecation,
            ),
        )
        calls.count += call.count

    for calls in calls_by_user.values():
        calls = list(calls.values())
        mails.deprecated_routes_called(calls).send(calls[0].token.user)
    log.info(f"Notified {len(calls_by_user)} users calling deprecated routes")
