import gzip
import json
from datetime import UTC, datetime, timedelta
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

import feedparser
import pytest
import requests
import requests_mock
from flask import url_for
from mongoengine.fields import BooleanField
from werkzeug.test import TestResponse

import udata.core.organization.constants as org_constants
from udata import uris
from udata.api import fields
from udata.app import cache
from udata.core import storages
from udata.core.access_type.constants import (
    AccessAudienceCondition,
    AccessAudienceType,
    AccessType,
    InspireLimitationCategory,
)
from udata.core.badges.factories import badge_factory
from udata.core.dataset import api as api_module
from udata.core.dataset.activities import UserAddedResourceToDataset, UserUpdatedResource
from udata.core.dataset.constants import (
    DEFAULT_LICENSE,
    DESCRIPTION_SIZE_LIMIT,
    FULL_OBJECTS_HEADER,
    RESOURCE_TYPES,
    TITLE_SIZE_LIMIT,
    UpdateFrequency,
)
from udata.core.dataset.factories import (
    CommunityResourceFactory,
    DatasetFactory,
    HiddenDatasetFactory,
    LicenseFactory,
    ResourceFactory,
    ResourceSchemaMockData,
)
from udata.core.dataset.models import (
    Checksum,
    HarvestDatasetMetadata,
    HarvestResourceMetadata,
    Resource,
    ResourceMixin,
    Schema,
)
from udata.core.organization.factories import OrganizationFactory
from udata.core.organization.models import OrganizationBadge
from udata.core.spatial.factories import (
    SAMPLE_GEOM,
    GeoLevelFactory,
    GeoZoneFactory,
    SpatialCoverageFactory,
)
from udata.core.spatial.models import SpatialCoverage
from udata.core.storages.api import META, chunk_filename
from udata.core.topic.factories import TopicElementDatasetFactory, TopicFactory
from udata.core.user.factories import AdminFactory, UserFactory
from udata.geopf.models import (
    GeopfDatasetMetadata,
    GeopfDatasetPushMetadata,
    GeopfResourceMetadata,
    GeopfResourceOfferingMetadata,
    GeopfResourcePushMetadata,
)
from udata.i18n import gettext as _
from udata.models import CommunityResource, Dataset, Follow, Member
from udata.mongo.datetime_fields import DateRange
from udata.tags import TAG_MAX_LENGTH, TAG_MIN_LENGTH
from udata.tests.helpers import assert200, assert404, create_geozones_fixtures
from udata.utils import faker, unique_string

from . import APITestCase, PytestOnlyAPITestCase


def dataset_in_response(response: TestResponse, dataset: Dataset) -> bool:
    only_dataset = [r for r in response.json["data"] if r["id"] == str(dataset.id)]
    return len(only_dataset) > 0


