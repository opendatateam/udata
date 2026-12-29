import json
from datetime import UTC, datetime
from io import BytesIO

import pytest
from flask import url_for

from udata.auth.grants import Action, Role
from udata.core.dataservices.factories import DataserviceFactory
from udata.core.dataset.constants import DEFAULT_LICENSE
from udata.core.dataset.factories import DatasetFactory, LicenseFactory, ResourceFactory
from udata.core.organization.factories import OrganizationFactory
from udata.core.reuse.factories import ReuseFactory
from udata.core.user.factories import AdminFactory
from udata.tests.api import PytestOnlyAPITestCase

from .permission_helpers import REMOTE, grantee, key_headers


def remote_dataset(count=1, **kwargs):
    resources = ResourceFactory.build_batch(count, filetype="remote")
    # Built resources get their final ids and dates on save.
    return DatasetFactory(org=True, resources=resources, **kwargs).reload()


class DatasetPutTest(PytestOnlyAPITestCase):
    def test_replace_only_key_on_full_dataset(self):
        LicenseFactory(id=DEFAULT_LICENSE["id"])
        # Read as their defaults, which the client sends back.
        dataset = remote_dataset(frequency_date=datetime.now(UTC), license=None, frequency=None)
        url = url_for("api.dataset", dataset=dataset)
        headers = key_headers(dataset.organization, Action.REPLACE_RESOURCE)
        body = self.get(url, headers=headers).json
        body["resources"][0]["url"] = "https://example.org/new.csv"
        self.assert200(self.put(url, body, headers=headers))
        assert dataset.reload().resources[0].url == "https://example.org/new.csv"
        body["title"] = "Denied"
        self.assert403(self.put(url, body, headers=headers))

    @pytest.mark.parametrize("role", ["admins", "editors", "contributors"])
    def test_owner_must_transfer_personal_dataset(self, role):
        user = self.login()
        org = OrganizationFactory(**{role: [user]})
        dataset = DatasetFactory(owner=user)
        response = self.put(url_for("api.dataset", dataset=dataset), {"organization": str(org.id)})
        self.assert400(response)
        assert "transfer" in response.get_data(as_text=True)
        assert dataset.reload().organization is None and dataset.owner == user

    @pytest.mark.parametrize(
        "factory,arg,method,field,action",
        [
            (DatasetFactory, "dataset", "put", "archived", Action.ARCHIVE_DATASET),
            (DataserviceFactory, "dataservice", "patch", "archived_at", Action.ARCHIVE_DATASERVICE),
        ],
    )
    def test_archive_key_can_echo_blank_values(self, factory, arg, method, field, action):
        """Values stored blank are read back as null, which changes nothing."""
        obj = factory(organization=OrganizationFactory())
        type(obj)._get_collection().update_one({"_id": obj.id}, {"$set": {"acronym": ""}})
        headers = key_headers(obj.organization, action)
        url = url_for(f"api.{arg}", **{arg: obj.id})
        payload = {"acronym": self.get(url).json["acronym"], field: datetime.now(UTC).isoformat()}
        self.assert200(self.perform(method, url, data=payload, headers=headers))
        assert obj.reload()[field]

    def test_duplicate_ids_are_refused(self):
        dataset = remote_dataset()
        self.login(AdminFactory())
        url = url_for("api.dataset", dataset=dataset)
        response = self.put(url, {"resources": self.get(url).json["resources"] * 2})
        assert (response.status_code, len(dataset.reload().resources)) == (400, 1)

    def test_put_cannot_delete_a_dataset_with_a_doi(self):
        dataset = remote_dataset(doi="10.1234/x")
        self.login(AdminFactory())
        response = self.put(
            url_for("api.dataset", dataset=dataset), {"deleted": "2025-01-01T00:00:00"}
        )
        assert (response.status_code, dataset.reload().deleted) == (400, None)
        assert "DOI" in response.get_data(as_text=True)


