import json
from datetime import UTC, datetime
from io import BytesIO

import pytest
from flask import url_for

from udata.auth.grants import Action, Grant, Role, Scope
from udata.core.dataservices.factories import DataserviceFactory
from udata.core.dataset.constants import DEFAULT_LICENSE
from udata.core.dataset.factories import DatasetFactory, LicenseFactory, ResourceFactory
from udata.core.organization.factories import OrganizationFactory
from udata.core.reuse.factories import ReuseFactory
from udata.core.user.factories import AdminFactory, UserFactory
from udata.tests.api import PytestOnlyAPITestCase

from .permission_helpers import org_key


class DatasetPutTest(PytestOnlyAPITestCase):
    def test_replace_only_key_on_full_dataset(self):
        LicenseFactory(id=DEFAULT_LICENSE["id"])
        # Read as their defaults, which the client sends back.
        dataset = self.dataset(1, frequency_date=datetime.now(UTC), license=None, frequency=None)
        url = url_for("api.dataset", dataset=dataset)
        headers = org_key(dataset.organization, Action.REPLACE_RESOURCE)[1]
        body = self.get(url, headers=headers).json
        body["resources"][0]["url"] = "https://example.org/new.csv"
        self.assert200(self.put(url, body, headers=headers))
        assert dataset.reload().resources[0].url == "https://example.org/new.csv"
        body["title"] = "Denied"
        self.assert403(self.put(url, body, headers=headers))

    def test_moderator_cannot_delete_an_already_deleted_dataset(self):
        self.moderator()
        dataset = DatasetFactory(deleted=datetime.now(UTC))
        self.assert403(self.delete(url_for("api.dataset", dataset=dataset)))

    @pytest.mark.parametrize("role", ["admins", "editors", "partial_editors"])
    def test_owner_must_transfer_personal_dataset(self, role):
        user = self.login()
        org = OrganizationFactory(**{role: [user]})
        dataset = DatasetFactory(owner=user)
        response = self.put(url_for("api.dataset", dataset=dataset), {"organization": str(org.id)})
        self.assert400(response)
        assert "transfer" in response.get_data(as_text=True)
        assert dataset.reload().organization is None and dataset.owner == user

    @pytest.mark.parametrize("field", ["description", "mime", "format"])
    def test_moderator_can_echo_empty_metadata(self, field):
        dataset = DatasetFactory(
            resources=[ResourceFactory.build(filetype="remote", **{field: ""})]
        )
        self.moderator()
        self.assert200(self.put_resources(dataset, self.read(dataset)))

    @pytest.mark.parametrize(
        "factory,endpoint,arg,field",
        [
            (DatasetFactory, "api.dataset", "dataset", "archived"),
            (ReuseFactory, "api.reuse", "reuse", "archived"),
            (DataserviceFactory, "api.dataservice", "dataservice", "archived_at"),
        ],
    )
    def test_echo_archive(self, factory, endpoint, arg, field):
        self.moderator()
        obj = factory(organization=OrganizationFactory(), **{field: datetime.now(UTC)})
        url = url_for(endpoint, **{arg: obj.id})
        body = self.get(url).json
        method = self.patch if arg == "dataservice" else self.put
        self.assert200(method(url, {field: body[field], "description": "Corrected"}))
        assert obj.reload().description == "Corrected"
        self.assert403(method(url, {field: None}))

    @pytest.mark.parametrize(
        "factory,endpoint,action",
        [
            (DatasetFactory, "api.dataset", Action.ARCHIVE_DATASET),
            (DataserviceFactory, "api.dataservice", Action.ARCHIVE_DATASERVICE),
        ],
    )
    def test_archive_key_can_echo_blank_values(self, factory, endpoint, action):
        """Values stored blank are read back as null, which changes nothing."""
        obj = factory(organization=OrganizationFactory())
        type(obj)._get_collection().update_one({"_id": obj.id}, {"$set": {"acronym": ""}})
        headers = org_key(obj.organization, action)[1]
        url = url_for(endpoint, **{endpoint.removeprefix("api."): obj.id})
        name = "archived_at" if factory is DataserviceFactory else "archived"
        payload = {"acronym": self.get(url).json["acronym"], name: datetime.now(UTC).isoformat()}
        method = self.patch if factory is DataserviceFactory else self.put
        self.assert200(method(url, payload, headers=headers))
        assert obj.reload()[name]

    def test_deleted_needs_restore(self):
        self.moderator()
        dataset = DatasetFactory(deleted=datetime.now(UTC), private=False)
        self.assertStatus(self.get(url_for("api.dataset", dataset=dataset)), 410)
        assert self.get(url_for("api.datasets", deleted="true")).json["total"] == 0

    def dataset(self, count=2, **kwargs):
        resources = [ResourceFactory.build(filetype="remote") for _ in range(count)]
        # Reloaded, as the ids and dates of a built resource are not those the API reads.
        return DatasetFactory(
            organization=OrganizationFactory(), resources=resources, **kwargs
        ).reload()

    def read(self, dataset):
        return self.get(url_for("api.dataset", dataset=dataset)).json["resources"]

    def put_resources(self, dataset, resources):
        return self.put(url_for("api.dataset", dataset=dataset), {"resources": resources})

    def moderator(self):
        return self.login(UserFactory(grants=[Grant(scope=Scope.PLATFORM, role=Role.MODERATOR)]))

    def test_moderator_echo_is_accepted(self):
        dataset = self.dataset()
        self.moderator()
        self.assert200(self.put_resources(dataset, self.read(dataset)))

    def test_moderator_cannot_add_a_resource(self):
        dataset = self.dataset(1)
        self.moderator()
        extra = ResourceFactory.as_dict(filetype="remote")
        response = self.put_resources(dataset, [*self.read(dataset), extra])
        assert (response.status_code, len(dataset.reload().resources)) == (403, 1)

    def test_moderator_cannot_reorder(self):
        dataset = self.dataset()
        ids = [r.id for r in dataset.resources]
        self.moderator()
        response = self.put_resources(dataset, self.read(dataset)[::-1])
        assert (response.status_code, [r.id for r in dataset.reload().resources]) == (403, ids)

    def test_moderator_cannot_drop_one_resource(self):
        dataset = self.dataset()
        self.moderator()
        response = self.put_resources(dataset, self.read(dataset)[:1])
        assert (response.status_code, len(dataset.reload().resources)) == (403, 2)

    def test_moderator_cannot_change_a_url(self):
        dataset = self.dataset(1)
        self.moderator()
        [resource] = self.read(dataset)
        response = self.put_resources(dataset, [{**resource, "url": "https://example.org/x.csv"}])
        assert (response.status_code, dataset.reload().resources[0].url) == (403, resource["url"])

    def test_duplicate_ids_are_refused(self):
        dataset = self.dataset(1)
        self.login(AdminFactory())
        response = self.put_resources(dataset, self.read(dataset) * 2)
        assert (response.status_code, len(dataset.reload().resources)) == (400, 1)

    def test_put_cannot_delete_a_dataset_with_a_doi(self):
        dataset = self.dataset(1, doi="10.1234/x")
        self.login(AdminFactory())
        response = self.put(
            url_for("api.dataset", dataset=dataset), {"deleted": "2025-01-01T00:00:00"}
        )
        assert (response.status_code, dataset.reload().deleted) == (400, None)
        assert "DOI" in response.get_data(as_text=True)

    @pytest.mark.usefixtures("instance_path")
    def test_replace_key_cannot_send_metadata(self):
        dataset = DatasetFactory(organization=OrganizationFactory(), resources=[ResourceFactory()])
        url = url_for("api.upload_dataset_resource", dataset=dataset, rid=dataset.resources[0].id)
        headers = org_key(dataset.organization, Action.REPLACE_RESOURCE)[1]
        statuses = [
            self.post(
                url, {"file": (BytesIO(b"aaa"), name), **extra}, json=False, headers=headers
            ).status_code
            # Two names: the storage refuses the same one twice within a second.
            for name, extra in (
                ("a.csv", {}),
                ("b.csv", {"metadata": json.dumps({"title": "New title"})}),
            )
        ]
        assert statuses == [200, 403]
        title = dataset.resources[0].title
        assert dataset.reload().resources[0].title == title