class DatasetAPITest(APITestCase):
    def test_dataset_api_list(self):
        """It should fetch a dataset list from the API"""
        datasets = [DatasetFactory() for i in range(2)]

        response = self.get(url_for("api.datasets"))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), len(datasets))
        self.assertTrue("quality" in response.json["data"][0])

    def test_dataset_api_full_text_search(self):
        """Should proceed to full text search on datasets"""
        [DatasetFactory() for i in range(2)]
        DatasetFactory(title="some spécial integer")
        DatasetFactory(title="some spécial float")
        dataset = DatasetFactory(title="some spécial chars")

        # with accent
        response = self.get(url_for("api.datasets", q="some spécial chars"))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), 1)
        self.assertEqual(response.json["data"][0]["id"], str(dataset.id))

        # with accent
        response = self.get(url_for("api.datasets", q="spécial"))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), 3)

        # without accent
        response = self.get(url_for("api.datasets", q="special"))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), 3)

    def test_dataset_api_sorting(self):
        """Should sort datasets results from the API"""
        self.login()
        [DatasetFactory() for i in range(2)]

        to_follow = DatasetFactory(title="dataset to follow")

        response = self.post(url_for("api.dataset_followers", id=to_follow.id))
        self.assert201(response)

        to_follow.count_followers()
        self.assertEqual(to_follow.get_metrics()["followers"], 1)

        # without accent
        response = self.get(url_for("api.datasets", sort="-followers"))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), 3)
        self.assertEqual(response.json["data"][0]["id"], str(to_follow.id))

    def test_dataset_api_sorting_created(self):
        self.login()
        first = DatasetFactory(title="first created dataset")
        second = DatasetFactory(title="second created dataset")
        response = self.get(url_for("api.datasets", sort="created"))
        self.assert200(response)
        self.assertEqual(response.json["data"][0]["id"], str(first.id))

        response = self.get(url_for("api.datasets", sort="-created"))
        self.assert200(response)
        self.assertEqual(response.json["data"][0]["id"], str(second.id))

    def test_dataset_api_default_sorting(self):
        # Default sort should be -created
        self.login()
        [DatasetFactory(title="some created dataset") for i in range(10)]
        last = DatasetFactory(title="last created dataset")
        response = self.get(url_for("api.datasets"))
        self.assert200(response)
        self.assertEqual(response.json["data"][0]["id"], str(last.id))

    def test_dataset_api_sorting_last_update(self):
        # Sort on last_update that takes resources update into account
        self.login()
        [
            DatasetFactory(
                title="some created dataset",
                resources=[ResourceFactory(last_modified_internal=f"2025-01-0{i}")],
            )
            for i in range(1, 10)
        ]
        oldest_updated_dataset_ = DatasetFactory(
            title="last created dataset",
            resources=[ResourceFactory(last_modified_internal="2014-01-01")],
        )
        most_recent_updated_dataset = DatasetFactory(
            title="last created dataset",
            resources=[ResourceFactory(last_modified_internal="2025-07-01")],
        )
        response = self.get(url_for("api.datasets", sort="-last_update"))
        self.assert200(response)
        self.assertEqual(response.json["data"][0]["id"], str(most_recent_updated_dataset.id))

        response = self.get(url_for("api.datasets", sort="last_update"))
        self.assert200(response)
        self.assertEqual(response.json["data"][0]["id"], str(oldest_updated_dataset_.id))

    def test_dataset_api_list_with_filters(self):
        """Should filters datasets results based on query filters"""
        owner = UserFactory()
        org = OrganizationFactory()
        org_public_service = OrganizationFactory()
        org_public_service.add_badge(org_constants.PUBLIC_SERVICE)

        [DatasetFactory() for i in range(2)]

        tag_dataset_1 = DatasetFactory(tags=["my-tag-shared", "my-tag-1"])
        tag_dataset_2 = DatasetFactory(tags=["my-tag-shared", "my-tag-2"])
        license_dataset = DatasetFactory(license=LicenseFactory(id="cc-by"))
        format_dataset = DatasetFactory(resources=[ResourceFactory(format="my-format")])
        featured_dataset = DatasetFactory(featured=True)
        topic_dataset = DatasetFactory()
        topic = TopicFactory()
        TopicElementDatasetFactory(element=topic_dataset, topic=topic)

        paca, _, _ = create_geozones_fixtures()
        geozone_dataset = DatasetFactory(spatial=SpatialCoverageFactory(zones=[paca.id]))
        granularity_dataset = DatasetFactory(spatial=SpatialCoverageFactory(granularity="country"))

        temporal_coverage = DateRange(start="2022-05-03", end="2022-05-04")
        temporal_coverage_dataset = DatasetFactory(temporal_coverage=temporal_coverage)
        _ = DatasetFactory(access_type=AccessType.OPEN)
        restricted_dataset = DatasetFactory(access_type=AccessType.RESTRICTED)

        owner_dataset = DatasetFactory(owner=owner)
        org_dataset = DatasetFactory(organization=org)
        org_dataset_public_service = DatasetFactory(organization=org_public_service)

        schema_dataset = DatasetFactory(
            resources=[
                ResourceFactory(
                    schema={"name": "my-schema", "url": "https://example.org", "version": "1.0.0"}
                )
            ]
        )
        schema_version2_dataset = DatasetFactory(
            resources=[
                ResourceFactory(
                    schema={
                        "name": "other-schema",
                        "url": "https://example.org",
                        "version": "2.0.0",
                    }
                )
            ]
        )

        total_datasets = Dataset.objects().count()

        # no filter
        response = self.get(url_for("api.datasets"))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), total_datasets)

        # filter on tag
        response = self.get(url_for("api.datasets", tag="my-tag-shared"))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), 2)
        self.assertEqual(
            {str(tag_dataset_1.id), str(tag_dataset_2.id)},
            {d["id"] for d in response.json["data"]},
        )

        # filter on multiple tags
        response = self.get(url_for("api.datasets", tag=["my-tag-shared", "my-tag-1"]))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), 1)
        self.assertEqual(response.json["data"][0]["id"], str(tag_dataset_1.id))

        # filter on format
        response = self.get(url_for("api.datasets", format="my-format"))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), 1)
        self.assertEqual(response.json["data"][0]["id"], str(format_dataset.id))

        # filter on featured
        response = self.get(url_for("api.datasets", featured=True))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), 1)
        self.assertEqual(response.json["data"][0]["id"], str(featured_dataset.id))

        response = self.get(url_for("api.datasets", featured=False))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), total_datasets - 1)
        self.assertNotIn(str(featured_dataset.id), (data["id"] for data in response.json["data"]))

        # filter on license
        response = self.get(url_for("api.datasets", license="cc-by"))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), 1)
        self.assertEqual(response.json["data"][0]["id"], str(license_dataset.id))

        # filter on geozone
        response = self.get(url_for("api.datasets", geozone=paca.id))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), 1)
        self.assertEqual(response.json["data"][0]["id"], str(geozone_dataset.id))

        # filter on granularity
        response = self.get(url_for("api.datasets", granularity="country"))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), 1)
        self.assertEqual(response.json["data"][0]["id"], str(granularity_dataset.id))

        # filter on temporal_coverage
        response = self.get(url_for("api.datasets", temporal_coverage="2022-05-03-2022-05-04"))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), 1)
        self.assertEqual(response.json["data"][0]["id"], str(temporal_coverage_dataset.id))

        # filter on access_type
        response = self.get(url_for("api.datasets", access_type=AccessType.RESTRICTED))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), 1)
        self.assertEqual(response.json["data"][0]["id"], str(restricted_dataset.id))

        # filter on owner
        response = self.get(url_for("api.datasets", owner=owner.id))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), 1)
        self.assertEqual(response.json["data"][0]["id"], str(owner_dataset.id))

        response = self.get(url_for("api.datasets", owner="owner-id"))
        self.assert400(response)

        # filter on organization
        response = self.get(url_for("api.datasets", organization=org.id))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), 1)
        self.assertEqual(response.json["data"][0]["id"], str(org_dataset.id))

        response = self.get(url_for("api.datasets", organization="org-id"))
        self.assert400(response)

        # filter on organization badge
        response = self.get(
            url_for("api.datasets", organization_badge=org_constants.PUBLIC_SERVICE)
        )
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), 1)
        self.assertEqual(response.json["data"][0]["id"], str(org_dataset_public_service.id))

        response = self.get(url_for("api.datasets", organization_badge="bad-badge"))
        self.assert400(response)

        # filter on schema
        response = self.get(url_for("api.datasets", schema="my-schema"))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), 1)
        self.assertEqual(response.json["data"][0]["id"], str(schema_dataset.id))

        # filter on schema version
        response = self.get(url_for("api.datasets", schema_version="2.0.0"))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), 1)
        self.assertEqual(response.json["data"][0]["id"], str(schema_version2_dataset.id))

        # filter on access rights open (default)
        response = self.get(url_for("api.datasets", access_type=AccessType.OPEN))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), total_datasets - 1)

        # filter on access rights restricted
        response = self.get(url_for("api.datasets", access_type=AccessType.RESTRICTED))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), 1)
        self.assertEqual(response.json["data"][0]["id"], str(restricted_dataset.id))

        # filter on topic
        response = self.get(url_for("api.datasets", topic=topic.id))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), 1)
        self.assertEqual(response.json["data"][0]["id"], str(topic_dataset.id))

        # filter on non existing topic
        response = self.get(url_for("api.datasets", topic=topic_dataset.id))
        self.assert200(response)
        self.assertTrue(len(response.json["data"]) > 0)

        # filter on non id for topic
        response = self.get(url_for("api.datasets", topic="xxx"))
        self.assert400(response)

    def test_dataset_api_list_filters_temporal_coverage_to_the_day(self):
        DatasetFactory(temporal_coverage=DateRange(start="2022-05-13", end="2022-05-20"))

        response = self.get(url_for("api.datasets", temporal_coverage="2022-05-13-2022-05-31"))
        assert response.json["total"] == 1

        response = self.get(url_for("api.datasets", temporal_coverage="2022-05-14-2022-05-31"))
        assert response.json["total"] == 0

        response = self.get(url_for("api.datasets", temporal_coverage="2022-05-01-2022-05-13"))
        assert response.json["total"] == 1

        response = self.get(url_for("api.datasets", temporal_coverage="2022-05-01-2022-05-12"))
        assert response.json["total"] == 0

    def test_dataset_api_list_with_restricted_filters(self):
        owner = UserFactory()
        org = OrganizationFactory(members=[Member(user=owner)])

        public_datasets = [DatasetFactory() for i in range(2)]
        private_datasets = [DatasetFactory(organization=org, private=True) for i in range(3)]
        archived_datasets = [
            DatasetFactory(organization=org, archived=datetime.now(UTC)) for i in range(4)
        ]
        deleted_datasets = [
            DatasetFactory(organization=org, deleted=datetime.now(UTC)) for i in range(5)
        ]
        total_datasets = (
            len(public_datasets)
            + len(private_datasets)
            + len(archived_datasets)
            + len(deleted_datasets)
        )

        # only 3 visible datasets for anonymous user
        response = self.get(url_for("api.datasets"))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), len(public_datasets))

        # anonmyous user can't filter on restricted params
        response = self.get(url_for("api.datasets", private=True))
        self.assert401(response)

        response = self.get(url_for("api.datasets", archived=True))
        self.assert401(response)

        response = self.get(url_for("api.datasets", deleted=True))
        self.assert401(response)

        # owner sees all their datasets
        self.login(owner)
        response = self.get(url_for("api.datasets"))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), total_datasets)

        # filter on private only datasets
        response = self.get(url_for("api.datasets", private=True))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), len(private_datasets))
        self.assertIn(str(private_datasets[0].id), (data["id"] for data in response.json["data"]))

        # filter out private datasets
        response = self.get(url_for("api.datasets", private=False))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), total_datasets - len(private_datasets))
        self.assertNotIn(
            str(private_datasets[0].id), (data["id"] for data in response.json["data"])
        )

        # filter on archived only datasets
        response = self.get(url_for("api.datasets", archived=True))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), len(archived_datasets))
        self.assertIn(str(archived_datasets[0].id), (data["id"] for data in response.json["data"]))

        # filter out archived datasets
        response = self.get(url_for("api.datasets", archived=False))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), total_datasets - len(archived_datasets))
        self.assertNotIn(
            str(archived_datasets[0].id), (data["id"] for data in response.json["data"])
        )

        # filter on deleted only datasets
        response = self.get(url_for("api.datasets", deleted=True))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), len(deleted_datasets))
        self.assertIn(str(deleted_datasets[0].id), (data["id"] for data in response.json["data"]))

        # filter out deleted datasets
        response = self.get(url_for("api.datasets", deleted=False))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), total_datasets - len(deleted_datasets))
        self.assertNotIn(
            str(deleted_datasets[0].id), (data["id"] for data in response.json["data"])
        )

    def test_dataset_api_list_owned(self) -> None:
        """Should filter out private datasets if not owner"""
        owner = UserFactory()
        org = OrganizationFactory()
        public_dataset = DatasetFactory()
        private_user_dataset = DatasetFactory(private=True, owner=owner)
        private_org_dataset = DatasetFactory(private=True, organization=org)

        # Only public datasets for non-authenticated user.
        response = self.get(url_for("api.datasets"))
        assert200(response)
        assert len(response.json["data"]) == 1
        assert dataset_in_response(response, public_dataset)

        # Only public dataset for a non-owner authenticated user.
        self.login(UserFactory())
        response = self.get(url_for("api.datasets"))
        assert200(response)
        assert len(response.json["data"]) == 1
        assert dataset_in_response(response, public_dataset)

        # Authenticated user is the owner
        self.login(owner)

        # Public and 1 private dataset for the owner
        response = self.get(url_for("api.datasets"))
        assert200(response)
        assert len(response.json["data"]) == 2  # Return everything
        assert dataset_in_response(response, public_dataset)
        assert dataset_in_response(response, private_user_dataset)

        # Authenticated user is now also member of the organization
        member = Member(user=owner, role="editor")
        org.members = [member]
        org.save()
        del owner.organizations  # clear user.organizations cached property
        owner.reload()

        # Public and 2 private dataset for the owner + organization member
        response = self.get(url_for("api.datasets"))
        assert200(response)
        assert len(response.json["data"]) == 3  # Return everything
        assert dataset_in_response(response, public_dataset)
        assert dataset_in_response(response, private_user_dataset)
        assert dataset_in_response(response, private_org_dataset)

    def test_dataset_api_get(self):
        """It should fetch a dataset from the API"""
        resources = [ResourceFactory() for _ in range(2)]
        dataset = DatasetFactory(resources=resources)
        response = self.get(url_for("api.dataset", dataset=dataset))
        self.assert200(response)
        data = json.loads(response.data)
        self.assertEqual(len(data["resources"]), len(resources))
        self.assertTrue("quality" in data)
        self.assertTrue("internal" in data)
        # Reloads dataset from mongoDB to get mongoDB's date's milliseconds reset.
        dataset.reload()
        self.assertEqual(
            data["internal"]["created_at_internal"],
            fields.ISODateTime().format(dataset.created_at_internal),
        )
        self.assertEqual(
            data["internal"]["last_modified_internal"],
            fields.ISODateTime().format(dataset.last_modified_internal),
        )

        self.assertTrue("internal" in data["resources"][0])
        self.assertEqual(
            data["resources"][0]["internal"]["created_at_internal"],
            fields.ISODateTime().format(dataset.resources[0].created_at_internal),
        )
        self.assertEqual(
            data["resources"][0]["internal"]["last_modified_internal"],
            fields.ISODateTime().format(dataset.resources[0].last_modified_internal),
        )

    def test_dataset_api_get_deleted(self):
        """It should not fetch a deleted dataset from the API and raise 410"""
        dataset = DatasetFactory(deleted=datetime.now(UTC))

        response = self.get(url_for("api.dataset", dataset=dataset))
        self.assert410(response)

    def test_dataset_api_get_deleted_but_authorized(self):
        """It should fetch a deleted dataset from the API if user is authorized"""
        self.login()
        dataset = DatasetFactory(owner=self.user, deleted=datetime.now(UTC))

        response = self.get(url_for("api.dataset", dataset=dataset))
        self.assert200(response)

    def test_dataset_api_get_private(self):
        """It should not fetch a private dataset from the API and raise 404"""
        dataset = DatasetFactory(private=True)

        response = self.get(url_for("api.dataset", dataset=dataset))
        self.assert404(response)

    def test_dataset_api_get_private_but_authorized(self):
        """It should fetch a private dataset from the API if user is authorized"""
        self.login()
        dataset = DatasetFactory(owner=self.user, private=True)

        response = self.get(url_for("api.dataset", dataset=dataset))
        self.assert200(response)

    def test_dataset_api_get_with_full_objects(self):
        """It should render frequency and license as objects with the full objects header"""
        license = LicenseFactory(id="lov2", title="Licence Ouverte Version 2.0")

        dataset = DatasetFactory(frequency=UpdateFrequency.MONTHLY, license=license)

        response = self.get(url_for("apiv2.dataset", dataset=dataset))
        self.assert200(response)
        assert response.json["frequency"] == UpdateFrequency.MONTHLY.id
        assert response.json["license"] == "lov2"

        response = self.get(
            url_for("apiv2.dataset", dataset=dataset),
            headers={
                FULL_OBJECTS_HEADER: "True",
            },
        )
        self.assert200(response)
        assert response.json["frequency"]["id"] == UpdateFrequency.MONTHLY.id
        assert response.json["frequency"]["label"] == UpdateFrequency.MONTHLY.label
        assert response.json["license"]["id"] == "lov2"
        assert response.json["license"]["title"] == license.title

        dataset_without_anything = DatasetFactory(frequency=None, license=None)

        response = self.get(
            url_for("apiv2.dataset", dataset=dataset_without_anything),
            headers={
                FULL_OBJECTS_HEADER: "True",
            },
        )
        self.assert200(response)
        assert response.json["frequency"]["id"] == UpdateFrequency.UNKNOWN.id
        assert response.json["frequency"]["label"] == UpdateFrequency.UNKNOWN.label
        # Not in the database here: rendered from the constant, which leaves out some fields
        assert response.json["license"] == {
            "id": "notspecified",
            "title": "License Not Specified",
            "alternate_titles": None,
            "url": None,
            "alternate_urls": None,
            "maintainer": None,
            "flags": ["generic"],
            "skos_exact_match": None,
            "skos_narrow_match": None,
        }

    def test_dataset_api_create(self):
        """It should create a dataset from the API"""
        data = DatasetFactory.as_dict()
        self.login()
        response = self.post(url_for("api.datasets"), data)
        self.assert201(response)
        self.assertEqual(Dataset.objects.count(), 1)

        dataset = Dataset.objects.first()
        self.assertEqual(dataset.owner, self.user)
        self.assertIsNone(dataset.organization)

    def test_dataset_api_create_as_org(self):
        """It should create a dataset as organization from the API"""
        self.login()
        data = DatasetFactory.as_dict()
        member = Member(user=self.user, role="editor")
        org = OrganizationFactory(members=[member])
        data["organization"] = str(org.id)

        response = self.post(url_for("api.datasets"), data)
        self.assert201(response)
        self.assertEqual(Dataset.objects.count(), 1)

        dataset = Dataset.objects.first()
        self.assertEqual(dataset.organization, org)
        self.assertIsNone(dataset.owner)

    def test_dataset_api_create_as_org_permissions(self):
        """It should create a dataset as organization from the API

        only if the current user is member.
        """
        self.login()
        data = DatasetFactory.as_dict()
        org = OrganizationFactory()
        data["organization"] = str(org.id)
        response = self.post(url_for("api.datasets"), data)
        self.assert400(response)
        self.assertEqual(Dataset.objects.count(), 0)

    def test_dataset_api_create_tags(self):
        """It should create a dataset from the API with tags"""
        data = DatasetFactory.as_dict()
        data["tags"] = [unique_string(16) for _ in range(3)]
        with self.api_user():
            response = self.post(url_for("api.datasets"), data)
        self.assert201(response)
        self.assertEqual(Dataset.objects.count(), 1)
        dataset = Dataset.objects.first()
        self.assertEqual(dataset.tags, sorted(data["tags"]))

    @pytest.mark.options(TAG_MIN_LENGTH=3, TAG_MAX_LENGTH=10)
    def test_dataset_api_fail_to_create_too_short_tags(self):
        """It should fail to create a dataset from the API because
        the tag is too short"""
        data = DatasetFactory.as_dict()
        data["tags"] = [unique_string(TAG_MIN_LENGTH - 1)]
        with self.api_user():
            response = self.post(url_for("api.datasets"), data)
        self.assertStatus(response, 400)

    @pytest.mark.options(TAG_MIN_LENGTH=3, TAG_MAX_LENGTH=10)
    def test_dataset_api_fail_to_create_too_long_tags(self):
        """Should fail creating a dataset with a tag long"""
        data = DatasetFactory.as_dict()
        data["tags"] = [unique_string(TAG_MAX_LENGTH + 1)]
        with self.api_user():
            response = self.post(url_for("api.datasets"), data)
        self.assertStatus(response, 400)

    def test_dataset_api_create_and_slugify_tags(self):
        """It should create a dataset from the API and slugify the tags"""
        data = DatasetFactory.as_dict()
        data["tags"] = [" Aaa bBB $$ $$-µ  "]
        with self.api_user():
            response = self.post(url_for("api.datasets"), data)
        self.assert201(response)
        self.assertEqual(Dataset.objects.count(), 1)
        dataset = Dataset.objects.first()
        self.assertEqual(dataset.tags, ["aaa-bbb-u"])

    def test_dataset_api_create_with_extras(self):
        """It should create a dataset with extras from the API"""
        data = DatasetFactory.as_dict()
        data["extras"] = {
            "integer": 42,
            "float": 42.0,
            "string": "value",
            "dict": {
                "foo": "bar",
            },
        }
        with self.api_user():
            response = self.post(url_for("api.datasets"), data)
        self.assert201(response)
        self.assertEqual(Dataset.objects.count(), 1)

        dataset = Dataset.objects.first()
        self.assertEqual(dataset.extras["integer"], 42)
        self.assertEqual(dataset.extras["float"], 42.0)
        self.assertEqual(dataset.extras["string"], "value")
        self.assertEqual(dataset.extras["dict"]["foo"], "bar")

    def test_dataset_api_create_ignores_reserved_extras(self):
        """A creation must drop platform-reserved extras, dataset and resources alike.

        Otherwise anyone could forge platform-generated metadata on a brand new dataset.
        """
        data = DatasetFactory.as_dict()
        data["extras"] = {"transport:url": "https://evil.example/x", "string": "value"}
        data["resources"] = [ResourceFactory.as_dict(filetype="remote")]
        data["resources"][0]["extras"] = {"check:available": True, "string": "value"}

        with self.api_user():
            response = self.post(url_for("api.datasets"), data)
        self.assert201(response)

        dataset = Dataset.objects.first()
        assert "transport:url" not in dataset.extras
        assert dataset.extras["string"] == "value"
        assert "check:available" not in dataset.resources[0].extras
        assert dataset.resources[0].extras["string"] == "value"

    def test_dataset_api_create_with_resources(self):
        """It should create a dataset with resources from the API"""
        data = DatasetFactory.as_dict()
        data["resources"] = [ResourceFactory.as_dict(filetype="remote") for _ in range(3)]

        with self.api_user():
            response = self.post(url_for("api.datasets"), data)
        self.assert201(response)
        self.assertEqual(Dataset.objects.count(), 1)

        dataset = Dataset.objects.first()
        self.assertEqual(len(dataset.resources), 3)

    def test_dataset_api_create_cannot_create_hosted_file_without_upload(self):
        data = DatasetFactory.as_dict()
        data["resources"] = [
            {"title": faker.sentence(), "type": "main", "filetype": "file", "url": faker.url()}
        ]
        with self.api_user():
            response = self.post(url_for("api.datasets"), data)
        self.assert400(response)
        assert "filetype" in response.json["errors"]["resources"]["0"]
        assert Dataset.objects.count() == 0

    def test_dataset_api_create_resource_without_filetype_is_rejected(self):
        data = DatasetFactory.as_dict()
        data["resources"] = [{"title": faker.sentence(), "type": "main", "url": faker.url()}]
        with self.api_user():
            response = self.post(url_for("api.datasets"), data)
        self.assert400(response)
        assert "filetype" in response.json["errors"]["resources"]["0"]
        assert Dataset.objects.count() == 0

    def test_dataset_api_create_with_resources_dict(self):
        """Create a dataset w/ resources in a dict instead of list,
        should fail
        """
        data = DatasetFactory.as_dict()
        data["resources"] = {
            k: v
            for k, v in enumerate([ResourceFactory.as_dict(filetype="remote") for _ in range(3)])
        }
        with self.api_user():
            response = self.post(url_for("api.datasets"), data)
        self.assert400(response)

    def test_dataset_api_create_with_geom(self):
        """It should create a dataset with resources from the API"""
        data = DatasetFactory.as_dict()
        data["spatial"] = {"geom": SAMPLE_GEOM}
        with self.api_user():
            response = self.post(url_for("api.datasets"), data)
        self.assert201(response)
        self.assertEqual(Dataset.objects.count(), 1)

        dataset = Dataset.objects.first()
        self.assertEqual(dataset.spatial.geom, SAMPLE_GEOM)

    def test_dataset_api_create_with_invalid_geom_coordinates(self):
        """It should return 400 with invalid GeoJSON coordinates, not 500"""
        self.login()
        data = DatasetFactory.as_dict()
        # Invalid GeoJSON: {} in coordinates instead of numbers (Sentry issue)
        data["spatial"] = {"geom": {"type": "Point", "coordinates": {}}}
        response = self.post(url_for("api.datasets"), data)
        self.assert400(response)
        self.assertEqual(Dataset.objects.count(), 0)
        # Verify error is properly captured in the validation errors
        self.assertIn("errors", response.json)
        self.assertIn("spatial", response.json["errors"])

    def test_dataset_api_create_with_legacy_frequency(self):
        """It should create a dataset from the API with a legacy frequency"""
        self.login()

        for oldFreq, newFreq in UpdateFrequency._LEGACY_FREQUENCIES.items():  # type: ignore[misc]
            data = DatasetFactory.as_dict()
            data["frequency"] = oldFreq
            response = self.post(url_for("api.datasets"), data)
            self.assert201(response)
            self.assertEqual(response.json["frequency"], newFreq.id)

    def test_dataset_api_update(self):
        """It should update a dataset from the API"""
        user = self.login()
        dataset = DatasetFactory(owner=user)
        data = dataset.to_dict()
        data["description"] = "new description"
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)
        self.assertEqual(Dataset.objects.count(), 1)
        self.assertEqual(Dataset.objects.first().description, "new description")

    def test_dataset_api_update_with_non_object_body(self):
        user = self.login()
        dataset = DatasetFactory(owner=user)

        for body in ([1, 2, 3], 1, "deleted"):
            response = self.put(url_for("api.dataset", dataset=dataset), body)
            self.assert400(response)
            self.assertEqual(response.json["errors"], {"request": "expecting a JSON object"})

        self.assertEqual(Dataset.objects.first().description, dataset.description)

    def test_dataset_api_update_with_null_frequency(self):
        """It should update the item even though internal frequency is null"""
        user = self.login()
        dataset = DatasetFactory(owner=user, frequency=None)
        data = dataset.to_dict()
        # Update doesn't matter as long as we don't touch `frequency`
        data["tags"] = ["test"]
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)
        self.assertEqual(Dataset.objects.count(), 1)
        self.assertEqual(Dataset.objects.first().frequency, None)

    def test_dataset_api_update_valid_frequency(self):
        """It should update a dataset from the API"""
        user = self.login()
        dataset = DatasetFactory(owner=user)
        data = dataset.to_dict()
        data["frequency"] = "monthly"
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)
        self.assertEqual(Dataset.objects.count(), 1)
        self.assertEqual(Dataset.objects.first().frequency, UpdateFrequency.MONTHLY)

    def test_dataset_api_update_invalid_frequency(self):
        """It should return an error saying the frequency is invalid"""
        user = self.login()
        dataset = DatasetFactory(owner=user, frequency=UpdateFrequency.ANNUAL)
        data = dataset.to_dict()

        data["frequency"] = 1  # invalid type
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert400(response)
        assert response.json["errors"]["frequency"].startswith("Value must be one of: ")
        self.assertEqual(Dataset.objects.count(), 1)
        self.assertEqual(Dataset.objects.first().frequency, UpdateFrequency.ANNUAL)

        data["frequency"] = "foo"  # valid type but invalid term
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert400(response)
        assert response.json["errors"]["frequency"].startswith("Value must be one of: ")
        self.assertEqual(Dataset.objects.count(), 1)
        self.assertEqual(Dataset.objects.first().frequency, UpdateFrequency.ANNUAL)

    def test_cannot_modify_dataset_id(self):
        user = self.login()
        dataset = DatasetFactory(owner=user)

        data = dataset.to_dict()
        data["id"] = "7776aa373aa050e302b5714d"

        response = self.put(url_for("api.dataset", dataset=dataset.id), data)

        self.assert200(response)
        self.assertEqual(response.json["id"], str(dataset.id))

    def test_dataset_api_update_org(self):
        """It shouldn't update the dataset org"""
        user = self.login()
        original_member = Member(user=user, role="editor")
        original_org = OrganizationFactory(members=[original_member])
        dataset = DatasetFactory(organization=original_org)

        new_member = Member(user=self.user, role="admin")
        new_org = OrganizationFactory(members=[new_member])

        data = dataset.to_dict()
        data["organization"] = {"id": new_org.id}
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert400(response)
        self.assertEqual(Dataset.objects.count(), 1)
        self.assertNotEqual(Dataset.objects.first().organization.id, new_org.id)

        self.login(AdminFactory())
        data = dataset.to_dict()
        data["organization"] = {"id": new_org.id}
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)
        self.assertEqual(Dataset.objects.count(), 1)
        self.assertEqual(Dataset.objects.first().organization.id, new_org.id)

    def test_dataset_api_update_org_editor_cannot_take_ownership(self):
        """An organization editor cannot move an organization dataset to themselves"""
        editor = self.login()
        org = OrganizationFactory(members=[Member(user=editor, role="editor")])
        dataset = DatasetFactory(organization=org)

        data = dataset.to_dict()
        del data["organization"]
        data["owner"] = str(editor.id)
        response = self.put(url_for("api.dataset", dataset=dataset), data)

        self.assert400(response)
        dataset.reload()
        self.assertEqual(dataset.organization, org)
        self.assertIsNone(dataset.owner)

    def test_dataset_api_update_with_resources(self):
        """It should update a dataset from the API with resources parameters"""
        user = self.login()
        dataset = DatasetFactory(owner=user)
        initial_length = len(dataset.resources)
        data = dataset.to_dict()
        data["resources"].append(ResourceFactory.as_dict(filetype="remote"))
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)
        self.assertEqual(Dataset.objects.count(), 1)

        dataset = Dataset.objects.first()
        self.assertEqual(len(dataset.resources), initial_length + 1)

    def test_dataset_api_update_with_resource_unknown_id(self):
        """A resource submitted with an id matching nothing is added with a server-generated id

        Regression test: it used to crash with a 500 while looking for the initial
        values to prefill the resource with (e.g. a client sending back a resource
        deleted in the meantime). The submitted id is dropped rather than honoured,
        so a client cannot pick the id of an existing resource.
        """
        user = self.login()
        dataset = DatasetFactory(owner=user, nb_resources=1)
        initial_id = dataset.resources[0].id
        data = dataset.to_dict()
        # to_dict() serializes embedded resources with the mongo `_id` key
        data["resources"][0]["id"] = str(initial_id)
        unknown_id = str(uuid4())
        resource_data = ResourceFactory.as_dict(filetype="remote")
        resource_data["id"] = unknown_id
        data["resources"].append(resource_data)

        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)

        dataset.reload()
        self.assertEqual(len(dataset.resources), 2)
        self.assertEqual(dataset.resources[0].id, initial_id)
        self.assertEqual(dataset.resources[1].title, resource_data["title"])
        self.assertNotEqual(str(dataset.resources[1].id), unknown_id)

    def test_dataset_api_update_with_malformed_resource_id(self):
        """A malformed resource id is a client error, not an entry to create"""
        user = self.login()
        dataset = DatasetFactory(owner=user)
        data = dataset.to_dict()
        resource_data = ResourceFactory.as_dict(filetype="remote")
        resource_data["id"] = "not-an-uuid"
        data["resources"] = [resource_data]

        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert400(response)

    def test_dataset_api_update_cannot_squat_another_dataset_resource_id(self):
        """A client cannot give one of its resources the id of someone else's resource

        Resource ids are resolved globally by `/datasets/r/<id>`, so honouring a
        client-chosen id would let anyone hijack another dataset's permalink.
        """
        victim = DatasetFactory(nb_resources=1)
        victim_id = victim.resources[0].id

        user = self.login()
        dataset = DatasetFactory(owner=user)
        data = dataset.to_dict()
        resource_data = ResourceFactory.as_dict(filetype="remote")
        resource_data["id"] = str(victim_id)
        data["resources"] = [resource_data]

        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)

        dataset.reload()
        self.assertEqual(len(dataset.resources), 1)
        self.assertNotEqual(dataset.resources[0].id, victim_id)
        self.assertEqual(Dataset.objects(resources__id=victim_id).count(), 1)

    def test_dataset_api_create_cannot_choose_resource_id(self):
        """Same guarantee on creation, where there is no instance to prefill from"""
        self.login()
        chosen_id = str(uuid4())
        resource_data = ResourceFactory.as_dict(filetype="remote")
        resource_data["id"] = chosen_id
        data = DatasetFactory.as_dict()
        data["resources"] = [resource_data]

        response = self.post(url_for("api.datasets"), data)
        self.assert201(response)

        dataset = Dataset.objects.get(id=response.json["id"])
        self.assertEqual(len(dataset.resources), 1)
        self.assertNotEqual(str(dataset.resources[0].id), chosen_id)

    def test_dataset_api_create_cannot_squat_resource_id_sent_as_list(self):
        """Sending the id as a JSON list does not get around the guarantee"""
        victim = DatasetFactory(nb_resources=1)
        victim_id = victim.resources[0].id

        self.login()
        resource_data = ResourceFactory.as_dict(filetype="remote")
        resource_data["id"] = [str(victim_id)]
        data = DatasetFactory.as_dict()
        data["resources"] = [resource_data]

        response = self.post(url_for("api.datasets"), data)
        self.assert201(response)

        dataset = Dataset.objects.get(id=response.json["id"])
        self.assertEqual(len(dataset.resources), 1)
        self.assertNotEqual(dataset.resources[0].id, victim_id)
        self.assertEqual(Dataset.objects(resources__id=victim_id).count(), 1)

    def test_dataset_api_update_from_api_payload_keeps_resource_ids(self):
        """A client doing GET then PUT must not renumber the resources

        Resource ids are public permalinks (`/datasets/r/<id>`): they have to survive a
        round-trip through the API, which is how clients update a dataset.
        """
        user = self.login()
        # A dataset without license is read with this one, as stored in production.
        LicenseFactory(id=DEFAULT_LICENSE["id"])
        dataset = DatasetFactory(owner=user, nb_resources=2)
        initial_ids = [resource.id for resource in dataset.resources]

        response = self.get(url_for("api.dataset", dataset=dataset))
        self.assert200(response)

        response = self.put(url_for("api.dataset", dataset=dataset), response.json)
        self.assert200(response)

        dataset.reload()
        self.assertEqual([resource.id for resource in dataset.resources], initial_ids)

    def test_dataset_api_update_with_resource_id_sent_as_list_keeps_the_resource(self):
        """An existing id sent as a JSON list updates its resource, as the id field reads it"""
        user = self.login()
        dataset = DatasetFactory(owner=user, nb_resources=1)
        resource = dataset.resources[0]
        data = dataset.to_dict()
        data["resources"] = [{"id": [str(resource.id)], "title": "New title"}]

        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)

        dataset.reload()
        self.assertEqual([r.id for r in dataset.resources], [resource.id])
        self.assertEqual(dataset.resources[0].title, "New title")

    def test_dataset_api_update_private(self):
        user = self.login()
        dataset = HiddenDatasetFactory(owner=user)
        data = dataset.to_dict()
        data["description"] = "new description"
        del data["private"]

        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)
        dataset.reload()
        self.assertEqual(dataset.description, "new description")
        self.assertEqual(dataset.private, True)

        data["private"] = None
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)
        dataset.reload()
        self.assertEqual(dataset.private, False)

        data["private"] = True
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)
        dataset.reload()
        self.assertEqual(dataset.private, True)

    def test_dataset_api_update_new_resource_with_extras(self):
        """It should update a dataset with a new resource with extras"""
        user = self.login()
        dataset = DatasetFactory(owner=user)
        data = dataset.to_dict()
        resource_data = ResourceFactory.as_dict(filetype="remote")
        resource_data["extras"] = {"extra:id": "id"}
        data["resources"].append(resource_data)
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)
        dataset.reload()
        resource = next(r for r in dataset.resources if r.title == resource_data["title"])
        self.assertEqual(resource.extras, {"extra:id": "id"})

    def test_dataset_api_update_existing_resource_with_extras(self):
        """It should update a dataset's existing resource with extras"""
        user = self.login()
        dataset = DatasetFactory(owner=user, nb_resources=1)
        data = dataset.to_dict()
        # to_dict() serializes embedded resources with the mongo `_id` key
        data["resources"][0]["id"] = str(dataset.resources[0].id)
        data["resources"][0]["extras"] = {"extra:id": "id"}
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)
        dataset.reload()
        resource = dataset.resources[0]
        self.assertEqual(resource.extras, {"extra:id": "id"})

    def test_dataset_api_update_ignores_reserved_resource_extra(self):
        """A non-admin cannot forge a platform-reserved resource extra through a dataset PUT.

        Regression: analysis:parsing:*_url was user-writable this way, and rendered
        by the frontend as a download link (stored XSS).
        """
        user = self.login()
        dataset = DatasetFactory(owner=user, nb_resources=1)
        data = dataset.to_dict()
        data["resources"][0]["id"] = str(dataset.resources[0].id)
        data["resources"][0]["extras"] = {
            "analysis:parsing:parquet_url": "https://example.org/f.parquet"
        }
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)
        dataset.reload()
        assert "analysis:parsing:parquet_url" not in dataset.resources[0].extras

    def test_dataset_api_update_ignores_reserved_dataset_extra(self):
        """A non-admin cannot forge a platform-reserved dataset extra through a PUT."""
        user = self.login()
        dataset = DatasetFactory(owner=user)
        data = dataset.to_dict()
        data["extras"] = {"transport:url": "https://transport.data.gouv.fr/x"}
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)
        dataset.reload()
        assert "transport:url" not in dataset.extras

    def test_dataset_api_update_preserves_existing_reserved_resource_extra(self):
        """Echoing a hydra-written extra in a full PUT must neither fail nor drop it.

        A datetime extra serializes to a string that differs from the stored value,
        so a naive change-detection would wrongly reject the legitimate update. The
        reserved extra is kept untouched instead.
        """
        user = self.login()
        finished_at = datetime(2024, 4, 14, 8, 42)
        resource = ResourceFactory(extras={"analysis:parsing:finished_at": finished_at})
        dataset = DatasetFactory(owner=user, resources=[resource])
        data = dataset.to_dict()
        data["resources"][0]["id"] = str(resource.id)
        data["resources"][0]["title"] = "new title"
        data["resources"][0]["extras"] = {"analysis:parsing:finished_at": "2024-04-14T08:42:00"}
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)
        dataset.reload()
        assert dataset.resources[0].title == "new title"
        assert dataset.resources[0].extras["analysis:parsing:finished_at"] == finished_at

    def test_dataset_api_update_preserves_omitted_reserved_dataset_extra(self):
        """A full PUT that drops a reserved dataset extra must not erase it.

        The payload replaces the whole extras dict, so the stored reserved keys have
        to be merged back in.
        """
        user = self.login()
        dataset = DatasetFactory(owner=user, extras={"recommendations:sources": ["x"]})
        data = dataset.to_dict()
        data["extras"] = {}
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)
        dataset.reload()
        assert dataset.extras["recommendations:sources"] == ["x"]

    def test_dataset_api_update_ignores_forged_detected_zones(self):
        """A non-admin cannot forge the zones detected from the geometry."""
        user = self.login()
        dataset = DatasetFactory(owner=user)
        data = dataset.to_dict()
        data["extras"] = {"analysis:spatial:zones": ["country:fr"]}
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)
        dataset.reload()
        assert "analysis:spatial:zones" not in dataset.extras

    def test_dataset_api_update_preserves_omitted_reserved_resource_extra(self):
        """A resource whose extras are emptied by a full PUT keeps its reserved keys.

        Each resource of the payload merges its own extras (`resource_input`), apart from
        the dataset ones.
        """
        user = self.login()
        resource = ResourceFactory(extras={"check:status": 200})
        dataset = DatasetFactory(owner=user, resources=[resource])
        data = dataset.to_dict()
        data["resources"][0]["id"] = str(resource.id)
        data["resources"][0]["extras"] = {}
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)
        dataset.reload()
        assert dataset.resources[0].extras["check:status"] == 200

    def test_dataset_api_update_ignores_wrongly_typed_reserved_extra(self):
        """A reserved key is dropped whatever its value, not rejected on its type.

        The extras are filtered before being parsed: a key the caller may not write
        must not be able to fail its registered type. Otherwise the same forged key
        answers 200 with a valid value and 400 with an invalid one, which both
        contradicts the drop contract and leaks the registered types.
        """
        user = self.login()
        resource = ResourceFactory()
        dataset = DatasetFactory(owner=user, resources=[resource])
        data = dataset.to_dict()
        data["resources"][0]["id"] = str(resource.id)
        data["resources"][0]["extras"] = {"check:status": "not-an-int"}
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)
        dataset.reload()
        assert "check:status" not in dataset.resources[0].extras

    def test_dataset_api_update_without_extras_keeps_stored_reserved_extra(self):
        """A payload that omits `extras` entirely keeps the reserved keys in place."""
        user = self.login()
        dataset = DatasetFactory(owner=user, extras={"recommendations:sources": ["x"]})
        data = dataset.to_dict()
        data.pop("extras", None)
        data["title"] = "new title"
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)

        dataset.reload()
        assert dataset.title == "new title"
        assert dataset.extras["recommendations:sources"] == ["x"]

    def test_dataset_api_update_as_admin_erases_omitted_reserved_extra(self):
        """A sysadmin owns the reserved extras, so omitting one deletes it.

        `ExtrasField.merge_input` only restores what the caller may not write:
        for an admin nothing is restored, which is what lets a platform service
        clear a key it wrote.
        """
        self.login(AdminFactory())
        dataset = DatasetFactory(extras={"recommendations:sources": ["x"]})
        data = dataset.to_dict()
        data["extras"] = {}
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)
        dataset.reload()
        assert "recommendations:sources" not in dataset.extras

    def test_dataset_api_update_rejects_wrongly_typed_url_extra(self):
        """A URL extra fed a non-string must be a validation error, not a crash."""
        user = self.login()
        dataset = DatasetFactory(owner=user)
        data = dataset.to_dict()
        data["extras"] = {"datafairOrigin": 123}
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert400(response)

    def test_dataset_api_update_does_not_override_hosted_resource_fields(self):
        """A dataset PUT with stale resources must not override upload-computed fields

        Regression test: publishers chaining file uploads with a dataset PUT
        built from stale metadata used to overwrite the fresh checksum
        computed at upload time (e.g. data.gouv.fr RNE dataset).
        """
        user = self.login()
        resource = ResourceFactory(mime="text/csv", format="csv")
        dataset = DatasetFactory(owner=user, resources=[resource])
        data = dataset.to_dict()
        # to_dict() serializes embedded resources with the mongo `_id` key
        data["resources"][0]["id"] = str(resource.id)
        data["resources"][0]["title"] = "new title"
        data["resources"][0]["url"] = faker.url()
        data["resources"][0]["checksum"] = {"type": "sha1", "value": "0" * 40}
        data["resources"][0]["filesize"] = resource.filesize + 1
        data["resources"][0]["mime"] = "application/pdf"
        data["resources"][0]["format"] = "pdf"
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)
        dataset.reload()
        updated = dataset.resources[0]
        self.assertEqual(updated.title, "new title")
        self.assertEqual(updated.url, resource.url)
        self.assertEqual(updated.checksum.value, resource.checksum.value)
        self.assertEqual(updated.filesize, resource.filesize)
        self.assertEqual(updated.filetype, "file")
        self.assertEqual(updated.mime, "text/csv")
        self.assertEqual(updated.format, "csv")

    def test_dataset_api_update_cannot_turn_remote_resource_into_file(self):
        """A remote link must not be turned into a hosted file without any upload"""
        user = self.login()
        resource = ResourceFactory(filetype="remote", format="url")
        dataset = DatasetFactory(owner=user, resources=[resource])
        data = dataset.to_dict()
        data["resources"][0]["id"] = str(resource.id)
        data["resources"][0]["filetype"] = "file"
        data["resources"][0]["format"] = "pdf"
        data["resources"][0]["mime"] = "application/pdf"
        data["resources"][0]["filesize"] = 123456
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert400(response)
        assert "filetype" in response.json["errors"]["resources"]["0"]
        dataset.reload()
        self.assertEqual(dataset.resources[0].filetype, "remote")
        self.assertEqual(dataset.resources[0].format, "url")

    def test_dataset_api_update_cannot_turn_hosted_file_into_remote(self):
        user = self.login()
        resource = ResourceFactory()
        dataset = DatasetFactory(owner=user, resources=[resource])
        data = dataset.to_dict()
        data["resources"][0]["id"] = str(resource.id)
        data["resources"][0]["filetype"] = "remote"
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert400(response)
        assert "filetype" in response.json["errors"]["resources"]["0"]
        dataset.reload()
        self.assertEqual(dataset.resources[0].filetype, "file")

    def test_dataset_api_update_resource_without_filetype_keeps_remote(self):
        user = self.login()
        remote = ResourceFactory(filetype="remote")
        dataset = DatasetFactory(owner=user, resources=[remote])
        data = dataset.to_dict()
        data["resources"] = [{"id": str(remote.id), "title": "new title"}]
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)
        dataset.reload()
        self.assertEqual(dataset.resources[0].title, "new title")
        self.assertEqual(dataset.resources[0].filetype, "remote")

    def test_dataset_api_update_without_resources(self):
        """It should update a dataset from the API without resources"""
        user = self.login()
        dataset = DatasetFactory(owner=user, resources=ResourceFactory.build_batch(3))
        initial_length = len(dataset.resources)
        data = dataset.to_dict()
        del data["resources"]
        data["description"] = faker.sentence()
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)
        self.assertEqual(Dataset.objects.count(), 1)

        dataset.reload()
        self.assertEqual(dataset.description, data["description"])
        self.assertEqual(len(dataset.resources), initial_length)

    def test_dataset_api_update_with_an_empty_resource_list_keeps_the_resources(self):
        """cdata publishes a new dataset by sending back the creation response, read before
        its files were uploaded."""
        user = self.login()
        dataset = DatasetFactory(owner=user, private=True, resources=ResourceFactory.build_batch(2))
        response = self.put(
            url_for("api.dataset", dataset=dataset), {"private": False, "resources": []}
        )
        self.assert200(response)
        dataset.reload()
        assert len(dataset.resources) == 2

    def test_dataset_api_update_with_extras(self):
        """It should update a dataset from the API with extras parameters"""
        user = self.login()
        dataset = DatasetFactory(owner=user)
        data = dataset.to_dict()
        data["extras"] = {
            "integer": 42,
            "float": 42.0,
            "string": "value",
        }
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)
        self.assertEqual(Dataset.objects.count(), 1)

        dataset = Dataset.objects.first()
        self.assertEqual(dataset.extras["integer"], 42)
        self.assertEqual(dataset.extras["float"], 42.0)
        self.assertEqual(dataset.extras["string"], "value")

    def test_dataset_api_update_with_no_extras(self):
        """It should update a dataset from the API with no extras

        In that case the extras parameters are kept.
        """
        data = DatasetFactory.as_dict()
        data["extras"] = {
            "integer": 42,
            "float": 42.0,
            "string": "value",
        }
        with self.api_user():
            response = self.post(url_for("api.datasets"), data)

        dataset = Dataset.objects.first()
        data = dataset.to_dict()
        del data["extras"]
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)
        self.assertEqual(Dataset.objects.count(), 1)

        dataset = Dataset.objects.first()
        self.assertEqual(dataset.extras["integer"], 42)
        self.assertEqual(dataset.extras["float"], 42.0)
        self.assertEqual(dataset.extras["string"], "value")

    def test_dataset_api_update_with_empty_extras(self):
        """It should update a dataset from the API with empty extras

        In that case the extras parameters are set to an empty dict.
        """
        data = DatasetFactory.as_dict()
        data["extras"] = {
            "integer": 42,
            "float": 42.0,
            "string": "value",
        }
        with self.api_user():
            response = self.post(url_for("api.datasets"), data)

        dataset = Dataset.objects.first()
        data = dataset.to_dict()
        data["extras"] = {}
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)
        self.assertEqual(Dataset.objects.count(), 1)

        dataset = Dataset.objects.first()
        self.assertEqual(dataset.extras, {})

    def test_dataset_api_update_deleted(self):
        """It should not update a deleted dataset from the API and raise 401"""
        user = self.login()
        dataset = DatasetFactory(owner=user, deleted=datetime.now(UTC))
        data = dataset.to_dict()
        data["description"] = "new description"
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert410(response)
        self.assertEqual(Dataset.objects.count(), 1)
        self.assertEqual(Dataset.objects.first().description, dataset.description)

    def test_update_temporal_coverage(self):
        user = self.login()
        dataset = DatasetFactory(owner=user)
        data = dataset.to_dict()
        data["temporal_coverage"] = {
            "start": "2024-01-01",
            "end": "2024-01-31",
        }
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)
        assert response.json["temporal_coverage"] == {"start": "2024-01-01", "end": "2024-01-31"}
        dataset.reload()
        self.assertEqual("2024-01-01", str(dataset.temporal_coverage.start))
        self.assertEqual("2024-01-31", str(dataset.temporal_coverage.end))
        data = dataset.to_dict()
        data["temporal_coverage"] = {"start": "2024-01-01", "end": None}
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)
        dataset.reload()
        self.assertEqual("2024-01-01", str(dataset.temporal_coverage.start))
        self.assertIsNone(dataset.temporal_coverage.end)

    def test_update_temporal_coverage_keeps_the_date_of_a_datetime(self):
        user = self.login()
        dataset = DatasetFactory(owner=user)
        response = self.put(
            url_for("api.dataset", dataset=dataset),
            {"temporal_coverage": {"start": "2024-01-01T10:00:00Z", "end": "2024-01-31T00:00:00Z"}},
        )
        self.assert200(response)
        dataset.reload()
        assert str(dataset.temporal_coverage.start) == "2024-01-01"
        assert str(dataset.temporal_coverage.end) == "2024-01-31"

    def test_update_temporal_coverage_with_an_empty_object_removes_it(self):
        user = self.login()
        dataset = DatasetFactory(
            owner=user, temporal_coverage=DateRange(start="2024-01-01", end="2024-01-31")
        )
        response = self.put(url_for("api.dataset", dataset=dataset), {"temporal_coverage": {}})
        self.assert200(response)
        dataset.reload()
        assert dataset.temporal_coverage is None

    def test_update_without_temporal_coverage_nor_tags_keeps_them(self):
        """The dataset form cleared both when left out, e.g. when the moderation only sends
        `private`: an update leaves out what it does not change, `null` clears a field."""
        user = self.login()
        dataset = DatasetFactory(
            owner=user,
            tags=["tag-a", "tag-b"],
            temporal_coverage=DateRange(start="2024-01-01", end="2024-01-31"),
        )
        response = self.put(url_for("api.dataset", dataset=dataset), {"private": True})
        self.assert200(response)
        dataset.reload()
        assert dataset.tags == ["tag-a", "tag-b"]
        assert str(dataset.temporal_coverage.start) == "2024-01-01"

    def test_update_with_null_temporal_coverage_and_empty_tags_clears_them(self):
        user = self.login()
        dataset = DatasetFactory(
            owner=user,
            tags=["tag-a", "tag-b"],
            temporal_coverage=DateRange(start="2024-01-01", end="2024-01-31"),
        )
        response = self.put(
            url_for("api.dataset", dataset=dataset), {"temporal_coverage": None, "tags": []}
        )
        self.assert200(response)
        dataset.reload()
        assert dataset.tags == []
        assert dataset.temporal_coverage is None

    def test_update_temporal_coverage_without_start_is_rejected(self):
        user = self.login()
        dataset = DatasetFactory(owner=user)
        response = self.put(
            url_for("api.dataset", dataset=dataset), {"temporal_coverage": {"end": "2024-01-31"}}
        )
        self.assert400(response)
        assert "temporal_coverage" in response.json["errors"]

    def test_create_as_organization(self):
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        data = DatasetFactory.as_dict()
        data["organization"] = str(org.id)
        response = self.post(url_for("api.datasets"), data)
        self.assert201(response)
        dataset = Dataset.objects.get(id=response.json["id"])
        assert dataset.organization == org
        assert dataset.owner is None

    def test_owner_and_organization_sent_together_are_rejected(self):
        """As for the other owned objects: a dataset belongs to one of them."""
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        both = {"organization": str(org.id), "owner": str(user.id)}
        response = self.post(url_for("api.datasets"), {**DatasetFactory.as_dict(), **both})
        self.assert400(response)
        assert Dataset.objects.count() == 0
        dataset = DatasetFactory(owner=user)
        response = self.put(url_for("api.dataset", dataset=dataset), both)
        self.assert400(response)
        dataset.reload()
        assert dataset.owner == user
        assert dataset.organization is None

    def test_create_without_frequency_defaults_to_unknown(self):
        self.login()
        response = self.post(url_for("api.datasets"), {"title": "Title", "description": "Desc"})
        self.assert201(response)
        dataset = Dataset.objects.get(id=response.json["id"])
        assert dataset.frequency == UpdateFrequency.UNKNOWN

    def test_update_moves_own_dataset_to_an_organization(self):
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        dataset = DatasetFactory(owner=user)
        response = self.put(url_for("api.dataset", dataset=dataset), {"organization": str(org.id)})
        self.assert200(response)
        dataset.reload()
        assert dataset.organization == org
        assert dataset.owner is None

    def test_update_cannot_move_a_dataset_to_another_organization(self):
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        other = OrganizationFactory(members=[Member(user=user, role="admin")])
        dataset = DatasetFactory(organization=org)
        response = self.put(
            url_for("api.dataset", dataset=dataset), {"organization": str(other.id)}
        )
        self.assert400(response)
        dataset.reload()
        assert dataset.organization == org

    def test_update_with_an_empty_license_removes_it(self):
        """The dataset form read an empty license as none, as clients relied on to remove it."""
        user = self.login()
        dataset = DatasetFactory(owner=user, license=LicenseFactory())
        response = self.put(url_for("api.dataset", dataset=dataset), {"license": ""})
        self.assert200(response)
        dataset.reload()
        assert dataset.license is None

    def test_update_with_an_empty_description_is_rejected(self):
        user = self.login()
        dataset = DatasetFactory(owner=user)
        response = self.put(url_for("api.dataset", dataset=dataset), {"description": " "})
        self.assert400(response)
        assert "description" in response.json["errors"]

    def test_update_with_too_long_title_and_description_is_rejected(self):
        user = self.login()
        dataset = DatasetFactory(owner=user)
        for key, limit in (("title", TITLE_SIZE_LIMIT), ("description", DESCRIPTION_SIZE_LIMIT)):
            response = self.put(url_for("api.dataset", dataset=dataset), {key: "x" * (limit + 1)})
            self.assert400(response)
            assert key in response.json["errors"]

    def test_update_with_non_object_extras_is_rejected(self):
        user = self.login()
        dataset = DatasetFactory(owner=user)
        response = self.put(url_for("api.dataset", dataset=dataset), {"extras": ["a"]})
        self.assert400(response)
        assert "extras" in response.json["errors"]

    def test_update_spatial_with_unknown_granularity_is_rejected(self):
        user = self.login()
        dataset = DatasetFactory(owner=user)
        response = self.put(
            url_for("api.dataset", dataset=dataset), {"spatial": {"granularity": "unknown-level"}}
        )
        self.assert400(response)
        dataset.reload()
        assert dataset.spatial is None

    def test_update_private_from_a_string(self):
        user = self.login()
        dataset = DatasetFactory(owner=user)
        for value, expected in (("true", True), ("false", False)):
            response = self.put(url_for("api.dataset", dataset=dataset), {"private": value})
            self.assert200(response)
            dataset.reload()
            assert dataset.private is expected
        for value in ("1", ""):
            response = self.put(url_for("api.dataset", dataset=dataset), {"private": value})
            self.assert400(response)
            assert "private" in response.json["errors"]

    def test_update_spatial_zones_by_geoid(self):
        """Legacy GeoIDs, a comma-separated string, ids that keep the case of their code."""
        user = self.login()
        level = GeoLevelFactory(id="fr:commune")
        paris = GeoZoneFactory(id="fr:commune:75056", level=level.id, code="75056")
        ajaccio = GeoZoneFactory(id="fr:commune:2A004", level=level.id, code="2A004")
        dataset = DatasetFactory(owner=user)
        for zones, expected in (
            (["FR/Commune/75056@1942-01-01"], [paris]),
            ("fr:commune:75056,fr:commune:2A004", [paris, ajaccio]),
            (["fr:commune:2A004"], [ajaccio]),
            ({"id": "fr:commune:75056"}, [paris]),
            ([{"id": "fr:commune:2A004"}], [ajaccio]),
            ([""], []),
            (["fr:commune:75056"], [paris]),
            ("", []),
            (["fr:commune:75056"], [paris]),
            (None, []),
            (["fr:commune:75056"], [paris]),
            # Unlike a topic, whose zones an empty list clears.
            ([], [paris]),
        ):
            response = self.put(
                url_for("api.dataset", dataset=dataset), {"spatial": {"zones": zones}}
            )
            self.assert200(response)
            dataset.reload()
            assert dataset.spatial.zones == expected, zones

        response = self.put(
            url_for("api.dataset", dataset=dataset),
            {"spatial": {"zones": [], "granularity": level.id}},
        )
        self.assert200(response)
        dataset.reload()
        assert dataset.spatial.zones == [paris]
        assert dataset.spatial.granularity == level.id

    def test_update_spatial_with_an_unknown_zone_is_rejected(self):
        user = self.login()
        dataset = DatasetFactory(owner=user)
        response = self.put(
            url_for("api.dataset", dataset=dataset), {"spatial": {"zones": ["fr:commune:00000"]}}
        )
        self.assert400(response)
        assert "fr:commune:00000" in json.dumps(response.json)
        dataset.reload()
        assert dataset.spatial is None

    def test_update_spatial_keeps_the_geometry_it_leaves_out(self):
        """cdata sends the zones and the granularity, never the geometry harvesting writes."""
        user = self.login()
        dataset = DatasetFactory(owner=user, spatial=SpatialCoverage(geom=SAMPLE_GEOM))
        response = self.put(
            url_for("api.dataset", dataset=dataset),
            {"title": "New title", "spatial": {"zones": None, "granularity": "other"}},
        )
        self.assert200(response)
        dataset.reload()
        assert dataset.spatial.geom == SAMPLE_GEOM

    def test_update_spatial_keeps_the_keys_it_leaves_out(self):
        user = self.login()
        commune = GeoLevelFactory(id="fr:commune")
        region = GeoLevelFactory(id="fr:region")
        zone = GeoZoneFactory(id="fr:region:93", level=region.id, code="93")
        dataset = DatasetFactory(
            owner=user, spatial=SpatialCoverage(zones=[zone], granularity=commune.id)
        )
        for spatial in ({"granularity": region.id}, {}):
            response = self.put(url_for("api.dataset", dataset=dataset), {"spatial": spatial})
            self.assert200(response)
            dataset.reload()
            assert dataset.spatial.zones == [zone]
            assert dataset.spatial.granularity == region.id

    def test_update_spatial_with_an_empty_object_keeps_no_coverage(self):
        user = self.login()
        dataset = DatasetFactory(owner=user)
        response = self.put(url_for("api.dataset", dataset=dataset), {"spatial": {}})
        self.assert200(response)
        dataset.reload()
        assert dataset.spatial is None

    def test_update_spatial_zones_on_a_stored_geometry_is_rejected(self):
        """The geometry left out is kept, and a coverage cannot have both."""
        user = self.login()
        region = GeoLevelFactory(id="fr:region")
        zone = GeoZoneFactory(id="fr:region:93", level=region.id, code="93")
        dataset = DatasetFactory(owner=user, spatial=SpatialCoverage(geom=SAMPLE_GEOM))
        response = self.put(
            url_for("api.dataset", dataset=dataset), {"spatial": {"zones": [zone.id]}}
        )
        self.assert400(response)
        dataset.reload()
        assert dataset.spatial.geom == SAMPLE_GEOM

    def test_update_nested_resource_checksum_without_type_keeps_the_stored_type(self):
        user = self.login()
        resource = ResourceFactory(filetype="remote", checksum=Checksum(type="md5", value="0" * 32))
        dataset = DatasetFactory(owner=user, resources=[resource])
        item = {"id": str(resource.id), "title": resource.title, "url": resource.url}
        response = self.put(
            url_for("api.dataset", dataset=dataset),
            {"resources": [{**item, "filetype": "remote", "checksum": {"value": "1" * 32}}]},
        )
        self.assert200(response)
        dataset.reload()
        assert dataset.resources[0].checksum.type == "md5"
        assert dataset.resources[0].checksum.value == "1" * 32

    def test_create_without_description_is_rejected(self):
        self.login()
        response = self.post(url_for("api.datasets"), {"title": "Title"})
        self.assert400(response)
        assert "description" in response.json["errors"]
        assert Dataset.objects.count() == 0

    def test_update_temporal_coverage_with_an_unreadable_date_is_rejected(self):
        user = self.login()
        dataset = DatasetFactory(owner=user)
        for coverage in (
            {"start": "2024-01-01", "end": "abc"},
            {"start": "2024-01-01", "end": 5},
            {"start": "2024-01-01", "end": "2024-13-45"},
        ):
            response = self.put(
                url_for("api.dataset", dataset=dataset), {"temporal_coverage": coverage}
            )
            self.assert400(response)
            assert "temporal_coverage" in response.json["errors"]

    def test_update_owner_as_admin_moves_the_dataset_out_of_its_organization(self):
        admin = self.login(AdminFactory())
        dataset = DatasetFactory(organization=OrganizationFactory())
        response = self.put(url_for("api.dataset", dataset=dataset), {"owner": str(admin.id)})
        self.assert200(response)
        dataset.reload()
        assert dataset.owner == admin
        assert dataset.organization is None

    def test_update_with_a_null_owner_keeps_it(self):
        user = self.login()
        dataset = DatasetFactory(owner=user)
        response = self.put(url_for("api.dataset", dataset=dataset), {"owner": None})
        self.assert200(response)
        dataset.reload()
        assert dataset.owner == user

    def test_update_with_an_empty_owner_or_organization_keeps_them(self):
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        for owner, organization, data in (
            (user, None, {"owner": ""}),
            (None, org, {"organization": ""}),
        ):
            dataset = DatasetFactory(owner=owner, organization=organization)
            response = self.put(url_for("api.dataset", dataset=dataset), data)
            self.assert200(response)
            dataset.reload()
            assert dataset.owner == owner
            assert dataset.organization == organization

    def test_update_private_from_an_integer(self):
        user = self.login()
        dataset = DatasetFactory(owner=user)
        for value, expected in ((1, True), (0, False)):
            response = self.put(url_for("api.dataset", dataset=dataset), {"private": value})
            self.assert200(response)
            dataset.reload()
            assert dataset.private is expected

    def test_update_with_an_empty_frequency_is_rejected(self):
        user = self.login()
        dataset = DatasetFactory(owner=user, frequency=UpdateFrequency.ANNUAL)
        response = self.put(url_for("api.dataset", dataset=dataset), {"frequency": ""})
        self.assert400(response)
        dataset.reload()
        assert dataset.frequency == UpdateFrequency.ANNUAL

    def test_update_ignores_the_dataset_schema(self):
        """Only harvesting writes the schema of a dataset: unlike a resource one, it is not
        checked against the catalog."""
        user = self.login()
        dataset = DatasetFactory(owner=user, schema=Schema(name="harvested"))
        for schema in ({"name": "made-up"}, {}, None):
            response = self.put(url_for("api.dataset", dataset=dataset), {"schema": schema})
            self.assert200(response)
            dataset.reload()
            assert dataset.schema.name == "harvested"

    def test_update_with_a_non_object_resource_is_rejected(self):
        user = self.login()
        dataset = DatasetFactory(owner=user)
        response = self.put(url_for("api.dataset", dataset=dataset), {"resources": ["x"]})
        self.assert400(response)
        assert response.json["errors"] == {"resources": {"0": _("Expected an object")}}

    def test_update_with_a_non_string_value_is_rejected(self):
        user = self.login()
        dataset = DatasetFactory(owner=user)
        for data, key in (
            ({"title": 123}, "title"),
            ({"description": 5}, "description"),
            ({"spatial": {"granularity": ["x"]}}, "granularity"),
        ):
            response = self.put(url_for("api.dataset", dataset=dataset), data)
            self.assert400(response)
            assert key in response.json["errors"]

    def test_update_with_a_non_object_temporal_coverage_is_rejected(self):
        user = self.login()
        dataset = DatasetFactory(owner=user)
        for value in ("", 0, []):
            response = self.put(
                url_for("api.dataset", dataset=dataset), {"temporal_coverage": value}
            )
            self.assert400(response)
            assert "temporal_coverage" in response.json["errors"]

    def test_update_with_null_access_audiences_removes_them(self):
        user = self.login()
        dataset = DatasetFactory(owner=user)
        response = self.put(url_for("api.dataset", dataset=dataset), {"access_audiences": None})
        self.assert200(response)
        dataset.reload()
        assert dataset.access_audiences == []

    def test_dataset_api_update_contact_point(self):
        """It should update a dataset from the API"""
        self.login()

        # Org and contact point creation
        member = Member(user=self.user, role="admin")
        org = OrganizationFactory(members=[member])
        contact_point_data = {
            "email": "mooneywayne@cobb-cochran.com",
            "name": "Martin Schultz",
            "organization": str(org.id),
            "role": "contact",
        }
        response = self.post(url_for("api.contact_points"), contact_point_data)
        self.assert201(response)

        response = self.get(url_for("api.org_contact_points", org=org))
        assert200(response)
        contact_point_id = response.json["data"][0]["id"]

        # Dataset creation
        dataset = DatasetFactory(organization=org)
        data = DatasetFactory.as_dict()

        data["contact_points"] = [contact_point_id]
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)

        dataset = Dataset.objects.first()
        self.assertEqual(dataset.contact_points[0].name, contact_point_data["name"])

        data["contact_points"] = []
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)

        dataset.reload()
        self.assertEqual(dataset.contact_points, [])

        data["contact_points"] = [contact_point_id]
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)

        # `null` clears them too, as cdata sends it (:RemoveAllContactPoints in cdata).
        data["contact_points"] = None
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)

        dataset.reload()
        self.assertEqual(dataset.contact_points, [])

    def test_dataset_api_update_contact_point_error(self):
        """It should update a dataset from the API"""
        self.login()

        # Org and contact point creation
        member = Member(user=self.user, role="admin")
        org = OrganizationFactory(members=[member])
        contact_point_data = {
            "email": "mooneywayne@cobb-cochran.com",
            "name": "Martin Schultz",
            "organization": str(org.id),
            "role": "contact",
        }
        response = self.post(url_for("api.contact_points"), contact_point_data)
        self.assert201(response)

        response = self.get(url_for("api.org_contact_points", org=org))
        assert200(response)
        contact_point_id = response.json["data"][0]["id"]

        # Dataset creation
        dataset = DatasetFactory(owner=self.user)
        data = DatasetFactory.as_dict()

        data["contact_points"] = [contact_point_id]
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert400(response)
        self.assertEqual(
            response.json["errors"]["contact_points"],
            _("Contact point {id} does not belong to the owner of this object").format(
                id=contact_point_id
            ),
        )

    def test_dataset_api_delete(self):
        """It should delete a dataset from the API"""
        user = self.login()
        dataset = DatasetFactory(owner=user, nb_resources=1)
        response = self.delete(url_for("api.dataset", dataset=dataset))

        self.assertStatus(response, 204)
        self.assertEqual(Dataset.objects.count(), 1)
        self.assertIsNotNone(Dataset.objects[0].deleted)

        # Login with a distinct user, without visibility on the deleted dataset
        self.login(UserFactory())

        response = self.get(url_for("api.datasets"))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), 0)

    def test_dataset_api_delete_deleted(self):
        """It should delete a deleted dataset from the API and raise 410"""
        user = self.login()
        dataset = DatasetFactory(owner=user, deleted=datetime.now(UTC), nb_resources=1)
        response = self.delete(url_for("api.dataset", dataset=dataset))

        self.assert410(response)

    def test_dataset_api_feature(self):
        """It should mark the dataset featured on POST"""
        self.login(AdminFactory())
        dataset = DatasetFactory(featured=False)

        response = self.post(url_for("api.dataset_featured", dataset=dataset))
        self.assert200(response)

        dataset.reload()
        self.assertTrue(dataset.featured)

    def test_dataset_api_feature_already(self):
        """It shouldn't do anything to feature an already featured dataset"""
        self.login(AdminFactory())
        dataset = DatasetFactory(featured=True)

        response = self.post(url_for("api.dataset_featured", dataset=dataset))
        self.assert200(response)

        dataset.reload()
        self.assertTrue(dataset.featured)

    def test_dataset_api_unfeature(self):
        """It should unmark the dataset featured on POST"""
        self.login(AdminFactory())
        dataset = DatasetFactory(featured=True)

        response = self.delete(url_for("api.dataset_featured", dataset=dataset))
        self.assert200(response)

        dataset.reload()
        self.assertFalse(dataset.featured)

    def test_dataset_api_unfeature_already(self):
        """It shouldn't do anything to unfeature a not featured dataset"""
        self.login(AdminFactory())
        dataset = DatasetFactory(featured=False)

        response = self.delete(url_for("api.dataset_featured", dataset=dataset))
        self.assert200(response)

        dataset.reload()
        self.assertFalse(dataset.featured)

    @pytest.mark.options(SCHEMA_CATALOG_URL="https://example.com/schemas")
    @requests_mock.Mocker(kw="rmock")
    def test_dataset_new_resource_with_schema(self, rmock):
        """Tests api validation to prevent schema creation with a name and a url"""
        rmock.get("https://example.com/schemas", json=ResourceSchemaMockData.get_mock_data())

        user = self.login()
        # The API reads a dataset without license with this one, sent back below.
        LicenseFactory(id=DEFAULT_LICENSE["id"])
        dataset = DatasetFactory(owner=user)
        data = dataset.to_dict()
        resource_data = ResourceFactory.as_dict(filetype="remote")

        resource_data["schema"] = {"url": "test"}
        data["resources"].append(resource_data)
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert400(response)
        assert response.json["errors"]["resources"]["0"]["schema"]["url"] == _(
            'Invalid URL "{url}"'
        ).format(url="test")

        resource_data["schema"] = {"name": "unknown-schema"}
        data["resources"].append(resource_data)
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert400(response)
        assert response.json["errors"]["resources"]["0"]["schema"] == _(
            'Schema name "{schema}" is not an allowed value. Allowed values: {values}'
        ).format(
            schema="unknown-schema",
            values="etalab/schema-irve-statique, 139bercy/format-commande-publique",
        )

        resource_data["schema"] = {"name": "etalab/schema-irve"}
        data["resources"].append(resource_data)
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert400(response)
        assert response.json["errors"]["resources"]["0"]["schema"] == _(
            'Schema name "{schema}" is not an allowed value. Allowed values: {values}'
        ).format(
            schema="etalab/schema-irve",
            values="etalab/schema-irve-statique, 139bercy/format-commande-publique",
        )

        resource_data["schema"] = {"name": "etalab/schema-irve-statique", "version": "42.0.0"}
        data["resources"].append(resource_data)
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert400(response)
        assert response.json["errors"]["resources"]["0"]["schema"] == _(
            'Version "{version}" is not an allowed value for the schema "{name}". Allowed versions: {values}'
        ).format(
            version="42.0.0", name="etalab/schema-irve-statique", values="2.2.0, 2.2.1, latest"
        )

        resource_data["schema"] = {
            "url": "http://example.com",
            "name": "etalab/schema-irve-statique",
        }
        data["resources"].append(resource_data)
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)
        dataset.reload()
        assert dataset.resources[0].schema["url"] == "http://example.com"
        assert dataset.resources[0].schema["name"] == "etalab/schema-irve-statique"
        assert dataset.resources[0].schema["version"] is None

        resource_data["schema"] = {"name": "etalab/schema-irve-statique"}
        data["resources"].append(resource_data)
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)

        dataset.reload()
        assert dataset.resources[0].schema["name"] == "etalab/schema-irve-statique"
        assert dataset.resources[0].schema["url"] is None
        assert dataset.resources[0].schema["version"] is None

        resource_data["schema"] = {"name": "etalab/schema-irve-statique", "version": "2.2.0"}
        data["resources"].append(resource_data)
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)

        dataset.reload()
        assert dataset.resources[0].schema["name"] == "etalab/schema-irve-statique"
        assert dataset.resources[0].schema["url"] is None
        assert dataset.resources[0].schema["version"] == "2.2.0"

        resource_data["schema"] = {
            "url": "https://schema.data.gouv.fr/schemas/etalab/schema-irve-statique/2.2.1/schema-statique.json"
        }
        data["resources"].append(resource_data)
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)

        dataset.reload()
        assert dataset.resources[0].schema["name"] == "etalab/schema-irve-statique"
        assert dataset.resources[0].schema["url"] is None
        assert dataset.resources[0].schema["version"] == "2.2.1"

        # A null schema removes it, as on the resource endpoint.
        data = response.json
        data["resources"][0]["schema"] = None
        response = self.put(url_for("api.dataset", dataset=dataset), data)
        self.assert200(response)

        dataset.reload()
        assert not dataset.resources[0].schema

    def test_get_schemas(self):
        resources = []
        resources.append(ResourceFactory(schema={"name": "etalab/schema-irve-statique"}))
        resources.append(
            ResourceFactory(
                schema={"name": "etalab/schema-irve-statique", "url": "http://example.org"}
            )
        )
        resources.append(ResourceFactory(schema={"name": "etalab/schema-irve-dynamique"}))
        resources.append(ResourceFactory(schema={"name": "etalab/schema-irve-dynamique"}))
        resources.append(ResourceFactory(schema=None))
        dataset = DatasetFactory(resources=resources)

        response = self.get(url_for("apiv2.dataset_schemas", dataset=dataset))
        assert len(response.json) == 3
        assert response.json[0] == {
            "name": "etalab/schema-irve-statique",
            "url": None,
            "version": None,
        }
        assert response.json[1] == {
            "name": "etalab/schema-irve-statique",
            "url": "http://example.org",
            "version": None,
        }
        assert response.json[2] == {
            "name": "etalab/schema-irve-dynamique",
            "url": None,
            "version": None,
        }

        # Empty dataset (no resources)
        empty_dataset = Dataset.objects.create(title="test", resources=None)
        response = self.get(url_for("apiv2.dataset_schemas", dataset=empty_dataset))
        assert len(response.json) == 0

    def test_remove_schema(self):
        self.login(AdminFactory())
        resource = ResourceFactory(schema={"name": "etalab/schema-irve-statique"})
        dataset = DatasetFactory(resources=[resource])

        # not sending the schema should keep the current one
        data = {"title": "updated 1"}
        response = self.put(url_for("api.resource", dataset=dataset, rid=str(resource.id)), data)
        self.assert200(response)
        dataset.reload()
        assert dataset.resources[0].title == "updated 1"
        assert dataset.resources[0].schema is not None

        # sending a None schema should remove it
        data = {"title": "updated 2", "schema": None}
        response = self.put(url_for("api.resource", dataset=dataset, rid=str(resource.id)), data)
        self.assert200(response)

        dataset.reload()
        assert dataset.resources[0].title == "updated 2"
        assert dataset.resources[0].schema is None

    def test_add_access_type(self):
        self.login(AdminFactory())
        dataset = DatasetFactory()
        assert dataset.access_type == AccessType.OPEN

        response = self.get(url_for("api.dataset", dataset=dataset))

        self.assert200(response)
        assert response.json["access_type"] == AccessType.OPEN

        response = self.put(
            url_for("api.dataset", dataset=dataset),
            {
                "access_type": AccessType.RESTRICTED,
                "access_audiences": [
                    {
                        "role": AccessAudienceType.ADMINISTRATION,
                        "condition": AccessAudienceCondition.YES,
                    },
                    {"role": AccessAudienceType.COMPANY, "condition": AccessAudienceCondition.NO},
                    {
                        "role": AccessAudienceType.PRIVATE,
                        "condition": AccessAudienceCondition.UNDER_CONDITIONS,
                    },
                ],
                "authorization_request_url": "https://example.org",
                "access_type_reason_category": InspireLimitationCategory.INTERNATIONAL_RELATIONS,
                "access_type_reason": "Les données contiennent des information sensibles ou liées au secret défense",
            },
        )

        self.assert200(response)
        assert response.json["access_type"] == AccessType.RESTRICTED
        assert (
            response.json["access_type_reason_category"]
            == InspireLimitationCategory.INTERNATIONAL_RELATIONS
        )
        assert (
            response.json["access_type_reason"]
            == "Les données contiennent des information sensibles ou liées au secret défense"
        )
        assert response.json["access_audiences"][0]["role"] == AccessAudienceType.ADMINISTRATION
        assert response.json["access_audiences"][0]["condition"] == AccessAudienceCondition.YES
        assert "id" not in response.json["access_audiences"][0]

        dataset.reload()
        assert dataset.access_type == AccessType.RESTRICTED
        assert dataset.access_audiences[0].role == AccessAudienceType.ADMINISTRATION
        assert dataset.access_audiences[0].condition == AccessAudienceCondition.YES
        assert dataset.access_audiences[1].role == AccessAudienceType.COMPANY
        assert dataset.access_audiences[1].condition == AccessAudienceCondition.NO
        assert dataset.access_audiences[2].role == AccessAudienceType.PRIVATE
        assert dataset.access_audiences[2].condition == AccessAudienceCondition.UNDER_CONDITIONS
        assert dataset.authorization_request_url == "https://example.org"
        assert (
            dataset.access_type_reason_category == InspireLimitationCategory.INTERNATIONAL_RELATIONS
        )
        assert (
            dataset.access_type_reason
            == "Les données contiennent des information sensibles ou liées au secret défense"
        )

    def test_cannot_duplicate_access_audiences(self):
        self.login(AdminFactory())
        dataset = DatasetFactory()

        response = self.put(
            url_for("api.dataset", dataset=dataset),
            {
                "access_type": AccessType.RESTRICTED,
                "access_audiences": [
                    {
                        "role": AccessAudienceType.ADMINISTRATION,
                        "condition": AccessAudienceCondition.YES,
                    },
                    {
                        "role": AccessAudienceType.ADMINISTRATION,
                        "condition": AccessAudienceCondition.YES,
                    },
                ],
            },
        )

        self.assert400(response)

    def test_update_with_a_null_license_removes_it(self):
        user = self.login()
        dataset = DatasetFactory(owner=user, license=LicenseFactory(id="cc-by"))
        response = self.put(url_for("api.dataset", dataset=dataset), {"license": None})
        self.assert200(response)
        dataset.reload()
        assert dataset.license is None

    def test_reset_license_on_restricted(self):
        self.login(AdminFactory())
        dataset = DatasetFactory(license=LicenseFactory(id="cc-by"))

        response = self.put(
            url_for("api.dataset", dataset=dataset),
            {
                "access_type": AccessType.RESTRICTED,
            },
        )

        self.assert200(response)

        dataset.reload()
        assert dataset.license is None


