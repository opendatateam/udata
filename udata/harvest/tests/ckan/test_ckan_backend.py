import json
import random
from datetime import date, datetime, timedelta
from io import BytesIO

import pytest
from mongoengine.connection import get_db

from udata.core import storages
from udata.core.dataset.constants import UpdateFrequency
from udata.core.dataset.factories import ResourceFactory
from udata.core.dataset.models import Checksum
from udata.core.organization.factories import OrganizationFactory
from udata.core.spatial.factories import GeoZoneFactory
from udata.harvest import actions
from udata.harvest.backends.ckan.harvesters import ALLOWED_RESOURCE_TYPES
from udata.harvest.backends.ckan.schemas.ckan import RESOURCE_TYPES
from udata.harvest.tests.factories import HarvestSourceFactory
from udata.models import Dataset
from udata.tests.api import PytestOnlyDBTestCase
from udata.utils import faker


@pytest.fixture
def source(ckan):
    org = OrganizationFactory()
    return HarvestSourceFactory(backend="ckan", url=ckan.BASE_URL, organization=org)


def ckan_package(data):
    result_data = {
        "id": faker.uuid4(),
        "metadata_modified": faker.date(),
        "tags": [],
        "license_id": None,
        "metadata_created": faker.date(),
        "type": "dataset",
        "author": None,
        "maintainer_email": None,
        "state": None,
        "author_email": None,
        "license_title": None,
        "organization": None,
        "private": False,
        "maintainer": None,
    }
    result_data.update(data)

    for res in result_data.get("resources", []):
        res.setdefault("id", faker.uuid4())
        res["resource_type"] = res.get("resource_type", "file")
        res["created"] = res.get("created", faker.date())
        res["last_modified"] = res.get("last_modified", faker.date())

    return {"success": True, "result": result_data}


@pytest.fixture
def harvest_ckan(request, source, ckan, rmock):
    """
    This fixture performs the harvesting and return the data, result
    and kwargs for this test case
    """

    fixture = request.node.get_closest_marker("ckan_data").args[0]
    values = request.getfixturevalue(fixture)
    data, kwargs = values if isinstance(values, tuple) else (values, {})
    result = ckan_package(data)

    rmock.get(
        ckan.PACKAGE_SHOW_URL,
        json=result,
        status_code=200,
        headers={"Content-Type": "application/json"},
    )
    rmock.get(
        ckan.PACKAGE_LIST_URL,
        json={"success": True, "result": [result["result"]["id"]]},
        status_code=200,
        headers={"Content-Type": "application/json"},
    )

    actions.run(source)
    source.reload()
    job = source.get_last_job()
    assert len(job.items) == 1

    return data, result, kwargs


##############################################################################
#                       Method fixtures and helpers                          #
##############################################################################


@pytest.fixture
def data(harvest_ckan):
    return harvest_ckan[0]


@pytest.fixture
def result(harvest_ckan):
    return harvest_ckan[1]


@pytest.fixture
def kwargs(harvest_ckan):
    return harvest_ckan[2]


def job_item_for(job, result):
    """Get the job item for a given result"""
    remote_id = result["result"]["id"]
    return next(i for i in job.items if i.remote_id == remote_id)


def dataset_for(result):
    """Get the dataset associated to a given result"""
    return Dataset.objects(harvest__remote_id=result["result"]["id"]).first()


##############################################################################
#                                Data Fixtures                               #
# These are functions () -> (dict, Any)                                      #
# The 1st dict is the ckan package_create API payload                        #
# The 2nd argument can ben whatever needs to be given to the test function   #
##############################################################################


@pytest.fixture
def resource_data():
    return {
        "id": faker.uuid4(),
        "position": faker.random_digit(),
        "name": faker.word(),
        "description": faker.sentence(),
        "format": faker.file_extension(),
        "mimetype": faker.mime_type(),
        "size": faker.random_digit(),
        "hash": faker.md5(),
        "created": faker.date(),
        "last_modified": faker.date(),
        "url": faker.unique_url(),
        "resource_type": random.choice(list(set(RESOURCE_TYPES) & set(ALLOWED_RESOURCE_TYPES))),
    }


