import logging
from datetime import UTC, datetime

import pytest
from bson import ObjectId
from flask import current_app, url_for
from mongoengine.connection import get_db
from mongoengine.context_managers import query_counter
from pytest_mock import MockerFixture

from udata.core.dataservices.factories import DataserviceFactory
from udata.core.dataset.factories import DatasetFactory
from udata.core.organization.factories import OrganizationFactory
from udata.core.user.factories import AdminFactory, UserFactory
from udata.db import migrations
from udata.harvest.backends import get_enabled_backends
from udata.models import Member, PeriodicTask
from udata.routing import HarvestJobConverter, HarvestJobWithoutItemsConverter
from udata.tests.api import PytestOnlyAPITestCase
from udata.tests.helpers import (
    argvalues,
    assert200,
    assert201,
    assert204,
    assert400,
    assert403,
    assert404,
    assert410,
    assert_emit,
    assert_redirects,
)
from udata.utils import faker

from .. import actions, signals
from ..models import (
    VALIDATION_ACCEPTED,
    VALIDATION_PENDING,
    VALIDATION_REFUSED,
    HarvestError,
    HarvestItem,
    HarvestJob,
    HarvestSource,
    HarvestSourceValidation,
)
from .factories import HarvestJobFactory, HarvestSourceFactory, MockBackendsMixin

log = logging.getLogger(__name__)


def assert_preview_datasets_have_no_link(response):
    """A preview lists datasets that are not persisted yet: it must not expose links
    (page/API URL) pointing to resources that do not exist."""
    datasets = [item["dataset"] for item in response.json["items"] if item["dataset"] is not None]
    assert datasets
    for dataset in datasets:
        assert dataset["uri"] is None
        assert dataset["page"] is None