class DatasetsFeedAPItest(APITestCase):
    @pytest.mark.options(DELAY_BEFORE_APPEARING_IN_RSS_FEED=10)
    def test_recent_feed(self):
        certified_org = OrganizationFactory(badges=[OrganizationBadge(kind="certified")])
        # We have a 10 hours delay for a new object to appear in feed. A newly created one shouldn't appear.
        DatasetFactory(
            title="A", resources=[ResourceFactory()], created_at_internal=datetime.now(UTC)
        )
        # Except in the case of a new dataset published by a certified organization
        DatasetFactory(
            title="B",
            created_at_internal=datetime.now(UTC),
            organization=certified_org,
        )
        DatasetFactory(
            title="C",
            created_at_internal=datetime.now(UTC) - timedelta(days=2),
        )
        DatasetFactory(
            title="D",
            created_at_internal=datetime.now(UTC) - timedelta(days=1),
        )
        # Even if dataset E is created more recently than D, it should appear after in the feed, since it doesn't have a delay
        # before appearing in the field because it is published by a certified organization
        DatasetFactory(
            title="E",
            created_at_internal=datetime.now(UTC) - timedelta(hours=23),
            organization=certified_org,
        )

        response = self.get(url_for("api.recent_datasets_atom_feed"))
        self.assert200(response)

        feed = feedparser.parse(response.data)

        self.assertEqual(len(feed.entries), 4)
        self.assertEqual(feed.entries[0].title, "B")
        self.assertEqual(feed.entries[1].title, "D")
        self.assertEqual(feed.entries[2].title, "E")
        self.assertEqual(feed.entries[3].title, "C")

    @pytest.mark.options(DELAY_BEFORE_APPEARING_IN_RSS_FEED=0)
    def test_recent_feed_owner(self):
        owner = UserFactory()
        DatasetFactory(owner=owner, resources=[ResourceFactory()])

        response = self.get(url_for("api.recent_datasets_atom_feed"))

        self.assert200(response)

        feed = feedparser.parse(response.data)

        self.assertEqual(len(feed.entries), 1)
        entry = feed.entries[0]
        self.assertEqual(len(entry.authors), 1)
        author = entry.authors[0]
        self.assertEqual(author.name, owner.fullname)
        self.assertEqual(author.href, owner.url_for())

    @pytest.mark.options(DELAY_BEFORE_APPEARING_IN_RSS_FEED=0)
    def test_recent_feed_org(self):
        org = OrganizationFactory()
        DatasetFactory(organization=org, resources=[ResourceFactory()])

        response = self.get(url_for("api.recent_datasets_atom_feed"))

        self.assert200(response)

        feed = feedparser.parse(response.data)

        self.assertEqual(len(feed.entries), 1)
        entry = feed.entries[0]
        self.assertEqual(len(entry.authors), 1)
        author = entry.authors[0]
        self.assertEqual(author.name, org.name)
        self.assertEqual(author.href, org.url_for())

    @pytest.mark.options(DELAY_BEFORE_APPEARING_IN_RSS_FEED=0)
    def test_feed_html_content(self):
        DatasetFactory(description="# My title\n\n* a list\n* of items")

        response = self.get(url_for("api.recent_datasets_atom_feed"))

        self.assert200(response)

        assert "&lt;h1&gt;" in response.text
        assert "&lt;ul&gt;" in response.text

    @pytest.mark.options(DELAY_BEFORE_APPEARING_IN_RSS_FEED=0, CDATA_BASE_URL="http://example.org")
    def test_feed_id_uri_is_valid(self):
        DatasetFactory()

        response = self.get(url_for("api.recent_datasets_atom_feed"))

        self.assert200(response)

        feed = feedparser.parse(response.data)

        entry = feed.entries[0]
        assert uris.validate(entry["id"])

    @pytest.mark.options(DELAY_BEFORE_APPEARING_IN_RSS_FEED=0)
    def test_recent_feed_with_organization_filter(self):
        org1 = OrganizationFactory()
        org2 = OrganizationFactory()
        DatasetFactory(title="Dataset Org1", organization=org1, resources=[ResourceFactory()])
        DatasetFactory(title="Dataset Org2", organization=org2, resources=[ResourceFactory()])

        response = self.get(url_for("api.recent_datasets_atom_feed", organization=str(org1.id)))
        self.assert200(response)

        feed = feedparser.parse(response.data)
        self.assertEqual(len(feed.entries), 1)
        self.assertEqual(feed.entries[0].title, "Dataset Org1")

    @pytest.mark.options(DELAY_BEFORE_APPEARING_IN_RSS_FEED=0)
    def test_recent_feed_with_tag_filter(self):
        DatasetFactory(title="Tagged", tags=["transport"], resources=[ResourceFactory()])
        DatasetFactory(title="Not Tagged", tags=["other"], resources=[ResourceFactory()])

        response = self.get(url_for("api.recent_datasets_atom_feed", tag="transport"))
        self.assert200(response)

        feed = feedparser.parse(response.data)
        self.assertEqual(len(feed.entries), 1)
        self.assertEqual(feed.entries[0].title, "Tagged")

    @pytest.mark.options(DELAY_BEFORE_APPEARING_IN_RSS_FEED=0)
    def test_recent_feed_with_search_query(self):
        DatasetFactory(title="Transport public", resources=[ResourceFactory()])
        DatasetFactory(title="Environnement", resources=[ResourceFactory()])

        response = self.get(url_for("api.recent_datasets_atom_feed", q="transport"))
        self.assert200(response)

        feed = feedparser.parse(response.data)
        self.assertEqual(len(feed.entries), 1)
        self.assertEqual(feed.entries[0].title, "Transport public")

    @pytest.mark.options(DELAY_BEFORE_APPEARING_IN_RSS_FEED=0)
    def test_recent_feed_with_geozone_filter(self):
        paca, _, _ = create_geozones_fixtures()
        DatasetFactory(
            title="PACA Dataset",
            spatial=SpatialCoverageFactory(zones=[paca.id]),
            resources=[ResourceFactory()],
        )
        DatasetFactory(title="No Zone", resources=[ResourceFactory()])

        response = self.get(url_for("api.recent_datasets_atom_feed", geozone=paca.id))
        self.assert200(response)

        feed = feedparser.parse(response.data)
        self.assertEqual(len(feed.entries), 1)
        self.assertEqual(feed.entries[0].title, "PACA Dataset")

    @pytest.mark.options(DELAY_BEFORE_APPEARING_IN_RSS_FEED=0)
    def test_recent_feed_with_granularity_filter(self):
        DatasetFactory(
            title="Country Dataset",
            spatial=SpatialCoverageFactory(granularity="country"),
            resources=[ResourceFactory()],
        )
        DatasetFactory(title="No Granularity", resources=[ResourceFactory()])

        response = self.get(url_for("api.recent_datasets_atom_feed", granularity="country"))
        self.assert200(response)

        feed = feedparser.parse(response.data)
        self.assertEqual(len(feed.entries), 1)
        self.assertEqual(feed.entries[0].title, "Country Dataset")

    @pytest.mark.options(DELAY_BEFORE_APPEARING_IN_RSS_FEED=0)
    def test_recent_feed_with_schema_filter(self):
        DatasetFactory(
            title="Schema Dataset",
            resources=[ResourceFactory(schema={"name": "my-schema", "url": "https://example.org"})],
        )
        DatasetFactory(title="No Schema", resources=[ResourceFactory()])

        response = self.get(url_for("api.recent_datasets_atom_feed", schema="my-schema"))
        self.assert200(response)

        feed = feedparser.parse(response.data)
        self.assertEqual(len(feed.entries), 1)
        self.assertEqual(feed.entries[0].title, "Schema Dataset")

    @pytest.mark.options(DELAY_BEFORE_APPEARING_IN_RSS_FEED=0)
    def test_recent_feed_with_sort_by_last_update(self):
        response = self.get(url_for("api.recent_datasets_atom_feed", sort="-last_update"))
        self.assert200(response)