@pytest.fixture
def minimal(resource_data):
    data = {
        "name": faker.unique_string(),
        "title": faker.sentence(),
        "notes": faker.paragraph(),
        "resources": [resource_data],
    }
    return data, {"resource_url": resource_data["url"]}


@pytest.fixture
def two_resources(resource_data):
    other = dict(resource_data, id=faker.uuid4(), name=faker.word(), url=faker.unique_url())
    return {
        "name": faker.unique_string(),
        "title": faker.sentence(),
        "notes": faker.paragraph(),
        "resources": [resource_data, other],
    }


@pytest.fixture
def non_uuid_resource_id(resource_data):
    resource_data["id"] = "42"
    data = {
        "name": faker.unique_string(),
        "title": faker.sentence(),
        "notes": faker.paragraph(),
        "resources": [resource_data],
    }
    return data


@pytest.fixture
def all_metadata(resource_data):
    resource_data.update(
        {
            "name": faker.sentence(),
            "description": faker.paragraph(),
            "url": faker.unique_url(),
            "mimetype": faker.mime_type(),
            "format": faker.file_extension(),
            "last_modified": "2022-09-30",
            "created": "2022-09-29",
        }
    )
    data = {
        "name": faker.unique_string(),
        "title": faker.sentence(),
        "notes": faker.paragraph(),
        "tags": [{"name": faker.unique_string(), "id": faker.unique_string()} for _ in range(3)],
        "resources": [resource_data],
    }
    return data, {"resource_data": resource_data}


@pytest.fixture
def spatial_geom_polygon(resource_data):
    polygon = faker.polygon()
    data = {
        "name": faker.unique_string(),
        "title": faker.sentence(),
        "notes": faker.paragraph(),
        "resources": [resource_data],
        "extras": [{"key": "spatial", "value": json.dumps(polygon)}],
    }
    return data, {"polygon": polygon}


@pytest.fixture
def spatial_geom_multipolygon(resource_data):
    multipolygon = faker.multipolygon()
    data = {
        "name": faker.unique_string(),
        "title": faker.sentence(),
        "notes": faker.paragraph(),
        "resources": [resource_data],
        "extras": [{"key": "spatial", "value": json.dumps(multipolygon)}],
    }
    return data, {"multipolygon": multipolygon}


@pytest.fixture
def spatial_geom_polygon_as_dict(resource_data):
    """
    Test case where extra["value"] is already a dict in CKAN (e.g., datasud.fr).
    In some CKAN instances, the spatial value is returned as a dict directly
    instead of a JSON string, so json.loads() would fail.
    """
    polygon = faker.polygon()
    data = {
        "name": faker.unique_string(),
        "title": faker.sentence(),
        "notes": faker.paragraph(),
        "resources": [resource_data],
        "extras": [{"key": "spatial", "value": polygon}],
    }
    return data, {"polygon": polygon}


@pytest.fixture
def known_spatial_text_name(resource_data):
    zone = GeoZoneFactory()
    data = {
        "name": faker.unique_string(),
        "title": faker.sentence(),
        "notes": faker.paragraph(),
        "resources": [resource_data],
        "extras": [{"key": "spatial-text", "value": zone.name}],
    }
    return data, {"zone": zone}


@pytest.fixture
def known_spatial_text_slug(resource_data):
    zone = GeoZoneFactory()
    data = {
        "name": faker.unique_string(),
        "title": faker.sentence(),
        "notes": faker.paragraph(),
        "resources": [resource_data],
        "extras": [{"key": "spatial-text", "value": zone.slug}],
    }
    return data, {"zone": zone}


@pytest.fixture
def multiple_known_spatial_text(resource_data):
    name = faker.word()
    GeoZoneFactory.create_batch(2, name=name)
    data = {
        "name": faker.unique_string(),
        "title": faker.sentence(),
        "notes": faker.paragraph(),
        "resources": [resource_data],
        "extras": [{"key": "spatial-text", "value": name}],
    }
    return data, {"name": name}


