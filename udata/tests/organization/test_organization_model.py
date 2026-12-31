from datetime import UTC, datetime

import pytest
from flask import current_app
from mongoengine.errors import ValidationError
from werkzeug.exceptions import Conflict

import udata.core.organization.constants as org_constants
from udata.core import metrics
from udata.core.dataservices.factories import DataserviceFactory
from udata.core.dataservices.models import Dataservice
from udata.core.dataset.factories import DatasetFactory, HiddenDatasetFactory
from udata.core.followers.signals import on_follow, on_unfollow
from udata.core.organization.factories import OrganizationFactory
from udata.core.organization.models import MembershipRequest, Organization, OrganizationBadge
from udata.core.reuse.factories import ReuseFactory, VisibleReuseFactory
from udata.core.user.factories import UserFactory
from udata.models import Dataset, Follow, Member, Reuse
from udata.tests.api import DBTestCase
from udata.tests.helpers import assert_emit


class OrganizationModelTest(DBTestCase):
    # Load metrics
    import udata.core.organization.metrics  # noqa
    import udata.core.followers.metrics  # noqa

    def test_concurrent_membership_acceptances_keep_both_members(self):
        admin, alice, bob = UserFactory.create_batch(3)
        org = OrganizationFactory(
            admins=[admin],
            requests=[MembershipRequest(user=user, comment="Join") for user in (alice, bob)],
        )
        stale = Organization.objects.get(id=org.id)
        org.accept_membership_request(org.requests[0], handled_by=admin)
        stale.accept_membership_request(stale.requests[1], handled_by=admin)

        org.reload()
        assert org.is_member(alice) and org.is_member(bob)
        assert len(org.accepted_requests) == 2
        assert org.metrics["members"] == 3

    def test_member_count_is_right_when_acceptances_interleave(self):
        admin, alice, bob = UserFactory.create_batch(3)
        org = OrganizationFactory(
            admins=[admin],
            requests=[MembershipRequest(user=user, comment="Join") for user in (alice, bob)],
        )
        stale = Organization.objects.get(id=org.id)
        org.accept_membership_request(org.requests[0], handled_by=admin)
        org.accept_membership_request(org.requests[1], handled_by=admin)

        # `stale` counts last, from a copy loaded before both acceptances.
        stale.count_members()

        assert stale.metrics["members"] == 3
        assert org.reload().metrics["members"] == 3

    def test_stale_acceptance_does_not_restore_a_canceled_invitation(self):
        admin, applicant = UserFactory.create_batch(2)
        invitation = MembershipRequest(user=applicant, kind="invitation", created_by=admin)
        org = OrganizationFactory(admins=[admin], requests=[invitation])
        org.update(set__requests__0__status="canceled")
        with pytest.raises(Conflict):
            org.accept_membership_request(invitation, handled_by=applicant)
        assert not org.reload().is_member(applicant)

    def test_accepting_a_request_leaves_the_other_ones_pending(self):
        admin, alice, bob = UserFactory.create_batch(3)
        org = OrganizationFactory(
            admins=[admin],
            requests=[MembershipRequest(user=user, comment="Join") for user in (alice, bob)],
        )
        org.accept_membership_request(org.requests[1], handled_by=admin)
        assert [r.status for r in org.reload().requests] == ["pending", "accepted"]

    def test_only_a_pending_request_can_be_accepted(self):
        admin, applicant = UserFactory.create_batch(2)
        request = MembershipRequest(user=applicant, comment="Join", status="refused")
        org = OrganizationFactory(admins=[admin], requests=[request])
        with pytest.raises(Conflict, match="no longer pending"):
            org.accept_membership_request(request, handled_by=admin)
        assert not org.reload().is_member(applicant)

    def test_account_deletion_preserves_concurrent_role_change(self):
        departing, remaining = UserFactory.create_batch(2)
        org = OrganizationFactory(editors=[departing, remaining])
        # Loads and caches the organization, so that the deletion works on an outdated copy.
        assert list(departing.organizations) == [org]
        org.member(remaining).role = "admin"
        org.save()
        with assert_emit(Organization.on_update):
            departing.mark_as_deleted(notify=False)

        assert org.reload().is_admin(remaining)
        assert not org.is_member(departing)

    def test_organization_metrics(self):
        # We need to init metrics module
        metrics.init_app(current_app)
        # Members count update are in API calls, thus being tested in API dedicated tests

        member = Member(user=UserFactory(), role="admin")
        org = OrganizationFactory(members=[member])

        with assert_emit(Reuse.on_create):
            reuse = VisibleReuseFactory(organization=org)
            ReuseFactory(organization=org)
        with assert_emit(Dataservice.on_create):
            dataservice = DataserviceFactory(organization=org)
        with assert_emit(Dataset.on_create):
            dataset = DatasetFactory(organization=org)
            HiddenDatasetFactory(organization=org)
        with assert_emit(on_follow):
            follow = Follow.objects.create(
                following=org, follower=UserFactory(), since=datetime.now(UTC)
            )

        assert org.get_metrics()["datasets"] == 1
        assert org.get_metrics()["reuses"] == 1
        assert org.get_metrics()["dataservices"] == 1
        assert org.get_metrics()["followers"] == 1

        with assert_emit(Reuse.on_delete):
            reuse.deleted = datetime.now(UTC)
            reuse.save()
        with assert_emit(Dataservice.on_delete):
            dataservice.deleted_at = datetime.now(UTC)
            dataservice.save()
        with assert_emit(Dataset.on_delete):
            dataset.deleted = datetime.now(UTC)
            dataset.save()
        with assert_emit(on_unfollow):
            follow.until = datetime.now(UTC)
            follow.save()

        assert org.get_metrics()["datasets"] == 0
        assert org.get_metrics()["reuses"] == 0
        assert org.get_metrics()["dataservices"] == 0
        assert org.get_metrics()["followers"] == 0

    def test_organization_queryset_with_badge(self):
        org_public_service = OrganizationFactory()
        org_public_service.add_badge(org_constants.PUBLIC_SERVICE)
        org_certified_association = OrganizationFactory()
        org_certified_association.add_badge(org_constants.CERTIFIED)
        org_certified_association.add_badge(org_constants.ASSOCIATION)

        public_services = list(Organization.objects.with_badge(org_constants.PUBLIC_SERVICE))
        assert len(public_services) == 1
        assert org_public_service in public_services

        certified = list(Organization.objects.with_badge(org_constants.CERTIFIED))
        assert len(certified) == 1
        assert org_certified_association in certified

        associations = list(Organization.objects.with_badge(org_constants.ASSOCIATION))
        assert len(associations) == 1
        assert org_certified_association in associations

    def test_organization__url(self):
        with pytest.raises(ValidationError):
            OrganizationFactory(url="not-an-url")

    def test_banner_defaults(self):
        org = OrganizationFactory()
        assert org.banner_color is None
        assert not org.banner_image
        assert org.banner_image_position == 50

    def test_banner_color_accepts_six_digit_hex(self):
        org = OrganizationFactory(banner_color="#000091")
        org.save()
        org.reload()
        assert org.banner_color == "#000091"

    def test_banner_color_rejects_other_formats(self):
        org = OrganizationFactory(banner_color="#000091")
        for invalid in ("white", "#fff", "#00009100", "000091"):
            org.banner_color = invalid
            with pytest.raises(ValidationError):
                org.save()

    def test_banner_image_position_bounds(self):
        org = OrganizationFactory(banner_image_position=0)
        org.save()
        org.reload()
        assert org.banner_image_position == 0

        org.banner_image_position = 101
        with pytest.raises(ValidationError):
            org.save()


class OrganizationBadgeTest(DBTestCase):
    def test_validation(self):
        """It should only validate the badges of the organizations"""
        badge = OrganizationBadge(kind="public-service")
        badge.validate()

        with self.assertRaises(ValidationError):
            badge = OrganizationBadge(kind="doesnotexist")
            badge.validate()