class DatasetBadgeAPITest(APITestCase):
    @classmethod
    def setUpClass(cls):
        cls.factory = badge_factory(Dataset)

    def setUp(self):
        self.login(AdminFactory())
        self.dataset = DatasetFactory(owner=UserFactory())

    def test_list(self):
        response = self.get(url_for("api.available_dataset_badges"))
        self.assertStatus(response, 200)
        self.assertEqual(len(response.json), len(Dataset.__badges__))
        for kind, label in Dataset.__badges__.items():
            self.assertIn(kind, response.json)
            self.assertEqual(response.json[kind], label)

    def test_list_excludes_hidden_badges(self):
        self.app.config["DATASET_HIDDEN_BADGES"] = ["inspire"]
        response = self.get(url_for("api.available_dataset_badges"))
        self.assertStatus(response, 200)
        self.assertNotIn("inspire", response.json)
        self.assertIn("hvd", response.json)

    def test_create(self):
        data = self.factory.as_dict()
        response = self.post(url_for("api.dataset_badges", dataset=self.dataset), data)
        self.assert201(response)
        self.dataset.reload()
        self.assertEqual(len(self.dataset.badges), 1)

    def test_create_same(self):
        data = self.factory.as_dict()
        self.post(url_for("api.dataset_badges", dataset=self.dataset), data)
        response = self.post(url_for("api.dataset_badges", dataset=self.dataset), data)
        self.assertStatus(response, 200)
        self.dataset.reload()
        self.assertEqual(len(self.dataset.badges), 1)

    def test_create_2nd(self):
        # Explicitely setting the kind to avoid collisions given the
        # small number of choices for kinds.
        kinds_keys = list(Dataset.__badges__)
        self.dataset.add_badge(kinds_keys[0])
        data = self.factory.as_dict()
        data["kind"] = kinds_keys[1]
        response = self.post(url_for("api.dataset_badges", dataset=self.dataset), data)
        self.assert201(response)
        self.dataset.reload()
        self.assertEqual(len(self.dataset.badges), 2)

    def test_delete(self):
        badge = self.factory()
        self.dataset.add_badge(badge.kind)
        response = self.delete(
            url_for("api.dataset_badge", dataset=self.dataset, badge_kind=str(badge.kind))
        )
        self.assertStatus(response, 204)
        self.dataset.reload()
        self.assertEqual(len(self.dataset.badges), 0)

    def test_create_unknown_kind(self):
        response = self.post(
            url_for("api.dataset_badges", dataset=self.dataset), {"kind": "doesnotexist"}
        )
        self.assert400(response)

    def test_delete_404(self):
        response = self.delete(
            url_for("api.dataset_badge", dataset=self.dataset, badge_kind=str(self.factory().kind))
        )
        self.assert404(response)