@pytest.fixture
def unknown_spatial_text(resource_data):
    spatial = "Somewhere"
    data = {
        "name": faker.unique_string(),
        "title": faker.sentence(),
        "notes": faker.paragraph(),
        "resources": [resource_data],
        "extras": [{"key": "spatial-text", "value": spatial}],
    }
    return data, {"spatial": spatial}


@pytest.fixture
def spatial_uri(resource_data):
    spatial = "http://www.geonames.org/2111964"
    data = {
        "name": faker.unique_string(),
        "title": faker.sentence(),
        "notes": faker.paragraph(),
        "resources": [resource_data],
        "extras": [{"key": "spatial-uri", "value": spatial}],
    }
    return data, {"spatial": spatial}


@pytest.fixture
def invalid_tags(resource_data):
    data = {
        "name": faker.unique_string(),
        "title": faker.sentence(),
        "notes": faker.paragraph(),
        "tags": [
            {"name": "a", "id": faker.unique_string()},  # too short
            {"name": "duplicate", "id": faker.unique_string()},
            {"name": "DuPliCate", "id": faker.unique_string()},
            {"name": "WAY TOO LONG KEYWORD THAT WILL BE CROPPED", "id": faker.unique_string()},
        ],
        "resources": [resource_data],
    }
    return data, {"resource_url": resource_data["url"]}


def with_spatial_extra(resource_data, value):
    return {
        "name": faker.unique_string(),
        "title": faker.sentence(),
        "notes": faker.paragraph(),
        "resources": [resource_data],
        "extras": [{"key": "spatial", "value": value}],
    }


@pytest.fixture
def spatial_geom_point(resource_data):
    return with_spatial_extra(resource_data, json.dumps({"type": "Point", "coordinates": [1, 2]}))


@pytest.fixture
def spatial_geom_without_type(resource_data):
    return with_spatial_extra(
        resource_data, json.dumps({"coordinates": [[[0, 0], [1, 0], [0, 0]]]})
    )


@pytest.fixture
def spatial_geom_unparsable(resource_data):
    return with_spatial_extra(resource_data, "{not json")


@pytest.fixture
def spatial_geom_invalid_polygon(resource_data):
    """A ring of three positions is no polygon."""
    return with_spatial_extra(
        resource_data, json.dumps({"type": "Polygon", "coordinates": [[[0, 0], [1, 1], [0, 0]]]})
    )


@pytest.fixture
def spatial_geom_three_dimensional(resource_data):
    return with_spatial_extra(
        resource_data,
        json.dumps(
            {"type": "Polygon", "coordinates": [[[0, 0, 1], [1, 0, 1], [1, 1, 1], [0, 0, 1]]]}
        ),
    )


@pytest.fixture
def spatial_geom_without_coordinates(resource_data):
    return with_spatial_extra(resource_data, json.dumps({"type": "MultiPolygon"}))


@pytest.fixture
def spatial_geom_not_an_object(resource_data):
    return with_spatial_extra(resource_data, [1, 2])


@pytest.fixture
def skipped_no_resources():
    return {
        "name": faker.unique_string(),
        "title": faker.sentence(),
        "notes": faker.paragraph(),
        "tags": [{"name": faker.unique_string(), "id": faker.unique_string()} for _ in range(3)],
        "resources": [],
    }


@pytest.fixture
def ckan_url_is_url(resource_data):
    url = faker.unique_url()
    data = {
        "name": faker.unique_string(),
        "title": faker.sentence(),
        "notes": faker.paragraph(),
        "resources": [resource_data],
        "url": url,
    }
    return data, {"url": url}


@pytest.fixture
def ckan_url_is_a_string(resource_data):
    url = faker.sentence()
    data = {
        "name": faker.unique_string(),
        "title": faker.sentence(),
        "notes": faker.paragraph(),
        "resources": [resource_data],
        "url": url,
    }
    return data, {"url": url}