class ModeratorPermissionsTest(PytestOnlyAPITestCase):
    @pytest.fixture(autouse=True)
    def login_moderator(self):
        self.login(grantee(Role.MODERATOR))

    def test_deleted_dataset_requires_restore(self):
        dataset = DatasetFactory(deleted=datetime.now(UTC), private=False)
        url = url_for("api.dataset", dataset=dataset)
        self.assertStatus(self.get(url), 410)
        assert self.get(url_for("api.datasets", deleted="true")).json["total"] == 0
        self.assert403(self.delete(url))

    @pytest.mark.parametrize(
        "factory,arg,method,field",
        [
            (DatasetFactory, "dataset", "put", "archived"),
            (ReuseFactory, "reuse", "put", "archived"),
            (DataserviceFactory, "dataservice", "patch", "archived_at"),
        ],
    )
    def test_can_echo_archive_date_but_not_clear_it(self, factory, arg, method, field):
        obj = factory(organization=OrganizationFactory(), **{field: datetime.now(UTC)})
        url = url_for(f"api.{arg}", **{arg: obj.id})
        data = {field: self.get(url).json[field], "description": "Corrected"}
        self.assert200(self.perform(method, url, data=data))
        assert obj.reload().description == "Corrected"
        self.assert403(self.perform(method, url, data={field: None}))
        assert obj.reload()[field]

    @pytest.mark.parametrize("field", [None, "description", "mime", "format"])
    def test_can_echo_resources_including_empty_metadata(self, field):
        if field:
            resource = ResourceFactory.build(filetype="remote", **{field: ""})
            dataset = DatasetFactory(resources=[resource])
        else:
            dataset = remote_dataset(2)
        url = url_for("api.dataset", dataset=dataset)
        resources = self.get(url).json["resources"]
        self.assert200(self.put(url, {"resources": resources}))

    @pytest.mark.parametrize(
        "change",
        [
            pytest.param(
                lambda rows: [*rows, ResourceFactory.as_dict(filetype="remote")], id="add"
            ),
            pytest.param(lambda rows: rows[::-1], id="reorder"),
            pytest.param(lambda rows: rows[:1], id="remove"),
            pytest.param(
                lambda rows: [{**rows[0], "url": "https://example.org/x.csv"}, rows[1]],
                id="replace",
            ),
        ],
    )
    def test_cannot_change_resources(self, change):
        dataset = remote_dataset(2)
        url = url_for("api.dataset", dataset=dataset)
        resources = self.get(url).json["resources"]
        before = [(r.id, r.url) for r in dataset.resources]
        self.assert403(self.put(url, {"resources": change(resources)}))
        assert [(r.id, r.url) for r in dataset.reload().resources] == before


class ResourcePermissionsTest(PytestOnlyAPITestCase):
    @pytest.fixture
    def dataset(self):
        return DatasetFactory(org=True, nb_resources=1)

    @pytest.mark.parametrize(
        "action,status,count", [(Action.UPDATE_RESOURCE, 403, 1), (Action.CREATE_RESOURCE, 201, 2)]
    )
    @pytest.mark.parametrize("upload", [False, True], ids=["remote", "upload"])
    def test_adding_a_resource_requires_create(self, dataset, action, status, count, upload):
        self.login(grantee(action))
        if upload:
            url = url_for("api.upload_new_dataset_resource", dataset=dataset)
            response = self.post(url, {"file": (BytesIO(b"aaa"), "test.csv")}, json=False)
        else:
            response = self.post(url_for("api.resources", dataset=dataset), REMOTE)
        self.assertStatus(response, status)
        assert len(dataset.reload().resources) == count

    @pytest.mark.parametrize(
        "action,status,count", [(Action.UPDATE_RESOURCE, 403, 1), (Action.DELETE_RESOURCE, 204, 0)]
    )
    def test_removing_a_resource_requires_delete(self, dataset, action, status, count):
        self.login(grantee(action))
        url = url_for("api.resource", dataset=dataset, rid=dataset.resources[0].id)
        self.assertStatus(self.delete(url), status)
        assert len(dataset.reload().resources) == count

    @pytest.mark.parametrize("metadata,status", [({}, 200), ({"title": "New title"}, 403)])
    def test_replace_key_cannot_send_metadata(self, dataset, metadata, status):
        resource = dataset.resources[0]
        url = url_for("api.upload_dataset_resource", dataset=dataset, rid=resource.id)
        headers = key_headers(dataset.organization, Action.REPLACE_RESOURCE)
        upload = {"file": (BytesIO(b"aaa"), "test.csv")}
        if metadata:
            upload["metadata"] = json.dumps(metadata)
        self.assertStatus(self.post(url, upload, json=False, headers=headers), status)
        assert dataset.reload().resources[0].title == resource.title