class DatasetResourceAPITest(APITestCase):
    def setUp(self):
        self.login()
        self.dataset = DatasetFactory(owner=self.user)

    def test_get(self):
        """It should fetch a resource from the API"""
        resource = ResourceFactory()
        dataset = DatasetFactory(resources=[resource])
        response = self.get(url_for("api.resource", dataset=dataset, rid=resource.id))
        self.assert200(response)
        data = json.loads(response.data)
        assert data["title"] == resource.title
        assert data["latest"] == resource.latest
        assert data["url"] == resource.url

    def test_create(self):
        data = ResourceFactory.as_dict()
        data["extras"] = {"extra:id": "id"}
        data["filetype"] = "remote"
        response = self.post(url_for("api.resources", dataset=self.dataset), data)
        self.assert201(response)
        self.dataset.reload()
        self.assertEqual(len(self.dataset.resources), 1)
        self.assertEqual(self.dataset.resources[0].extras, {"extra:id": "id"})

    def test_unallowed_create_filetype_file(self):
        initial_count = len(self.dataset.resources)
        data = ResourceFactory.as_dict()
        data["filetype"] = "file"  # to be explicit
        response = self.post(url_for("api.resources", dataset=self.dataset), data)
        self.assert400(response)
        assert "filetype" in response.json["errors"]
        self.dataset.reload()
        assert len(self.dataset.resources) == initial_count

    def test_creating_and_updating_resource_uuid(self):
        uuid_a = "c312cfb0-60f7-417c-9cf9-3d985196b22a"
        uuid_b = "e8262134-5ff0-4bd8-98bc-5db76bb27856"

        data = ResourceFactory.as_dict()
        data["filetype"] = "remote"
        data["id"] = uuid_a
        response = self.post(url_for("api.resources", dataset=self.dataset), data)
        self.assert201(response)
        self.assertNotEqual(response.json["id"], uuid_a)

        first_generated_uuid = response.json["id"]

        # Sending the same UUID twice doesn't change anything…
        data = ResourceFactory.as_dict()
        data["filetype"] = "remote"
        data["id"] = first_generated_uuid
        response = self.post(url_for("api.resources", dataset=self.dataset), data)
        self.assert201(response)
        self.assertNotEqual(response.json["id"], first_generated_uuid)

        # Cannot modify the ID of an existing resource
        data = response.json
        data["id"] = uuid_b
        response = self.put(
            url_for("api.resource", dataset=self.dataset, rid=first_generated_uuid),
            data,
        )
        self.assert200(response)
        self.assertEqual(response.json["id"], first_generated_uuid)

    def test_create_normalize_format(self):
        _format = " FORMAT "
        data = ResourceFactory.as_dict()
        data["filetype"] = "remote"
        data["format"] = _format
        response = self.post(url_for("api.resources", dataset=self.dataset), data)
        self.assert201(response)
        self.dataset.reload()
        self.assertEqual(self.dataset.resources[0].format, _format.strip().lower())

    def test_create_2nd(self):
        self.dataset.resources.append(ResourceFactory())
        self.dataset.save()

        data = ResourceFactory.as_dict()
        data["filetype"] = "remote"
        response = self.post(url_for("api.resources", dataset=self.dataset), data)
        self.assert201(response)
        self.dataset.reload()
        self.assertEqual(len(self.dataset.resources), 2)

    def test_create_with_list_returns_400(self):
        """It should return 400 when sending a list instead of a dict"""
        data = [ResourceFactory.as_dict(filetype="remote")]
        response = self.post(url_for("api.resources", dataset=self.dataset), data)
        self.assert400(response)

    def test_create_with_file(self):
        """It should create a resource from the API with a file"""
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        dataset = DatasetFactory(organization=org)
        response = self.post(
            url_for("api.upload_new_dataset_resource", dataset=dataset),
            {"file": (BytesIO(b"aaa"), "test.txt")},
            json=False,
        )
        self.assert201(response)
        data = json.loads(response.data)
        self.assertEqual(data["title"], "test.txt")
        self.assertEqual(data["filesize"], 3)
        self.assertEqual(data["mime"], "text/plain")
        self.assertEqual(data["checksum"]["type"], "sha1")
        self.assertEqual(data["checksum"]["value"], "7e240de74fb1ed08fa08d38063f6a6a91462a815")
        response = self.put(url_for("api.resource", dataset=dataset, rid=data["id"]), data)
        self.assert200(response)
        dataset.reload()
        self.assertEqual(len(dataset.resources), 1)
        self.assertTrue(dataset.resources[0].url.endswith("test.txt"))

    def test_uploads_of_the_same_file_name_at_the_same_second_get_their_own_file(self):
        user = self.login()
        dataset = DatasetFactory(owner=user)
        with patch("udata.core.dataset.api.datetime") as mock_datetime:
            mock_datetime.now.return_value = datetime(2026, 11, 26, 12, 0, 0, tzinfo=UTC)
            for content in (b"first", b"second"):
                response = self.post(
                    url_for("api.upload_new_dataset_resource", dataset=dataset),
                    {"file": (BytesIO(content), "data.csv")},
                    json=False,
                )
                self.assert201(response)

        dataset.reload()
        assert sorted(storages.resources.read(r.fs_filename) for r in dataset.resources) == [
            b"first",
            b"second",
        ]
        assert all(f"/{r.id}/" in r.fs_filename for r in dataset.resources)

    def test_create_with_compressed_file(self):
        """A compressed file is described as the archive it is, not as its content"""
        user = self.login()
        dataset = DatasetFactory(owner=user)
        response = self.post(
            url_for("api.upload_new_dataset_resource", dataset=dataset),
            {"file": (BytesIO(gzip.compress(b"a;b\n1;2\n")), "test.csv.gz")},
            json=False,
        )
        self.assert201(response)
        self.assertEqual(response.json["mime"], "application/gzip")

    def test_create_with_file_chunks(self):
        """It should create a resource from the API with a chunked file"""
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        dataset = DatasetFactory(organization=org)

        uuid = str(uuid4())
        parts = 4
        url = url_for("api.upload_new_dataset_resource", dataset=dataset)

        # Distinct chunk contents so the final checksum proves the combination order
        for i, chunk in enumerate([b"a", b"b", b"c", b"d"]):
            response = self.post(
                url,
                {
                    "file": (BytesIO(chunk), "blob"),
                    "uuid": uuid,
                    "filename": "test.txt",
                    "partindex": i,
                    "partbyteoffset": 0,
                    "totalfilesize": parts,
                    "totalparts": parts,
                    "chunksize": 1,
                },
                json=False,
            )

            self.assert200(response)
            assert response.json["success"]
            assert "filename" not in response.json
            assert "url" not in response.json
            assert "size" not in response.json
            assert "sha1" not in response.json
            assert "url" not in response.json

        response = self.post(
            url,
            {
                "uuid": uuid,
                "filename": "test.txt",
                "totalfilesize": parts,
                "totalparts": parts,
            },
            json=False,
        )
        self.assert201(response)
        data = json.loads(response.data)
        self.assertEqual(data["title"], "test.txt")
        self.assertEqual(data["filesize"], parts)
        self.assertEqual(data["mime"], "text/plain")
        # The sha1 of b"abcd" proves the chunks were combined in order
        self.assertEqual(data["checksum"]["type"], "sha1")
        self.assertEqual(data["checksum"]["value"], "81fe8bfe87576c3ecb22426f8e57847382917acf")
        self.assertEqual(list(storages.chunks.list_files()), [])

    def test_create_with_file_chunks_unauthorized_extension(self):
        """It should reject a chunked upload whose extension is not allowed"""
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        dataset = DatasetFactory(organization=org)

        uuid = str(uuid4())
        url = url_for("api.upload_new_dataset_resource", dataset=dataset)

        for i, chunk in enumerate([b"a", b"b"]):
            response = self.post(
                url,
                {
                    "file": (BytesIO(chunk), "blob"),
                    "uuid": uuid,
                    "filename": "test.exe",
                    "partindex": i,
                    "partbyteoffset": 0,
                    "totalfilesize": 2,
                    "totalparts": 2,
                    "chunksize": 1,
                },
                json=False,
            )
            self.assert200(response)

        response = self.post(
            url,
            {
                "uuid": uuid,
                "filename": "test.exe",
                "totalfilesize": 2,
                "totalparts": 2,
            },
            json=False,
        )

        self.assert400(response)
        self.assertIn("This file type is not allowed", response.json["message"])
        dataset.reload()
        self.assertEqual(dataset.resources, [])
        self.assertEqual(list(storages.resources.list_files()), [])
        # The parts outlive a failed combination so the upload can be retried:
        # they are dropped only once the file reached its destination.
        self.assertEqual(
            set(storages.chunks.list_files()),
            {chunk_filename(uuid, 0), chunk_filename(uuid, 1), chunk_filename(uuid, META)},
        )

    def test_create_with_file_chunk_bad_size(self):
        """It should reject a chunk whose size does not match chunksize"""
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        dataset = DatasetFactory(organization=org)

        response = self.post(
            url_for("api.upload_new_dataset_resource", dataset=dataset),
            {
                "file": (BytesIO(b"a"), "blob"),
                "uuid": str(uuid4()),
                "filename": "test.txt",
                "partindex": 0,
                "partbyteoffset": 0,
                "totalfilesize": 4,
                "totalparts": 4,
                "chunksize": 10,  # Does not match the 1-byte chunk
            },
            json=False,
        )

        self.assert400(response)
        self.assertFalse(response.json["success"])
        self.assertEqual(list(storages.chunks.list_files()), [])

    def test_create_with_file_missing_file(self):
        """It should return an error when no file is provided"""
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        dataset = DatasetFactory(organization=org)

        response = self.post(
            url_for("api.upload_new_dataset_resource", dataset=dataset),
            {"bad": (BytesIO(b"aaa"), "test.txt")},
            json=False,
        )

        self.assert400(response)
        self.assertFalse(response.json["success"])
        self.assertIn("error", response.json)

    def test_reorder(self):
        # Register an extra field in order to test
        # https://github.com/opendatateam/udata/issues/1794
        ResourceMixin.extras.register("my:register", BooleanField)
        self.dataset.resources = ResourceFactory.build_batch(3)
        self.dataset.resources[0].extras = {
            "my:register": True,
        }
        self.dataset.save()
        self.dataset.reload()  # Otherwise `last_modified` date is inaccurate.
        initial_last_modified = self.dataset.last_modified

        initial_order = [r.id for r in self.dataset.resources]
        expected_order = [{"id": str(id)} for id in reversed(initial_order)]

        response = self.put(url_for("api.resources", dataset=self.dataset), expected_order)
        self.assertStatus(response, 200)
        self.assertEqual(
            [str(r["id"]) for r in response.json], [str(r["id"]) for r in expected_order]
        )
        self.dataset.reload()
        self.assertEqual(
            [str(r.id) for r in self.dataset.resources], [str(r["id"]) for r in expected_order]
        )
        self.assertEqual(self.dataset.last_modified, initial_last_modified)

    def test_reorder_keeps_the_filetype_of_links_and_hosted_files(self):
        # cdata only sends the ids
        remote = ResourceFactory(filetype="remote")
        hosted = ResourceFactory()
        dataset = DatasetFactory(owner=self.user, resources=[remote, hosted])

        response = self.put(
            url_for("api.resources", dataset=dataset),
            [{"id": str(hosted.id)}, {"id": str(remote.id)}],
        )

        self.assert200(response)
        dataset.reload()
        assert [r.id for r in dataset.resources] == [hosted.id, remote.id]
        assert [r.filetype for r in dataset.resources] == ["file", "remote"]

    def test_invalid_reorder(self):
        self.dataset.resources = ResourceFactory.build_batch(3)
        self.dataset.save()

        initial_order = [r.id for r in self.dataset.resources]

        # Not enough resources
        wrong_order_not_enough_resources = initial_order[:2]
        response = self.put(
            url_for("api.resources", dataset=self.dataset), wrong_order_not_enough_resources
        )
        self.assertStatus(response, 400)
        self.assertEqual(
            response.json["message"], "All resources must be reordered, you provided 2 out of 3"
        )

        # Too many resources
        wrong_order_too_many_resources = initial_order + [str(uuid4())]
        response = self.put(
            url_for("api.resources", dataset=self.dataset), wrong_order_too_many_resources
        )
        self.assertStatus(response, 400)
        self.assertEqual(
            response.json["message"], "All resources must be reordered, you provided 4 out of 3"
        )

        # Duplicated resources
        wrong_order_duplicated_resources = [initial_order[0]] * 3
        response = self.put(
            url_for("api.resources", dataset=self.dataset), wrong_order_duplicated_resources
        )
        self.assertStatus(response, 400)
        self.assertEqual(
            response.json["message"],
            f"Resource ids must match existing ones in dataset, ie: { {str(r.id) for r in self.dataset.resources} }",
        )

        # Resources that don't belong to this dataset
        wrong_order_random_resources_id = [str(uuid4()) for _ in range(3)]
        response = self.put(
            url_for("api.resources", dataset=self.dataset), wrong_order_random_resources_id
        )
        self.assertStatus(response, 400)
        self.assertEqual(
            response.json["message"],
            f"Resource ids must match existing ones in dataset, ie: { {str(r.id) for r in self.dataset.resources} }",
        )

    def test_invalid_reorder_dict_without_id(self):
        """It should return 400 when dict in resources list has no 'id' key"""
        self.dataset.resources = ResourceFactory.build_batch(3)
        self.dataset.save()

        # Dict without 'id' key should fail gracefully, not raise KeyError
        wrong_order_dict_without_id = [{"title": "foo"}, {"title": "bar"}, {"title": "baz"}]
        response = self.put(
            url_for("api.resources", dataset=self.dataset), wrong_order_dict_without_id
        )
        self.assertStatus(response, 400)

    def test_invalid_reorder_reports_the_failing_resource(self):
        self.dataset.resources = ResourceFactory.build_batch(2, filetype="remote")
        self.dataset.save()
        first, second = self.dataset.resources

        response = self.put(
            url_for("api.resources", dataset=self.dataset),
            [{"id": str(first.id)}, {"id": str(second.id), "url": "not an url"}],
        )

        self.assert400(response)
        assert list(response.json["errors"]["resources"]) == ["1"]
        assert "url" in response.json["errors"]["resources"]["1"]
        assert response.json["message"].startswith("Invalid resource at index 1(")
        assert "ValidationError" not in response.json["message"]

    def test_reorder_ignores_the_protected_fields_of_a_hosted_file(self):
        resource = ResourceFactory(extras={"check:status": 200})
        self.dataset.resources = [resource]
        self.dataset.save()
        original_url = resource.url
        original_checksum = resource.checksum.value

        response = self.put(
            url_for("api.resources", dataset=self.dataset),
            [
                {
                    "id": str(resource.id),
                    "url": "https://evil.example.org/f.csv",
                    "checksum": {"type": "sha1", "value": "0" * 40},
                    "extras": {
                        "check:status": 500,
                        "analysis:parsing:parquet_url": "https://evil.example.org/f.parquet",
                    },
                }
            ],
        )

        self.assert200(response)
        self.dataset.reload()
        stored = self.dataset.resources[0]
        assert stored.url == original_url
        assert stored.checksum.value == original_checksum
        assert stored.extras == {"check:status": 200}

    def test_update_local(self):
        resource = ResourceFactory()
        self.dataset.resources.append(resource)
        self.dataset.save()
        data = {
            "title": faker.sentence(),
            "description": faker.text(),
            "url": faker.url(),
            "extras": {
                "extra:id": "id",
            },
        }
        response = self.put(
            url_for("api.resource", dataset=self.dataset, rid=str(resource.id)), data
        )
        self.assert200(response)
        self.dataset.reload()
        self.assertEqual(len(self.dataset.resources), 1)
        updated = self.dataset.resources[0]
        self.assertEqual(updated.title, data["title"])
        self.assertEqual(updated.description, data["description"])
        # Url should NOT have been updated as it is a hosted resource
        self.assertNotEqual(updated.url, data["url"])
        self.assertEqual(updated.extras, {"extra:id": "id"})

    def test_update_records_an_activity_naming_the_resource_and_the_changed_fields(self):
        """The recorded activity says which resource was touched, and how.

        Going through the endpoint on purpose: a PUT writes back every field of the
        resource, so this is what says the activity reports the edited ones rather than
        all of them.
        """
        resource = ResourceFactory(title="Original title", description="Original description")
        self.dataset.resources.append(resource)
        self.dataset.save()

        response = self.put(
            url_for("api.resource", dataset=self.dataset, rid=str(resource.id)),
            {
                "title": "New title",
                "description": resource.description,
                "url": resource.url,
                "filetype": resource.filetype,
            },
        )
        self.assert200(response)

        activity = UserUpdatedResource.objects.get(related_to=self.dataset)
        assert activity.changes == ["title"]
        assert activity.extras == {
            "resource_id": str(resource.id),
            "resource_title": "New title",
        }

    def test_update_activity_ignores_stale_hosted_file_metadata(self):
        """A client resending stale metadata of a hosted file does not show it as edited.

        Those fields are kept server-side (#2544), so the activity must not report them.
        """
        resource = ResourceFactory()
        dataset = DatasetFactory(owner=self.user, resources=[resource])

        response = self.put(
            url_for("api.resource", dataset=dataset, rid=str(resource.id)),
            {
                "title": "New title",
                "description": resource.description,
                "filetype": resource.filetype,
                "url": "https://stale.example.org/old.csv",
                "checksum": {"type": "sha1", "value": "stale-checksum"},
                "filesize": resource.filesize + 1,
                "mime": "application/stale",
            },
        )
        self.assert200(response)

        activity = UserUpdatedResource.objects.get(related_to=dataset)
        assert activity.changes == ["title"]

    def test_update_remote(self):
        resource = ResourceFactory()
        resource.filetype = "remote"
        self.dataset.resources.append(resource)
        self.dataset.save()
        data = {
            "title": faker.sentence(),
            "description": faker.text(),
            "url": faker.url(),
            "extras": {
                "extra:id": "id",
            },
        }
        response = self.put(
            url_for("api.resource", dataset=self.dataset, rid=str(resource.id)), data
        )
        self.assert200(response)
        self.dataset.reload()
        self.assertEqual(len(self.dataset.resources), 1)
        updated = self.dataset.resources[0]
        self.assertEqual(updated.title, data["title"])
        self.assertEqual(updated.description, data["description"])
        # Url should have been updated as it is a remote resource
        self.assertEqual(updated.url, data["url"])
        self.assertEqual(updated.extras, {"extra:id": "id"})

    def test_update_local_does_not_override_server_computed_fields(self):
        """A stale client payload must not override upload-computed fields of a hosted file

        Regression test: clients sending metadata fetched before a new file
        upload used to overwrite the fresh checksum with a stale one, leaving
        a checksum in database that does not match the hosted file.
        """
        resource = ResourceFactory(mime="text/csv", format="csv")
        original_checksum = resource.checksum.value
        original_filesize = resource.filesize
        original_url = resource.url
        original_mime = resource.mime
        original_format = resource.format
        self.dataset.resources.append(resource)
        self.dataset.save()
        data = {
            "title": faker.sentence(),
            "url": faker.url(),
            "checksum": {"type": "sha1", "value": "0" * 40},
            "filesize": original_filesize + 1,
            "mime": "application/pdf",
            "format": "pdf",
        }
        response = self.put(
            url_for("api.resource", dataset=self.dataset, rid=str(resource.id)), data
        )
        self.assert200(response)
        self.dataset.reload()
        updated = self.dataset.resources[0]
        self.assertEqual(updated.title, data["title"])
        self.assertEqual(updated.checksum.value, original_checksum)
        self.assertEqual(updated.filesize, original_filesize)
        self.assertEqual(updated.url, original_url)
        self.assertEqual(updated.mime, original_mime)
        self.assertEqual(updated.format, original_format)

    def test_update_local_cannot_remove_checksum(self):
        """Sending a null checksum must not remove the checksum of a hosted file"""
        resource = ResourceFactory()
        original_checksum = resource.checksum.value
        self.dataset.resources.append(resource)
        self.dataset.save()
        data = {
            "title": faker.sentence(),
            "url": resource.url,
            "checksum": None,
        }
        response = self.put(
            url_for("api.resource", dataset=self.dataset, rid=str(resource.id)), data
        )
        self.assert200(response)
        self.dataset.reload()
        self.assertEqual(self.dataset.resources[0].checksum.value, original_checksum)

    def test_update_remote_checksum(self):
        """Server-computed fields of a remote resource should remain editable by clients"""
        resource = ResourceFactory(filetype="remote", mime="text/csv", format="csv")
        self.dataset.resources.append(resource)
        self.dataset.save()
        data = {
            "title": faker.sentence(),
            "url": resource.url,
            "checksum": {"type": "sha1", "value": "0" * 40},
            "filesize": 42,
            "mime": "application/pdf",
            "format": "pdf",
        }
        response = self.put(
            url_for("api.resource", dataset=self.dataset, rid=str(resource.id)), data
        )
        self.assert200(response)
        self.dataset.reload()
        updated = self.dataset.resources[0]
        self.assertEqual(updated.checksum.value, "0" * 40)
        self.assertEqual(updated.filesize, 42)
        self.assertEqual(updated.mime, "application/pdf")
        self.assertEqual(updated.format, "pdf")

    def test_update_remote_empty_checksum_removes_it(self):
        resource = ResourceFactory(filetype="remote")
        self.dataset.resources.append(resource)
        self.dataset.save()

        response = self.put(
            url_for("api.resource", dataset=self.dataset, rid=str(resource.id)),
            {"checksum": {}},
        )

        self.assert200(response)
        assert response.json["checksum"] is None
        self.dataset.reload()
        assert self.dataset.resources[0].checksum is None

    def test_update_remote_can_remove_checksum(self):
        """Sending a null checksum should remove the checksum of a remote resource"""
        resource = ResourceFactory(filetype="remote")
        self.assertIsNotNone(resource.checksum)
        self.dataset.resources.append(resource)
        self.dataset.save()
        data = {
            "title": faker.sentence(),
            "url": resource.url,
            "checksum": None,
        }
        response = self.put(
            url_for("api.resource", dataset=self.dataset, rid=str(resource.id)), data
        )
        self.assert200(response)
        self.dataset.reload()
        self.assertIsNone(self.dataset.resources[0].checksum)

    def test_update_null_type_is_refused(self):
        """A null type is refused, as it was before resources were written through `patch()`.

        Kept for compatibility with the resource forms, which answered 400 here: without
        a check, MongoEngine replaces the `None` with the field default (`main`) before
        `required` is checked, and the resource would silently change type.
        """
        resource = ResourceFactory(filetype="remote", type="documentation")
        self.dataset.resources.append(resource)
        self.dataset.save()

        response = self.put(
            url_for("api.resource", dataset=self.dataset, rid=str(resource.id)),
            {"type": None},
        )

        self.assert400(response)
        assert "type" in response.json["errors"]
        self.dataset.reload()
        assert self.dataset.resources[0].type == "documentation"

    def test_cannot_update_resource_filetype(self):
        user = self.login()
        resource = ResourceFactory(filetype="file")
        dataset = DatasetFactory(owner=user, resources=[resource])

        data = {
            "filetype": "remote",
            "url": faker.url(),
        }
        response = self.put(url_for("api.resource", dataset=dataset, rid=str(resource.id)), data)
        self.assert400(response)

        dataset.reload()
        self.assertEqual(dataset.resources[0].filetype, "file")

    def test_create_without_type_is_other(self):
        data = ResourceFactory.as_dict()
        data["filetype"] = "remote"
        del data["type"]
        response = self.post(url_for("api.resources", dataset=self.dataset), data)
        self.assert201(response)
        self.dataset.reload()
        assert self.dataset.resources[0].type == "other"

    def test_create_without_title(self):
        data = ResourceFactory.as_dict()
        data["filetype"] = "remote"
        del data["title"]
        response = self.post(url_for("api.resources", dataset=self.dataset), data)
        self.assert400(response)
        assert "title" in response.json["errors"]
        self.dataset.reload()
        assert self.dataset.resources == []

    def test_create_with_too_long_title(self):
        data = ResourceFactory.as_dict()
        data["filetype"] = "remote"
        data["title"] = "a" * (TITLE_SIZE_LIMIT + 1)
        response = self.post(url_for("api.resources", dataset=self.dataset), data)
        self.assert400(response)
        assert "title" in response.json["errors"]

    def test_create_with_too_long_description(self):
        data = ResourceFactory.as_dict()
        data["filetype"] = "remote"
        data["description"] = "a" * (DESCRIPTION_SIZE_LIMIT + 1)
        response = self.post(url_for("api.resources", dataset=self.dataset), data)
        self.assert400(response)
        assert "description" in response.json["errors"]

    def test_create_with_invalid_url(self):
        data = ResourceFactory.as_dict()
        data["filetype"] = "remote"
        data["url"] = "not an url"
        response = self.post(url_for("api.resources", dataset=self.dataset), data)
        self.assert400(response)
        assert "url" in response.json["errors"]

    def test_create_checksum_without_type_is_sha1(self):
        data = ResourceFactory.as_dict()
        data["filetype"] = "remote"
        data["checksum"] = {"value": "0" * 40}
        response = self.post(url_for("api.resources", dataset=self.dataset), data)
        self.assert201(response)
        self.dataset.reload()
        assert self.dataset.resources[0].checksum.type == "sha1"
        assert self.dataset.resources[0].checksum.value == "0" * 40

    def test_update_checksum_without_type_keeps_the_stored_type(self):
        resource = ResourceFactory(filetype="remote", checksum=Checksum(type="md5", value="0" * 32))
        self.dataset.resources.append(resource)
        self.dataset.save()

        response = self.put(
            url_for("api.resource", dataset=self.dataset, rid=str(resource.id)),
            {"checksum": {"value": "1" * 32}},
        )

        self.assert200(response)
        self.dataset.reload()
        assert self.dataset.resources[0].checksum.type == "md5"
        assert self.dataset.resources[0].checksum.value == "1" * 32

    def test_update_null_checksum_type_is_refused(self):
        resource = ResourceFactory(filetype="remote", checksum=Checksum(type="md5", value="0" * 32))
        self.dataset.resources.append(resource)
        self.dataset.save()

        response = self.put(
            url_for("api.resource", dataset=self.dataset, rid=str(resource.id)),
            {"checksum": {"type": None, "value": "1" * 32}},
        )

        self.assert400(response)
        assert "checksum" in response.json["errors"]
        self.dataset.reload()
        assert self.dataset.resources[0].checksum.type == "md5"

    def test_create_with_reserved_extras_drops_them(self):
        data = ResourceFactory.as_dict()
        data["filetype"] = "remote"
        data["extras"] = {
            "check:available": True,
            "analysis:parsing:parquet_url": "https://evil.example.org/f.parquet",
            "my:extra": "kept",
        }
        response = self.post(url_for("api.resources", dataset=self.dataset), data)
        self.assert201(response)
        self.dataset.reload()
        assert self.dataset.resources[0].extras == {"my:extra": "kept"}

    def test_create_with_a_non_string_format(self):
        data = ResourceFactory.as_dict()
        data["filetype"] = "remote"
        data["format"] = 5
        response = self.post(url_for("api.resources", dataset=self.dataset), data)
        self.assert400(response)
        assert "format" in response.json["errors"]

    def test_update_normalize_format(self):
        resource = ResourceFactory(filetype="remote")
        self.dataset.resources.append(resource)
        self.dataset.save()
        response = self.put(
            url_for("api.resource", dataset=self.dataset, rid=str(resource.id)),
            {"format": " CSV "},
        )
        self.assert200(response)
        self.dataset.reload()
        assert self.dataset.resources[0].format == "csv"

    @pytest.mark.options(SCHEMA_CATALOG_URL="https://example.com/schemas")
    @requests_mock.Mocker(kw="rmock")
    def test_update_with_a_schema_unknown_to_the_catalog(self, rmock):
        rmock.get("https://example.com/schemas", json=ResourceSchemaMockData.get_mock_data())
        resource = ResourceFactory(filetype="remote")
        self.dataset.resources.append(resource)
        self.dataset.save()

        response = self.put(
            url_for("api.resource", dataset=self.dataset, rid=str(resource.id)),
            {"schema": {"name": "unknown-schema"}},
        )
        self.assert400(response)
        assert "schema" in response.json["errors"]

        response = self.put(
            url_for("api.resource", dataset=self.dataset, rid=str(resource.id)),
            {"schema": {"name": "etalab/schema-irve-statique", "version": "2.2.0"}},
        )
        self.assert200(response)
        self.dataset.reload()
        assert self.dataset.resources[0].schema.name == "etalab/schema-irve-statique"
        assert self.dataset.resources[0].schema.version == "2.2.0"

    def test_update_ignores_reserved_extra(self):
        resource = ResourceFactory(filetype="remote", extras={"check:status": 200})
        self.dataset.resources.append(resource)
        self.dataset.save()

        response = self.put(
            url_for("api.resource", dataset=self.dataset, rid=str(resource.id)),
            {"extras": {"analysis:parsing:parquet_url": "https://example.org/f.parquet"}},
        )

        self.assert200(response)
        self.dataset.reload()
        # The forged reserved key is dropped, the stored one is kept although omitted.
        assert self.dataset.resources[0].extras == {"check:status": 200}

    def test_update_null_extras_keeps_reserved_extra(self):
        resource = ResourceFactory(
            filetype="remote", extras={"check:status": 200, "my:extra": "value"}
        )
        self.dataset.resources.append(resource)
        self.dataset.save()

        response = self.put(
            url_for("api.resource", dataset=self.dataset, rid=str(resource.id)),
            {"extras": None},
        )

        self.assert200(response)
        self.dataset.reload()
        assert self.dataset.resources[0].extras == {"check:status": 200}

    def test_update_with_a_non_string_title(self):
        resource = ResourceFactory(filetype="remote")
        self.dataset.resources.append(resource)
        self.dataset.save()

        response = self.put(
            url_for("api.resource", dataset=self.dataset, rid=str(resource.id)),
            {"title": 12345},
        )

        self.assert400(response)
        assert "title" in response.json["errors"]

    def test_update_empty_schema_clears_it(self):
        resource = ResourceFactory(filetype="remote", schema={"url": "https://example.org/s"})
        self.dataset.resources.append(resource)
        self.dataset.save()

        response = self.put(
            url_for("api.resource", dataset=self.dataset, rid=str(resource.id)),
            {"schema": {}},
        )

        self.assert200(response)
        assert response.json["schema"] is None
        self.dataset.reload()
        assert self.dataset.resources[0].schema is None

    def test_update_as_admin_writes_reserved_extra(self):
        self.login(AdminFactory())
        resource = ResourceFactory(filetype="remote", extras={"check:status": 200})
        self.dataset.resources.append(resource)
        self.dataset.save()

        response = self.put(
            url_for("api.resource", dataset=self.dataset, rid=str(resource.id)),
            {"extras": {"check:date": "2024-04-14T08:42:00"}},
        )

        self.assert200(response)
        self.dataset.reload()
        assert self.dataset.resources[0].extras == {"check:date": datetime(2024, 4, 14, 8, 42)}

    def test_update_as_admin_parses_string_extras_as_their_registered_type(self):
        self.login(AdminFactory())
        resource = ResourceFactory(filetype="remote")
        self.dataset.resources.append(resource)
        self.dataset.save()

        response = self.put(
            url_for("api.resource", dataset=self.dataset, rid=str(resource.id)),
            {
                "extras": {
                    "check:available": "false",
                    "check:status": "200",
                    "apidocUrl": " https://example.org/doc ",
                }
            },
        )

        self.assert200(response)
        self.dataset.reload()
        assert self.dataset.resources[0].extras == {
            "check:available": False,
            "check:status": 200,
            "apidocUrl": "https://example.org/doc",
        }

    def test_update_as_admin_reads_a_boolean_extra_as_a_boolean_field(self):
        self.login(AdminFactory())
        resource = ResourceFactory(filetype="remote")
        self.dataset.resources.append(resource)
        self.dataset.save()
        url = url_for("api.resource", dataset=self.dataset, rid=str(resource.id))

        for value, expected in ((1, True), (0, False), ("True", True), ("False", False)):
            self.assert200(self.put(url, {"extras": {"check:available": value}}))
            self.dataset.reload()
            assert self.dataset.resources[0].extras["check:available"] is expected

        for value in (2, "0", "no", "", None, []):
            response = self.put(url, {"extras": {"check:available": value}})
            self.assert400(response)
            assert "extras" in response.json["errors"]

    def test_update_as_admin_with_an_invalid_registered_extra_names_the_value(self):
        self.login(AdminFactory())
        resource = ResourceFactory(filetype="remote")
        self.dataset.resources.append(resource)
        self.dataset.save()

        for key, value in [
            ("check:date", "garbage"),
            ("check:date", "9" * 30),
            ("check:status", "garbage"),
            ("check:status", ["garbage"]),
            ("apidocUrl", 424242),
        ]:
            response = self.put(
                url_for("api.resource", dataset=self.dataset, rid=str(resource.id)),
                {"extras": {key: value}},
            )

            self.assert400(response)
            assert str(value) in response.json["errors"]["extras"][key]

    def test_reorder_cannot_turn_remote_resource_into_file(self):
        """A remote link must not be turned into a hosted file without any upload"""
        resource = ResourceFactory(filetype="remote", format="url")
        dataset = DatasetFactory(owner=self.user, resources=[resource])
        data = [
            {
                "id": str(resource.id),
                "title": resource.title,
                "url": resource.url,
                "filetype": "file",
                "format": "pdf",
                "mime": "application/pdf",
                "filesize": 123456,
            }
        ]
        response = self.put(url_for("api.resources", dataset=dataset), data)
        self.assert400(response)
        assert "filetype" in response.json["errors"]["resources"]["0"]
        dataset.reload()
        self.assertEqual(dataset.resources[0].filetype, "remote")
        self.assertEqual(dataset.resources[0].format, "url")

    def test_upload_turns_remote_resource_into_hosted_file(self):
        """Uploading a file onto a remote resource, then saving its metadata, hosts it"""
        resource = ResourceFactory(filetype="remote", format="url")
        dataset = DatasetFactory(owner=self.user, resources=[resource])
        response = self.post(
            url_for("api.upload_dataset_resource", dataset=dataset, rid=str(resource.id)),
            {"file": (BytesIO(b"aaa"), "test.txt")},
            json=False,
        )
        self.assert200(response)
        data = {"title": "new title", "filetype": "file"}
        response = self.put(url_for("api.resource", dataset=dataset, rid=str(resource.id)), data)
        self.assert200(response)
        dataset.reload()
        updated = dataset.resources[0]
        self.assertEqual(updated.filetype, "file")
        self.assertEqual(updated.title, "new title")
        self.assertIsNotNone(updated.fs_filename)
        self.assertTrue(updated.url.endswith("test.txt"))

    def test_bulk_update(self):
        resources = ResourceFactory.build_batch(2)
        self.dataset.resources.extend(resources)
        self.dataset.save()
        ids = [r.id for r in self.dataset.resources]
        data = [
            {
                "id": str(id),
                "title": faker.sentence(),
                "description": faker.text(),
            }
            for id in ids
        ]
        response = self.put(url_for("api.resources", dataset=self.dataset), data)
        self.assert200(response)
        self.dataset.reload()
        self.assertEqual(len(self.dataset.resources), 2)
        for idx, id in enumerate(ids):
            resource = self.dataset.resources[idx]
            rdata = data[idx]
            self.assertEqual(str(resource.id), rdata["id"])
            self.assertEqual(resource.title, rdata["title"])
            self.assertEqual(resource.description, rdata["description"])
            self.assertIsNotNone(resource.url)

    def test_update_404(self):
        data = {
            "title": faker.sentence(),
            "description": faker.text(),
            "url": faker.url(),
        }
        response = self.put(
            url_for("api.resource", dataset=self.dataset, rid=str(ResourceFactory().id)), data
        )
        self.assert404(response)

    def test_update_with_file(self):
        """It should update a resource from the API with a file"""
        user = self.login()
        resource = ResourceFactory()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        dataset = DatasetFactory(resources=[resource], organization=org)
        response = self.post(
            url_for("api.upload_dataset_resource", dataset=dataset, rid=resource.id),
            {"file": (BytesIO(b"aaa"), "test.txt")},
            json=False,
        )
        self.assert200(response)
        data = json.loads(response.data)
        self.assertEqual(data["title"], "test.txt")
        response = self.put(url_for("api.resource", dataset=dataset, rid=data["id"]), data)
        self.assert200(response)
        dataset.reload()
        self.assertEqual(len(dataset.resources), 1)
        self.assertTrue(dataset.resources[0].url.endswith("test.txt"))

    def test_create_with_file_and_metadata(self):
        """The metadata sent with the file are saved with it, once"""
        response = self.post(
            url_for("api.upload_new_dataset_resource", dataset=self.dataset),
            {
                "file": (BytesIO(b"aaa"), "comptes.csv"),
                "metadata": json.dumps(
                    {
                        "title": "Comptes 2025",
                        "description": "Les comptes de l'année",
                        "type": "main",
                        "filetype": "file",
                        "checksum": None,
                        "schema": None,
                        # Computed from the file: ignored
                        "url": "https://example.org/other.csv",
                        "filesize": 1,
                    }
                ),
            },
            json=False,
        )
        self.assert201(response)

        self.dataset.reload()
        [resource] = self.dataset.resources
        assert resource.title == "Comptes 2025"
        assert resource.description == "Les comptes de l'année"
        assert resource.type == "main"
        assert resource.filetype == "file"
        assert resource.url.endswith("comptes.csv")
        assert resource.filesize == 3
        assert response.json["title"] == "Comptes 2025"
        activity = UserAddedResourceToDataset.objects.get(related_to=self.dataset)
        assert activity.extras["resource_title"] == "Comptes 2025"
        assert UserUpdatedResource.objects(related_to=self.dataset).count() == 0

    def test_create_with_file_chunks_and_metadata(self):
        """The metadata of a chunked upload are sent with the request assembling it"""
        uuid = str(uuid4())
        url = url_for("api.upload_new_dataset_resource", dataset=self.dataset)
        for i, chunk in enumerate([b"a", b"b"]):
            response = self.post(
                url,
                {
                    "file": (BytesIO(chunk), "blob"),
                    "uuid": uuid,
                    "filename": "comptes.csv",
                    "partindex": i,
                    "totalparts": 2,
                    "chunksize": 1,
                },
                json=False,
            )
            self.assert200(response)

        response = self.post(
            url,
            {
                "uuid": uuid,
                "filename": "comptes.csv",
                "totalparts": 2,
                "metadata": json.dumps({"title": "Comptes 2025", "filetype": "file"}),
            },
            json=False,
        )
        self.assert201(response)

        self.dataset.reload()
        [resource] = self.dataset.resources
        assert resource.title == "Comptes 2025"
        assert resource.filesize == 2

    def test_create_with_file_and_invalid_metadata(self):
        """Invalid metadata create nothing and leave no file behind"""
        response = self.post(
            url_for("api.upload_new_dataset_resource", dataset=self.dataset),
            {
                "file": (BytesIO(b"aaa"), "comptes.csv"),
                "metadata": json.dumps({"title": "", "filetype": "file"}),
            },
            json=False,
        )
        self.assert400(response)
        assert "title" in response.json["errors"]

        self.dataset.reload()
        assert self.dataset.resources == []
        assert list(storages.resources.list_files()) == []

    def test_upload_ignores_the_file_fields_of_its_metadata(self):
        """The fields computed from the file are ignored, even invalid"""
        response = self.post(
            url_for("api.upload_new_dataset_resource", dataset=self.dataset),
            {
                "file": (BytesIO(b"aaa"), "comptes.csv"),
                "metadata": json.dumps(
                    {
                        "title": "Comptes 2025",
                        "url": "",
                        "filesize": "abc",
                        "checksum": {"type": "sha1"},
                        "mime": "text/html",
                        "format": "pdf",
                    }
                ),
            },
            json=False,
        )
        self.assert201(response)

        self.dataset.reload()
        [resource] = self.dataset.resources
        assert resource.url.endswith("comptes.csv")
        assert resource.filesize == 3
        assert resource.checksum.value == "7e240de74fb1ed08fa08d38063f6a6a91462a815"
        assert resource.mime == "text/csv"
        assert resource.format == "csv"

    def test_upload_with_metadata_of_a_remote_resource(self):
        """An upload says it makes a hosted file, before storing anything"""
        remote = ResourceFactory(filetype="remote")
        self.dataset.add_resource(remote)
        community_remote = CommunityResourceFactory(
            dataset=self.dataset, owner=self.user, filetype="remote"
        )
        for url in (
            url_for("api.upload_new_dataset_resource", dataset=self.dataset),
            url_for("api.upload_dataset_resource", dataset=self.dataset, rid=str(remote.id)),
            url_for("api.upload_new_community_resource", dataset=self.dataset),
            url_for("api.upload_community_resource", community=community_remote),
        ):
            with patch.object(api_module, "handle_upload") as store_upload:
                response = self.post(
                    url,
                    {
                        "file": (BytesIO(b"aaa"), "comptes.csv"),
                        "metadata": json.dumps({"title": "Comptes 2025", "filetype": "remote"}),
                    },
                    json=False,
                )
            self.assert400(response)
            assert response.json["errors"] == {
                "filetype": (
                    "Un upload crée toujours un fichier hébergé : filetype ne peut valoir que 'file'"
                )
            }
            store_upload.assert_not_called()

    def test_create_with_file_and_metadata_without_title(self):
        """The file name stays the title of a new resource when the metadata give none"""
        response = self.post(
            url_for("api.upload_new_dataset_resource", dataset=self.dataset),
            {
                "file": (BytesIO(b"aaa"), "comptes.csv"),
                "metadata": json.dumps({"description": "Les comptes"}),
            },
            json=False,
        )
        self.assert201(response)

        self.dataset.reload()
        [resource] = self.dataset.resources
        assert resource.title == "comptes.csv"
        assert resource.description == "Les comptes"

    @pytest.mark.options(ALLOWED_RESOURCES_EXTENSIONS=["html"])
    def test_upload_of_html_leaves_no_file(self):
        response = self.post(
            url_for("api.upload_new_dataset_resource", dataset=self.dataset),
            {"file": (BytesIO(b"<!DOCTYPE html><html><body>x</body></html>"), "page.html")},
            json=False,
        )
        self.assertStatus(response, 415)
        assert list(storages.resources.list_files()) == []

    def test_upload_keeps_the_file_of_a_saved_resource_when_a_later_step_fails(self):
        """A failure after the resource is saved (a signal receiver, the task broker)
        must not delete the file it now references"""

        def failing_receiver(*args, **kwargs):
            raise RuntimeError("broker unavailable")

        with Dataset.on_resource_added.connected_to(failing_receiver):
            response = self.post(
                url_for("api.upload_new_dataset_resource", dataset=self.dataset),
                {"file": (BytesIO(b"aaa"), "comptes.csv")},
                json=False,
            )
        self.assertStatus(response, 500)

        self.dataset.reload()
        [resource] = self.dataset.resources
        assert storages.resources.read(resource.fs_filename) == b"aaa"

    def test_reupload_keeps_the_file_of_a_saved_resource_when_a_later_step_fails(self):
        resource = self._hosted_resource("comptes.csv")

        def failing_receiver(*args, **kwargs):
            raise RuntimeError("broker unavailable")

        with Dataset.on_resource_updated.connected_to(failing_receiver):
            response = self.post(
                url_for("api.upload_dataset_resource", dataset=self.dataset, rid=str(resource.id)),
                {"file": (BytesIO(b"bbb"), "comptes-corriges.csv")},
                json=False,
            )
        self.assertStatus(response, 500)

        self.dataset.reload()
        [updated] = self.dataset.resources
        assert updated.fs_filename != resource.fs_filename
        assert storages.resources.read(updated.fs_filename) == b"bbb"

    def test_reupload_succeeds_when_the_replaced_file_cannot_be_deleted(self):
        """The resource already references its new file: answering an error would make
        the client send it again"""
        resource = self._hosted_resource("comptes.csv")

        with patch.object(storages.resources, "delete", side_effect=OSError("storage down")):
            response = self.post(
                url_for("api.upload_dataset_resource", dataset=self.dataset, rid=str(resource.id)),
                {"file": (BytesIO(b"bbb"), "comptes-corriges.csv")},
                json=False,
            )
        self.assert200(response)

        self.dataset.reload()
        [updated] = self.dataset.resources
        assert storages.resources.read(updated.fs_filename) == b"bbb"

    def test_reupload_with_metadata_turns_a_remote_resource_into_a_hosted_file(self):
        """A client sending back the link it read gets the hosted file, with its metadata"""
        remote = ResourceFactory(filetype="remote", url="https://example.org/old.csv", format="url")
        self.dataset.add_resource(remote)
        response = self.post(
            url_for("api.upload_dataset_resource", dataset=self.dataset, rid=str(remote.id)),
            {
                "file": (BytesIO(b"aaa"), "comptes.csv"),
                "metadata": json.dumps(
                    {
                        "title": "Comptes 2025",
                        "filetype": "file",
                        "url": "https://example.org/old.csv",
                        "format": "url",
                    }
                ),
            },
            json=False,
        )
        self.assert200(response)

        self.dataset.reload()
        [resource] = self.dataset.resources
        assert resource.filetype == "file"
        assert resource.title == "Comptes 2025"
        assert resource.format == "csv"
        assert resource.url.endswith("comptes.csv")

    def test_create_with_metadata_sent_as_a_file(self):
        """A browser Blob or a `curl -F metadata=@…` sends the metadata as a file part"""
        response = self.post(
            url_for("api.upload_new_dataset_resource", dataset=self.dataset),
            {
                "file": (BytesIO(b"aaa"), "comptes.csv"),
                "metadata": (BytesIO(json.dumps({"title": "Comptes 2025"}).encode()), "blob"),
            },
            json=False,
        )
        self.assert400(response)
        assert "metadata" in response.json["errors"]

        self.dataset.reload()
        assert self.dataset.resources == []
        assert list(storages.resources.list_files()) == []

    def test_create_with_file_and_metadata_not_a_json_object(self):
        for metadata in ("not json", json.dumps(["title"]), "[" * 100_000):
            response = self.post(
                url_for("api.upload_new_dataset_resource", dataset=self.dataset),
                {"file": (BytesIO(b"aaa"), "comptes.csv"), "metadata": metadata},
                json=False,
            )
            self.assert400(response)
            assert "metadata" in response.json["errors"]

        self.dataset.reload()
        assert self.dataset.resources == []
        assert list(storages.resources.list_files()) == []

    def test_file_update_with_metadata(self):
        """Re-uploading with metadata keeps them, and records a single change"""
        resource = ResourceFactory(title="Comptes 2025", format="csv", filesize=1024)
        dataset = DatasetFactory(owner=self.user, resources=[resource])

        response = self.post(
            url_for("api.upload_dataset_resource", dataset=dataset, rid=str(resource.id)),
            {
                "file": (BytesIO(b"aaa"), "comptes.csv"),
                "metadata": json.dumps(
                    {"title": "Comptes 2025", "description": "Corrigés", "filetype": "file"}
                ),
            },
            json=False,
        )
        self.assert200(response)

        dataset.reload()
        [updated] = dataset.resources
        assert updated.id == resource.id
        assert updated.title == "Comptes 2025"
        assert updated.description == "Corrigés"
        assert updated.url.endswith("comptes.csv")
        activity = UserUpdatedResource.objects.get(related_to=dataset)
        assert "title" not in activity.changes
        assert "description" in activity.changes
        assert activity.extras["resource_title"] == "Comptes 2025"

    def test_file_update_with_metadata_without_title(self):
        """Metadata without a title keep the current one, as the update does"""
        resource = ResourceFactory(title="Comptes 2025")
        dataset = DatasetFactory(owner=self.user, resources=[resource])

        response = self.post(
            url_for("api.upload_dataset_resource", dataset=dataset, rid=str(resource.id)),
            {
                "file": (BytesIO(b"aaa"), "comptes.csv"),
                "metadata": json.dumps({"description": "Corrigés"}),
            },
            json=False,
        )
        self.assert200(response)

        dataset.reload()
        [updated] = dataset.resources
        assert updated.title == "Comptes 2025"
        assert updated.description == "Corrigés"

    def test_file_update_with_invalid_metadata(self):
        """Invalid metadata leave the resource and its current file untouched"""
        upload_url = url_for(
            "api.upload_dataset_resource",
            dataset=self.dataset,
            rid=str(self._hosted_resource("comptes.csv").id),
        )

        response = self.post(
            upload_url,
            {
                "file": (BytesIO(b"bbb"), "comptes-corriges.csv"),
                "metadata": json.dumps({"title": "", "filetype": "file"}),
            },
            json=False,
        )
        self.assert400(response)

        self.dataset.reload()
        [resource] = self.dataset.resources
        assert resource.title == "comptes.csv"
        assert storages.resources.read(resource.fs_filename) == b"aaa"
        assert list(storages.resources.list_files()) == [resource.fs_filename]

    def _hosted_resource(self, filename: str) -> Resource:
        response = self.post(
            url_for("api.upload_new_dataset_resource", dataset=self.dataset),
            {"file": (BytesIO(b"aaa"), filename)},
            json=False,
        )
        self.assert201(response)
        self.dataset.reload()
        return self.dataset.resources[0]

    def test_file_update_records_the_new_file_metadata_as_changed(self):
        """Re-uploading reports what describes the new file, not its storage key."""
        # Pin filesize: the factory draws a random int, which can equal the 3 bytes uploaded below.
        resource = ResourceFactory(format="csv", mime="text/csv", filesize=1024)
        dataset = DatasetFactory(owner=self.user, resources=[resource])

        response = self.post(
            url_for("api.upload_dataset_resource", dataset=dataset, rid=str(resource.id)),
            {"file": (BytesIO(b"aaa"), "test.txt")},
            json=False,
        )
        self.assert200(response)

        activity = UserUpdatedResource.objects.get(related_to=dataset)
        assert sorted(activity.changes) == sorted(
            ["title", "url", "checksum", "filesize", "mime", "format"]
        )

    def test_file_update_old_file_deletion(self):
        """It should update a resource's file and delete the old one"""
        resource = ResourceFactory()
        self.dataset.resources.append(resource)
        self.dataset.save()

        upload_response = self.post(
            url_for("api.upload_dataset_resource", dataset=self.dataset, rid=str(resource.id)),
            {"file": (BytesIO(b"aaa"), "test.txt")},
            json=False,
        )

        data = json.loads(upload_response.data)
        self.assertEqual(data["title"], "test.txt")

        upload_response = self.post(
            url_for("api.upload_dataset_resource", dataset=self.dataset, rid=str(resource.id)),
            {"file": (BytesIO(b"aaa"), "test_update.txt")},
            json=False,
        )

        data = json.loads(upload_response.data)
        self.assertEqual(data["title"], "test-update.txt")

        resource_strorage = list(storages.resources.list_files())
        self.assertEqual(len(resource_strorage), 1)
        self.assertEqual(resource_strorage[0][-15:], "test-update.txt")

    def test_delete(self):
        resource = ResourceFactory()
        self.dataset.resources.append(resource)
        self.dataset.save()
        upload_response = self.post(
            url_for("api.upload_dataset_resource", dataset=self.dataset, rid=str(resource.id)),
            {"file": (BytesIO(b"aaa"), "test.txt")},
            json=False,
        )

        data = json.loads(upload_response.data)
        self.assertEqual(data["title"], "test.txt")

        response = self.delete(url_for("api.resource", dataset=self.dataset, rid=str(resource.id)))

        self.assertStatus(response, 204)
        self.dataset.reload()
        self.assertEqual(len(self.dataset.resources), 0)
        self.assertEqual(list(storages.resources.list_files()), [])

    def test_delete_404(self):
        response = self.delete(
            url_for("api.resource", dataset=self.dataset, rid=str(ResourceFactory().id))
        )
        self.assert404(response)

    def test_resource_redirect_success(self):
        """It should redirect to the resource URL"""
        resource = ResourceFactory(url="https://example.com/data.csv")
        DatasetFactory(resources=[resource])

        response = self.get(
            url_for("api.resource_redirect", id=resource.id), follow_redirects=False
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, "https://example.com/data.csv")

    def test_resource_redirect_ignores_ambiguous_id(self):
        """A duplicated resource id resolves to nothing rather than to an arbitrary dataset

        Nothing enforces the uniqueness of resource ids across datasets (they are
        embedded documents), so the global lookup has to fail closed. The duplication is
        reported as an error since no API path should be able to produce it.
        """
        shared_id = uuid4()
        DatasetFactory(resources=[ResourceFactory(id=shared_id)])
        DatasetFactory(resources=[ResourceFactory(id=shared_id)])

        with self.assertLogs("udata.core.dataset.models", level="ERROR") as logs:
            response = self.get(
                url_for("api.resource_redirect", id=shared_id), follow_redirects=False
            )
        self.assert404(response)
        self.assertIn(str(shared_id), logs.output[0])

        response = self.get(url_for("apiv2.resource", rid=shared_id))
        self.assert404(response)

    def test_follow_dataset(self):
        """It should follow a dataset on POST"""
        user = self.login()
        to_follow = DatasetFactory()

        response = self.post(url_for("api.dataset_followers", id=to_follow.id))
        self.assert201(response)

        to_follow.count_followers()
        self.assertEqual(to_follow.get_metrics()["followers"], 1)

        self.assertEqual(Follow.objects.following(to_follow).count(), 0)
        self.assertEqual(Follow.objects.followers(to_follow).count(), 1)
        follow = Follow.objects.followers(to_follow).first()
        self.assertIsInstance(follow.following, Dataset)
        self.assertEqual(Follow.objects.following(user).count(), 1)
        self.assertEqual(Follow.objects.followers(user).count(), 0)

    def test_unfollow_dataset(self):
        """It should unfollow the dataset on DELETE"""
        user = self.login()
        to_follow = DatasetFactory()
        Follow.objects.create(follower=user, following=to_follow)

        response = self.delete(url_for("api.dataset_followers", id=to_follow.id))
        self.assert200(response)

        nb_followers = Follow.objects.followers(to_follow).count()

        self.assertEqual(response.json["followers"], nb_followers)

        self.assertEqual(Follow.objects.following(to_follow).count(), 0)
        self.assertEqual(nb_followers, 0)
        self.assertEqual(Follow.objects.following(user).count(), 0)
        self.assertEqual(Follow.objects.followers(user).count(), 0)

    @pytest.mark.options(ALLOWED_RESOURCES_EXTENSIONS=["txt", "html", "kml", "kml-1", "qml", "xml"])
    def test_suggest_formats_api(self):
        response = self.get(url_for("api.suggest_formats", q="km", size=5))
        self.assert200(response)

        self.assertEqual(len(response.json), 2)
        self.assertEqual(response.json[0]["text"], "kml")
        self.assertEqual(response.json[1]["text"], "kml-1")

    @pytest.mark.options(ALLOWED_RESOURCES_EXTENSIONS=["txt", "html", "kml", "kml-1", "qml", "xml"])
    def test_suggest_format_api_no_match(self):
        response = self.get(url_for("api.suggest_formats", q="test", size=5))
        self.assert200(response)
        self.assertEqual(len(response.json), 0)

    @pytest.mark.options(ALLOWED_RESOURCES_EXTENSIONS=[])
    def test_suggest_format_api_empty(self):
        """It should not provide format suggestion if no data"""
        response = self.get(url_for("api.suggest_formats", q="txt", size=5))
        self.assert200(response)
        self.assertEqual(len(response.json), 0)

    def test_suggest_mime_api(self):
        """It should suggest mime types"""
        DatasetFactory(
            resources=[
                ResourceFactory(mime=f)
                for f in (
                    faker.mime_type(category=None),
                    faker.mime_type(category=None),
                    "application/json",
                    "application/json-1",
                )
            ]
        )

        response = self.get(url_for("api.suggest_mime", q="js", size=5))
        self.assert200(response)
        self.assertLessEqual(len(response.json), 5)

        for suggestion in response.json:
            self.assertIn("text", suggestion)

    def test_suggest_mime_api_plus(self):
        """It should suggest mime types"""
        DatasetFactory(resources=[ResourceFactory(mime="application/xhtml+xml")])

        response = self.get(url_for("api.suggest_mime", q="xml", size=5))
        self.assert200(response)

        self.assertEqual(len(response.json), 5)

    def test_suggest_mime_api_no_match(self):
        """It should not provide format suggestion if no match"""
        DatasetFactory(resources=[ResourceFactory(mime=faker.word()) for _ in range(3)])

        response = self.get(url_for("api.suggest_mime", q="test", size=5))
        self.assert200(response)
        self.assertEqual(len(response.json), 0)

    def test_suggest_mime_api_empty(self):
        """It should not provide mime suggestion if no data"""
        response = self.get(url_for("api.suggest_mime", q="test", size=5))
        self.assert200(response)
        self.assertEqual(len(response.json), 0)

    def test_suggest_datasets_api(self):
        """It should suggest datasets"""
        for i in range(3):
            DatasetFactory(
                title=f"title-test-{i}" if i % 2 else faker.word(),
                visible=True,
                metrics={"followers": i},
            )
        max_follower_dataset = DatasetFactory(
            title="title-test-4", visible=True, metrics={"followers": 10}
        )

        response = self.get(url_for("api.suggest_datasets", q="title-test", size=5))
        self.assert200(response)

        self.assertLessEqual(len(response.json), 5)
        self.assertGreater(len(response.json), 1)
        for suggestion in response.json:
            self.assertIn("id", suggestion)
            self.assertIn("title", suggestion)
            self.assertIn("slug", suggestion)
            self.assertIn("image_url", suggestion)
            self.assertIn("title-test", suggestion["title"])
        self.assertEqual(response.json[0]["id"], str(max_follower_dataset.id))

    def test_suggest_datasets_acronym_api(self):
        """It should suggest datasets from their acronyms"""
        for i in range(4):
            DatasetFactory(
                # Ensure title does not contains 'acronym-tes'
                title=faker.unique_string(),
                acronym=f"acronym-test-{i}" if i % 2 else None,
                visible=True,
            )

        response = self.get(url_for("api.suggest_datasets", q="acronym-test", size=5))
        self.assert200(response)

        self.assertLessEqual(len(response.json), 5)
        self.assertGreater(len(response.json), 1)

        for suggestion in response.json:
            self.assertIn("id", suggestion)
            self.assertIn("title", suggestion)
            self.assertIn("slug", suggestion)
            self.assertIn("image_url", suggestion)
            self.assertNotIn("tes", suggestion["title"])
            self.assertIn("acronym-test", suggestion["acronym"])

    def test_suggest_datasets_api_unicode(self):
        """It should suggest datasets with special characters"""
        for i in range(4):
            DatasetFactory(
                title=f"title-testé-{i}" if i % 2 else faker.word(),
                resources=[ResourceFactory()],
            )

        response = self.get(url_for("api.suggest_datasets", q="title-testé", size=5))
        self.assert200(response)

        self.assertLessEqual(len(response.json), 5)
        self.assertGreater(len(response.json), 1)

        for suggestion in response.json:
            self.assertIn("id", suggestion)
            self.assertIn("title", suggestion)
            self.assertIn("slug", suggestion)
            self.assertIn("image_url", suggestion)
            self.assertIn("title-testé", suggestion["title"])

    def test_suggest_datasets_api_no_match(self):
        """It should not provide dataset suggestion if no match"""
        for i in range(3):
            DatasetFactory(resources=[ResourceFactory()])

        response = self.get(url_for("api.suggest_datasets", q="xxxxxx", size=5))
        self.assert200(response)
        self.assertEqual(len(response.json), 0)

    def test_suggest_datasets_api_empty(self):
        """It should not provide dataset suggestion if no data"""
        response = self.get(url_for("api.suggest_datasets", q="xxxxxx", size=5))
        self.assert200(response)
        self.assertEqual(len(response.json), 0)