@pytest.fixture
def frequency_as_rdf_uri(resource_data):
    data = {
        "name": faker.unique_string(),
        "title": faker.sentence(),
        "notes": faker.paragraph(),
        "resources": [resource_data],
        "extras": [{"key": "frequency", "value": "http://purl.org/cld/freq/daily"}],
    }
    return data, {"expected": UpdateFrequency.DAILY}


@pytest.fixture
def frequency_as_exact_match(resource_data):
    data = {
        "name": faker.unique_string(),
        "title": faker.sentence(),
        "notes": faker.paragraph(),
        "resources": [resource_data],
        "extras": [{"key": "frequency", "value": "daily"}],
    }
    return data, {"expected": UpdateFrequency.DAILY}


@pytest.fixture
def frequency_as_unknown_value(resource_data):
    value = "unkowwn-value"
    data = {
        "name": faker.unique_string(),
        "title": faker.sentence(),
        "notes": faker.paragraph(),
        "resources": [resource_data],
        "extras": [{"key": "frequency", "value": value}],
    }
    return data, {"expected": value}


@pytest.fixture
def empty_extras(resource_data):
    return {
        "name": faker.unique_string(),
        "title": faker.sentence(),
        "notes": faker.paragraph(),
        "resources": [resource_data],
        "extras": [
            {"key": "none", "value": None},
            {"key": "blank", "value": ""},
            {"key": "spaces", "value": "  "},
        ],
    }


##############################################################################
#                                     Tests                                  #
#                                                                            #
# They are using the `ckan_data` marker to specify the data fixture          #
# they rely on. This allows `data`, `result` and `kwargs` fixtures to be     #
# populated with the associated data harvest data                            #
##############################################################################


