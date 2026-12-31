import factory
from bson import ObjectId

from udata.auth.grants import Grant, Role
from udata.core.user.factories import UserFactory
from udata.factories import ModelFactory
from udata.features.notifications.constants import NotificationType
from udata.features.notifications.models import Notification

from .models import Member, Organization, Team
from .notifications import MembershipRequestNotificationDetails


class OrganizationFactory(ModelFactory):
    class Meta:
        model = Organization

    id = factory.LazyFunction(ObjectId)
    name = factory.Faker("sentence")
    description = factory.Faker("text")
    members = factory.LazyAttribute(
        lambda o: (
            [
                Member(user=user, grants=[Grant.organization_role(o.id, role)])
                for role, users in (
                    (Role.ADMIN, o.admins),
                    (Role.EDITOR, o.editors),
                    (Role.CONTRIBUTOR, o.contributors),
                )
                for user in users
            ]
            + [Member(user=user) for user in o.readers]
        )
    )

    class Params:
        admins = []
        editors = []
        contributors = []
        readers = []


class TeamFactory(ModelFactory):
    class Meta:
        model = Team

    name = factory.Faker("sentence")


class MembershipRequestNotificationFactory(ModelFactory):
    class Meta:
        model = Notification
        exclude = ("request_organization", "request_user")

    user = factory.SubFactory(UserFactory)
    type = NotificationType.ORGANIZATION_MEMBERSHIP_REQUESTED
    details = factory.LazyAttribute(
        lambda o: MembershipRequestNotificationDetails(
            request_organization=o.request_organization, request_user=o.request_user
        )
    )
    request_organization = factory.SubFactory(OrganizationFactory)
    request_user = factory.SubFactory(UserFactory)

    class Params:
        invitation = factory.Trait(type=NotificationType.ORGANIZATION_MEMBERSHIP_INVITED)
