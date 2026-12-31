import logging
from datetime import UTC, datetime, timedelta

from flask import current_app

from udata.core.api_token.models import ApiTokenCall
from udata.tasks import job

log = logging.getLogger(__name__)


@job("purge-api-token-calls")
def purge_api_token_calls(self):
    """Delete the recorded calls past their retention: their responses can repeat personal data"""
    retention_days = current_app.config["API_TOKEN_CALLS_RETENTION_DAYS"]
    today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    deleted = ApiTokenCall.objects(day__lt=today - timedelta(days=retention_days)).delete()
    log.info(f"Purged {deleted} API token calls older than {retention_days} days")