@pytest.mark.options(HARVESTER_BACKENDS=["ckan"])
class CkanBackendTest(PytestOnlyDBTestCase):
    @pytest.mark.ckan_data("minimal")
    def test_minimal_metadata(self, data, result, kwargs):
        resource_url = kwargs["resource_url"]

        dataset = dataset_for(result)
        assert dataset.title == data["title"]
        assert dataset.description == data["notes"]
        assert dataset.harvest.remote_id == result["result"]["id"]
        assert dataset.harvest.domain == "localhost"
        assert dataset.harvest.ckan_name == data["name"]
        assert len(dataset.resources) == 1

        resource = dataset.resources[0]
        assert resource.url == resource_url

    @pytest.mark.ckan_data("all_metadata")
    def test_all_metadata(self, data, result):
        resource_data = data["resources"][0]
        resource_result = result["result"]["resources"][0]

        dataset = dataset_for(result)
        assert dataset.title == data["title"]
        assert dataset.description == data["notes"]
        assert set(dataset.tags) == {t["name"] for t in data["tags"]}
        assert dataset.harvest.remote_id == result["result"]["id"]
        assert dataset.harvest.domain == "localhost"
        assert dataset.harvest.ckan_name == data["name"]
        assert len(dataset.resources) == 1

        resource = dataset.resources[0]
        assert resource.title == resource_data["name"]
        assert resource.description == resource_data["description"]
        assert resource.url == resource_data["url"]
        # Use result because format is normalized by CKAN
        assert resource.format == resource_result["format"].lower()
        assert resource.mime == resource_data["mimetype"].lower()
        assert resource.harvest.issued_at.date() == date(2022, 9, 29)
        assert resource.harvest.modified_at.date() == date(2022, 9, 30)
        # Mongo DateTime is UTC and strips tz, so do the same on now() for comparison
        assert resource.harvest.last_update - datetime.now(tz=None) < timedelta(seconds=1)

    @pytest.mark.ckan_data("spatial_geom_polygon")
    def test_geospatial_geom_polygon(self, result, kwargs):
        polygon = kwargs["polygon"]
        dataset = dataset_for(result)

        assert dataset.spatial.geom == {
            "type": "MultiPolygon",
            "coordinates": [polygon["coordinates"]],
        }

    @pytest.mark.ckan_data("spatial_geom_multipolygon")
    def test_geospatial_geom_multipolygon(self, result, kwargs):
        multipolygon = kwargs["multipolygon"]

        dataset = dataset_for(result)
        assert dataset.spatial.geom == multipolygon

    @pytest.mark.ckan_data("spatial_geom_polygon_as_dict")
    def test_geospatial_geom_polygon_as_dict(self, result, kwargs):
        """
        Test that spatial geometry works when the value is already a dict.
        Some CKAN instances (e.g., datasud.fr) return the spatial value as a dict
        directly instead of a JSON string.
        """
        polygon = kwargs["polygon"]
        dataset = dataset_for(result)

        assert dataset.spatial.geom == {
            "type": "MultiPolygon",
            "coordinates": [polygon["coordinates"]],
        }

    @pytest.mark.parametrize(
        "fixture",
        [
            "spatial_geom_point",
            "spatial_geom_without_type",
            "spatial_geom_unparsable",
            "spatial_geom_invalid_polygon",
            "spatial_geom_three_dimensional",
            "spatial_geom_without_coordinates",
            "spatial_geom_not_an_object",
        ],
    )
    def test_geospatial_geom_unusable_is_dropped(self, request, fixture):
        """As the DCAT harvester does: the dataset is harvested without the geometry."""
        request.node.add_marker(pytest.mark.ckan_data(fixture))
        _data, result, _kwargs = request.getfixturevalue("harvest_ckan")
        source = request.getfixturevalue("source")
        item = job_item_for(source.get_last_job(), result)
        assert item.status == "done", item.errors
        dataset = dataset_for(result)
        assert dataset is not None
        assert dataset.spatial is None

    @pytest.mark.ckan_data("skipped_no_resources")
    def test_skip_no_resources(self, source, result):
        job = source.get_last_job()
        item = job_item_for(job, result)
        assert item.status == "skipped"
        assert dataset_for(result) is None

    @pytest.mark.ckan_data("ckan_url_is_url")
    def test_ckan_url_is_url(self, data, result):
        dataset = dataset_for(result)
        assert dataset.harvest.remote_url == data["url"]
        assert dataset.harvest.ckan_source is None

    @pytest.mark.ckan_data("minimal")
    def test_resource_id_is_not_the_remote_id(self, result):
        """Resource ids are resolved platform-wide by `/datasets/r/<id>`, so a remote one
        cannot be adopted: two datasets harvested from the same portal would share it."""
        remote_id = result["result"]["resources"][0]["id"]

        resource = dataset_for(result).resources[0]
        assert resource.harvest.remote_id == remote_id
        assert str(resource.id) != remote_id

    @pytest.mark.ckan_data("minimal")
    def test_reharvesting_updates_the_same_resource(self, source, result):
        dataset = dataset_for(result)
        resource_id = dataset.resources[0].id

        actions.run(source)

        dataset.reload()
        assert len(dataset.resources) == 1
        assert dataset.resources[0].id == resource_id

    @pytest.mark.ckan_data("minimal")
    def test_reharvesting_turns_an_uploaded_resource_back_into_a_link(
        self, source, result, kwargs, instance_path
    ):
        dataset = dataset_for(result)
        fs_filename = storages.resources.save(BytesIO(b"uploaded"), filename="uploaded.csv")
        resource = dataset.resources[0]
        resource.filetype = "file"
        resource.fs_filename = fs_filename
        resource.url = storages.resources.url(fs_filename, external=True)
        resource.checksum = Checksum(type="sha1", value="a" * 40)
        resource.filesize = 8
        dataset.save()

        actions.run(source)

        dataset.reload()
        assert dataset.resources[0].filetype == "remote"
        assert dataset.resources[0].fs_filename is None
        assert dataset.resources[0].checksum is None
        assert dataset.resources[0].filesize is None
        assert dataset.resources[0].url == kwargs["resource_url"]
        assert not storages.resources.exists(fs_filename)
        item = job_item_for(source.get_last_job(), result)
        assert item.status == "done"
        assert [log.level for log in item.logs if fs_filename in log.message] == ["WARNING"]

    @pytest.mark.ckan_data("minimal")
    def test_reharvesting_keeps_the_file_of_another_resource(self, source, result, instance_path):
        dataset = dataset_for(result)
        fs_filename = storages.resources.save(BytesIO(b"uploaded"), filename="uploaded.csv")
        dataset.resources.append(
            ResourceFactory(
                filetype="file",
                fs_filename=fs_filename,
                url=storages.resources.url(fs_filename, external=True),
            )
        )
        dataset.save()

        actions.run(source)

        dataset.reload()
        assert dataset.resources[1].fs_filename == fs_filename
        assert storages.resources.exists(fs_filename)

    @pytest.mark.ckan_data("two_resources")
    def test_reharvesting_correlates_on_the_remote_id_not_the_position(
        self, source, result, ckan, rmock
    ):
        dataset = dataset_for(result)
        ids = {r.harvest.remote_id: r.id for r in dataset.resources}
        assert len(ids) == 2

        result["result"]["resources"].reverse()
        rmock.get(
            ckan.PACKAGE_SHOW_URL,
            json=result,
            status_code=200,
            headers={"Content-Type": "application/json"},
        )
        actions.run(source)

        dataset.reload()
        assert len(dataset.resources) == 2
        assert {r.harvest.remote_id: r.id for r in dataset.resources} == ids

    @pytest.mark.ckan_data("minimal")
    def test_resource_id_is_matched_on_the_uuid_value_not_its_spelling(self, source, result):
        """A portal may write the same id in another case, as it always could."""
        remote_id = result["result"]["resources"][0]["id"]
        dataset = dataset_for(result)
        get_db().dataset.update_one(
            {"_id": dataset.id},
            {"$set": {"resources.0._id": remote_id}, "$unset": {"resources.0.harvest": ""}},
        )
        result["result"]["resources"][0]["id"] = remote_id.upper()

        actions.run(source)

        dataset.reload()
        assert len(dataset.resources) == 1
        assert str(dataset.resources[0].id) == remote_id

    @pytest.mark.ckan_data("minimal")
    def test_resource_harvested_before_remote_ids_is_recognized(self, source, result):
        """The shape every resource had before this backend stopped adopting the remote id.
        The migration copies that id into `harvest.remote_id`, but only where the harvest
        metadata survived — and not at all until it runs.
        """
        remote_id = result["result"]["resources"][0]["id"]
        dataset = dataset_for(result)
        get_db().dataset.update_one(
            {"_id": dataset.id},
            {"$set": {"resources.0._id": remote_id}, "$unset": {"resources.0.harvest": ""}},
        )

        actions.run(source)

        dataset.reload()
        assert len(dataset.resources) == 1
        assert str(dataset.resources[0].id) == remote_id
        assert dataset.resources[0].harvest.remote_id == remote_id

    @pytest.mark.ckan_data("non_uuid_resource_id")
    def test_non_uuid_remote_id_is_harvested(self, result):
        """Remote ids are opaque strings: DKAN portals number their resources."""
        resource = dataset_for(result).resources[0]
        assert resource.harvest.remote_id == "42"

    @pytest.mark.ckan_data("non_uuid_resource_id")
    def test_reharvesting_a_non_uuid_remote_id_does_not_duplicate(self, source, result):
        """Those resources were dropped until now, so they are all created on the first run
        and have to be recognized on the second one like any other."""
        dataset = dataset_for(result)
        resource_id = dataset.resources[0].id

        actions.run(source)

        dataset.reload()
        assert len(dataset.resources) == 1
        assert dataset.resources[0].id == resource_id

    @pytest.mark.ckan_data("ckan_url_is_a_string")
    def test_ckan_url_is_string(self, ckan, data, result):
        dataset = dataset_for(result)
        expected_url = "{}/dataset/{}".format(ckan.BASE_URL, data["name"])
        assert dataset.harvest.remote_url == expected_url
        assert dataset.harvest.ckan_source == data["url"]

    @pytest.mark.ckan_data("frequency_as_rdf_uri")
    def test_can_parse_frequency_as_uri(self, result, kwargs):
        dataset = dataset_for(result)
        assert dataset.frequency == kwargs["expected"]
        assert "ckan:frequency" not in dataset.extras

    @pytest.mark.ckan_data("frequency_as_exact_match")
    def test_can_parse_frequency_as_exact_match(self, result, kwargs):
        dataset = dataset_for(result)
        assert dataset.frequency == kwargs["expected"]
        assert "ckan:frequency" not in dataset.extras

    @pytest.mark.ckan_data("frequency_as_unknown_value")
    def test_can_parse_frequency_as_unknown_value(self, result, kwargs):
        dataset = dataset_for(result)
        assert dataset.extras["ckan:frequency"] == kwargs["expected"]
        assert dataset.frequency is None

    @pytest.mark.ckan_data("empty_extras")
    def test_skip_empty_extras(self, result):
        dataset = dataset_for(result)
        assert "none" not in dataset.extras
        assert "blank" not in dataset.extras
        assert "spaces" not in dataset.extras

    @pytest.mark.ckan_data("known_spatial_text_name")
    def test_known_spatial_text_name(self, result, kwargs):
        zone = kwargs["zone"]
        dataset = dataset_for(result)
        assert zone in dataset.spatial.zones
        assert "ckan:spatial-text" not in dataset.extras

    @pytest.mark.ckan_data("known_spatial_text_slug")
    def test_known_spatial_text_slug(self, result, kwargs):
        zone = kwargs["zone"]
        dataset = dataset_for(result)
        assert zone in dataset.spatial.zones
        assert "ckan:spatial-text" not in dataset.extras

    @pytest.mark.ckan_data("multiple_known_spatial_text")
    def test_store_unsure_spatial_text_as_extra(self, result, kwargs):
        dataset = dataset_for(result)
        assert dataset.extras["ckan:spatial-text"] == kwargs["name"]
        assert dataset.spatial is None

    @pytest.mark.ckan_data("unknown_spatial_text")
    def test_keep_unknown_spatial_text_as_extra(self, result, kwargs):
        dataset = dataset_for(result)
        assert dataset.extras["ckan:spatial-text"] == kwargs["spatial"]
        assert dataset.spatial is None

    @pytest.mark.ckan_data("spatial_uri")
    def test_keep_unknown_spatial_uri_as_extra(self, result, kwargs):
        dataset = dataset_for(result)
        assert dataset.extras["ckan:spatial-uri"] == kwargs["spatial"]
        assert dataset.spatial is None

    @pytest.mark.options(TAG_MIN_LENGTH=3, TAG_MAX_LENGTH=10)
    @pytest.mark.ckan_data("invalid_tags")
    def test_normalize_and_filter_invalid_tags(self, result, kwargs):
        dataset = dataset_for(result)
        assert set(dataset.tags) == {"duplicate", "way-too-lo"}