class DatasetReferencesAPITest(APITestCase):
    def test_dataset_licenses_list(self):
        """It should fetch the dataset licenses list from the API"""
        licenses = LicenseFactory.create_batch(4)

        response = self.get(url_for("api.licenses"))
        self.assert200(response)
        self.assertEqual(len(response.json), len(licenses))

    def test_dataset_licenses_list_content(self):
        """It should render the public fields of a license, and nothing else"""
        LicenseFactory(
            id="lov2",
            title="Licence Ouverte Version 2.0",
            alternate_titles=["LOv2"],
            url="https://example.com/lov2",
            alternate_urls=["https://example.com/lov2-bis"],
            maintainer="Etalab",
            flags=["generic"],
            skos_exact_match="https://example.com/exact",
            skos_narrow_match="https://example.com/narrow",
        )

        response = self.get(url_for("api.licenses"))
        self.assert200(response)
        assert response.json == [
            {
                "id": "lov2",
                "title": "Licence Ouverte Version 2.0",
                "alternate_titles": ["LOv2"],
                "url": "https://example.com/lov2",
                "alternate_urls": ["https://example.com/lov2-bis"],
                "maintainer": "Etalab",
                "flags": ["generic"],
                "skos_exact_match": "https://example.com/exact",
                "skos_narrow_match": "https://example.com/narrow",
            }
        ]

    def test_dataset_licenses_list_exposes_skos_mapping(self):
        """It should expose the SKOS HVD mapping fields on the licenses API"""
        mapped_license = LicenseFactory(
            skos_exact_match="http://publications.europa.eu/resource/authority/licence/CC_BY_4_0",
        )
        unmapped_license = LicenseFactory()

        response = self.get(url_for("api.licenses"))
        self.assert200(response)

        mapped = next(l for l in response.json if l["id"] == mapped_license.id)
        self.assertEqual(
            mapped["skos_exact_match"],
            "http://publications.europa.eu/resource/authority/licence/CC_BY_4_0",
        )
        self.assertIsNone(mapped["skos_narrow_match"])

        unmapped = next(l for l in response.json if l["id"] == unmapped_license.id)
        self.assertIsNone(unmapped["skos_exact_match"])
        self.assertIsNone(unmapped["skos_narrow_match"])

    def test_dataset_frequencies_list(self):
        """It should fetch the dataset frequencies list from the API"""
        response = self.get(url_for("api.dataset_frequencies"))
        self.assert200(response)
        self.assertEqual(len(response.json), len(UpdateFrequency))

    def test_dataset_allowed_resources_extensions(self):
        """It should fetch the resources allowed extensions list from the API"""
        extensions = ["csv", "json", "xml"]
        self.app.config["ALLOWED_RESOURCES_EXTENSIONS"] = extensions
        response = self.get(url_for("api.allowed_extensions"))
        self.assert200(response)
        self.assertEqual(response.json, extensions)