class HarvestAPITest(MockBackendsMixin, PytestOnlyAPITestCase):
    def test_list_backends(self):
        """It should fetch the harvest backends list from the API"""
        response = self.get(url_for("api.harvest_backends"))
        assert200(response)
        assert len(response.json) == len(get_enabled_backends())
        for data in response.json:
            assert "id" in data
            assert "label" in data
            assert "filters" in data
            assert isinstance(data["filters"], (list, tuple))
            assert "extra_configs" in data

    def test_list_sources(self):
        sources = HarvestSourceFactory.create_batch(3)

        response = self.get(url_for("api.harvest_sources"))
        assert200(response)
        assert len(response.json["data"]) == len(sources)

    def test_list_sources_exclude_deleted(self):
        # A sysadmin may read the deleted sources: only the default of `deleted` leaves them out.
        self.login(AdminFactory())
        sources = HarvestSourceFactory.create_batch(3)
        HarvestSourceFactory.create_batch(2, deleted=datetime.now(UTC))

        response = self.get(url_for("api.harvest_sources"))
        assert200(response)
        assert len(response.json["data"]) == len(sources)

    def test_list_sources_include_deleted(self):
        self.login(AdminFactory())
        sources = HarvestSourceFactory.create_batch(3)
        sources.extend(HarvestSourceFactory.create_batch(2, deleted=datetime.now(UTC)))

        response = self.get(url_for("api.harvest_sources", deleted=True))
        assert200(response)
        assert len(response.json["data"]) == len(sources)

    def deleted_source_urls(self, source: HarvestSource) -> list[str]:
        job = HarvestJobFactory(source=source, items=[HarvestItem(dataset=DatasetFactory())])
        return [
            url_for("api.harvest_source", source=source),
            url_for("api.harvest_jobs", source=source),
            url_for("api.harvest_job", job=job),
            url_for("api.harvest_job_items", job=job),
        ]

    @pytest.mark.parametrize("logged_in", [False, True], ids=["anonymous", "other-user"])
    def test_deleted_source_is_hidden_from_others(self, logged_in):
        owner = UserFactory()
        kept = HarvestSourceFactory(owner=owner)
        deleted = HarvestSourceFactory(owner=owner, deleted=datetime.now(UTC))
        urls = self.deleted_source_urls(deleted)
        if logged_in:
            self.login()

        response = self.get(url_for("api.harvest_sources", deleted=True))
        assert200(response)
        assert [source["id"] for source in response.json["data"]] == [str(kept.id)]
        for url in urls:
            assert410(self.get(url))
        assert200(self.get(url_for("api.harvest_source", source=kept)))
        assert200(self.get(url_for("api.harvest_jobs", source=kept)))

    @pytest.mark.parametrize("reader", ["owner", "member", "sysadmin"])
    def test_deleted_source_is_readable_by_its_producer_and_sysadmins(self, reader):
        user = self.login(AdminFactory() if reader == "sysadmin" else None)
        producer = {"owner": user if reader == "owner" else UserFactory()}
        if reader == "member":
            members = [Member(user=user, role="partial_editor")]
            producer = {"organization": OrganizationFactory(members=members)}
        deleted = HarvestSourceFactory(deleted=datetime.now(UTC), **producer)
        # Somebody else's deleted source stays hidden from an owner or a member.
        HarvestSourceFactory(owner=UserFactory(), deleted=datetime.now(UTC))

        response = self.get(url_for("api.harvest_sources", deleted=True))
        assert200(response)
        listed = {source["id"] for source in response.json["data"]}
        assert str(deleted.id) in listed
        assert len(listed) == (2 if reader == "sysadmin" else 1)
        for url in self.deleted_source_urls(deleted):
            assert200(self.get(url))

    @pytest.mark.parametrize("reader", ["member", "sysadmin"])
    def test_list_deleted_sources_keeps_the_other_filters(self, reader):
        user = self.login(AdminFactory() if reader == "sysadmin" else None)
        members = [Member(user=user, role="admin")] if reader == "member" else []
        org, other_org = OrganizationFactory.create_batch(2, members=members)
        now = datetime.now(UTC)
        rennes = HarvestSourceFactory(name="Rennes", organization=org, deleted=now)
        brest = HarvestSourceFactory(name="Brest", organization=org, deleted=now)
        # The reader may read this one too: only the `organization` filter leaves it out.
        HarvestSourceFactory(name="Rennes", organization=other_org, deleted=now)

        def listed(**filters) -> set[str]:
            response = self.get(url_for("api.harvest_sources", deleted=True, **filters))
            assert200(response)
            return {source["id"] for source in response.json["data"]}

        assert listed(organization=org.id) == {str(rennes.id), str(brest.id)}
        assert listed(organization=org.id, q="rennes") == {str(rennes.id)}

    def test_list_sources_for_owner(self):
        owner = UserFactory()
        sources = HarvestSourceFactory.create_batch(3, owner=owner)
        # An org-owned source must NOT match the `owner` filter (aligned with
        # other Owned models: `owner` is user-only, `organization` is org-only).
        HarvestSourceFactory(organization=OrganizationFactory())
        HarvestSourceFactory()

        url = url_for("api.harvest_sources", owner=str(owner.id))
        response = self.get(url)
        assert200(response)

        assert len(response.json["data"]) == len(sources)

    def test_list_sources_for_org(self):
        org = OrganizationFactory()
        sources = HarvestSourceFactory.create_batch(3, organization=org)
        # A user-owned source must NOT match the `organization` filter.
        HarvestSourceFactory(owner=UserFactory())
        HarvestSourceFactory()

        response = self.get(url_for("api.harvest_sources", organization=str(org.id)))
        assert200(response)

        assert len(response.json["data"]) == len(sources)

    def test_list_sources_search(self):
        HarvestSourceFactory.create_batch(3)
        source = HarvestSourceFactory(name="Moissonneur GeoNetwork de la ville de Rennes")

        url = url_for("api.harvest_sources", q="geonetwork rennes")
        response = self.get(url)
        assert200(response)

        assert len(response.json["data"]) == 1
        assert response.json["data"][0]["id"] == str(source.id)

    def test_list_sources_paginate(self):
        total = 25
        page_size = 20
        HarvestSourceFactory.create_batch(total)

        url = url_for("api.harvest_sources", page=1, page_size=page_size)
        response = self.get(url)
        assert200(response)
        assert len(response.json["data"]) == page_size
        assert response.json["total"] == total

        url = url_for("api.harvest_sources", page=2, page_size=page_size)
        response = self.get(url)
        assert200(response)
        assert len(response.json["data"]) == total - page_size
        assert response.json["total"] == total

        url = url_for("api.harvest_sources", page=3, page_size=page_size)
        response = self.get(url)
        assert404(response)

    def test_create_source_with_owner(self):
        """It should create and attach a new source to an owner"""
        user = self.login()
        source_url = faker.url()
        data = {"name": "Test source", "url": source_url, "backend": "factory"}
        with assert_emit(signals.harvest_source_created):
            response = self.post(url_for("api.harvest_sources"), data)

        assert201(response)

        source = response.json
        assert source["validation"]["state"] == VALIDATION_PENDING
        assert source["owner"]["id"] == str(user.id)
        assert source["organization"] is None

        created = HarvestSource.objects.get(id=source["id"])
        assert created.name == "Test source"
        assert created.slug == "test-source"
        assert created.url == source_url
        assert created.backend == "factory"
        assert created.frequency == "manual"
        assert created.active
        assert created.validation.on is None
        assert created.validation.by is None
        assert created.validation.comment is None

    def test_create_source_without_name(self):
        """A source without a name is rejected"""
        self.login()
        data = {"url": faker.url(), "backend": "factory"}
        response = self.post(url_for("api.harvest_sources"), data)

        assert400(response)

    def test_create_source_with_unknown_backend(self):
        """A source referencing a backend that is not enabled is rejected"""
        self.login()
        data = {"name": faker.word(), "url": faker.url(), "backend": "not-a-backend"}
        response = self.post(url_for("api.harvest_sources"), data)

        assert400(response)

    def test_create_source_with_empty_backend(self):
        """An empty backend is rejected"""
        self.login()
        data = {"name": faker.word(), "url": faker.url(), "backend": ""}
        response = self.post(url_for("api.harvest_sources"), data)

        assert400(response)

    def test_create_source_with_non_object_config(self):
        """A config that is not an object is rejected, not crashed on"""
        self.login()
        data = {
            "name": faker.word(),
            "url": faker.url(),
            "backend": "factory",
            "config": ["not-an-object"],
        }
        response = self.post(url_for("api.harvest_sources"), data)

        assert400(response)

    def test_create_source_with_non_object_features(self):
        """Features that are not an object are rejected, not crashed on"""
        self.login()
        data = {
            "name": faker.word(),
            "url": faker.url(),
            "backend": "factory",
            "config": {"features": ["test"]},
        }
        response = self.post(url_for("api.harvest_sources"), data)

        assert400(response)

    def test_create_source_with_explicit_null_producer(self):
        """A payload spelling out both producers as null falls back to the current user"""
        user = self.login()
        data = {
            "name": faker.word(),
            "url": faker.url(),
            "backend": "factory",
            "owner": None,
            "organization": None,
        }
        response = self.post(url_for("api.harvest_sources"), data)

        assert201(response)
        assert response.json["owner"]["id"] == str(user.id)
        assert response.json["organization"] is None

    def test_create_source_with_org(self):
        """It should create and attach a new source to an organization"""
        user = self.login()
        member = Member(user=user, role="admin")
        org = OrganizationFactory(members=[member])
        data = {
            "name": faker.word(),
            "url": faker.url(),
            "backend": "factory",
            "organization": str(org.id),
        }
        response = self.post(url_for("api.harvest_sources"), data)

        assert201(response)

        source = response.json
        assert source["validation"]["state"] == VALIDATION_PENDING
        assert source["owner"] is None
        assert source["organization"]["id"] == str(org.id)

    def test_create_source_with_org_not_member(self):
        """It should create and attach a new source to an organization"""
        user = self.login()
        member = Member(user=user, role="editor")
        org = OrganizationFactory(members=[member])
        data = {
            "name": faker.word(),
            "url": faker.url(),
            "backend": "factory",
            "organization": str(org.id),
        }
        response = self.post(url_for("api.harvest_sources"), data)

        assert403(response)

    def test_create_source_with_config(self):
        """It should create a new source with configuration"""
        self.login()
        data = {
            "name": faker.word(),
            "url": faker.url(),
            "backend": "factory",
            "config": {
                "filters": [
                    {"key": "test", "value": 1},
                    {"key": "test", "value": 42},
                    {"key": "tag", "value": "my-tag"},
                ],
                "features": {
                    "test": True,
                    "toggled": True,
                },
                "extra_configs": [
                    {"key": "test_int", "value": 1},
                    {"key": "test_str", "value": "test"},
                ],
            },
        }
        response = self.post(url_for("api.harvest_sources"), data)

        assert201(response)

        source = response.json
        assert source["config"] == {
            "filters": [
                {"key": "test", "value": 1},
                {"key": "test", "value": 42},
                {"key": "tag", "value": "my-tag"},
            ],
            "features": {
                "test": True,
                "toggled": True,
            },
            "extra_configs": [
                {"key": "test_int", "value": 1},
                {"key": "test_str", "value": "test"},
            ],
        }

    def test_create_source_with_unknown_filter(self):
        """Can only use known filters in config"""
        self.login()
        data = {
            "name": faker.word(),
            "url": faker.url(),
            "backend": "factory",
            "config": {
                "filters": [
                    {"key": "unknown", "value": "any"},
                ]
            },
        }
        response = self.post(url_for("api.harvest_sources"), data)

        assert400(response)

    def test_create_source_with_bad_filter_type(self):
        """Can only use the xpected filter type"""
        self.login()
        data = {
            "name": faker.word(),
            "url": faker.url(),
            "backend": "factory",
            "config": {
                "filters": [
                    {"key": "test", "value": "not-an-integer"},
                ]
            },
        }
        response = self.post(url_for("api.harvest_sources"), data)

        assert400(response)

    def test_create_source_with_bad_filter_format(self):
        """Filters should have the right format"""
        self.login()
        data = {
            "name": faker.word(),
            "url": faker.url(),
            "backend": "factory",
            "config": {
                "filters": [
                    {"key": "unknown", "notvalue": "any"},
                ]
            },
        }
        response = self.post(url_for("api.harvest_sources"), data)

        assert400(response)

    def test_create_source_with_unknown_extra_config(self):
        """Can only use known extra config in config"""
        self.login()
        data = {
            "name": faker.word(),
            "url": faker.url(),
            "backend": "factory",
            "config": {
                "extra_configs": [
                    {"key": "unknown", "value": "any"},
                ]
            },
        }
        response = self.post(url_for("api.harvest_sources"), data)

        assert400(response)

    def test_create_source_with_bad_extra_config_type(self):
        """Can only use the expected extra config type"""
        self.login()
        data = {
            "name": faker.word(),
            "url": faker.url(),
            "backend": "factory",
            "config": {
                "extra_configs": [
                    {"key": "test_int", "value": "not-an-integer"},
                ]
            },
        }
        response = self.post(url_for("api.harvest_sources"), data)

        assert400(response)

    def test_create_source_with_bad_extra_config_format(self):
        """Extra config should have the right format"""
        self.login()
        data = {
            "name": faker.word(),
            "url": faker.url(),
            "backend": "factory",
            "config": {
                "extra_configs": [
                    {"key": "unknown", "notvalue": "any"},
                ]
            },
        }
        response = self.post(url_for("api.harvest_sources"), data)

        assert400(response)

    def test_create_source_with_unknown_feature(self):
        """Can only use known features in config"""
        self.login()
        data = {
            "name": faker.word(),
            "url": faker.url(),
            "backend": "factory",
            "config": {
                "features": {"unknown": True},
            },
        }
        response = self.post(url_for("api.harvest_sources"), data)

        assert400(response)

    def test_create_source_with_false_feature(self):
        """It should handled negative values"""
        self.login()
        data = {
            "name": faker.word(),
            "url": faker.url(),
            "backend": "factory",
            "config": {
                "features": {
                    "test": False,
                    "toggled": False,
                }
            },
        }
        response = self.post(url_for("api.harvest_sources"), data)

        assert201(response)

        source = response.json
        assert source["config"] == {
            "features": {
                "test": False,
                "toggled": False,
            }
        }

    def test_create_source_with_not_boolean_feature(self):
        """It should handled negative values"""
        self.login()
        data = {
            "name": faker.word(),
            "url": faker.url(),
            "backend": "factory",
            "config": {
                "features": {
                    "test": "not a boolean",
                }
            },
        }
        response = self.post(url_for("api.harvest_sources"), data)

        assert400(response)

    def test_create_source_with_config_with_custom_key(self):
        self.login()
        data = {
            "name": faker.word(),
            "url": faker.url(),
            "backend": "factory",
            "config": {"custom": "value", "apikey": "secret-key"},
        }
        response = self.post(url_for("api.harvest_sources"), data)

        assert201(response)

        source = response.json
        assert source["config"] == {"custom": "value"}
        assert HarvestSource.objects.get(id=source["id"]).config == data["config"]

    def test_update_source(self):
        """It should update a source if owner or orga admin"""
        user = self.login()
        source = HarvestSourceFactory(owner=user)
        new_url = faker.url()
        data = {
            "name": source.name,
            "description": source.description,
            "url": new_url,
            "backend": "factory",
        }
        api_url = url_for("api.harvest_source", source=source)
        response = self.put(api_url, data)
        assert200(response)
        assert response.json["url"] == new_url

        source.reload()
        assert source.url == new_url

        # Source is now owned by orga, with user as admin
        source.organization = OrganizationFactory(members=[Member(user=user, role="admin")])
        source.save()
        api_url = url_for("api.harvest_source", source=source)
        response = self.put(api_url, data)
        assert200(response)

    @pytest.mark.parametrize(
        "payload, expected_config",
        [
            ({"name": "Renamed"}, {"custom": "value", "apikey": "secret"}),
            ({"config": {"new": 1}}, {"new": 1, "apikey": "secret"}),
            ({"config": None}, {"apikey": "secret"}),
            ({"config": {"apikey": "replacement"}}, {"apikey": "replacement"}),
            ({"config": {"apikey": None}}, {}),
            ({"url": "https://other.example.org/"}, {"custom": "value"}),
            ({"backend": "factory"}, {"custom": "value"}),
            ({"url": "https://other.example.org/", "config": {}}, {}),
            (
                {"url": "https://other.example.org/", "config": {"apikey": "new"}},
                {"apikey": "new"},
            ),
        ],
    )
    def test_update_source_api_key(self, payload, expected_config):
        source = HarvestSourceFactory(
            owner=self.login(),
            backend="ckan" if "backend" in payload else "factory",
            url="https://source.example.org/",
            config={"custom": "value", "apikey": "secret"},
        )

        response = self.put(url_for("api.harvest_source", source=source), payload)

        assert200(response)
        assert "apikey" not in response.json["config"]
        assert source.reload().config == expected_config

    def test_update_source_config_without_resending_backend(self):
        """A config sent alone is still validated against the backend already stored"""
        user = self.login()
        source = HarvestSourceFactory(owner=user)

        api_url = url_for("api.harvest_source", source=source)
        response = self.put(api_url, {"config": {"filters": [{"key": "unknown", "value": "any"}]}})
        assert400(response)

        response = self.put(api_url, {"config": {"filters": [{"key": "test", "value": 42}]}})
        assert200(response)

    def test_update_source_with_unknown_backend(self):
        """A backend sent alone is still validated"""
        user = self.login()
        source = HarvestSourceFactory(owner=user)

        api_url = url_for("api.harvest_source", source=source)
        response = self.put(api_url, {"backend": "not-a-backend"})

        assert400(response)

    def test_update_source_with_a_stored_backend_no_longer_enabled(self):
        """A backend left out of the payload is validated against the enabled ones too"""
        user = self.login()
        source = HarvestSourceFactory(owner=user, backend="not-enabled-anymore")

        api_url = url_for("api.harvest_source", source=source)
        response = self.put(api_url, {"url": faker.url()})

        assert400(response)

    def test_update_source_renaming_redirects_the_previous_slug(self):
        """Renaming a source moves its slug and leaves the previous one redirecting"""
        user = self.login()
        source = HarvestSourceFactory(owner=user, name="Old name")
        previous_url = url_for("api.harvest_source", source=source)

        response = self.put(previous_url, {"name": "New name"})
        assert200(response)
        assert response.json["slug"] == "new-name"

        source.reload()
        assert source.slug == "new-name"
        assert_redirects(self.get(previous_url), url_for("api.harvest_source", source=source))

    def test_update_source_resending_its_producer(self):
        """Clients resend the unchanged producer on every save: that is not a change"""
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        source = HarvestSourceFactory(organization=org)

        api_url = url_for("api.harvest_source", source=source)
        response = self.put(api_url, {"organization": str(org.id), "owner": None})

        assert200(response)
        source.reload()
        assert source.organization == org

    def test_update_source_cannot_change_its_producer(self):
        """The producer is set at creation and cannot be transferred through an update"""
        user = self.login()
        source = HarvestSourceFactory(owner=user)
        new_org = OrganizationFactory(members=[Member(user=user, role="admin")])

        api_url = url_for("api.harvest_source", source=source)
        response = self.put(api_url, {"organization": str(new_org.id)})

        assert400(response)
        source.reload()
        assert source.organization is None
        assert source.owner == user

    def test_update_source_require_permission(self):
        """It should not update a source if not the owner"""
        self.login()
        source = HarvestSourceFactory()
        new_url: str = faker.url()
        data = {
            "name": source.name,
            "description": source.description,
            "url": new_url,
            "backend": "factory",
        }
        api_url: str = url_for("api.harvest_source", source=source)
        response = self.put(api_url, data)

        assert403(response)

    def test_validate_source(self):
        """It should allow to validate a source if admin"""
        user = self.login(AdminFactory())
        source = HarvestSourceFactory()

        data = {"state": VALIDATION_ACCEPTED}
        url = url_for("api.validate_harvest_source", source=source)
        response = self.post(url, data)
        assert200(response)

        source.reload()
        assert source.validation.state == VALIDATION_ACCEPTED
        assert source.validation.by == user

    def test_reject_source(self):
        """It should allow to reject a source if admin"""
        user = self.login(AdminFactory())
        source = HarvestSourceFactory()

        data = {"state": VALIDATION_REFUSED, "comment": "Not valid"}
        url = url_for("api.validate_harvest_source", source=source)
        response = self.post(url, data)
        assert200(response)

        source.reload()
        assert source.validation.state == VALIDATION_REFUSED
        assert source.validation.comment == "Not valid"
        assert source.validation.by == user

    def test_validate_source_rejects_unknown_state(self):
        """An unknown `state` value must be rejected with 400, not silently treated as a refusal"""
        self.login(AdminFactory())
        source = HarvestSourceFactory()

        data = {"state": "not_a_real_state", "comment": "anything"}
        response = self.post(url_for("api.validate_harvest_source", source=source), data)
        assert400(response)

        source.reload()
        assert source.validation.state == VALIDATION_PENDING

    def test_reject_source_without_comment_fails(self):
        """Rejection requires a comment (required_if check on the comment field)"""
        self.login(AdminFactory())
        source = HarvestSourceFactory()

        data = {"state": VALIDATION_REFUSED}
        response = self.post(url_for("api.validate_harvest_source", source=source), data)
        assert400(response)

        source.reload()
        assert source.validation.state == VALIDATION_PENDING

    def test_reject_source_with_an_empty_comment_fails(self):
        """An empty comment is no comment: it must be rejected like an absent one"""
        self.login(AdminFactory())
        source = HarvestSourceFactory()

        data = {"state": VALIDATION_REFUSED, "comment": "  "}
        response = self.post(url_for("api.validate_harvest_source", source=source), data)
        assert400(response)

        source.reload()
        assert source.validation.state == VALIDATION_PENDING

    def test_validate_source_is_admin_only(self):
        """It should allow to validate a source if admin"""
        self.login()
        source = HarvestSourceFactory()

        data = {"validate": True}
        url = url_for("api.validate_harvest_source", source=source)
        response = self.post(url, data)
        assert403(response)

    def test_get_source(self):
        source = HarvestSourceFactory(config={"apikey": "secret-key", "custom": "value"})

        url = url_for("api.harvest_source", source=source)
        response = self.get(url)
        assert200(response)
        assert response.json["config"] == {"custom": "value"}

    def test_list_sources_hides_api_key(self):
        HarvestSourceFactory(config={"apikey": "secret-key"})

        response = self.get(url_for("api.harvest_sources"))
        assert200(response)
        assert response.json["data"][0]["config"] == {}

    def test_get_missing_source(self):
        url = url_for("api.harvest_source", source="685bb38b9cb9284b93fd9e72")
        response = self.get(url)
        assert404(response)

    def test_get_source_exposes_last_job_with_item_counters(self):
        """A source exposes its last job nested, whose `items` link must carry the
        stored counters — even though `last_job` is queried in a reduced form that
        excludes the embedded items themselves (`get_last_job(reduced=True)`). This
        locks that the counters survive the reduced/no_dereference query.
        """
        source = HarvestSourceFactory()
        HarvestJobFactory(
            source=source,
            status="done",
            items=[
                HarvestItem(status="done", dataset=DatasetFactory()),
                HarvestItem(status="failed", dataservice=DataserviceFactory()),
            ],
        )

        response = self.get(url_for("api.harvest_source", source=source))
        assert200(response)

        last_job = response.json["last_job"]
        assert last_job is not None
        items_link = last_job["items"]
        assert items_link["rel"] == "subsection"
        assert items_link["href"].endswith("/items/")
        assert items_link["total"] == 2
        assert items_link["by_status"]["done"] == 1
        assert items_link["by_status"]["failed"] == 1
        assert items_link["by_type"] == {"dataset": 1, "dataservice": 1}

    def test_source_preview(self):
        user = self.login()
        source = HarvestSourceFactory(backend="factory", owner=user)

        url = url_for("api.preview_harvest_source", source=source)
        response = self.get(url)
        assert200(response)

        assert_preview_datasets_have_no_link(response)

    @pytest.mark.options(HARVEST_ENABLE_MANUAL_RUN=True)
    def test_run_source(self, mocker: MockerFixture):
        launch = mocker.patch.object(actions.harvest, "delay")
        user = self.login()

        source = HarvestSourceFactory(
            backend="factory",
            owner=user,
            validation=HarvestSourceValidation(state=VALIDATION_ACCEPTED),
        )

        url = url_for("api.run_harvest_source", source=source)
        response = self.post(url)
        assert200(response)

        launch.assert_called()

    @pytest.mark.options(HARVEST_ENABLE_MANUAL_RUN=False)
    def test_cannot_run_source_if_disabled(self, mocker: MockerFixture):
        launch = mocker.patch.object(actions.harvest, "delay")
        user = self.login()

        source = HarvestSourceFactory(
            backend="factory",
            owner=user,
            validation=HarvestSourceValidation(state=VALIDATION_ACCEPTED),
        )

        url = url_for("api.run_harvest_source", source=source)
        response = self.post(url)
        assert400(response)

        launch.assert_not_called()

    @pytest.mark.options(HARVEST_ENABLE_MANUAL_RUN=True)
    def test_cannot_run_source_if_not_owned(self, mocker: MockerFixture):
        launch = mocker.patch.object(actions.harvest, "delay")
        other_user = UserFactory()
        self.login()

        source = HarvestSourceFactory(
            backend="factory",
            owner=other_user,
            validation=HarvestSourceValidation(state=VALIDATION_ACCEPTED),
        )

        url = url_for("api.run_harvest_source", source=source)
        response = self.post(url)
        assert403(response)

        launch.assert_not_called()

    @pytest.mark.options(HARVEST_ENABLE_MANUAL_RUN=True)
    def test_cannot_run_source_if_not_validated(self, mocker: MockerFixture):
        launch = mocker.patch.object(actions.harvest, "delay")
        user = self.login()

        source = HarvestSourceFactory(
            backend="factory",
            owner=user,
            validation=HarvestSourceValidation(state=VALIDATION_PENDING),
        )

        url = url_for("api.run_harvest_source", source=source)
        response = self.post(url)
        assert400(response)

        launch.assert_not_called()

    def test_source_from_config(self):
        self.login()
        data = {"name": faker.word(), "url": faker.url(), "backend": "factory"}
        response = self.post(url_for("api.preview_harvest_source_config"), data)
        assert200(response)

        assert_preview_datasets_have_no_link(response)

    @pytest.mark.parametrize(
        "payload",
        argvalues(
            ({"url": faker.url(), "backend": "factory"}, "no-name"),
            ({"name": faker.word(), "backend": "factory"}, "no-url"),
            ({"name": faker.word(), "url": faker.url()}, "no-backend"),
            ({"name": faker.word(), "url": faker.url(), "backend": ""}, "empty-backend"),
            ({"name": faker.word(), "url": "not-an-url", "backend": "factory"}, "invalid-url"),
        ),
    )
    def test_source_from_incomplete_config(self, payload):
        """The preview never saves, so it validates the source explicitly"""
        self.login()
        response = self.post(url_for("api.preview_harvest_source_config"), payload)

        assert400(response)

    def test_source_from_config_previews_as_the_current_user(self):
        """A preview harvests as the producer creating the same source would"""
        user = self.login()
        data = {"name": faker.word(), "url": faker.url(), "backend": "factory"}
        response = self.post(url_for("api.preview_harvest_source_config"), data)

        assert200(response)
        assert all(
            item["dataset"]["owner"]["id"] == str(user.id) for item in response.json["items"]
        )

    def test_delete_source(self):
        user = self.login()
        source = HarvestSourceFactory(owner=user)

        url = url_for("api.harvest_source", source=source)
        response = self.delete(url)
        assert204(response)

        deleted_sources = HarvestSource.objects(deleted__exists=True)
        assert len(deleted_sources) == 1

    def test_delete_source_require_permission(self):
        """It should not delete a source if not the owner"""
        self.login()
        source = HarvestSourceFactory()

        url = url_for("api.harvest_source", source=source)
        response = self.delete(url)

        assert403(response)

    def test_schedule_source(self):
        """It should allow to schedule a source if admin"""
        self.login(AdminFactory())
        source = HarvestSourceFactory()

        data = "0 0 * * *"
        url = url_for("api.schedule_harvest_source", source=source)
        response = self.post(url, data)
        assert200(response)

        assert response.json["schedule"] == "0 0 * * *"

        source.reload()
        assert source.periodic_task is not None
        periodic_task = source.periodic_task
        assert periodic_task.crontab.hour == "0"
        assert periodic_task.crontab.minute == "0"
        assert periodic_task.crontab.day_of_week == "*"
        assert periodic_task.crontab.day_of_month == "*"
        assert periodic_task.crontab.month_of_year == "*"
        assert periodic_task.enabled

    def test_schedule_source_is_admin_only(self):
        """It should only allow admins to schedule a source"""
        self.login()
        source = HarvestSourceFactory()

        data = "0 0 * * *"
        url = url_for("api.schedule_harvest_source", source=source)
        response = self.post(url, data)
        assert403(response)

        source.reload()
        assert source.periodic_task is None

    def test_unschedule_source(self):
        """It should allow to unschedule a source if admin"""
        self.login(AdminFactory())
        periodic_task = PeriodicTask.objects.create(
            task="harvest",
            name=faker.name(),
            description=faker.sentence(),
            enabled=True,
            crontab=PeriodicTask.Crontab(),
        )
        source = HarvestSourceFactory(periodic_task=periodic_task)

        url = url_for("api.schedule_harvest_source", source=source)
        response = self.delete(url)
        assert204(response)

        source.reload()
        assert source.periodic_task is None

    def test_unschedule_source_is_admin_only(self):
        """It should only allow admins to unschedule a source"""
        self.login()
        periodic_task = PeriodicTask.objects.create(
            task="harvest",
            name=faker.name(),
            description=faker.sentence(),
            enabled=True,
            crontab=PeriodicTask.Crontab(),
        )
        source = HarvestSourceFactory(periodic_task=periodic_task)

        url = url_for("api.schedule_harvest_source", source=source)
        response = self.delete(url)
        assert403(response)

        source.reload()
        assert source.periodic_task is not None

    def test_get_unknown_job(self):
        """An unknown job ID is a 404, on the job and on its items subresource.

        Regression test: the raw `DoesNotExist` used to bubble up as a 500.
        """
        unknown = str(ObjectId())

        assert404(self.get(url_for("api.harvest_job", job=unknown)))
        assert404(self.get(url_for("api.harvest_job_items", job=unknown)))

    def test_get_job_with_a_malformed_id(self):
        """A malformed ID designates no resource either: 404, not a validation error."""
        assert404(self.get(url_for("api.harvest_job", job="not-an-object-id")))
        assert404(self.get(url_for("api.harvest_job_items", job="not-an-object-id")))

    def test_job_converters_never_load_the_data_blob(self):
        """The heavy `data` blob is never serialized by the read endpoints, so both
        converters exclude it from the query — it dominates the document size."""
        job = HarvestJobFactory(
            data={"raw": "a very heavy blob"},
            items=[HarvestItem(remote_id="1"), HarvestItem(remote_id="2")],
        )

        with_items = HarvestJobConverter(current_app.url_map).to_python(str(job.id))
        without_items = HarvestJobWithoutItemsConverter(current_app.url_map).to_python(str(job.id))

        # Excluded from the projection: the field falls back to its default.
        assert with_items.data == {}
        assert without_items.data == {}
        # Only the items subresource route loads them.
        assert len(with_items.items) == 2
        assert without_items.items == []

    def test_get_job_error_details_hidden_from_non_admin(self):
        """Error `details` (stack traces / internal info) must only be exposed to admins.

        Regression test: before this was fixed, the lambda checked truthiness of the
        `admin_permission` object instead of `.can()`, which leaked details to everyone.
        """
        job = HarvestJobFactory(
            errors=[HarvestError(message="oops", details="secret stack trace")],
        )

        response = self.get(url_for("api.harvest_job", job=job))
        assert200(response)
        assert response.json["errors"][0]["message"] == "oops"
        assert response.json["errors"][0]["details"] is None

        self.login(AdminFactory())
        response = self.get(url_for("api.harvest_job", job=job))
        assert200(response)
        assert response.json["errors"][0]["details"] == "secret stack trace"

    def test_get_job_source_is_a_reference_object(self):
        """A job exposes its source as a {id, class, name} reference, not a bare string ID.

        This is a contract change vs the v1 API (which returned the source ID as a string).
        Locking it here so the breaking change shows up in the diff if it's ever reverted.
        """
        source = HarvestSourceFactory()
        job = HarvestJobFactory(source=source)

        response = self.get(url_for("api.harvest_job", job=job))
        assert200(response)
        assert response.json["source"] == {
            "id": str(source.id),
            "class": "HarvestSource",
            "name": source.name,
        }

    def test_get_job_items_link(self):
        """A job exposes its items as a paginated subresource link with counters"""
        job = HarvestJobFactory(
            items=[
                HarvestItem(dataset=DatasetFactory()),
                HarvestItem(dataservice=DataserviceFactory()),
                HarvestItem(dataset=DatasetFactory(), remote_url="https://my.remote.example.com"),
            ],
        )
        response = self.get(url_for("api.harvest_job", job=job))
        assert200(response)
        items_link = response.json["items"]
        assert items_link["rel"] == "subsection"
        assert items_link["type"] == "GET"
        assert items_link["href"].endswith(f"/harvest/job/{job.id}/items/")
        assert items_link["total"] == 3
        assert items_link["by_status"] == {
            "pending": 3,
            "started": 0,
            "done": 0,
            "failed": 0,
            "skipped": 0,
            "archived": 0,
        }
        assert items_link["by_type"] == {"dataset": 2, "dataservice": 1}

    def test_list_jobs(self):
        """The jobs list endpoint returns a source's jobs, newest first."""
        source = HarvestSourceFactory()
        HarvestJobFactory.create_batch(3, source=source)
        HarvestJobFactory()  # belongs to another source

        response = self.get(url_for("api.harvest_jobs", source=source))
        assert200(response)
        assert response.json["total"] == 3

    def test_list_jobs_exposes_item_counters_from_stored_metrics(self):
        """Listing jobs excludes the embedded `items` (and `data`) from the query,
        so the `items` link counters must come from the stored metrics — not from
        len(job.items), which would force loading and dereferencing every item.

        Asserting correct counters while the items are excluded is the functional
        proof that they are read from the stored fields and never from the items.
        """
        source = HarvestSourceFactory()
        HarvestJobFactory(
            source=source,
            items=[
                HarvestItem(status="done", dataset=DatasetFactory()),
                HarvestItem(status="failed", dataservice=DataserviceFactory()),
            ],
        )

        response = self.get(url_for("api.harvest_jobs", source=source))
        assert200(response)
        items_link = response.json["data"][0]["items"]
        assert items_link["total"] == 2
        assert items_link["by_status"]["done"] == 1
        assert items_link["by_status"]["failed"] == 1
        assert items_link["by_type"] == {"dataset": 1, "dataservice": 1}

    def test_job_counters_recomputed_on_save(self):
        """The stored item counters are kept up to date on every save."""
        job = HarvestJobFactory(items=[HarvestItem(status="done", dataset=DatasetFactory())])
        assert job.items_by_status["done"] == 1
        assert job.items_by_type["dataset"] == 1
        assert job.items_by_type["dataservice"] == 0

        job.items.append(HarvestItem(status="failed", dataservice=DataserviceFactory()))
        job.save()
        job.reload()

        assert job.items_by_status["done"] == 1
        assert job.items_by_status["failed"] == 1
        assert job.items_by_type == {"dataset": 1, "dataservice": 1}

    def test_get_job_does_not_load_or_dereference_items(self):
        """Reading a job exposes the item counters from stored metrics and never
        loads the items themselves, so its query count is constant whether or not
        the items hold dataset references.

        With the previous live counters, the link's `total` did `len(job.items)`,
        which loaded the items list and dereferenced every dataset in one extra
        batched query — so a job with referenced items cost one query more. The
        two remaining queries are: loading the job + dereferencing its `source`
        (serialized as a {id, class} reference).
        """

        def read_job_query_count(*, with_refs):
            items = [
                HarvestItem(dataset=DatasetFactory()) if with_refs else HarvestItem()
                for _ in range(5)
            ]
            job = HarvestJobFactory(items=items)
            with query_counter() as counter:
                response = self.get(url_for("api.harvest_job", job=job))
                assert200(response)
                assert response.json["items"]["total"] == 5
                assert response.json["items"]["by_type"]["dataset"] == (5 if with_refs else 0)
                return int(counter)

        assert read_job_query_count(with_refs=True) == read_job_query_count(with_refs=False) == 2

    def test_backfill_item_metrics_migration(self):
        """The backfill migration must reproduce exactly what clean() computes
        for existing jobs that predate the stored counters."""
        job = HarvestJobFactory(
            items=[
                HarvestItem(status="done", dataset=DatasetFactory()),
                HarvestItem(status="failed", dataservice=DataserviceFactory()),
                HarvestItem(status="done"),
            ],
        )
        expected_total = job.items_total
        expected_status = dict(job.items_by_status)
        expected_type = dict(job.items_by_type)
        assert expected_total == 3
        assert expected_type == {"dataset": 1, "dataservice": 1}

        # Simulate a pre-migration job by stripping the stored counters.
        db = get_db()
        db[HarvestJob._get_collection_name()].update_one(
            {"_id": job.id},
            {"$unset": {"items_total": "", "items_by_status": "", "items_by_type": ""}},
        )

        migrations.get("2026-06-01-backfill-harvest-job-item-metrics.py").migrate(db)

        job.reload()
        assert job.items_total == expected_total
        assert job.items_by_status == expected_status
        assert job.items_by_type == expected_type

    def test_list_items(self):
        """It should fetch the harvest items list from the dedicated paginated endpoint"""
        dataset = DatasetFactory()
        dataservice = DataserviceFactory()
        job = HarvestJobFactory(
            items=[
                HarvestItem(dataset=dataset),
                HarvestItem(dataservice=dataservice),
                HarvestItem(dataset=DatasetFactory(), remote_url="https://my.remote.example.com"),
            ],
        )
        response = self.get(url_for("api.harvest_job_items", job=job))
        assert200(response)
        assert response.json["total"] == 3
        assert len(response.json["data"]) == 3
        assert set(response.json["data"][0].keys()) == {
            "created",
            "started",
            "ended",
            "dataset",
            "dataservice",
            "remote_url",
            "remote_id",
            "args",
            "errors",
            "kwargs",
            "logs",
            "status",
        }
        # Make sure appropriate dataset or dataservice is set
        assert response.json["data"][0]["dataset"] is not None
        assert response.json["data"][0]["dataservice"] is None
        assert response.json["data"][1]["dataset"] is None
        assert response.json["data"][1]["dataservice"] is not None
        # Make sure remote_url is exposed if exists
        assert response.json["data"][1]["remote_url"] is None
        assert response.json["data"][2]["remote_url"] == "https://my.remote.example.com"

        # Dataset and dataservice references must expose enough info for the frontend
        # to render a link (title + URLs), not just {id, class}.
        dataset_ref = response.json["data"][0]["dataset"]
        assert dataset_ref["id"] == str(dataset.id)
        assert dataset_ref["class"] == "Dataset"
        assert dataset_ref["title"] == dataset.title
        assert dataset_ref["page"] == dataset.self_web_url()
        assert dataset_ref["uri"] == dataset.self_api_url()

        dataservice_ref = response.json["data"][1]["dataservice"]
        assert dataservice_ref["id"] == str(dataservice.id)
        assert dataservice_ref["class"] == "Dataservice"
        assert dataservice_ref["title"] == dataservice.title
        assert dataservice_ref["self_web_url"] == dataservice.self_web_url()
        assert dataservice_ref["self_api_url"] == dataservice.self_api_url()

    def test_list_items_paginated(self):
        """Items endpoint paginates with page/page_size"""
        job = HarvestJobFactory(items=[HarvestItem() for _ in range(5)])
        response = self.get(url_for("api.harvest_job_items", job=job, page=2, page_size=2))
        assert200(response)
        assert response.json["total"] == 5
        assert response.json["page"] == 2
        assert response.json["page_size"] == 2
        assert len(response.json["data"]) == 2

    def test_list_items_paginated_links(self):
        """Items endpoint exposes next_page/previous_page URLs at the right places"""
        job = HarvestJobFactory(items=[HarvestItem() for _ in range(5)])

        first = self.get(url_for("api.harvest_job_items", job=job, page=1, page_size=2))
        assert200(first)
        assert first.json["previous_page"] is None
        assert "page=2" in first.json["next_page"]

        middle = self.get(url_for("api.harvest_job_items", job=job, page=2, page_size=2))
        assert200(middle)
        assert "page=1" in middle.json["previous_page"]
        assert "page=3" in middle.json["next_page"]

        last = self.get(url_for("api.harvest_job_items", job=job, page=3, page_size=2))
        assert200(last)
        assert "page=2" in last.json["previous_page"]
        assert last.json["next_page"] is None

    def test_list_items_past_last_page_returns_404(self):
        """Requesting a page beyond the last one returns 404 (Pagination aborts
        when a non-first page holds no item)."""
        job = HarvestJobFactory(items=[HarvestItem() for _ in range(5)])
        response = self.get(url_for("api.harvest_job_items", job=job, page=4, page_size=2))
        assert404(response)

    def test_list_items_filtered_by_status(self):
        """Items endpoint accepts a status filter"""
        job = HarvestJobFactory(
            items=[
                HarvestItem(status="done"),
                HarvestItem(status="done"),
                HarvestItem(status="failed"),
                HarvestItem(status="skipped"),
            ],
        )
        response = self.get(url_for("api.harvest_job_items", job=job, status="done"))
        assert200(response)
        assert response.json["total"] == 2
        assert {item["status"] for item in response.json["data"]} == {"done"}

        response = self.get(url_for("api.harvest_job_items", job=job, status="failed"))
        assert200(response)
        assert response.json["total"] == 1

    def test_list_items_filtered_by_unknown_status(self):
        """Status filter rejects unknown values"""
        job = HarvestJobFactory(items=[HarvestItem()])
        response = self.get(url_for("api.harvest_job_items", job=job, status="bogus"))
        assert400(response)

    def test_get_source_permissions_as_anonymous(self):
        """It should return all permissions as False for anonymous users"""
        source = HarvestSourceFactory()

        url = url_for("api.harvest_source", source=source)
        response = self.get(url)
        assert200(response)

        assert "permissions" in response.json
        permissions = response.json["permissions"]
        assert permissions["edit"] is False
        assert permissions["delete"] is False
        assert permissions["run"] is False
        assert permissions["preview"] is False
        assert permissions["validate"] is False
        assert permissions["schedule"] is False

    def test_get_source_permissions_as_owner(self):
        """It should return owner permissions as True for source owner"""
        user = self.login()
        source = HarvestSourceFactory(owner=user)

        url = url_for("api.harvest_source", source=source)
        response = self.get(url)
        assert200(response)

        permissions = response.json["permissions"]
        assert permissions["edit"] is True
        assert permissions["delete"] is True
        assert permissions["run"] is True
        assert permissions["preview"] is True
        assert permissions["validate"] is False
        assert permissions["schedule"] is False

    def test_get_source_permissions_as_org_admin(self):
        """It should return owner permissions as True for org admins"""
        user = self.login()
        member = Member(user=user, role="admin")
        org = OrganizationFactory(members=[member])
        source = HarvestSourceFactory(organization=org)

        url = url_for("api.harvest_source", source=source)
        response = self.get(url)
        assert200(response)

        permissions = response.json["permissions"]
        assert permissions["edit"] is True
        assert permissions["delete"] is True
        assert permissions["run"] is True
        assert permissions["preview"] is True
        assert permissions["validate"] is False
        assert permissions["schedule"] is False

    def test_get_source_permissions_as_org_editor(self):
        """It should return only preview permission as True for org editors"""
        user = self.login()
        member = Member(user=user, role="editor")
        org = OrganizationFactory(members=[member])
        source = HarvestSourceFactory(organization=org)

        url = url_for("api.harvest_source", source=source)
        response = self.get(url)
        assert200(response)

        permissions = response.json["permissions"]
        assert permissions["edit"] is False
        assert permissions["delete"] is False
        assert permissions["run"] is False
        assert permissions["preview"] is True
        assert permissions["validate"] is False
        assert permissions["schedule"] is False

    def test_get_source_permissions_as_superadmin(self):
        """It should return all permissions as True for admin users"""
        self.login(AdminFactory())
        source = HarvestSourceFactory()

        url = url_for("api.harvest_source", source=source)
        response = self.get(url)
        assert200(response)

        permissions = response.json["permissions"]
        assert permissions["edit"] is True
        assert permissions["delete"] is True
        assert permissions["run"] is True
        assert permissions["preview"] is True
        assert permissions["validate"] is True
        assert permissions["schedule"] is True

    def test_get_source_permissions_as_other_user(self):
        """It should return all permissions as False for non-owner users"""
        self.login()
        source = HarvestSourceFactory()  # owned by another user

        url = url_for("api.harvest_source", source=source)
        response = self.get(url)
        assert200(response)

        permissions = response.json["permissions"]
        assert permissions["edit"] is False
        assert permissions["delete"] is False
        assert permissions["run"] is False
        assert permissions["preview"] is False
        assert permissions["validate"] is False
        assert permissions["schedule"] is False

    def test_preview_source_require_permission(self):
        """It should not allow preview if not the owner"""
        self.login()
        source = HarvestSourceFactory()  # owned by another user

        url = url_for("api.preview_harvest_source", source=source)
        response = self.get(url)
        assert403(response)