##############################################################################
#                       Edge cases manually written                          #
##############################################################################


@pytest.mark.options(HARVESTER_BACKENDS=["ckan"])
class CkanBackendEdgeCasesTest(PytestOnlyDBTestCase):
    def test_minimal_ckan_response(self, rmock):
        """CKAN Harvester should accept the minimum dataset payload"""
        CKAN_URL = "https://harvest.me/"
        API_URL = f"{CKAN_URL}api/3/action/"
        PACKAGE_LIST_URL = f"{API_URL}package_list"
        PACKAGE_SHOW_URL = f"{API_URL}package_show"

        name = faker.unique_string()
        json = {
            "success": True,
            "result": self.minimal_data(name=name),
        }
        source = HarvestSourceFactory(backend="ckan", url=CKAN_URL)
        rmock.get(
            PACKAGE_LIST_URL,
            json={"success": True, "result": [name]},
            status_code=200,
            headers={"Content-Type": "application/json"},
        )
        rmock.get(
            PACKAGE_SHOW_URL,
            json=json,
            status_code=200,
            headers={"Content-Type": "application/json"},
        )
        actions.run(source)
        source.reload()
        assert source.get_last_job().status == "done"

    def test_flawed_ckan_response(self, rmock):
        """CKAN Harvester should report item error with id == remote_id in item"""
        CKAN_URL = "https://harvest.me/"
        API_URL = f"{CKAN_URL}api/3/action/"
        PACKAGE_LIST_URL = f"{API_URL}package_list"
        PACKAGE_SHOW_URL = f"{API_URL}package_show"

        name = faker.unique_string()
        _id = faker.uuid4()
        # flawed response, missing way too much required attrs
        json = {
            "success": True,
            "result": {
                "id": _id,
                "name": name,
            },
        }
        source = HarvestSourceFactory(backend="ckan", url=CKAN_URL)
        rmock.get(
            PACKAGE_LIST_URL,
            json={"success": True, "result": [name]},
            status_code=200,
            headers={"Content-Type": "application/json"},
        )
        rmock.get(
            PACKAGE_SHOW_URL,
            json=json,
            status_code=200,
            headers={"Content-Type": "application/json"},
        )
        actions.run(source)
        source.reload()
        assert source.get_last_job().status == "done-errors"
        assert source.get_last_job().items[0].remote_id == _id
        # flawed response, without an id, we should fallback on the name
        json = {
            "success": True,
            "result": {
                "name": name,
            },
        }
        rmock.get(
            PACKAGE_SHOW_URL,
            json=json,
            status_code=200,
            headers={"Content-Type": "application/json"},
        )
        actions.run(source)
        source.reload()
        assert source.get_last_job().status == "done-errors"
        assert source.get_last_job().items[0].remote_id == name

    @pytest.mark.options(HARVEST_MAX_ITEMS=1)
    def test_max_items(self, app, rmock):
        """CKAN Harvester should report item error with id == remote_id in item"""
        CKAN_URL = "https://harvest.me/"
        API_URL = f"{CKAN_URL}api/3/action/"
        PACKAGE_LIST_URL = f"{API_URL}package_list"
        PACKAGE_SHOW_URL = f"{API_URL}package_show"

        name_a = faker.unique_string()
        name_b = faker.unique_string()
        id_a = faker.uuid4()
        json_a = {
            "success": True,
            "result": self.minimal_data(id=id_a, name=name_a),
        }
        id_b = faker.uuid4()
        json_b = {
            "success": True,
            "result": self.minimal_data(id=id_b, name=name_b),
        }
        source = HarvestSourceFactory(backend="ckan", url=CKAN_URL)
        rmock.get(
            PACKAGE_LIST_URL,
            json={"success": True, "result": [name_a, name_b]},
            status_code=200,
            headers={"Content-Type": "application/json"},
        )
        rmock.get(
            f"{PACKAGE_SHOW_URL}?id={name_a}",
            json=json_a,
            status_code=200,
            headers={"Content-Type": "application/json"},
        )
        rmock.get(
            f"{PACKAGE_SHOW_URL}?id={name_b}",
            json=json_b,
            status_code=200,
            headers={"Content-Type": "application/json"},
        )
        actions.run(source)
        source.reload()
        assert source.get_last_job().status == "done"
        assert len(source.get_last_job().items) == 1
        assert source.get_last_job().items[0].remote_id == id_a

    def minimal_data(self, **kwargs):
        # extras and revision_id are not always present so we exclude them
        # from the minimal payload
        return {
            "id": faker.uuid4(),
            "name": faker.uuid4(),
            "title": faker.sentence(),
            "maintainer": faker.name(),
            "tags": [],
            "private": False,
            "maintainer_email": faker.email(),
            "license_id": None,
            "metadata_created": faker.iso8601(),
            "organization": None,
            "metadata_modified": faker.iso8601(),
            "author": None,
            "author_email": None,
            "notes": faker.paragraph(),
            "license_title": None,
            "state": None,
            "type": "dataset",
            "resources": [],
            **kwargs,
        }
