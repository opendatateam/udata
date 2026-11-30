from mongoengine.fields import ReferenceField

from udata.core.visualizations.models import Visualization
from udata.i18n import lazy_gettext as _
from udata.models import Activity

__all__ = ("UserCreatedVisualization", "UserUpdatedVisualization", "VisualizationRelatedActivity")


class VisualizationRelatedActivity:
    related_to = ReferenceField("Visualization")


class UserCreatedVisualization(VisualizationRelatedActivity, Activity):
    key = "visualization:created"
    icon = "fa fa-plus"
    badge_type = "success"
    label = _("created a visualization")


class UserUpdatedVisualization(VisualizationRelatedActivity, Activity):
    key = "visualization:updated"
    icon = "fa fa-pencil"
    label = _("updated a visualization")


@Visualization.on_create.connect
def on_user_created_visualization(visualization, **kwargs):
    UserCreatedVisualization.emit(visualization, visualization.organization)


@Visualization.on_update.connect
def on_user_updated_visualization(visualization, **kwargs):
    UserUpdatedVisualization.emit(
        visualization, visualization.organization, kwargs.get("changed_fields", [])
    )