class DatasetArchivedAPITest(APITestCase):
    def test_dataset_api_search_archived(self):
        """It should search datasets from the API, excluding archived ones"""
        DatasetFactory(archived=None)
        dataset = DatasetFactory(archived=datetime.now(UTC))

        response = self.get(url_for("api.datasets", q=""))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), 1)
        self.assertNotIn(str(dataset.id), [r["id"] for r in response.json["data"]])

    def test_dataset_api_get_archived(self):
        """It should fetch an archived dataset from the API and return 200"""
        dataset = DatasetFactory(archived=datetime.now(UTC))
        response = self.get(url_for("api.dataset", dataset=dataset))
        self.assert200(response)


@pytest.mark.options(
    PUBLISH_ON_RESOURCE_EVENTS=True,
    RESOURCES_ANALYSER_URI="http://hydra.test",
    RESOURCES_ANALYSER_API_KEY="hydra-api-key",
)
class ResourceAnalysisAPITest(APITestCase):
    def force_analysis(self):
        resource = ResourceFactory()
        dataset = DatasetFactory(resources=[resource])
        self.login(AdminFactory())
        return self.post(url_for("api.resource_analysis", dataset=dataset, rid=resource.id))

    @requests_mock.Mocker(kw="rmock")
    def test_admin_forces_analysis(self, rmock):
        rmock.post(
            "http://hydra.test/api/checks", status_code=201, json={"timeout": False, "error": None}
        )
        resource = ResourceFactory()
        dataset = DatasetFactory(resources=[resource])
        self.login(AdminFactory())

        response = self.post(url_for("api.resource_analysis", dataset=dataset, rid=resource.id))

        self.assertStatus(response, 202)
        assert rmock.call_count == 1
        assert rmock.last_request.json() == {
            "resource_id": str(resource.id),
            "force_analysis": True,
        }
        assert rmock.last_request.headers["Authorization"] == "Bearer hydra-api-key"

    @requests_mock.Mocker(kw="rmock")
    def test_resource_timed_out(self, rmock):
        rmock.post(
            "http://hydra.test/api/checks", status_code=201, json={"timeout": True, "error": None}
        )

        response = self.force_analysis()

        self.assertStatus(response, 502)
        assert "did not answer in time" in response.json["message"]

    @requests_mock.Mocker(kw="rmock")
    def test_resource_unreachable(self, rmock):
        rmock.post(
            "http://hydra.test/api/checks",
            status_code=201,
            json={"timeout": False, "error": "404, message='Not Found'"},
        )

        response = self.force_analysis()

        self.assertStatus(response, 502)
        assert "404, message='Not Found'" in response.json["message"]

    @requests_mock.Mocker(kw="rmock")
    def test_analyser_answers_an_error(self, rmock):
        rmock.post("http://hydra.test/api/checks", status_code=404)

        response = self.force_analysis()

        self.assertStatus(response, 502)
        assert "The resources analyser failed" in response.json["message"]

    @requests_mock.Mocker(kw="rmock")
    def test_analyser_unreachable(self, rmock):
        rmock.post("http://hydra.test/api/checks", exc=requests.ConnectionError)

        response = self.force_analysis()

        self.assertStatus(response, 502)
        assert "The resources analyser failed" in response.json["message"]

    @requests_mock.Mocker(kw="rmock")
    def test_dataset_owner_cannot_force_analysis(self, rmock):
        user = self.login()
        resource = ResourceFactory()
        dataset = DatasetFactory(owner=user, resources=[resource])

        response = self.post(url_for("api.resource_analysis", dataset=dataset, rid=resource.id))

        self.assert403(response)
        assert rmock.call_count == 0

    @requests_mock.Mocker(kw="rmock")
    def test_unknown_resource(self, rmock):
        dataset = DatasetFactory(resources=[ResourceFactory()])
        self.login(AdminFactory())

        response = self.post(url_for("api.resource_analysis", dataset=dataset, rid=uuid4()))

        self.assert404(response)
        assert rmock.call_count == 0


# pytest-flask applies class-level `options` after method-level ones, so the
# analyser can't be switched off from a method of the class above.
class ResourceAnalysisWithoutAnalyserAPITest(APITestCase):
    def force_analysis(self):
        resource = ResourceFactory()
        dataset = DatasetFactory(resources=[resource])
        self.login(AdminFactory())
        return self.post(url_for("api.resource_analysis", dataset=dataset, rid=resource.id))

    @requests_mock.Mocker(kw="rmock")
    @pytest.mark.options(PUBLISH_ON_RESOURCE_EVENTS=False)
    def test_events_not_published(self, rmock):
        response = self.force_analysis()

        self.assertStatus(response, 503)
        assert rmock.call_count == 0

    @requests_mock.Mocker(kw="rmock")
    @pytest.mark.options(PUBLISH_ON_RESOURCE_EVENTS=True, RESOURCES_ANALYSER_URI="")
    def test_no_analyser_uri(self, rmock):
        response = self.force_analysis()

        self.assertStatus(response, 503)
        assert rmock.call_count == 0


class CommunityResourceAPITest(APITestCase):
    def test_community_resource_api_get(self):
        """It should fetch a community resource from the API"""
        community_resource = CommunityResourceFactory()

        response = self.get(url_for("api.community_resource", community=community_resource))
        self.assert200(response)
        data = json.loads(response.data)
        self.assertEqual(data["id"], str(community_resource.id))

    def test_resources_api_list(self):
        """It should list community resources from the API"""
        community_resources = [CommunityResourceFactory() for _ in range(40)]
        response = self.get(url_for("api.community_resources"))
        self.assert200(response)
        resources = json.loads(response.data)["data"]

        response = self.get(url_for("api.community_resources", page=2))
        self.assert200(response)
        resources += json.loads(response.data)["data"]

        self.assertEqual(len(resources), len(community_resources))
        # Assert we don't have duplicates
        self.assertEqual(len({res["id"] for res in resources}), len(community_resources))

    def test_community_resource_api_get_from_string_id(self):
        """It should fetch a community resource from the API"""
        community_resource = CommunityResourceFactory()

        response = self.get(url_for("api.community_resource", community=str(community_resource.id)))
        self.assert200(response)
        data = json.loads(response.data)
        self.assertEqual(data["id"], str(community_resource.id))

    def test_community_resource_api_create_dataset_binding(self):
        """It should create a community resource linked to the right dataset"""
        dataset = DatasetFactory()
        self.login()
        response = self.post(
            url_for("api.upload_new_community_resource", dataset=dataset),
            {"file": (BytesIO(b"aaa"), "test.txt")},
            json=False,
        )
        self.assert201(response)
        self.assertEqual(CommunityResource.objects.count(), 1)
        community_resource = CommunityResource.objects.first()
        self.assertEqual(community_resource.dataset, dataset)

    def test_community_uploads_of_the_same_file_name_at_the_same_second_get_their_own_file(self):
        dataset = DatasetFactory()
        self.login()
        with patch("udata.core.dataset.api.datetime") as mock_datetime:
            mock_datetime.now.return_value = datetime(2026, 11, 26, 12, 0, 0, tzinfo=UTC)
            for content in (b"first", b"second"):
                response = self.post(
                    url_for("api.upload_new_community_resource", dataset=dataset),
                    {"file": (BytesIO(content), "data.csv")},
                    json=False,
                )
                self.assert201(response)

        community_resources = CommunityResource.objects(dataset=dataset)
        assert sorted(storages.resources.read(c.fs_filename) for c in community_resources) == [
            b"first",
            b"second",
        ]
        assert all(f"/{c.id}/" in c.fs_filename for c in community_resources)

    def test_community_resource_api_create(self):
        """It should create a community resource from the API"""
        dataset = DatasetFactory()
        self.login()
        response = self.post(
            url_for("api.upload_new_community_resource", dataset=dataset),
            {"file": (BytesIO(b"aaa"), "test.txt")},
            json=False,
        )
        self.assert201(response)
        data = json.loads(response.data)
        resource_id = data["id"]
        self.assertEqual(data["title"], "test.txt")
        response = self.put(url_for("api.community_resource", community=resource_id), data)
        self.assertStatus(response, 200)
        self.assertEqual(CommunityResource.objects.count(), 1)
        community_resource = CommunityResource.objects.first()
        self.assertEqual(community_resource.owner, self.user)
        self.assertIsNone(community_resource.organization)

    def test_community_resource_api_create_with_owner_and_organization(self):
        """A creation names either its organization or its owner, not both.

        The forms dropped the owner when an organization was given: sending both is a
        client bug, answered with a 400 since resources are written through `patch()`.
        """
        dataset = DatasetFactory()
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        data = CommunityResourceFactory.as_dict()
        data.update(
            filetype="remote",
            dataset=str(dataset.id),
            organization=str(org.id),
            owner=str(user.id),
        )

        response = self.post(url_for("api.community_resources"), data)

        self.assert400(response)
        assert CommunityResource.objects.count() == 0

    def test_community_resource_api_create_with_reserved_extras_drops_them(self):
        dataset = DatasetFactory()
        self.login()
        data = CommunityResourceFactory.as_dict()
        data.update(
            filetype="remote",
            dataset=str(dataset.id),
            extras={"check:available": True, "my:extra": "kept"},
        )

        response = self.post(url_for("api.community_resources"), data)

        self.assert201(response)
        assert CommunityResource.objects.first().extras == {"my:extra": "kept"}

    def test_community_resource_api_create_as_org(self):
        """It should create a community resource as org from the API"""
        dataset = DatasetFactory()
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        response = self.post(
            url_for("api.upload_new_community_resource", dataset=dataset),
            {"file": (BytesIO(b"aaa"), "test.txt")},
            json=False,
        )
        self.assert201(response)
        data = json.loads(response.data)
        self.assertEqual(data["title"], "test.txt")
        resource_id = data["id"]
        data["organization"] = str(org.id)
        response = self.put(url_for("api.community_resource", community=resource_id), data)
        self.assertStatus(response, 200)
        self.assertEqual(CommunityResource.objects.count(), 1)
        community_resource = CommunityResource.objects.first()
        self.assertEqual(community_resource.organization, org)
        self.assertIsNone(community_resource.owner)

    def test_community_resource_api_create_as_org_clearing_owner(self):
        """The PUT cdata sends after the upload moves the resource to the organization"""
        dataset = DatasetFactory()
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        response = self.post(
            url_for("api.upload_new_community_resource", dataset=dataset),
            {"file": (BytesIO(b"aaa"), "test.txt")},
            json=False,
        )
        self.assert201(response)
        response = self.put(
            url_for("api.community_resource", community=response.json["id"]),
            {
                "title": "A title",
                "type": "main",
                "dataset": str(dataset.id),
                "organization": str(org.id),
                "owner": None,
            },
        )
        self.assert200(response)
        community_resource = CommunityResource.objects.first()
        self.assertEqual(community_resource.organization, org)
        self.assertIsNone(community_resource.owner)

    def test_community_resource_api_update_cannot_change_organization(self):
        """Once published by an organization, a community resource keeps it"""
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        other_org = OrganizationFactory(members=[Member(user=user, role="admin")])
        community_resource = CommunityResourceFactory(organization=org)
        response = self.put(
            url_for("api.community_resource", community=community_resource),
            {"organization": str(other_org.id)},
        )
        self.assert400(response)
        self.assertEqual(CommunityResource.objects.first().organization, org)

    def test_community_resource_api_update_cannot_move_back_to_user(self):
        """Once published by an organization, a community resource cannot go back to a user"""
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        community_resource = CommunityResourceFactory(organization=org)
        response = self.put(
            url_for("api.community_resource", community=community_resource),
            {"owner": str(user.id), "organization": None},
        )
        self.assert400(response)
        self.assertEqual(CommunityResource.objects.first().organization, org)

    def test_community_resource_api_update_checksum_without_type_keeps_the_stored_type(self):
        user = self.login()
        community_resource = CommunityResourceFactory(
            owner=user, filetype="remote", checksum=Checksum(type="md5", value="0" * 32)
        )
        response = self.put(
            url_for("api.community_resource", community=community_resource),
            {"checksum": {"value": "1" * 32}},
        )
        self.assert200(response)
        community_resource.reload()
        assert community_resource.checksum.type == "md5"
        assert community_resource.checksum.value == "1" * 32

    def test_community_resource_api_update_checksum_type_alone_is_rejected(self):
        """The stored value is a hash of the stored type: a new type needs its value."""
        user = self.login()
        community_resource = CommunityResourceFactory(
            owner=user, filetype="remote", checksum=Checksum(type="sha1", value="0" * 40)
        )
        response = self.put(
            url_for("api.community_resource", community=community_resource),
            {"checksum": {"type": "md5"}},
        )
        self.assert400(response)
        community_resource.reload()
        assert community_resource.checksum.type == "sha1"

    def test_community_resource_api_update_checksum_on_a_stored_one_without_value(self):
        user = self.login()
        community_resource = CommunityResourceFactory(owner=user, filetype="remote")
        CommunityResource.objects(id=community_resource.id).update(
            __raw__={"$set": {"checksum": {"type": "sha1"}}}
        )
        response = self.put(
            url_for("api.community_resource", community=community_resource),
            {"checksum": {"value": "1" * 40}},
        )
        self.assert200(response)
        community_resource.reload()
        assert community_resource.checksum.type == "sha1"
        assert community_resource.checksum.value == "1" * 40

    def test_community_resource_api_update_cannot_remove_dataset(self):
        user = self.login()
        dataset = DatasetFactory()
        community_resource = CommunityResourceFactory(owner=user, dataset=dataset)
        response = self.put(
            url_for("api.community_resource", community=community_resource),
            {"dataset": None},
        )
        self.assert400(response)
        assert "dataset" in response.json["errors"]
        self.assertEqual(CommunityResource.objects.first().dataset, dataset)

    def test_community_resource_api_update(self):
        """It should update a community resource from the API"""
        user = self.login()
        community_resource = CommunityResourceFactory(owner=user)
        data = community_resource.to_dict()
        data["description"] = "new description"
        response = self.put(url_for("api.community_resource", community=community_resource), data)
        self.assert200(response)
        self.assertEqual(CommunityResource.objects.count(), 1)
        self.assertEqual(CommunityResource.objects.first().description, "new description")

    def test_community_resource_api_update_w_previous_owner(self):
        """Should update a community resource and keep the original author"""
        owner = UserFactory()
        community_resource = CommunityResourceFactory(owner=owner)
        self.login(AdminFactory())
        data = community_resource.to_dict()
        data["description"] = "new description"
        response = self.put(url_for("api.community_resource", community=community_resource), data)
        self.assert200(response)
        self.assertEqual(CommunityResource.objects.first().owner, owner)

    def test_community_resource_api_update_with_file(self):
        """It should update a community resource file from the API"""
        dataset = DatasetFactory()
        user = self.login()
        community_resource = CommunityResourceFactory(dataset=dataset, owner=user)
        response = self.post(
            url_for("api.upload_community_resource", community=community_resource),
            {"file": (BytesIO(b"aaa"), "test.txt")},
            json=False,
        )
        self.assert200(response)
        data = json.loads(response.data)
        self.assertEqual(data["id"], str(community_resource.id))
        self.assertEqual(data["title"], "test.txt")
        data["description"] = "new description"
        response = self.put(url_for("api.community_resource", community=community_resource), data)
        self.assert200(response)
        self.assertEqual(CommunityResource.objects.count(), 1)
        self.assertEqual(CommunityResource.objects.first().description, "new description")
        self.assertTrue(CommunityResource.objects.first().url.endswith("test.txt"))

    def test_community_resource_update_does_not_override_server_computed_fields(self):
        """A stale client payload must not override upload-computed fields of a hosted file"""
        user = self.login()
        community_resource = CommunityResourceFactory(
            dataset=DatasetFactory(), owner=user, mime="text/csv", format="csv"
        )
        original_url = community_resource.url
        original_checksum = community_resource.checksum.value
        original_filesize = community_resource.filesize
        original_mime = community_resource.mime
        original_format = community_resource.format
        data = {
            "title": faker.sentence(),
            "url": faker.url(),
            "checksum": {"type": "sha1", "value": "0" * 40},
            "filesize": original_filesize + 1,
            "mime": "application/pdf",
            "format": "pdf",
        }
        response = self.put(url_for("api.community_resource", community=community_resource), data)
        self.assert200(response)
        updated = CommunityResource.objects.first()
        self.assertEqual(updated.title, data["title"])
        self.assertEqual(updated.url, original_url)
        self.assertEqual(updated.checksum.value, original_checksum)
        self.assertEqual(updated.filesize, original_filesize)
        self.assertEqual(updated.mime, original_mime)
        self.assertEqual(updated.format, original_format)

    def test_community_resource_cannot_update_filetype_file_to_remote(self):
        user = self.login()
        community_resource = CommunityResourceFactory(dataset=DatasetFactory(), owner=user)
        data = {
            "title": faker.sentence(),
            "url": community_resource.url,
            "filetype": "remote",
        }
        response = self.put(url_for("api.community_resource", community=community_resource), data)
        self.assert400(response)
        assert "filetype" in response.json["errors"]
        self.assertEqual(CommunityResource.objects.first().filetype, "file")

    def test_community_resource_cannot_update_filetype_remote_to_file(self):
        """A remote link must not be turned into a hosted file without any upload"""
        user = self.login()
        community_resource = CommunityResourceFactory(
            dataset=DatasetFactory(), owner=user, filetype="remote", format="url"
        )
        data = {
            "title": faker.sentence(),
            "url": community_resource.url,
            "filetype": "file",
            "format": "pdf",
            "mime": "application/pdf",
            "filesize": 123456,
        }
        response = self.put(url_for("api.community_resource", community=community_resource), data)
        self.assert400(response)
        assert "filetype" in response.json["errors"]
        updated = CommunityResource.objects.first()
        self.assertEqual(updated.filetype, "remote")
        self.assertEqual(updated.format, "url")

    def test_community_resource_update_remote_without_filetype(self):
        """Omitting filetype keeps the current one"""
        user = self.login()
        community_resource = CommunityResourceFactory(
            dataset=DatasetFactory(), owner=user, filetype="remote"
        )
        data = {"title": "new title", "url": community_resource.url}
        response = self.put(url_for("api.community_resource", community=community_resource), data)
        self.assert200(response)
        updated = CommunityResource.objects.first()
        self.assertEqual(updated.title, "new title")
        self.assertEqual(updated.filetype, "remote")

    def test_community_resource_upload_turns_remote_into_hosted_file(self):
        """Uploading a file onto a remote link, then saving its metadata, hosts it"""
        user = self.login()
        community_resource = CommunityResourceFactory(
            dataset=DatasetFactory(), owner=user, filetype="remote", format="url"
        )
        response = self.post(
            url_for("api.upload_community_resource", community=community_resource),
            {"file": (BytesIO(b"aaa"), "test.txt")},
            json=False,
        )
        self.assert200(response)
        data = {"title": "new title", "filetype": "file"}
        response = self.put(url_for("api.community_resource", community=community_resource), data)
        self.assert200(response)
        updated = CommunityResource.objects.first()
        self.assertEqual(updated.filetype, "file")
        self.assertEqual(updated.title, "new title")
        self.assertIsNotNone(updated.fs_filename)
        self.assertTrue(updated.url.endswith("test.txt"))

    def test_community_resource_upload_with_metadata(self):
        """The metadata sent with the file are saved with it, publisher included"""
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="editor")])
        dataset = DatasetFactory()
        response = self.post(
            url_for("api.upload_new_community_resource", dataset=dataset),
            {
                "file": (BytesIO(b"aaa"), "comptes.csv"),
                "metadata": json.dumps(
                    {
                        "title": "Comptes 2025",
                        "filetype": "file",
                        "dataset": str(dataset.id),
                        "organization": str(org.id),
                        "owner": None,
                    }
                ),
            },
            json=False,
        )
        self.assert201(response)

        community_resource = CommunityResource.objects.get()
        assert community_resource.title == "Comptes 2025"
        assert community_resource.dataset == dataset
        assert community_resource.organization == org
        assert community_resource.owner is None
        assert community_resource.url.endswith("comptes.csv")

    def test_community_resource_upload_with_metadata_echoing_the_uploader(self):
        """A client sending back the uploading user with an organization publishes as it"""
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="editor")])
        dataset = DatasetFactory()
        response = self.post(
            url_for("api.upload_new_community_resource", dataset=dataset),
            {
                "file": (BytesIO(b"aaa"), "comptes.csv"),
                "metadata": json.dumps(
                    {
                        "title": "Comptes 2025",
                        "dataset": str(dataset.id),
                        "organization": str(org.id),
                        "owner": str(user.id),
                    }
                ),
            },
            json=False,
        )
        self.assert201(response)

        community_resource = CommunityResource.objects.get()
        assert community_resource.organization == org
        assert community_resource.owner is None

    def test_community_resource_upload_with_metadata_without_owner(self):
        """Without an organization, the uploading user owns the community resource"""
        user = self.login()
        dataset = DatasetFactory()
        response = self.post(
            url_for("api.upload_new_community_resource", dataset=dataset),
            {
                "file": (BytesIO(b"aaa"), "comptes.csv"),
                "metadata": json.dumps(
                    {"title": "Comptes 2025", "dataset": str(dataset.id), "owner": None}
                ),
            },
            json=False,
        )
        self.assert201(response)
        assert CommunityResource.objects.get().owner == user

    def test_community_resource_upload_with_metadata_for_another_dataset(self):
        """The dataset of the metadata cannot contradict the one of the upload URL"""
        self.login()
        dataset = DatasetFactory()
        for other in (None, str(DatasetFactory().id)):
            response = self.post(
                url_for("api.upload_new_community_resource", dataset=dataset),
                {
                    "file": (BytesIO(b"aaa"), "comptes.csv"),
                    "metadata": json.dumps({"title": "Comptes 2025", "dataset": other}),
                },
                json=False,
            )
            self.assert400(response)
            assert "dataset" in response.json["errors"]

        assert CommunityResource.objects.count() == 0
        assert list(storages.resources.list_files()) == []

    def test_community_resource_upload_with_metadata_without_title(self):
        self.login()
        dataset = DatasetFactory()
        response = self.post(
            url_for("api.upload_new_community_resource", dataset=dataset),
            {
                "file": (BytesIO(b"aaa"), "comptes.csv"),
                "metadata": json.dumps({"description": "Les comptes"}),
            },
            json=False,
        )
        self.assert201(response)
        assert CommunityResource.objects.get().title == "comptes.csv"

    def test_community_resource_upload_with_metadata_for_a_foreign_organization(self):
        self.login()
        dataset = DatasetFactory()
        response = self.post(
            url_for("api.upload_new_community_resource", dataset=dataset),
            {
                "file": (BytesIO(b"aaa"), "comptes.csv"),
                "metadata": json.dumps(
                    {
                        "title": "Comptes 2025",
                        "dataset": str(dataset.id),
                        "organization": str(OrganizationFactory().id),
                    }
                ),
            },
            json=False,
        )
        self.assert400(response)
        assert "organization" in response.json["errors"]
        assert CommunityResource.objects.count() == 0
        assert list(storages.resources.list_files()) == []

    def test_community_resource_remove_schema(self):
        """Sending a None schema removes it, by the update as by a re-upload"""
        user = self.login()
        community_resource = CommunityResourceFactory(
            dataset=DatasetFactory(), owner=user, schema={"url": "https://example.org/schema.json"}
        )

        response = self.put(
            url_for("api.community_resource", community=community_resource),
            {"title": "Comptes 2025", "url": community_resource.url},
        )
        self.assert200(response)
        community_resource.reload()
        assert community_resource.schema is not None

        response = self.put(
            url_for("api.community_resource", community=community_resource),
            {"title": "Comptes 2025", "url": community_resource.url, "schema": None},
        )
        self.assert200(response)
        community_resource.reload()
        assert community_resource.schema is None

        community_resource.schema = Schema(url="https://example.org/schema.json")
        community_resource.save()
        response = self.post(
            url_for("api.upload_community_resource", community=community_resource),
            {
                "file": (BytesIO(b"aaa"), "comptes.csv"),
                "metadata": json.dumps({"title": "Comptes 2025", "schema": None}),
            },
            json=False,
        )
        self.assert200(response)
        community_resource.reload()
        assert community_resource.schema is None

    def test_community_resource_deleted_during_its_reupload_stays_deleted(self):
        user = self.login()
        community_resource = CommunityResourceFactory(dataset=DatasetFactory(), owner=user)
        store_upload = api_module.handle_upload

        def delete_while_uploading(*args, **kwargs):
            CommunityResource.objects(id=community_resource.id).delete()
            return store_upload(*args, **kwargs)

        with patch.object(api_module, "handle_upload", delete_while_uploading):
            response = self.post(
                url_for("api.upload_community_resource", community=community_resource),
                {"file": (BytesIO(b"aaa"), "comptes.csv")},
                json=False,
            )

        self.assert404(response)
        assert CommunityResource.objects.count() == 0
        assert list(storages.resources.list_files()) == []

    def test_community_resource_reupload_succeeds_when_the_replaced_file_cannot_be_deleted(self):
        user = self.login()
        community_resource = CommunityResourceFactory(dataset=DatasetFactory(), owner=user)
        response = self.post(
            url_for("api.upload_community_resource", community=community_resource),
            {"file": (BytesIO(b"aaa"), "comptes.csv")},
            json=False,
        )
        self.assert200(response)

        with patch.object(storages.resources, "delete", side_effect=OSError("storage down")):
            response = self.post(
                url_for("api.upload_community_resource", community=community_resource),
                {"file": (BytesIO(b"bbb"), "comptes-corriges.csv")},
                json=False,
            )
        self.assert200(response)

        community_resource.reload()
        assert storages.resources.read(community_resource.fs_filename) == b"bbb"

    def test_community_resource_reupload_with_invalid_metadata(self):
        """Invalid metadata leave the community resource and its link untouched"""
        user = self.login()
        community_resource = CommunityResourceFactory(
            dataset=DatasetFactory(), owner=user, filetype="remote", title="Comptes 2025"
        )
        response = self.post(
            url_for("api.upload_community_resource", community=community_resource),
            {
                "file": (BytesIO(b"aaa"), "comptes.csv"),
                "metadata": json.dumps({"title": "", "filetype": "file"}),
            },
            json=False,
        )
        self.assert400(response)
        assert "title" in response.json["errors"]

        updated = CommunityResource.objects.get()
        assert updated.title == "Comptes 2025"
        assert updated.filetype == "remote"
        assert updated.url == community_resource.url
        assert list(storages.resources.list_files()) == []

    def test_community_resource_reupload_with_metadata_moving_it_to_an_organization(self):
        """A re-upload can publish the community resource of a user as their organization"""
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="editor")])
        community_resource = CommunityResourceFactory(dataset=DatasetFactory(), owner=user)
        response = self.post(
            url_for("api.upload_community_resource", community=community_resource),
            {
                "file": (BytesIO(b"aaa"), "comptes.csv"),
                "metadata": json.dumps(
                    {"title": "Comptes 2025", "organization": str(org.id), "owner": str(user.id)}
                ),
            },
            json=False,
        )
        self.assert200(response)

        updated = CommunityResource.objects.get()
        assert updated.organization == org
        assert updated.owner is None

    def test_community_resource_reupload_with_metadata_without_title(self):
        user = self.login()
        community_resource = CommunityResourceFactory(
            dataset=DatasetFactory(), owner=user, title="Comptes 2025"
        )
        response = self.post(
            url_for("api.upload_community_resource", community=community_resource),
            {
                "file": (BytesIO(b"aaa"), "comptes.csv"),
                "metadata": json.dumps({"description": "Corrigés"}),
            },
            json=False,
        )
        self.assert200(response)

        updated = CommunityResource.objects.get()
        assert updated.title == "Comptes 2025"
        assert updated.description == "Corrigés"

    def test_community_resource_of_an_organization_reupload_with_metadata(self):
        """The organization keeps the community resource its editor re-uploads"""
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="editor")])
        community_resource = CommunityResourceFactory(dataset=DatasetFactory(), organization=org)
        response = self.post(
            url_for("api.upload_community_resource", community=community_resource),
            {
                "file": (BytesIO(b"aaa"), "comptes.csv"),
                "metadata": json.dumps(
                    {"title": "Comptes 2025", "organization": str(org.id), "owner": None}
                ),
            },
            json=False,
        )
        self.assert200(response)

        community_resource.reload()
        assert community_resource.title == "Comptes 2025"
        assert community_resource.organization == org
        assert community_resource.owner is None

    def test_community_resource_reupload_with_metadata(self):
        user = self.login()
        community_resource = CommunityResourceFactory(
            dataset=DatasetFactory(), owner=user, filetype="remote", format="url"
        )
        response = self.post(
            url_for("api.upload_community_resource", community=community_resource),
            {
                "file": (BytesIO(b"aaa"), "comptes.csv"),
                "metadata": json.dumps({"title": "Comptes 2025", "filetype": "file"}),
            },
            json=False,
        )
        self.assert200(response)

        community_resource.reload()
        assert community_resource.title == "Comptes 2025"
        assert community_resource.filetype == "file"
        assert community_resource.owner == user
        assert community_resource.url.endswith("comptes.csv")

    def test_community_resource_file_update_old_file_deletion(self):
        """It should update a community resource's file and delete the old one"""
        dataset = DatasetFactory()
        user = self.login()
        community_resource = CommunityResourceFactory(dataset=dataset, owner=user)
        response = self.post(
            url_for("api.upload_community_resource", community=community_resource),
            {"file": (BytesIO(b"aaa"), "test.txt")},
            json=False,
        )
        self.assert200(response)
        data = json.loads(response.data)
        self.assertEqual(data["id"], str(community_resource.id))
        self.assertEqual(data["title"], "test.txt")

        response = self.post(
            url_for("api.upload_community_resource", community=community_resource),
            {"file": (BytesIO(b"aaa"), "test_update.txt")},
            json=False,
        )
        self.assert200(response)
        data = json.loads(response.data)
        self.assertEqual(data["id"], str(community_resource.id))
        self.assertEqual(data["title"], "test-update.txt")

        self.assertEqual(len(list(storages.resources.list_files())), 1)

    def test_community_resource_api_create_remote(self):
        """It should create a remote community resource from the API"""
        user = self.login()
        dataset = DatasetFactory()
        attrs = CommunityResourceFactory.as_dict()
        attrs["filetype"] = "remote"
        attrs["dataset"] = str(dataset.id)
        response = self.post(url_for("api.community_resources"), attrs)
        self.assert201(response)
        data = json.loads(response.data)
        self.assertEqual(data["title"], attrs["title"])
        self.assertEqual(data["url"], attrs["url"])
        self.assertEqual(CommunityResource.objects.count(), 1)
        community_resource = CommunityResource.objects.first()
        self.assertEqual(community_resource.dataset, dataset)
        self.assertEqual(community_resource.owner, user)
        self.assertIsNone(community_resource.organization)

    def test_community_resource_api_create_normalizes_and_defaults(self):
        self.login()
        dataset = DatasetFactory()
        attrs = CommunityResourceFactory.as_dict()
        attrs["filetype"] = "remote"
        attrs["dataset"] = str(dataset.id)
        attrs["format"] = " CSV "
        del attrs["type"]
        response = self.post(url_for("api.community_resources"), attrs)
        self.assert201(response)
        community_resource = CommunityResource.objects.first()
        assert community_resource.format == "csv"
        assert community_resource.type == "other"

    def test_community_resource_api_create_without_title(self):
        self.login()
        dataset = DatasetFactory()
        attrs = CommunityResourceFactory.as_dict()
        attrs["filetype"] = "remote"
        attrs["dataset"] = str(dataset.id)
        del attrs["title"]
        response = self.post(url_for("api.community_resources"), attrs)
        self.assert400(response)
        assert "title" in response.json["errors"]
        assert CommunityResource.objects.count() == 0

    def test_community_resource_api_update_ignores_reserved_extra(self):
        user = self.login()
        community_resource = CommunityResourceFactory(
            owner=user, filetype="remote", extras={"check:status": 200}
        )
        response = self.put(
            url_for("api.community_resource", community=community_resource),
            {"extras": {"analysis:parsing:parquet_url": "https://example.org/f.parquet"}},
        )
        self.assert200(response)
        community_resource.reload()
        assert community_resource.extras == {"check:status": 200}

    def test_community_resource_api_unallowed_create_filetype_file(self):
        self.login()
        dataset = DatasetFactory()
        attrs = CommunityResourceFactory.as_dict()
        attrs["filetype"] = "file"  # to be explicit
        attrs["dataset"] = str(dataset.id)
        response = self.post(url_for("api.community_resources"), attrs)
        self.assert400(response)
        assert "filetype" in response.json["errors"]
        assert CommunityResource.objects.count() == 0

    def test_community_resource_api_create_remote_needs_dataset(self):
        """
        It should prevent remote community resource creation without dataset
        from the API
        """
        self.login()
        attrs = CommunityResourceFactory.as_dict()
        attrs["filetype"] = "remote"
        response = self.post(url_for("api.community_resources"), attrs)
        self.assertStatus(response, 400)
        data = json.loads(response.data)
        self.assertIn("errors", data)
        self.assertIn("dataset", data["errors"])
        self.assertEqual(CommunityResource.objects.count(), 0)

    def test_community_resource_api_create_remote_needs_real_dataset(self):
        """
        It should prevent remote community resource creation without a valid
        dataset identifier
        """
        self.login()
        attrs = CommunityResourceFactory.as_dict(filetype="remote")
        attrs["dataset"] = "xxx"
        response = self.post(url_for("api.community_resources"), attrs)
        self.assertStatus(response, 400)
        data = json.loads(response.data)
        self.assertIn("errors", data)
        self.assertIn("dataset", data["errors"])
        self.assertEqual(CommunityResource.objects.count(), 0)

    def test_community_resource_api_delete(self):
        dataset = DatasetFactory()
        self.login()

        response = self.post(
            url_for("api.upload_new_community_resource", dataset=dataset),
            {"file": (BytesIO(b"aaa"), "test.txt")},
            json=False,
        )
        self.assert201(response)

        data = json.loads(response.data)
        resource_id = data["id"]
        self.assertEqual(data["title"], "test.txt")

        response = self.put(url_for("api.community_resource", community=resource_id), data)
        self.assertStatus(response, 200)
        self.assertEqual(CommunityResource.objects.count(), 1)

        response = self.delete(url_for("api.community_resource", community=resource_id))
        self.assertStatus(response, 204)

        self.assertEqual(CommunityResource.objects.count(), 0)
        self.assertEqual(list(storages.resources.list_files()), [])


