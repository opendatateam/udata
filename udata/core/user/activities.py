from mongoengine.fields import GenericReferenceField, ReferenceField

from udata.auth.grant_api import describe_grants
from udata.core.dataservices.activities import DataserviceRelatedActivity
from udata.core.dataservices.models import Dataservice
from udata.core.dataset.activities import DatasetRelatedActivity
from udata.core.discussions.signals import on_new_discussion, on_new_discussion_comment
from udata.core.followers.signals import on_follow
from udata.core.organization.activities import OrgRelatedActivity
from udata.core.organization.models import MembershipRequest
from udata.core.reuse.activities import ReuseRelatedActivity
from udata.i18n import lazy_gettext as _
from udata.models import Activity, Dataset, Organization, Reuse, User

__all__ = (
    "UserDiscussedDataset",
    "UserDiscussedReuse",
    "UserFollowedDataset",
    "UserFollowedOrganization",
    "UserFollowedReuse",
    "UserFollowedUser",
)


class GrantChanges:
    @classmethod
    def record(cls, user, before, after, org=None):
        old, new = describe_grants(before), describe_grants(after)
        added = [grant for grant in new if grant not in old]
        removed = [grant for grant in old if grant not in new]
        if added or removed:
            cls.emit(user, org, extras={"added": added, "removed": removed})


class UserPermissionsChanged(GrantChanges, Activity):
    key = "user:permissions"
    label = _("changed a user's permissions")
    related_to = ReferenceField(User)


class MemberPermissionsChanged(GrantChanges, Activity):
    key = "organization:member_permissions"
    label = _("changed a member's permissions")
    related_to = ReferenceField(User)


class MemberAssignmentsChanged(GrantChanges, Activity):
    key = "organization:assignments"
    label = _("changed a member's assignments")
    related_to = ReferenceField(User)


@MembershipRequest.after_handle.connect
def record_invited_assignments(request, org, **kwargs):
    if request.kind == "invitation" and request.status == "accepted":
        MemberAssignmentsChanged.record(request.user, [], org.member(request.user).grants, org)


class ServiceKeyCreated(Activity):
    key = "api_token:created"
    label = _("created a service API key")
    related_to = ReferenceField(User)


class ServiceKeyRevoked(Activity):
    key = "api_token:revoked"
    label = _("revoked a service API key")
    related_to = GenericReferenceField(choices=[Organization, User])


class FollowActivity:
    icon = "fa fa-eye"
    badge_type = "warning"


class DiscussActivity:
    icon = "fa fa-comments"
    badge_type = "warning"


class UserFollowedUser(FollowActivity, Activity):
    key = "user:followed"
    label = _("followed a user")
    related_to = ReferenceField(User)
    template = "activity/user.html"


class UserDiscussedDataservice(DiscussActivity, DataserviceRelatedActivity, Activity):
    key = "dataservice:discussed"
    label = _("discussed a dataservice")


class UserDiscussedDataset(DiscussActivity, DatasetRelatedActivity, Activity):
    key = "dataset:discussed"
    label = _("discussed a dataset")


class UserDiscussedReuse(DiscussActivity, ReuseRelatedActivity, Activity):
    key = "reuse:discussed"
    label = _("discussed a reuse")


class UserFollowedDataservice(FollowActivity, DataserviceRelatedActivity, Activity):
    key = "dataservice:followed"
    label = _("followed a dataservice")


class UserFollowedDataset(FollowActivity, DatasetRelatedActivity, Activity):
    key = "dataset:followed"
    label = _("followed a dataset")


class UserFollowedReuse(FollowActivity, ReuseRelatedActivity, Activity):
    key = "reuse:followed"
    label = _("followed a reuse")


class UserFollowedOrganization(FollowActivity, OrgRelatedActivity, Activity):
    key = "organization:followed"
    label = _("followed an organization")


@on_follow.connect
def write_activity_on_follow(follow, **kwargs):
    if isinstance(follow.following, Dataservice):
        UserFollowedDataservice.emit(follow.following)
    elif isinstance(follow.following, Dataset):
        UserFollowedDataset.emit(follow.following)
    elif isinstance(follow.following, Reuse):
        UserFollowedReuse.emit(follow.following)
    elif isinstance(follow.following, Organization):
        UserFollowedOrganization.emit(follow.following)
    elif isinstance(follow.following, User):
        UserFollowedUser.emit(follow.following)


@on_new_discussion.connect
@on_new_discussion_comment.connect
def write_activity_on_discuss(discussion, **kwargs):
    if isinstance(discussion.subject, Dataservice):
        UserDiscussedDataservice.emit(discussion.subject)
    if isinstance(discussion.subject, Dataset):
        UserDiscussedDataset.emit(discussion.subject)
    elif isinstance(discussion.subject, Reuse):
        UserDiscussedReuse.emit(discussion.subject)
