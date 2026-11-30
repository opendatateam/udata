from udata.core.activity.models import Activity
from udata.tasks import get_logger, job

from .models import Visualization

log = get_logger(__name__)


@job("purge-visualizations")
def purge_visualizations(self) -> None:
    """Purge permanently the deleted visualizations (their `post_delete` handler removes images)"""
    for visualization in Visualization.objects(deleted_at__ne=None):
        log.info(f"Purging visualization {visualization}")
        Activity.objects(related_to=visualization).delete()
        visualization.delete()
