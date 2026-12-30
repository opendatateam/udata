from mongoengine.fields import ReferenceField

from udata.i18n import lazy_gettext as _
from udata.models import Activity, Organization

__all__ = ("OrgRelatedActivity", "UserCreatedOrganization", "UserUpdatedOrganization")


class OrgRelatedActivity:
    related_to = ReferenceField("Organization")
    template = "activity/organization.html"


class UserCreatedOrganization(OrgRelatedActivity, Activity):
    key = "organization:created"
    icon = "fa fa-plus"
    badge_type = "success"
    label = _("created an organization")


class UserUpdatedOrganization(OrgRelatedActivity, Activity):
    key = "organization:updated"
    icon = "fa fa-pencil"
    badge_type = "error"
    label = _("updated an organization")


@Organization.on_create.connect
def on_user_created_organization(organization, **kwargs):
    UserCreatedOrganization.emit(organization, organization)


@Organization.on_update.connect
def on_user_updated_organization(organization, **kwargs):
    changed = kwargs.get("changed_fields", [])
    # Permission changes have their own restricted entries in the activity feed.
    public = [name for name in changed if "grants" not in name.split(".")]
    if not changed or public:
        UserUpdatedOrganization.emit(organization, organization, public)