@pytest.mark.options(READ_ONLY_MODE=True)
class ReadOnlyModeAPITest(APITestCase):
    """Read-only mode must block every endpoint storing a resource file."""

    def setUp(self):
        self.user = self.login()

    def test_upload_new_dataset_resource(self):
        dataset = DatasetFactory(owner=self.user)

        response = self.post(
            url_for("api.upload_new_dataset_resource", dataset=dataset),
            {"file": (BytesIO(b"aaa"), "test.txt")},
            json=False,
        )

        self.assertStatus(response, 423)
        self.assertEqual(list(storages.resources.list_files()), [])

    def test_upload_dataset_resource(self):
        resource = ResourceFactory()
        dataset = DatasetFactory(resources=[resource], owner=self.user)

        response = self.post(
            url_for("api.upload_dataset_resource", dataset=dataset, rid=str(resource.id)),
            {"file": (BytesIO(b"aaa"), "test.txt")},
            json=False,
        )

        self.assertStatus(response, 423)
        self.assertEqual(list(storages.resources.list_files()), [])

    def test_upload_new_community_resource(self):
        dataset = DatasetFactory(owner=self.user)

        response = self.post(
            url_for("api.upload_new_community_resource", dataset=dataset),
            {"file": (BytesIO(b"aaa"), "test.txt")},
            json=False,
        )

        self.assertStatus(response, 423)
        self.assertEqual(list(storages.resources.list_files()), [])

    def test_reupload_community_resource(self):
        community_resource = CommunityResourceFactory(
            dataset=DatasetFactory(owner=self.user), owner=self.user
        )

        response = self.post(
            url_for("api.upload_community_resource", community=community_resource),
            {"file": (BytesIO(b"aaa"), "test.txt")},
            json=False,
        )

        self.assertStatus(response, 423)
        self.assertEqual(list(storages.resources.list_files()), [])


class ResourcesTypesAPITest(APITestCase):
    def test_resource_types_list(self):
        """It should fetch the resource types list from the API"""
        response = self.get(url_for("api.resource_types"))
        self.assert200(response)
        self.assertEqual(len(response.json), len(RESOURCE_TYPES))


class DatasetSchemasAPITest(PytestOnlyAPITestCase):
    def test_dataset_schemas_api_list(self, rmock, app):
        # Can't use @pytest.mark.options otherwise a request will be
        # made before setting up rmock at module load, resulting in a 404
        app.config["SCHEMA_CATALOG_URL"] = "https://example.com/schemas"

        rmock.get("https://example.com/schemas", json=ResourceSchemaMockData.get_mock_data())
        response = self.get(url_for("api.schemas"))

        assert200(response)
        assert (
            response.json == ResourceSchemaMockData.get_expected_assignable_schemas_from_mock_data()
        )

    @pytest.mark.options(SCHEMA_CATALOG_URL=None)
    def test_dataset_schemas_api_list_no_catalog_url(self):
        response = self.get(url_for("api.schemas"))

        assert200(response)
        assert response.json == []

    @pytest.mark.options(SCHEMA_CATALOG_URL="https://example.com/notfound")
    def test_dataset_schemas_api_list_not_found(self, rmock):
        rmock.get("https://example.com/notfound", status_code=404)
        response = self.get(url_for("api.schemas"))
        assert404(response)

    @pytest.mark.options(SCHEMA_CATALOG_URL="https://example.com/schemas")
    def test_dataset_schemas_api_list_error_no_cache(self, rmock):
        rmock.get("https://example.com/schemas", status_code=500)

        response = self.get(url_for("api.schemas"))
        assert response.status_code == 503

    @pytest.mark.options(SCHEMA_CATALOG_URL="https://example.com/schemas")
    def test_dataset_schemas_api_list_error_w_cache(self, rmock, mocker):
        cache_mock_set = mocker.patch.object(cache, "set")
        # Only serve the inner long-term cache key, so the outer @memoize layer
        # does not short-circuit and the fallback logic is actually exercised.
        mocker.patch.object(
            cache,
            "get",
            side_effect=lambda key: (
                ResourceSchemaMockData.get_mock_data()["schemas"]
                if key == "schema-catalog-objects"
                else None
            ),
        )

        # Fill cache
        rmock.get("https://example.com/schemas", json=ResourceSchemaMockData.get_mock_data())
        response = self.get(url_for("api.schemas"))
        assert200(response)
        assert (
            response.json == ResourceSchemaMockData.get_expected_assignable_schemas_from_mock_data()
        )
        assert cache_mock_set.called

        # Endpoint becomes unavailable
        rmock.get("https://example.com/schemas", status_code=500)

        # Long term cache is used
        response = self.get(url_for("api.schemas"))
        assert200(response)
        assert (
            response.json == ResourceSchemaMockData.get_expected_assignable_schemas_from_mock_data()
        )


class HarvestMetadataAPITest(PytestOnlyAPITestCase):
    def test_dataset_with_harvest_metadata(self):
        date = datetime(2022, 2, 22, tzinfo=UTC)
        harvest_metadata = HarvestDatasetMetadata(
            backend="DCAT",
            domain="domain.gouv.fr",
            source_id="source_id",
            source_url="http://example.com/source",
            remote_id="remote_id",
            remote_url="http://domain.gouv.fr/dataset/remote_url",
            created_at=date,
            issued_at=date,
            modified_at=date,
            last_update=date,
            archived_at=date,
            archived_reason="not-on-remote",
            uri="http://domain.gouv.fr/dataset/uri",
            dct_identifier="http://domain.gouv.fr/dataset/identifier",
            doi="10.15148/762d02eb-82dc-46f4-b231-b67f3819a8ad",
        )
        dataset = DatasetFactory(harvest=harvest_metadata)

        response = self.get(url_for("api.dataset", dataset=dataset))
        assert200(response)
        assert response.json["harvest"] == {
            "backend": "DCAT",
            "domain": "domain.gouv.fr",
            "source_id": "source_id",
            "source_url": "http://example.com/source",
            "remote_id": "remote_id",
            "remote_url": "http://domain.gouv.fr/dataset/remote_url",
            "created_at": date.isoformat(),
            "issued_at": date.isoformat(),
            "modified_at": date.isoformat(),
            "last_update": date.isoformat(),
            "archived_at": date.isoformat(),
            "archived_reason": "not-on-remote",
            "uri": "http://domain.gouv.fr/dataset/uri",
            "dct_identifier": "http://domain.gouv.fr/dataset/identifier",
            "doi": "10.15148/762d02eb-82dc-46f4-b231-b67f3819a8ad",
        }

    def test_dataset_with_resource_harvest_metadata(self):
        date = datetime(2022, 2, 22, tzinfo=UTC)

        harvest_metadata = HarvestResourceMetadata(
            issued_at=date,
            modified_at=date,
            uri="http://domain.gouv.fr/dataset/uri",
        )
        dataset = DatasetFactory(resources=[ResourceFactory(harvest=harvest_metadata)])

        response = self.get(url_for("api.dataset", dataset=dataset))
        assert200(response)
        assert response.json["resources"][0]["harvest"] == {
            "issued_at": date.isoformat(),
            "modified_at": date.isoformat(),
            "uri": "http://domain.gouv.fr/dataset/uri",
        }

    def test_dataset_with_harvest_computed_dates(self):
        # issued_date takes precedence over internal creation date and harvest created_at on dataset
        issued_date = datetime(2022, 2, 22, tzinfo=UTC)
        creation_date = datetime(2022, 2, 23, tzinfo=UTC)
        modification_date = datetime(2022, 3, 19, tzinfo=UTC)
        harvest_metadata = HarvestDatasetMetadata(
            created_at=creation_date,
            issued_at=issued_date,
            modified_at=modification_date,
        )
        dataset = DatasetFactory(harvest=harvest_metadata)
        response = self.get(url_for("api.dataset", dataset=dataset))
        assert200(response)
        assert response.json["created_at"] == issued_date.isoformat()
        assert response.json["last_modified"] == modification_date.isoformat()

        # without issuance date, creation_date takes precedence over internal creation date on dataset
        modification_date = datetime(2022, 3, 19, tzinfo=UTC)
        harvest_metadata = HarvestDatasetMetadata(
            created_at=creation_date,
            modified_at=modification_date,
        )
        dataset = DatasetFactory(harvest=harvest_metadata)
        response = self.get(url_for("api.dataset", dataset=dataset))
        assert200(response)
        assert response.json["created_at"] == creation_date.isoformat()
        assert response.json["last_modified"] == modification_date.isoformat()

        # issued_date takes precedence over internal creation date on resource
        resource_harvest_metadata = HarvestResourceMetadata(
            issued_at=issued_date,
            modified_at=modification_date,
        )
        dataset = DatasetFactory(resources=[ResourceFactory(harvest=resource_harvest_metadata)])
        response = self.get(url_for("api.dataset", dataset=dataset))
        assert200(response)
        assert response.json["resources"][0]["created_at"] == issued_date.isoformat()
        assert response.json["resources"][0]["last_modified"] == modification_date.isoformat()


class GeopfMetadataAPITest(PytestOnlyAPITestCase):
    def test_dataset_with_geopf_push_metadata(self):
        dataset = DatasetFactory(
            geopf=GeopfDatasetMetadata(
                push=GeopfDatasetPushMetadata(datastore_id="ds-1", datasheet_name="Ma fiche")
            )
        )

        response = self.get(url_for("api.dataset", dataset=dataset))
        assert200(response)
        assert response.json["geopf"] == {
            "datasheet_url": "https://cartes.gouv.fr/tableau-de-bord/entrepots/ds-1/donnees/Ma%20fiche"
        }

    def test_dataset_without_geopf_metadata_is_null(self):
        dataset = DatasetFactory()

        response = self.get(url_for("api.dataset", dataset=dataset))
        assert200(response)
        assert response.json["geopf"] is None

    def test_resource_with_geopf_push_metadata(self):
        resource = ResourceFactory(
            geopf=GeopfResourceMetadata(push=GeopfResourcePushMetadata(status="done"))
        )
        dataset = DatasetFactory(resources=[resource])

        response = self.get(url_for("api.dataset", dataset=dataset))
        assert200(response)
        assert response.json["resources"][0]["geopf"] == {"push_status": "done"}

    def test_resource_with_geopf_offering_metadata(self):
        resource = ResourceFactory(
            geopf=GeopfResourceMetadata(offering=GeopfResourceOfferingMetadata(id="offering-1"))
        )
        dataset = DatasetFactory(resources=[resource])

        response = self.get(url_for("api.dataset", dataset=dataset))
        assert200(response)
        assert response.json["resources"][0]["geopf"] == {"offering_id": "offering-1"}


class ResourceOutputTest(PytestOnlyAPITestCase):
    def test_a_resource_renders_the_same_on_every_endpoint(self):
        issued_at = datetime(2022, 2, 22, tzinfo=UTC)
        modified_at = datetime(2022, 3, 19, tzinfo=UTC)
        created_at_internal = datetime(2024, 1, 1, tzinfo=UTC)
        last_modified_internal = datetime(2024, 6, 1, tzinfo=UTC)
        resource = ResourceFactory(
            title="My resource",
            description="Some **markdown**",
            filetype="remote",
            type="main",
            url="https://example.org/data.csv",
            format="csv",
            mime="text/csv",
            filesize=42,
            checksum=Checksum(type="sha256", value="abc"),
            extras={"check:available": True},
            harvest=HarvestResourceMetadata(
                uri="https://example.org/resource",
                issued_at=issued_at,
                modified_at=modified_at,
                last_update=modified_at,
                dct_identifier="not-exposed",
                remote_id="not-exposed",
            ),
            geopf=GeopfResourceMetadata(
                push=GeopfResourcePushMetadata(status="done"),
                offering=GeopfResourceOfferingMetadata(id="offering-1"),
            ),
            schema=Schema(name="etalab/schema-irve", version="2.0.0"),
            metrics={"views": 3},
            created_at_internal=created_at_internal,
            last_modified_internal=last_modified_internal,
        )
        dataset = DatasetFactory(resources=[resource])

        expected = {
            "id": str(resource.id),
            "title": "My resource",
            "description": "Some **markdown**",
            "filetype": "remote",
            "type": "main",
            "format": "csv",
            "url": "https://example.org/data.csv",
            "latest": url_for("api.resource_redirect", id=resource.id, _external=True),
            "checksum": {"type": "sha256", "value": "abc"},
            "filesize": 42,
            "mime": "text/csv",
            "created_at": issued_at.isoformat(),
            "last_modified": modified_at.isoformat(),
            "metrics": {"views": 3},
            "harvest": {
                "uri": "https://example.org/resource",
                "issued_at": issued_at.isoformat(),
                "modified_at": modified_at.isoformat(),
                "last_update": modified_at.isoformat(),
            },
            "geopf": {"push_status": "done", "offering_id": "offering-1"},
            "extras": {"check:available": True},
            "preview_url": None,
            "schema": {"name": "etalab/schema-irve", "version": "2.0.0", "url": None},
            "internal": {
                "created_at_internal": created_at_internal.isoformat(),
                "last_modified_internal": last_modified_internal.isoformat(),
            },
        }

        response = self.get(url_for("api.resource", dataset=dataset, rid=resource.id))
        assert200(response)
        assert response.json == expected

        response = self.get(url_for("api.dataset", dataset=dataset))
        assert200(response)
        assert response.json["resources"] == [expected]

        response = self.get(url_for("apiv2.resources", dataset=dataset))
        assert200(response)
        assert response.json["data"] == [expected]

        response = self.get(url_for("apiv2.resource", rid=resource.id))
        assert200(response)
        assert response.json["resource"] == expected

    def test_a_resource_without_optional_metadata(self):
        resource = ResourceFactory(checksum=None, harvest=None, geopf=None, schema=None)
        dataset = DatasetFactory(resources=[resource])

        response = self.get(url_for("api.resource", dataset=dataset, rid=resource.id))

        assert200(response)
        assert response.json["checksum"] is None
        assert response.json["harvest"] is None
        assert response.json["geopf"] is None
        assert response.json["schema"] is None

    def test_a_community_resource_renders_the_resource_fields(self):
        dataset = DatasetFactory()
        community_resource = CommunityResourceFactory(
            dataset=dataset, title="My community resource", format="csv"
        )

        response = self.get(url_for("api.community_resource", community=community_resource))

        assert200(response)
        assert response.json["title"] == "My community resource"
        assert response.json["format"] == "csv"
        assert response.json["dataset"]["id"] == str(dataset.id)
        assert set(response.json) == {
            "id",
            "title",
            "description",
            "filetype",
            "type",
            "format",
            "url",
            "latest",
            "checksum",
            "filesize",
            "mime",
            "created_at",
            "last_modified",
            "metrics",
            "harvest",
            "geopf",
            "extras",
            "preview_url",
            "schema",
            "internal",
            "dataset",
            "organization",
            "owner",
            "permissions",
        }
