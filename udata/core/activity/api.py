import logging

from mongoengine import Q
from mongoengine.errors import DoesNotExist

from udata.api import API, api
from udata.auth.access import Access, current_rights
from udata.auth.grants import ORGANIZATION_ACTIONS, Action, Scope
from udata.core.owned import Owned
from udata.core.user.activities import (
    MemberPermissionsChanged,
    ServiceKeyCreated,
    ServiceKeyRevoked,
    UserPermissionsChanged,
)
from udata.models import Activity

log = logging.getLogger(__name__)


@api.route("/activity/", endpoint="activity")
class SiteActivityAPI(API):
    @api.doc("activity")
    @api.expect(Activity.__index_parser__)
    @api.marshal_with(Activity.__page_fields__)
    def get(self):
        """Fetch site activity, optionally filtered by user or org."""
        activities = Activity.objects
        if not Access(Scope.PLATFORM, Action.READ_AUDIT).can():
            member_events = [
                MemberPermissionsChanged._class_name,
                ServiceKeyCreated._class_name,
                ServiceKeyRevoked._class_name,
            ]
            visible = Q(_cls__nin=[UserPermissionsChanged._class_name, *member_events])
            memberships = {
                r.organization for r in current_rights() if r.producer and r.organization
            }
            admin_orgs = [
                right.organization
                for right in current_rights()
                if right.organization in memberships and ORGANIZATION_ACTIONS <= right.actions
            ]
            if admin_orgs:
                visible |= Q(_cls__in=member_events, organization__in=admin_orgs)
            activities = activities.filter(visible)
        qs = Activity.apply_sort_filters(activities)
        qs = Activity.apply_pagination(qs)

        # - Filter out DBRefs
        # Always return a result even not complete
        # But log the error (ie. visible in sentry, silent for user)
        # Can happen when someone manually delete an object in DB (ie. without proper purge)
        # - Filter out items not visible to the current user
        safe_items = []
        for item in qs.queryset.items:
            try:
                # A token is serialized along with the user it acts for, and an OAuth2
                # token with its application.
                getattr(item.actor, "user", None)
                getattr(item.actor, "client", None)
                item.organization  # noqa: B018
                item.related_to  # noqa: B018
            except DoesNotExist as e:
                log.exception(e)
                continue

            if isinstance(item.related_to, Owned) and not Access(item.related_to).can():
                continue
            safe_items.append(item)
        qs.queryset.items = safe_items

        return qs
