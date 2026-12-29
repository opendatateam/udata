from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from flask import current_app
from mongoengine.errors import ValidationError

import udata.core.organization.constants as org_constants
from udata.core import metrics
from udata.core.dataservices.factories import DataserviceFactory
from udata.core.dataservices.models import Dataservice
from udata.core.dataset.factories import DatasetFactory, HiddenDatasetFactory
from udata.core.followers.signals import on_follow, on_unfollow
from udata.core.organization.factories import OrganizationFactory
from udata.core.organization.models import Organization, OrganizationBadge
from udata.core.reuse.factories import ReuseFactory, VisibleReuseFactory
from udata.core.user.factories import UserFactory
from udata.models import Dataset, Follow, Member, Reuse
from udata.tests.api import DBTestCase
from udata.tests.helpers import assert_emit


class OrganizationModelTest(DBTestCase):
    # Load metrics
    import udata.core.organization.metrics  # noqa
    import udata.core.followers.metrics  # noqa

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


# Model badges can be extended in plugins, for example in our previous plugin udata-front
# for french only badges.
@patch.dict(Organization.__badges__, {"new": "new"})
class OrganizationBadgeTest(DBTestCase):
    def test_validation(self):
        """It should validate default badges as well as extended ones"""
        badge = OrganizationBadge(kind="public-service")
        badge.validate()

        badge = OrganizationBadge(kind="new")
        badge.validate()

        with self.assertRaises(ValidationError):
            badge = OrganizationBadge(kind="doesnotexist")
            badge.validate()
