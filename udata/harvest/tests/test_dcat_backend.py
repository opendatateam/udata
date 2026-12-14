import logging
import os
import xml.etree.ElementTree as ET
from datetime import date

import pytest
from flask import current_app, url_for
from rdflib import BNode, Graph, Literal, URIRef
from rdflib.namespace import RDF

from udata.core.access_type.constants import AccessType, InspireLimitationCategory
from udata.core.dataservices.activities import UserCreatedDataservice
from udata.core.dataservices.factories import DataserviceFactory
from udata.core.dataservices.models import Dataservice
from udata.core.dataset.constants import DCAT_EXTRAS_KEY, UpdateFrequency
from udata.core.dataset.factories import DatasetFactory, LicenseFactory, ResourceSchemaMockData
from udata.core.dataset.rdf import get_dcat_extra
from udata.core.organization.factories import OrganizationFactory
from udata.core.themes import theme_label
from udata.harvest.backends import dcat as dcat_module
from udata.harvest.backends import get_backend
from udata.harvest.models import HarvestItem, HarvestJob
from udata.http import USER_AGENT
from udata.models import Dataset
from udata.rdf import DCAT, DCT
from udata.storage.s3 import get_from_json
from udata.tests.api import PytestOnlyAPITestCase, PytestOnlyDBTestCase
from udata.tests.helpers import argvalues, assert200

from .. import actions
from ..backends.dcat import (
    DCAT_EXTRAS_PARENT_KEY,
    URIS_TO_REPLACE,
    CswDcatBackend,
    DcatBackend,
    custom_iso19139_parent_record_id_from_rdf,
)
from .factories import HarvestSourceFactory

log = logging.getLogger(__name__)


TEST_DOMAIN = "data.test.org"  # Need to be used in fixture file
TEST_URL_PATTERN = "http://{domain}/{path}"
DCAT_FILES_DIR = os.path.join(os.path.dirname(__file__), "dcat")
CSW_DCAT_FILES_DIR = os.path.join(os.path.dirname(__file__), "csw_dcat")


def _get_dataset(**kwargs) -> Dataset:
    return Dataset.objects(**kwargs).first()


def _mock_single(rmock, method, filesdir, filename, path=None):
    url = TEST_URL_PATTERN.format(path=path or filename, domain=TEST_DOMAIN)
    with open(os.path.join(filesdir, filename)) as f:
        body = f.read()
    rmock.register_uri(method, url, text=body)
    return url


def mock_dcat(rmock, filename, path=None):
    return _mock_single(rmock, "GET", DCAT_FILES_DIR, filename, path)


def mock_csw(rmock, filename, path=None):
    return _mock_single(rmock, "POST", CSW_DCAT_FILES_DIR, filename, path)


def _mock_pagination(rmock, method, filesdir, pattern, get_page, path):
    url = TEST_URL_PATTERN.format(path=path, domain=TEST_DOMAIN)

    def callback(request, context):
        context.status_code = 200
        page = get_page(request)
        filename = pattern.format(page=page)
        with open(os.path.join(filesdir, filename)) as f:
            return f.read()

    rmock.register_uri(method, rmock.ANY, text=callback)
    return url


def mock_dcat_pagination(rmock, path, pattern):
    def get_page(request):
        return request.qs.get("page", [1])[0]

    return _mock_pagination(rmock, "GET", DCAT_FILES_DIR, pattern, get_page, path)


def mock_csw_pagination(rmock, path, pattern):
    def get_page(request):
        request_tree = ET.fromstring(request.body)
        return int(request_tree.get("startPosition"))

    return _mock_pagination(rmock, "POST", CSW_DCAT_FILES_DIR, pattern, get_page, path)


def mock_xslt(rmock, filename="iso-19139-to-dcat-ap.xsl"):
    with open(os.path.join(CSW_DCAT_FILES_DIR, filename), "r") as f:
        xslt = f.read()
    rmock.get(current_app.config.get("HARVEST_ISO19139_XSLT_URL"), text=xslt)


def _backend_with_items(*harvest_items, **kwargs):
    source = HarvestSourceFactory(backend="dcat")
    job = HarvestJob(source=source, status="initialized")
    job.items = list(harvest_items)
    backend = DcatBackend(job, **kwargs)
    for harvest_item in job.items:
        item = harvest_item.dataset or harvest_item.dataservice
        item.set_harvested()
        item.harvest.record_id = getattr(item, "record_id", None)
        item.harvest.source_id = str(source.id)
        item.save()
    return backend


@pytest.mark.options(HARVESTER_BACKENDS=["dcat"])
class DcatBackendTest(PytestOnlyDBTestCase):
    def test_simple_flat(self, rmock):
        filename = "flat.jsonld"
        url = mock_dcat(rmock, filename)
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="dcat", url=url, organization=org)

        actions.run(source)

        source.reload()

        job = source.get_last_job()
        assert len(job.items) == 3

        datasets = {d.harvest.dct_identifier: d for d in Dataset.objects}

        assert len(datasets) == 3

        for i in ["1", "2", "3"]:
            d = datasets[i]
            assert d.title == f"Dataset {i}"
            assert d.description == f"Dataset {i} description"
            assert d.harvest.remote_id == i
            assert d.harvest.backend == "DCAT"
            assert d.harvest.source_id == str(source.id)
            assert d.harvest.domain == source.domain
            assert d.harvest.dct_identifier == i
            assert d.harvest.remote_url == f"http://data.test.org/datasets/{i}"
            assert d.harvest.uri == f"http://data.test.org/datasets/{i}"
            assert d.harvest.issued_at.date() == date(2016, 12, 14)
            assert d.harvest.modified_at.date() == date(2016, 12, 14)
            assert d.harvest.last_update.date() == date.today()
            assert d.harvest.archived_at is None
            assert d.harvest.archived_reason is None

        # First dataset
        dataset = datasets["1"]
        assert dataset.tags == ["tag-1", "tag-2", "tag-3", "tag-4", "theme-1", "theme-2"]
        assert dataset.themes == []
        assert len(dataset.resources) == 2

        # Second dataset
        dataset = datasets["2"]
        assert dataset.tags == ["tag-1", "tag-2", "tag-3"]
        assert len(dataset.resources) == 2

        # Third dataset
        dataset = datasets["3"]
        assert dataset.tags == ["tag-1", "tag-2"]
        assert len(dataset.resources) == 1

        assert job.data["graphs"] is not None

    def test_flat_with_blank_nodes(self, rmock):
        filename = "bnodes.jsonld"
        url = mock_dcat(rmock, filename)
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="dcat", url=url, organization=org)

        actions.run(source)

        datasets = {d.harvest.dct_identifier: d for d in Dataset.objects}

        assert len(datasets) == 3
        assert len(datasets["1"].resources) == 2
        assert len(datasets["2"].resources) == 2
        assert len(datasets["3"].resources) == 1

        assert datasets["1"].resources[0].title == "Resource 1-1"
        assert datasets["1"].resources[0].description == "A JSON resource"
        assert datasets["1"].resources[0].format == "json"
        assert datasets["1"].resources[0].mime == "application/json"
        assert datasets["1"].resources[0].type == "main"

    @pytest.mark.options(
        SCHEMA_CATALOG_URL="https://example.com/schemas",
        HARVEST_MAX_CATALOG_SIZE_IN_MONGO=None,
        HARVEST_GRAPHS_S3_BUCKET="test_bucket",
        S3_URL="https://example.org",
        S3_ACCESS_KEY_ID="myUser",
        S3_SECRET_ACCESS_KEY="password",
    )
    def test_flat_with_blank_nodes_xml(self, rmock):
        rmock.get("https://example.com/schemas", json=ResourceSchemaMockData.get_mock_data())

        filename = "bnodes.xml"
        url = mock_dcat(rmock, filename)
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="dcat", url=url, organization=org)

        actions.run(source)

        datasets = {d.harvest.dct_identifier: d for d in Dataset.objects}

        assert len(datasets) == 3
        assert len(datasets["3"].resources) == 1
        assert len(datasets["1"].resources) == 2
        assert len(datasets["2"].resources) == 2

    def test_harvest_dataservices(self, rmock):
        rmock.get("https://example.com/schemas", json=ResourceSchemaMockData.get_mock_data())

        filename = "bnodes.xml"
        url = mock_dcat(rmock, filename)
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="dcat", url=url, organization=org)

        actions.run(source)

        dataservices = Dataservice.objects

        assert len(dataservices) == 1
        assert dataservices[0].title == "Explore API v2"
        assert dataservices[0].base_api_url == "https://data.paris2024.org/api/explore/v2.1/"
        assert (
            dataservices[0].machine_documentation_url
            == "https://data.paris2024.org/api/explore/v2.1/swagger.json"
        )
        assert (
            dataservices[0].harvest.remote_url
            == "https://data.paris2024.org/api/explore/v2.1/console"
        )
        assert [activity.actor for activity in UserCreatedDataservice.objects] == [source]

    def test_harvest_dataservices_serving_datasets_referenced_by_uri(self, rmock):
        """A `dcat:servesDataset` node can reference a dataset by URI only, without any
        `dcterms:identifier` (this is what GeoDCAT-AP emits). The dataset is then harvested
        from another page, and only its URI can link the two."""

        url = mock_dcat_pagination(rmock, "catalog.xml", "serves-dataset-by-uri-{page}.xml")
        source = HarvestSourceFactory(backend="dcat", url=url, organization=OrganizationFactory())

        actions.run(source)

        source.reload()
        assert [item.status for item in source.get_last_job().items] == ["done", "done"]

        dataservice = Dataservice.objects.first()
        # The dataset harvested from the first page is attached, the one outside of the
        # catalog is simply ignored.
        assert [dataset.title for dataset in dataservice.datasets] == ["Dataset 1"]

    def test_harvest_datasetseries(self, rmock):
        rmock.get("https://example.com/schemas", json=ResourceSchemaMockData.get_mock_data())

        source = HarvestSourceFactory(
            backend="dcat",
            url=mock_dcat(rmock, "series.xml"),
            organization=OrganizationFactory(),
        )
        actions.run(source)

        datasets = Dataset.objects

        assert len(datasets) == 1
        assert datasets[0].title == "DCE – Bassin Artois-Picardie - Etat global"

        # the node is typed both Dataset and DatasetSeries, but must only be harvested once
        source.reload()
        assert len(source.get_last_job().items) == 1

    def test_harvest_dataservices_keep_attached_associated_datasets(self, rmock):
        """It should update the existing list of dataservice.datasets and not overwrite existing ones"""

        filename = "bnodes.xml"
        url = mock_dcat(rmock, filename)
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="dcat", url=url, organization=org)

        previously_attached_dataset = DatasetFactory()
        previously_harvested_dataset = DatasetFactory(
            harvest={
                "remote_id": "2",
                "domain": source.domain,
                "source_id": str(source.id),
            }
        )
        existing_dataservice = DataserviceFactory(
            # Two datasets are already attached, the first one NOT connected via harvesting
            # when the second one is connected with dcat:servesDataset in harvest graph
            datasets=[
                previously_attached_dataset,
                previously_harvested_dataset,
            ],
            harvest={
                "remote_id": "https://data.paris2024.org/api/explore/v2.1/",
                "domain": source.domain,
                "source_id": str(source.id),
            },
        )

        actions.run(source)

        existing_dataservice.reload()

        assert len(Dataservice.objects) == 1
        assert existing_dataservice.title == "Explore API v2"
        assert (
            len(existing_dataservice.datasets) == 2 + 1
        )  # The previsouly harvested dataset, the previously attached one and a new harvested dataset
        assert previously_attached_dataset in existing_dataservice.datasets
        assert previously_harvested_dataset in existing_dataservice.datasets

    def test_harvest_dataservices_ignore_accessservices(self, rmock):
        rmock.get("https://example.com/schemas", json=ResourceSchemaMockData.get_mock_data())

        url = mock_dcat(rmock, "catalog.xml")
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="dcat", url=url, organization=org)

        actions.run(source)

        source.reload()

        job = source.get_last_job()
        assert len(job.items) == 4

        dataservices = Dataservice.objects
        assert len(dataservices) == 0

    def test_harvest_literal_spatial(self, rmock):
        # evian.json is a Project Open Data catalog, whose remote @context is replaced by a gist
        pod_context = URIS_TO_REPLACE[
            "https://project-open-data.cio.gov/v1.1/schema/catalog.jsonld"
        ]
        with open(os.path.join(DCAT_FILES_DIR, "pod-catalog-context.jsonld")) as f:
            rmock.get(pod_context, text=f.read())
        url = mock_dcat(rmock, "evian.json")
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="dcat", url=url, organization=org)

        actions.run(source)

        datasets = {d.harvest.dct_identifier: d for d in Dataset.objects}
        assert len(datasets) == 8
        assert (
            datasets[
                "https://www.arcgis.com/home/item.html?id=f6565516d1354383b25793e630cf3f2b&sublayer=5"
            ].spatial
            is not None
        )
        assert datasets[
            "https://www.arcgis.com/home/item.html?id=f6565516d1354383b25793e630cf3f2b&sublayer=5"
        ].spatial.geom == {
            "type": "MultiPolygon",
            "coordinates": [
                [
                    [
                        [6.5735, 46.3912],
                        [6.6069, 46.3912],
                        [6.6069, 46.4028],
                        [6.5735, 46.4028],
                        [6.5735, 46.3912],
                    ]
                ]
            ],
        }

    @pytest.mark.skip(
        reason="Mocking S3 requires `moto` which is not available for our current Python 3.7. We can manually test it."
    )
    @pytest.mark.options(
        SCHEMA_CATALOG_URL="https://example.com/schemas", HARVEST_JOBS_RETENTION_DAYS=0
    )
    # @mock_s3
    # @pytest.mark.options(HARVEST_MAX_CATALOG_SIZE_IN_MONGO=15, HARVEST_GRAPHS_S3_BUCKET="test_bucket", S3_URL="https://example.org", S3_ACCESS_KEY_ID="myUser", S3_SECRET_ACCESS_KEY="password")
    def test_harvest_big_catalog(self, rmock):
        rmock.get("https://example.com/schemas", json=ResourceSchemaMockData.get_mock_data())

        # We need to create the bucket since this is all in Moto's 'virtual' AWS account
        # conn = boto3.resource(
        #     "s3",
        #     endpoint_url="https://example.org",
        #     aws_access_key_id="myUser",
        #     aws_secret_access_key="password",
        # )
        # conn.create_bucket(Bucket="test_bucket")

        filename = "bnodes.xml"
        url = mock_dcat(rmock, filename)
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="dcat", url=url, organization=org)

        actions.run(source)

        datasets = {d.harvest.dct_identifier: d for d in Dataset.objects}

        assert datasets["1"].schema is None
        resources_by_title = {resource["title"]: resource for resource in datasets["1"].resources}

        # Schema with wrong version are considered as external. Maybe we could change this in the future
        assert (
            resources_by_title["Resource 1-2"].schema.url
            == "https://schema.data.gouv.fr/schemas/etalab/schema-irve-statique/1337.42.0/schema-statique.json"
        )
        assert resources_by_title["Resource 1-2"].schema.name is None
        assert resources_by_title["Resource 1-2"].schema.version is None

        assert datasets["2"].schema.name == "RGF93 / Lambert-93 (EPSG:2154)"
        assert (
            datasets["2"].schema.url
            == "http://inspire.ec.europa.eu/glossary/SpatialReferenceSystem"
        )
        resources_by_title = {resource["title"]: resource for resource in datasets["2"].resources}

        # Unknown schema are kept as they were provided
        assert resources_by_title["Resource 2-1"].schema.name == "Example Schema"
        assert resources_by_title["Resource 2-1"].schema.url == "https://example.org/schema.json"
        assert resources_by_title["Resource 2-1"].schema.version is None

        assert resources_by_title["Resource 2-2"].schema is None

        assert datasets["3"].schema is None
        resources_by_title = {resource["title"]: resource for resource in datasets["3"].resources}

        # If there is just the URL, and it matches a known schema inside the catalog, only set the name and the version
        # (discard the URL)
        assert resources_by_title["Resource 3-1"].schema.name == "etalab/schema-irve-statique"
        assert resources_by_title["Resource 3-1"].schema.url is None
        assert resources_by_title["Resource 3-1"].schema.version == "2.2.0"

        job = HarvestJob.objects.order_by("-id").first()

        assert job.source.slug == source.slug
        assert (
            get_from_json(current_app.config.get("HARVEST_GRAPHS_S3_BUCKET"), job.data["filename"])
            is not None
        )

        # Retention is 0 days in config
        actions.purge_jobs()
        assert (
            get_from_json(current_app.config.get("HARVEST_GRAPHS_S3_BUCKET"), job.data["filename"])
            is None
        )

    @pytest.mark.options(HARVEST_MAX_ITEMS=2)
    def test_harvest_max_items(self, rmock):
        filename = "bnodes.xml"
        url = mock_dcat(rmock, filename)
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="dcat", url=url, organization=org)

        actions.run(source)

        job = source.get_last_job()
        assert job.status == "done"
        assert len(job.items) == 2
        assert len(job.data["graphs"]) == 1
        assert Dataset.objects.count() == 2

    def test_harvest_spatial(self, rmock):
        filename = "bnodes.xml"
        url = mock_dcat(rmock, filename)
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="dcat", url=url, organization=org)

        actions.run(source)

        datasets = {d.harvest.dct_identifier: d for d in Dataset.objects}

        assert datasets["1"].spatial is None
        assert datasets["2"].spatial.geom == {
            "type": "MultiPolygon",
            "coordinates": [
                [[[-6, 51], [10, 51], [10, 40], [-6, 40], [-6, 51]]],
                [[[4, 45], [4, 46], [4, 46], [4, 45], [4, 45]]],
                [[[159, -25.0], [159, -11], [212, -11], [212, -25.0], [159, -25.0]]],
            ],
        }
        # dataset-3 has a spatial with NaN values…
        assert datasets["3"].spatial is None

    @pytest.mark.options(SCHEMA_CATALOG_URL="https://example.com/schemas")
    def test_harvest_schemas(self, rmock):
        rmock.get("https://example.com/schemas", json=ResourceSchemaMockData.get_mock_data())

        filename = "bnodes.xml"
        url = mock_dcat(rmock, filename)
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="dcat", url=url, organization=org)

        actions.run(source)

        datasets = {d.harvest.dct_identifier: d for d in Dataset.objects}

        assert datasets["1"].schema is None
        resources_by_title = {resource["title"]: resource for resource in datasets["1"].resources}

        # Schema with wrong version are considered as external. Maybe we could change this in the future
        assert (
            resources_by_title["Resource 1-2"].schema.url
            == "https://schema.data.gouv.fr/schemas/etalab/schema-irve-statique/1337.42.0/schema-statique.json"
        )
        assert resources_by_title["Resource 1-2"].schema.name is None
        assert resources_by_title["Resource 1-2"].schema.version is None

        assert datasets["2"].schema.name == "RGF93 / Lambert-93 (EPSG:2154)"
        assert (
            datasets["2"].schema.url
            == "http://inspire.ec.europa.eu/glossary/SpatialReferenceSystem"
        )
        resources_by_title = {resource["title"]: resource for resource in datasets["2"].resources}

        # Unknown schema are kept as they were provided
        assert resources_by_title["Resource 2-1"].schema.name == "Example Schema"
        assert resources_by_title["Resource 2-1"].schema.url == "https://example.org/schema.json"
        assert resources_by_title["Resource 2-1"].schema.version is None

        assert resources_by_title["Resource 2-2"].schema is None

        assert datasets["3"].schema is None
        resources_by_title = {resource["title"]: resource for resource in datasets["3"].resources}

        # If there is just the URL, and it matches a known schema inside the catalog, only set the name and the version
        # (discard the URL)
        assert resources_by_title["Resource 3-1"].schema.name == "etalab/schema-irve-statique"
        assert resources_by_title["Resource 3-1"].schema.url is None
        assert resources_by_title["Resource 3-1"].schema.version == "2.2.0"

    def test_harvest_inspire_themese(self, rmock):
        filename = "bnodes.xml"
        url = mock_dcat(rmock, filename)
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="dcat", url=url, organization=org)

        actions.run(source)

        datasets = {d.harvest.dct_identifier: d for d in Dataset.objects}

        assert set(datasets["1"].tags).issuperset({"repartition-des-especes", "inspire"})
        assert set(datasets["2"].tags).issuperset({"hydrographie", "inspire"})
        assert "inspire" not in datasets["3"].tags

        assert datasets["1"].themes == []  # blank-node concepts are not stored
        assert [t.uri for t in datasets["2"].themes] == ["http://bnode.namespace.voc/theme/hy"]
        assert datasets["2"].themes[0].label == "Hydrographie"
        assert datasets["2"].themes[0].scheme.uri == "http://inspire.ec.europa.eu/theme"
        assert datasets["3"].themes == []

    def test_simple_nested_attributes(self, rmock):
        filename = "nested.jsonld"
        url = mock_dcat(rmock, filename)
        source = HarvestSourceFactory(backend="dcat", url=url, organization=OrganizationFactory())

        actions.run(source)

        source.reload()

        job = source.get_last_job()
        assert len(job.items) == 1

        dataset = Dataset.objects.first()
        assert dataset.temporal_coverage is not None
        assert dataset.temporal_coverage.start == date(2016, 1, 1)
        assert dataset.temporal_coverage.end == date(2016, 12, 5)
        assert dataset.harvest.remote_url == "http://data.test.org/datasets/1"

        assert len(dataset.resources) == 1

        resource = dataset.resources[0]
        assert resource.type == "main"
        assert resource.checksum is not None
        assert resource.checksum.type == "sha1"
        assert resource.checksum.value == "fb4106aa286a53be44ec99515f0f0421d4d7ad7d"

    def test_idempotence(self, rmock):
        filename = "flat.jsonld"
        url = mock_dcat(rmock, filename)
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="dcat", url=url, organization=org)

        # Run the same havester twice
        actions.run(source)
        actions.run(source)

        datasets = {d.harvest.dct_identifier: d for d in Dataset.objects}

        assert len(datasets) == 3
        assert len(datasets["1"].resources) == 2
        assert len(datasets["2"].resources) == 2
        assert len(datasets["3"].resources) == 1

    def test_hydra_partial_collection_view_pagination(self, rmock):
        url = mock_dcat_pagination(rmock, "catalog.jsonld", "partial-collection-{page}.jsonld")
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="dcat", url=url, organization=org)

        actions.run(source)

        source.reload()

        job = source.get_last_job()
        assert len(job.items) == 4

    def test_hydra_legacy_paged_collection_pagination(self, rmock):
        url = mock_dcat_pagination(rmock, "catalog.jsonld", "paged-collection-{page}.jsonld")
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="dcat", url=url, organization=org)

        actions.run(source)

        source.reload()

        job = source.get_last_job()
        assert len(job.items) == 4

    def test_failure_on_initialize(self, rmock):
        url = TEST_URL_PATTERN.format(path="", domain=TEST_DOMAIN)
        rmock.get(url, text="should fail")
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="dcat", url=url, organization=org)

        actions.run(source)

        source.reload()

        job = source.get_last_job()

        assert job.status == "failed"

    def test_supported_mime_type(self, rmock):
        url = mock_dcat(rmock, "catalog.xml", path="without/extension")
        rmock.head(url, headers={"Content-Type": "application/xml; charset=utf-8"})
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="dcat", url=url, organization=org)

        actions.run(source)

        source.reload()

        job = source.get_last_job()

        assert job.status == "done"
        assert job.errors == []
        assert len(job.items) == 4
        assert len([item for item in job.items if item.status == "done"]) == 4

    def test_xml_catalog(self, rmock):
        LicenseFactory(id="lov2", title="Licence Ouverte Version 2.0")
        LicenseFactory(id="lov1", title="Licence Ouverte Version 1.0")

        url = mock_dcat(rmock, "catalog.xml", path="catalog.xml")
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="dcat", url=url, organization=org)

        actions.run(source)

        # test dct:license support
        dataset = Dataset.objects.get(harvest__dct_identifier="3")
        assert dataset.license is None
        assert dataset.access_type is AccessType.RESTRICTED
        assert (
            dataset.access_type_reason_category == InspireLimitationCategory.INTELLECTUAL_PROPERTY
        )
        assert dataset.harvest.remote_url == "http://data.test.org/datasets/3"
        assert dataset.harvest.remote_id == "3"
        assert dataset.harvest.issued_at.date() == date(2016, 12, 14)
        assert dataset.harvest.created_at.date() == date(2016, 12, 12)
        assert dataset.harvest.modified_at.date() == date(2016, 12, 14)
        assert dataset.frequency == UpdateFrequency.DAILY
        assert dataset.description == "Dataset 3 description"

        assert dataset.temporal_coverage is not None
        assert dataset.temporal_coverage.start == date(2016, 1, 1)
        assert dataset.temporal_coverage.end == date(2016, 12, 5)

        assert dataset.extras["dcat"]["accessRights"] == [
            "http://inspire.ec.europa.eu/metadata-codelist/LimitationsOnPublicAccess/INSPIRE_Directive_Article13_1e"
        ]
        assert dataset.extras["dcat"]["provenance"] == [
            "Description de la provenance des données du dataset 3"
        ]

        assert [t.uri for t in dataset.themes] == ["http://data.europa.eu/bna/c_dd313021"]
        assert dataset.themes[0].label == "Observation de la terre et environnement"
        assert dataset.themes[0].scheme.uri == "http://data.europa.eu/bna/asd487ae75"
        assert set(dataset.tags) == {
            "hvd",
            "observation-de-la-terre-et-environnement",
            "tag-1",
            "tag-2",
        }

        dataset = Dataset.objects.get(harvest__dct_identifier="1")
        # test html abstract description support
        assert dataset.description == "# h1 title\n\n## h2 title\n\n**and bold text**"
        # test DCAT periodoftime
        assert dataset.temporal_coverage is not None
        assert dataset.temporal_coverage.start == date(2016, 1, 1)
        assert dataset.temporal_coverage.end == date(2016, 12, 5)
        assert dataset.contact_points[0].email == "hello@its.me"
        assert dataset.contact_points[0].name == "Organization contact"
        assert dataset.contact_points[0].contact_form == "https://data.support.com"
        assert dataset.frequency is None
        # test dct:license nested in distribution
        assert dataset.license.id == "lov1"
        assert dataset.extras["dcat"]["provenance"] == [
            "Description de la provenance des données du dataset 1"
        ]

        assert len(dataset.resources) == 4

        resource_1 = next(res for res in dataset.resources if res.title == "Resource 1-1")
        assert resource_1.filetype == "remote"
        # Format is a IANA URI
        assert resource_1.format == "json"
        assert resource_1.mime == "application/json"
        assert resource_1.filesize == 12323
        assert resource_1.description == "A JSON resource"
        assert resource_1.url == "http://data.test.org/datasets/1/resources/1/file.json"
        assert resource_1.type == "main"
        assert resource_1.harvest.issued_at.date() == date(2018, 3, 12)
        assert resource_1.harvest.modified_at.date() == date(2018, 3, 14)

        resource_2 = next(res for res in dataset.resources if res.title == "Resource 1-2")
        assert resource_2.format == "json"
        assert resource_2.description == "A JSON resource"
        assert resource_2.url == "http://data.test.org/datasets/1/resources/2/file.json"
        assert resource_2.type == "main"

        # Make sure additionnal resource is correctly harvested
        resource_3 = next(res for res in dataset.resources if res.title == "Resource 1-3")
        assert resource_3.format == "json"
        assert resource_3.description == ""
        assert resource_3.url == "http://data.test.org/datasets/1/resources/3"
        assert resource_3.type == "other"

        # Make sure a resource with an accessService is of type api
        resource_4 = next(res for res in dataset.resources if res.title == "Resource 1-4")
        assert resource_4.format is None
        assert resource_4.description == "A resource pointing towards a Geo Service"
        assert (
            resource_4.url
            == "http://data.test.org/datasets/1/resources/4/services?SERVICE=WMS&REQUEST=GetCapabilities&VERSION=1.3.0"
        )
        assert resource_4.type == "api"

        # test dct:rights -> license support from dataset
        dataset = Dataset.objects.get(harvest__dct_identifier="2")
        assert dataset.license.id == "lov2"
        assert dataset.extras["dcat"]["rights"] == ["Licence Ouverte Version 2.0"]

        # test dct:rights storage in resource
        resource_2 = next(res for res in dataset.resources if res.title == "Resource 2-2")
        assert resource_2.extras["dcat"]["rights"] == ["Rights on nested resource"]

        # test different dct:accessRights on resources _not_ bubbling up to dataset
        dataset = Dataset.objects.get(harvest__dct_identifier="4")
        assert dataset.extras["dcat"].get("accessRights") is None
        # test dct:accessRights storage in resource
        for resource in dataset.resources:
            assert len(resource.extras["dcat"]["accessRights"]) == 2
            assert "Access right 4" in resource.extras["dcat"]["accessRights"]

    def test_geonetwork_xml_catalog(self, rmock):
        url = mock_dcat(rmock, "geonetwork.xml", path="catalog.xml")
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="dcat", url=url, organization=org)
        actions.run(source)
        dataset = Dataset.objects.filter(organization=org).first()
        assert dataset is not None
        assert dataset.harvest is not None
        assert (
            dataset.harvest.remote_id
            == "0c456d2d-9548-4a2a-94ef-231d9d890ce2 https://sig.oreme.org/geonetwork/srv/resources0c456d2d-9548-4a2a-94ef-231d9d890ce2"
        )
        assert (
            dataset.harvest.dct_identifier
            == "0c456d2d-9548-4a2a-94ef-231d9d890ce2 https://sig.oreme.org/geonetwork/srv/resources0c456d2d-9548-4a2a-94ef-231d9d890ce2"
        )
        assert dataset.harvest.issued_at.date() == date(2004, 11, 3)
        assert dataset.harvest.created_at is None
        assert dataset.harvest.modified_at is None
        assert (
            dataset.harvest.uri
            == "https://sig.oreme.org/geonetwork/srv/resources/datasets/0c456d2d-9548-4a2a-94ef-231d9d890ce2 https://sig.oreme.org/geonetwork/srv/resources0c456d2d-9548-4a2a-94ef-231d9d890ce2"
        )
        assert dataset.harvest.remote_url is None  # the uri validation failed
        assert dataset.description.startswith("Data of type chemistry")
        assert dataset.temporal_coverage is not None
        assert dataset.temporal_coverage.start == date(2004, 11, 3)
        assert dataset.temporal_coverage.end == date(2005, 3, 30)
        assert set(dataset.tags) == {
            "inspire",
            "biodiversity-dynamics",
        }  # The DCAT.theme with rdf:resource don't have labels properly defined
        assert [t.uri for t in dataset.themes] == [
            "http://inspire.ec.europa.eu/theme/ef",
            "http://inspire.ec.europa.eu/theme/hb",
            "http://www.eionet.europa.eu/gemet/concept/834",
            "http://www.eionet.europa.eu/gemet/concept/3305",
            "http://www.eionet.europa.eu/gemet/concept/5218",
            "http://www.eionet.europa.eu/gemet/concept/5261",
            "http://www.eionet.europa.eu/gemet/concept/6445",
            "http://www.eionet.europa.eu/gemet/concept/3138",
            "http://aims.fao.org/aos/agrovoc/c_910",
            "http://aims.fao.org/aos/agrovoc/c_4800",
            "http://aims.fao.org/aos/agrovoc/c_2821",
            "http://aims.fao.org/aos/agrovoc/c_29036",
        ]
        inspire_themes = [
            t for t in dataset.themes if t.uri.startswith("http://inspire.ec.europa.eu/theme/")
        ]
        assert all(t.label == theme_label(t.uri) for t in inspire_themes)
        assert all(
            t.scheme is not None and t.scheme.uri == "http://inspire.ec.europa.eu/theme"
            for t in inspire_themes
        )

    def test_sigoreme_xml_catalog(self, rmock):
        LicenseFactory(id="fr-lo", title="Licence ouverte / Open Licence")
        url = mock_dcat(rmock, "sig.oreme.rdf")
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="dcat", url=url, organization=org)
        actions.run(source)
        dataset = Dataset.objects.filter(organization=org).first()

        assert dataset is not None
        assert dataset.frequency == UpdateFrequency.IRREGULAR
        assert "gravi" in dataset.tags  # support dcat:keyword
        assert "geodesy" in dataset.tags  # support dcat:theme
        assert "solid-earth-dynamics" in dataset.tags
        assert dataset.themes == []
        assert dataset.license.id == "fr-lo"
        assert len(dataset.resources) == 1
        assert dataset.description.startswith("Data from the 'National network")
        assert dataset.harvest is not None
        assert dataset.harvest.dct_identifier == "0437a976-cff1-4fa6-807a-c23006df2f8f"
        assert dataset.harvest.remote_id == "0437a976-cff1-4fa6-807a-c23006df2f8f"
        assert dataset.harvest.created_at is None
        assert dataset.harvest.modified_at is None
        assert (
            dataset.harvest.uri
            == "https://sig.oreme.org/geonetwork/srv/eng/catalog.search#/metadata//datasets/0437a976-cff1-4fa6-807a-c23006df2f8f"
        )
        assert (
            dataset.harvest.remote_url
            == "https://sig.oreme.org/geonetwork/srv/eng/catalog.search#/metadata//datasets/0437a976-cff1-4fa6-807a-c23006df2f8f"
        )
        assert dataset.harvest.last_update.date() == date.today()

    def test_conflicting_dois_are_reported_in_the_harvest_logs(self, rmock):
        url = mock_dcat(rmock, "conflicting-dois.xml")
        source = HarvestSourceFactory(backend="dcat", url=url, organization=OrganizationFactory())

        actions.run(source)

        # The source error must not cost the dataset: it is harvested, without a DOI.
        item = source.get_last_job().items[0]
        assert item.status == "done"
        assert item.dataset.harvest.doi is None
        # Tasks run inline in tests: the debug line of the activity the harvest emits lands
        # in the item logs, which a worker keeps out of them in production.
        assert [(entry.level, entry.message) for entry in item.logs if entry.level != "DEBUG"] == [
            (
                "WARNING",
                (
                    "Several DOIs identify this dataset, none is kept: "
                    "10.15148/0e999ffc, 10.15148/762d02eb"
                ),
            )
        ]

    def test_datara_extended_roles_foaf(self, rmock):
        # Converted manually from ISO-19139 using SEMICeu XSLT (tag geodcat-ap-2.0.0)
        url = mock_dcat(rmock, "datara--5a26b0f6-0ccf-46ad-ac58-734054b91977.rdf.xml")
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="dcat", url=url, organization=org)
        actions.run(source)
        dataset = Dataset.objects.filter(organization=org).first()

        assert dataset is not None
        assert len(dataset.contact_points) == 2

        assert dataset.contact_points[0].name == "IGN"
        assert dataset.contact_points[0].email == "sav.bd@ign.fr"
        assert dataset.contact_points[0].role == "rightsHolder"

        assert (
            dataset.contact_points[1].name
            == "Administrateur de Données (Direction Régionale de l’Environnement de l’Aménagement et du Logement d'Auvergne-Rhône-Alpes (DREAL Auvergne-Rhône-Alpes))"
        )
        assert dataset.contact_points[1].email == "sig.dreal-ara@developpement-durable.gouv.fr"
        assert dataset.contact_points[1].role == "user"

    def test_datara_extended_roles_vcard(self, rmock):
        # Converted manually from ISO-19139 using SEMICeu XSLT (tag geodcat-ap-2.0.0)
        url = mock_dcat(rmock, "datara--f40c3860-7236-4b30-a141-23b8ae33f7b2.rdf.xml")
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="dcat", url=url, organization=org)
        actions.run(source)
        dataset = Dataset.objects.filter(organization=org).first()

        assert dataset is not None
        assert len(dataset.contact_points) == 3

        assert (
            dataset.contact_points[0].name
            == "Administrateur de Données (Direction Régionale de l’Environnement de l’Aménagement et du Logement d'Auvergne-Rhône-Alpes (DREAL Auvergne-Rhône-Alpes))"
        )
        assert dataset.contact_points[0].email == "sig.dreal-ara@developpement-durable.gouv.fr"
        assert dataset.contact_points[0].role == "contact"

        assert (
            dataset.contact_points[1].name
            == "Jean-Michel GENIS (Conservatoire Botanique National Alpin)"
        )
        assert dataset.contact_points[1].email == "jm.genis@cbn-alpin.fr"
        assert dataset.contact_points[1].role == "rightsHolder"

        assert dataset.contact_points[2].name == "Conservatoire Botanique National Massif Central"
        assert dataset.contact_points[2].email == "Benoit.Renaux@cbnmc.fr"
        assert dataset.contact_points[2].role == "rightsHolder"

    def test_udata_xml_catalog(self, rmock):
        LicenseFactory(id="fr-lo", title="Licence ouverte / Open Licence")
        url = mock_dcat(rmock, "udata.xml")
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="dcat", url=url, organization=org)
        actions.run(source)

        source.reload()
        job = source.get_last_job()
        assert len(job.items) == 3

        assert Dataset.objects.filter(organization=org).count() == 2
        dataset = Dataset.objects.filter(organization=org, title="Bureaux de vote - Vanves").first()

        assert dataset is not None
        assert "bureaux-de-vote" in dataset.tags  # support dcat:keyword
        assert len(dataset.resources) == 4
        assert dataset.description == "La liste des 23 bureaux de vote à Vanves"
        assert dataset.harvest is not None
        assert (
            dataset.harvest.dct_identifier
            == "https://vanves-seineouest.opendatasoft.com/explore/dataset/bureau-de-vote-vanves/"
        )
        assert (
            dataset.harvest.remote_id
            == "https://vanves-seineouest.opendatasoft.com/explore/dataset/bureau-de-vote-vanves/"
        )
        assert dataset.harvest.issued_at.isoformat() == "2019-04-19T12:21:56"
        assert dataset.harvest.created_at is None
        assert dataset.harvest.modified_at.isoformat() == "2019-04-19T12:21:56"
        assert (
            dataset.harvest.uri
            == "https://vanves-seineouest.opendatasoft.com/explore/dataset/bureau-de-vote-vanves/"
        )
        assert (
            dataset.harvest.remote_url
            == "https://vanves-seineouest.opendatasoft.com/explore/dataset/bureau-de-vote-vanves/"
        )
        assert dataset.harvest.last_update.date() == date.today()

        assert Dataservice.objects(organization=org).count() == 1
        service = Dataservice.objects(organization=org).first()

        assert service is not None
        assert len(service.datasets) == 2
        assert service.title == "Explore API v2 https://vanves-seineouest.opendatasoft.com"
        assert service.description == ""
        assert (
            service.machine_documentation_url
            == "https://vanves-seineouest.opendatasoft.com/api/explore/v2.1/swagger.json"
        )
        assert (
            service.base_api_url == "https://vanves-seineouest.opendatasoft.com/api/explore/v2.1/"
        )
        assert service.harvest is not None
        assert (
            service.harvest.remote_id
            == "https://vanves-seineouest.opendatasoft.com/api/explore/v2.1/"
        )
        assert service.harvest.issued_at.isoformat() == "2024-07-12T00:03:38.764000"
        assert service.harvest.created_at is None
        assert (
            service.harvest.remote_url
            == "https://vanves-seineouest.opendatasoft.com/api/explore/v2.1/console"
        )
        assert service.harvest.last_update.date() == date.today()

    def test_user_agent_get(self, rmock):
        url = mock_dcat(rmock, "catalog.xml", path="without/extension")
        rmock.head(url, headers={"Content-Type": "application/xml; charset=utf-8"})
        get_mock = rmock.get(url)
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="dcat", url=url, organization=org)
        actions.run(source)

        assert "User-Agent" in get_mock.last_request.headers
        assert get_mock.last_request.headers["User-Agent"] == f"{USER_AGENT} dcat"

    def test_unsupported_mime_type(self, rmock, caplog):
        url = TEST_URL_PATTERN.format(path="", domain=TEST_DOMAIN)
        rmock.head(url, headers={"Content-Type": "text/html; charset=utf-8"})
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="dcat", url=url, organization=org)

        actions.run(source)

        source.reload()

        job = source.get_last_job()

        assert job.status == "failed"
        assert len(job.errors) == 1

        error = job.errors[0]
        assert error.message == 'Unsupported mime type "text/html"'
        # A misconfigured source is not a udata bug: harvest report only, no Sentry event
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    def test_unable_to_detect_format(self, rmock, caplog):
        url = TEST_URL_PATTERN.format(path="", domain=TEST_DOMAIN)
        rmock.head(url, headers={"Content-Type": ""})
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="dcat", url=url, organization=org)

        actions.run(source)

        source.reload()

        job = source.get_last_job()

        assert job.status == "failed"
        assert len(job.errors) == 1

        error = job.errors[0]
        expected = "Unable to detect format from extension or mime type"
        assert error.message == expected
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    def test_use_replaced_uris(self, rmock, mocker):
        broken_context = "http://broken.test.org/context.jsonld"
        replacement_context = TEST_URL_PATTERN.format(path="context.jsonld", domain=TEST_DOMAIN)
        mocker.patch.dict(URIS_TO_REPLACE, {broken_context: replacement_context})
        rmock.get(
            replacement_context,
            json={"@context": {"@vocab": "http://www.w3.org/ns/dcat#", "dct": str(DCT)}},
        )
        url = TEST_URL_PATTERN.format(path="", domain=TEST_DOMAIN)
        rmock.get(
            url,
            json={
                "@context": broken_context,
                "@type": "Catalog",
                "dataset": [
                    {"@type": "Dataset", "dct:identifier": "1", "dct:title": "Dataset 1"},
                ],
            },
        )
        rmock.head(url, headers={"Content-Type": "application/json"})

        source = HarvestSourceFactory(backend="dcat", url=url, organization=OrganizationFactory())
        actions.run(source)

        source.reload()

        job = source.get_last_job()
        assert job.status == "done"
        assert Dataset.objects.get(harvest__dct_identifier="1").title == "Dataset 1"

    def test_target_404(self, rmock):
        filename = "obvious-format.jsonld"
        url = TEST_URL_PATTERN.format(path=filename, domain=TEST_DOMAIN)
        rmock.get(url, status_code=404)

        source = HarvestSourceFactory(backend="dcat", url=url, organization=OrganizationFactory())
        actions.run(source)
        source.reload()

        job = source.get_last_job()
        assert job.status == "failed"
        assert len(job.errors) == 1
        assert "404 Client Error" in job.errors[0].message

        filename = "need-to-head-to-guess-format"
        url = TEST_URL_PATTERN.format(path=filename, domain=TEST_DOMAIN)
        rmock.head(url, status_code=404)

        source = HarvestSourceFactory(backend="dcat", url=url, organization=OrganizationFactory())
        actions.run(source)
        source.reload()

        job = source.get_last_job()
        assert job.status == "failed"
        assert len(job.errors) == 1
        assert "404 Client Error" in job.errors[0].message

    def test_preview_does_not_create_contact_points(self, rmock):
        """Preview should not create ContactPoints in DB."""
        from udata.core.contact_point.models import ContactPoint

        LicenseFactory(id="lov2", title="Licence Ouverte Version 2.0")
        LicenseFactory(id="lov1", title="Licence Ouverte Version 1.0")

        url = mock_dcat(rmock, "catalog.xml", path="catalog.xml")
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="dcat", url=url, organization=org)

        assert ContactPoint.objects.count() == 0

        job = actions.preview(source)

        assert job.status == "done"
        assert len(job.items) == 4

        # No ContactPoints should have been created in the database
        assert ContactPoint.objects.count() == 0

        # No datasets should have been created either
        assert Dataset.objects.count() == 0

    def test_preview_dataservice_serving_datasets(self, rmock):
        """Preview a dataservice serving datasets that are created during the same run.

        In dryrun the harvested datasets are never saved. They used to keep no pk, which
        (1) made `dataservice.validate()` raise `ValidationError (... ['datasets'])` on
        the `datasets` LazyReferenceField, and (2) collapsed every served dataset into a
        single reference (they all compared equal through `pk=None`). Datasets now get a
        client-side id during the preview, so both issues are gone.
        """
        rmock.get("https://example.com/schemas", json=ResourceSchemaMockData.get_mock_data())

        url = mock_dcat(rmock, "bnodes.xml")
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="dcat", url=url, organization=org)

        job = actions.preview(source)

        assert job.status == "done"

        dataservice_items = [item for item in job.items if item.dataservice is not None]
        assert len(dataservice_items) == 1
        dataservice_item = dataservice_items[0]
        assert dataservice_item.status == "done", dataservice_item.errors
        assert dataservice_item.dataservice.title == "Explore API v2"

        # The dataservice serves dataset-2 and dataset-3: both stay attached as two
        # distinct references (the dedup no longer collapses them through pk=None).
        attached = dataservice_item.dataservice.datasets
        assert len(attached) == 2
        assert all(dataset.pk is not None for dataset in attached)
        assert attached[0].pk != attached[1].pk

        # A preview must not persist anything
        assert Dataset.objects.count() == 0
        assert Dataservice.objects.count() == 0

    def test_resolve_parents_failure_is_recorded(self, mocker):
        """A failure in `resolve_parents` is recorded and swallowed."""
        backend = DcatBackend(HarvestJob(source=HarvestSourceFactory(backend="dcat")))
        mocker.patch.object(
            DcatBackend, "format", new_callable=mocker.PropertyMock, return_value="xml"
        )
        mocker.patch.object(backend, "walk_paginated_graph", return_value=iter([]))
        mocker.patch.object(backend, "resolve_parents", side_effect=RuntimeError("boom"))

        backend.inner_harvest()

        assert len(backend.job.errors) == 1
        assert "boom" in backend.job.errors[0].message
        assert backend.job.errors[0].details is not None

    def test_store_graphs_failure_is_recorded(self, mocker):
        """A failure in `store_graphs` is recorded and swallowed."""
        backend = DcatBackend(HarvestJob(source=HarvestSourceFactory(backend="dcat")))
        mocker.patch.object(
            DcatBackend, "format", new_callable=mocker.PropertyMock, return_value="xml"
        )
        mocker.patch.object(backend, "walk_paginated_graph", return_value=iter([]))
        mocker.patch.object(backend, "store_graphs", side_effect=RuntimeError("boom"))

        backend.inner_harvest()

        assert len(backend.job.errors) == 1
        assert "boom" in backend.job.errors[0].message
        assert backend.job.errors[0].details is not None

    def test_resolve_parents_base(self):
        """A child dataset records its parent `dataset.id` in `extras["dcat"]["parent"]`, and the
        update is persisted in mongo.
        """
        parent = DatasetFactory(record_id="parent-record")
        child = DatasetFactory()

        backend = _backend_with_items(
            HarvestItem(remote_id="parent", status="done", dataset=parent),
            HarvestItem(
                remote_id="child",
                status="done",
                dataset=child,
                kwargs={"parent_record_id": parent.record_id},
            ),
        )
        backend.resolve_parents()

        for hi in backend.job.items:
            assert hi.status == "done"
            assert len(hi.errors) == 0

        assert get_dcat_extra(child, DCAT_EXTRAS_PARENT_KEY) == str(parent.id)
        assert get_dcat_extra(_get_dataset(id=child.id), DCAT_EXTRAS_PARENT_KEY) == str(parent.id)

    def test_resolve_parents_order_independent(self):
        """A parent is resolved even when it is harvested after its children."""
        parent = DatasetFactory(record_id="parent-record")
        child = DatasetFactory()

        backend = _backend_with_items(
            HarvestItem(
                remote_id="child",
                status="done",
                dataset=child,
                kwargs={"parent_record_id": parent.record_id},
            ),
            HarvestItem(remote_id="parent", status="done", dataset=parent),
        )
        backend.resolve_parents()

        for hi in backend.job.items:
            assert hi.status == "done"
            assert len(hi.errors) == 0

        assert get_dcat_extra(child, DCAT_EXTRAS_PARENT_KEY) == str(parent.id)

    def test_resolve_parents_unresolved(self):
        """A child whose parent doesn't exist removes its extra, records a warning, but stays `done`."""
        child = DatasetFactory(extras={DCAT_EXTRAS_KEY: {DCAT_EXTRAS_PARENT_KEY: "some-parent"}})
        hi = HarvestItem(
            remote_id="child",
            status="done",
            dataset=child,
            errors=[],
            kwargs={"parent_record_id": "missing-parent"},
        )
        assert get_dcat_extra(hi.dataset, DCAT_EXTRAS_PARENT_KEY) == "some-parent"

        _backend_with_items(hi).resolve_parents()

        assert hi.status == "done"
        assert len(hi.errors) == 1
        assert "missing-parent" in hi.errors[0].message

        assert get_dcat_extra(child, DCAT_EXTRAS_PARENT_KEY) is None
        assert get_dcat_extra(_get_dataset(id=child.id), DCAT_EXTRAS_PARENT_KEY) is None

    def test_resolve_parents_no_parent(self):
        """A dataset with no `parent_record_id` is left untouched."""
        child = DatasetFactory(record_id="child-record", extras={"some": "value"})
        hi = HarvestItem(remote_id="child", status="done", dataset=child, errors=[])

        _backend_with_items(hi).resolve_parents()

        assert hi.status == "done"
        assert len(hi.errors) == 0

        assert get_dcat_extra(child, DCAT_EXTRAS_PARENT_KEY) is None

    @pytest.mark.parametrize("status", ["skipped", "failed"])
    def test_resolve_parents_failed_child(self, status):
        """A non-`done` child doesn't resolve its parent."""
        parent = DatasetFactory(record_id="parent-record")
        child = DatasetFactory()

        _backend_with_items(
            HarvestItem(remote_id="parent", status="done", dataset=parent),
            HarvestItem(
                remote_id="child",
                status=status,
                dataset=child,
                kwargs={"parent_record_id": parent.record_id},
            ),
        ).resolve_parents()

        assert get_dcat_extra(child, DCAT_EXTRAS_PARENT_KEY) is None

    @pytest.mark.parametrize("status", ["skipped", "failed"])
    def test_resolve_parents_failed_parent(self, status):
        """A non-`done` parent is still a resolvable parent."""
        parent = DatasetFactory(record_id="parent-record")
        child = DatasetFactory()

        _backend_with_items(
            HarvestItem(remote_id="parent", status=status, dataset=parent),
            HarvestItem(
                remote_id="child",
                status="done",
                dataset=child,
                kwargs={"parent_record_id": parent.record_id},
            ),
        ).resolve_parents()

        assert get_dcat_extra(child, DCAT_EXTRAS_PARENT_KEY) == str(parent.id)

    @pytest.mark.parametrize("visible", [True, False])
    def test_resolve_parents_same_source(self, visible):
        """A parent from the same source is resolvable, as long as it is visible."""
        parent = DatasetFactory(record_id="parent-record", private=not visible)
        child = DatasetFactory()

        backend = _backend_with_items(
            # parent not in harvest run...
            HarvestItem(
                remote_id="child",
                status="done",
                dataset=child,
                kwargs={"parent_record_id": parent.record_id},
            ),
        )

        # ...but present in mongo
        parent.set_harvested()
        parent.harvest.record_id = parent.record_id
        parent.harvest.source_id = str(backend.source.id)
        parent.save()
        assert _get_dataset(id=parent.id) is not None

        backend.resolve_parents()

        expected_id = str(parent.id) if visible else None
        assert get_dcat_extra(child, DCAT_EXTRAS_PARENT_KEY) == expected_id

    def test_resolve_parents_other_source(self):
        """A parent from another source is not resolvable."""
        parent = DatasetFactory(record_id="parent-record")
        child = DatasetFactory()

        _backend_with_items(
            HarvestItem(remote_id="parent", status="done", dataset=parent),
        )
        assert _get_dataset(id=parent.id) is not None

        _backend_with_items(
            HarvestItem(
                remote_id="child",
                status="done",
                dataset=child,
                kwargs={"parent_record_id": parent.record_id},
            ),
        ).resolve_parents()

        assert get_dcat_extra(child, DCAT_EXTRAS_PARENT_KEY) is None

    def test_resolve_parents_partial_harvest(self, mocker):
        """Parents are resolved even when the harvest loop is interrupted."""
        backend = DcatBackend(HarvestJob(source=HarvestSourceFactory(backend="dcat")))
        mocker.patch.object(
            DcatBackend, "format", new_callable=mocker.PropertyMock, return_value="xml"
        )
        mocker.patch.object(backend, "walk_paginated_graph")
        mocker.patch.object(backend, "store_graphs")

        resolve_parents_mock = mocker.patch.object(backend, "resolve_parents")

        backend.inner_harvest()

        resolve_parents_mock.assert_called_once()

    def test_resolve_parents_targeted_update(self):
        """The targeted extras update preserves unrelated `extras["dcat"]` keys."""
        parent = DatasetFactory(record_id="parent-record")
        child = DatasetFactory(
            extras={"dcat": {"license": "odc-odbl", DCAT_EXTRAS_PARENT_KEY: "old"}}
        )

        _backend_with_items(
            HarvestItem(remote_id="parent", status="done", dataset=parent),
            HarvestItem(
                remote_id="child",
                status="done",
                dataset=child,
                kwargs={"parent_record_id": parent.record_id},
            ),
        ).resolve_parents()

        persisted = _get_dataset(id=child.id)
        assert get_dcat_extra(persisted, DCAT_EXTRAS_PARENT_KEY) == str(parent.id)
        assert get_dcat_extra(persisted, "license") == "odc-odbl"

    def test_resolve_parents_targeted_update_stale(self):
        """Stale `extras["dcat"]["parent"]` is cleaned up on child with no parent"""
        child = DatasetFactory(
            record_id="child-record",
            extras={DCAT_EXTRAS_KEY: {DCAT_EXTRAS_PARENT_KEY: "old"}},
        )
        hi = HarvestItem(remote_id="child", status="done", dataset=child, errors=[])

        _backend_with_items(hi).resolve_parents()

        assert hi.status == "done"
        assert len(hi.errors) == 0

        # Recursive empty dict removal up to and including `extras["dcat"]`.
        assert DCAT_EXTRAS_KEY not in child.extras
        assert DCAT_EXTRAS_KEY not in _get_dataset(id=child.id).extras

    def test_resolve_parents_isolate_item_error(self, mocker):
        """An error while updating one item is logged and does not prevent others from resolving."""
        parent = DatasetFactory(record_id="parent-record")
        child1 = DatasetFactory()
        child2 = DatasetFactory()
        hi1 = HarvestItem(
            remote_id="child1",
            status="done",
            dataset=child1,
            errors=[],
            kwargs={"parent_record_id": parent.record_id},
        )
        hi2 = HarvestItem(
            remote_id="child2",
            status="done",
            dataset=child2,
            errors=[],
            kwargs={"parent_record_id": parent.record_id},
        )

        original = dcat_module.set_dcat_extra

        def flaky_set(obj, key, value):
            if obj.id == child1.id:
                raise RuntimeError("boom")
            return original(obj, key, value)

        mocker.patch.object(dcat_module, "set_dcat_extra", side_effect=flaky_set)

        _backend_with_items(
            HarvestItem(remote_id="parent", status="done", dataset=parent),
            hi1,
            hi2,
        ).resolve_parents()

        assert len(hi1.errors) == 1
        assert "boom" in hi1.errors[0].message
        assert hi1.errors[0].details is not None

        assert hi2.errors == []
        assert get_dcat_extra(child2, DCAT_EXTRAS_PARENT_KEY) == str(parent.id)

    def test_resolve_parents_dryrun(self):
        """In preview mode the parent link is resolved but not persisted."""
        parent = DatasetFactory(record_id="parent-record")
        child = DatasetFactory()

        backend = _backend_with_items(
            HarvestItem(remote_id="parent", status="done", dataset=parent),
            HarvestItem(
                remote_id="child",
                status="done",
                dataset=child,
                kwargs={"parent_record_id": parent.record_id},
            ),
            dryrun=True,
        )
        backend.resolve_parents()

        for hi in backend.job.items:
            assert hi.status == "done"
            assert len(hi.errors) == 0

        assert get_dcat_extra(child, DCAT_EXTRAS_PARENT_KEY) == str(parent.id)
        assert get_dcat_extra(_get_dataset(id=child.id), DCAT_EXTRAS_PARENT_KEY) is None

    def test_parent_id_dcat(self, rmock):
        """A child DCAT dataset records its parent `dataset.id` in `extras["dcat"]["parent"]`."""
        turtle = """\
            @prefix dcat: <http://www.w3.org/ns/dcat#> .
            @prefix dct: <http://purl.org/dc/terms/> .
            @prefix foaf: <http://xmlns.com/foaf/0.1/> .

            <http://example.com/datasets/parent> a dcat:Dataset ;
                dct:title "Parent" ;
                dct:description "Parent description" ;
                dct:identifier "parent-id" .
            <http://example.com/datasets/child> a dcat:Dataset ;
                dct:title "Child" ;
                dct:description "Child description" ;
                dct:identifier "child-id" ;
                <http://www.w3.org/ns/dcat#inSeries> <urn:iso19139:parent:parent-record-id> .

            <http://example.com/records/parent-record-id> a dcat:CatalogRecord ;
                foaf:primaryTopic <http://example.com/datasets/parent> ;
                dct:identifier "parent-record-id" .
            <http://example.com/records/child-record-id> a dcat:CatalogRecord ;
                foaf:primaryTopic <http://example.com/datasets/child> ;
                dct:identifier "child-record-id" .
            """
        url = TEST_URL_PATTERN.format(path="catalog-parent.ttl", domain=TEST_DOMAIN)
        rmock.get(url, text=turtle)
        source = HarvestSourceFactory(backend="dcat", url=url)

        actions.run(source)
        source.reload()
        job = source.get_last_job()
        assert len(job.items) == 2

        parent = _get_dataset(harvest__remote_id="parent-id")
        child = _get_dataset(harvest__remote_id="child-id")
        assert get_dcat_extra(parent, DCAT_EXTRAS_PARENT_KEY) is None
        assert get_dcat_extra(child, DCAT_EXTRAS_PARENT_KEY) == str(parent.id)

    def test_parent_id_self_reference(self, rmock):
        """A dataset whose `dcat:inSeries` points at its own record id is not linked to itself."""
        turtle = """\
            @prefix dcat: <http://www.w3.org/ns/dcat#> .
            @prefix dct: <http://purl.org/dc/terms/> .
            @prefix foaf: <http://xmlns.com/foaf/0.1/> .

            <http://example.com/datasets/self> a dcat:Dataset ;
                dct:title "Self" ;
                dct:description "Self description" ;
                dct:identifier "self-id" ;
                <http://www.w3.org/ns/dcat#inSeries> <urn:iso19139:parent:self-record-id> .

            <http://example.com/records/self-record-id> a dcat:CatalogRecord ;
                foaf:primaryTopic <http://example.com/datasets/self> ;
                dct:identifier "self-record-id" .
            """
        url = TEST_URL_PATTERN.format(path="catalog-self.ttl", domain=TEST_DOMAIN)
        rmock.get(url, text=turtle)
        source = HarvestSourceFactory(backend="dcat", url=url)

        actions.run(source)
        source.reload()
        job = source.get_last_job()
        assert len(job.items) == 1

        # A record cannot be its own parent
        assert (
            get_dcat_extra(_get_dataset(harvest__remote_id="self-id"), DCAT_EXTRAS_PARENT_KEY)
            is None
        )

    def test_custom_iso19139_parent_record_id_from_rdf_bare_uriref(self):
        """A `dcat:inSeries` with `urn:iso19139:parent:<id>` URIRef returns the prefix-stripped
        record id."""
        g = Graph()
        node = BNode()
        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCAT.inSeries, URIRef("urn:iso19139:parent:abc-1234")))

        assert custom_iso19139_parent_record_id_from_rdf(g, node) == "abc-1234"

    def test_custom_iso19139_parent_record_id_from_rdf_literal(self):
        """A `dcat:inSeries` `urn:iso19139:parent:<id>` Literal returns the prefix-stripped record
        id."""
        g = Graph()
        node = BNode()
        g.add((node, DCAT.inSeries, Literal("urn:iso19139:parent:abc-1234")))

        assert custom_iso19139_parent_record_id_from_rdf(g, node) == "abc-1234"

    def test_custom_iso19139_parent_record_id_from_rdf_bnode(self):
        """A `dcat:inSeries` BNode object is ignored, and does not prevent a later match."""
        g = Graph()
        node = BNode()
        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCAT.inSeries, BNode()))

        assert custom_iso19139_parent_record_id_from_rdf(g, node) is None

        g.add((node, DCAT.inSeries, URIRef("urn:iso19139:parent:abc-1234")))

        assert custom_iso19139_parent_record_id_from_rdf(g, node) == "abc-1234"

    def test_custom_iso19139_parent_record_id_from_rdf_with_whitespace(self):
        """A `dcat:inSeries` value is stripped before the prefix check, whatever its node type."""
        g = Graph()
        node = BNode()
        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCAT.inSeries, Literal("\n  urn:iso19139:parent:abc-1234  ")))
        g.add((node, DCAT.inSeries, URIRef("urn:iso19139:parent:def-5678 ")))

        assert custom_iso19139_parent_record_id_from_rdf(g, node) == "abc-1234"

    def test_custom_iso19139_parent_record_id_from_rdf_without_prefix(self):
        """A `dcat:inSeries` without `urn:iso19139:parent:` prefix does not resolve."""
        g = Graph()
        node = BNode()
        g.add((node, DCAT.inSeries, URIRef("http://example.org/series")))

        assert custom_iso19139_parent_record_id_from_rdf(g, node) is None

    def test_custom_iso19139_parent_record_id_from_rdf_none(self):
        """A resource without `dcat:inSeries` has no parent record id."""
        g = Graph()
        node = BNode()
        g.add((node, RDF.type, DCAT.Dataset))

        assert custom_iso19139_parent_record_id_from_rdf(g, node) is None

    def test_custom_iso19139_parent_record_id_from_rdf_multiple(self):
        """Multiple `dcat:inSeries` return the first prefix-stripped `urn:iso19139:parent:<id>`
        record id."""
        g = Graph()
        node = BNode()
        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCAT.inSeries, URIRef("urn:iso19139:no-match")))
        g.add((node, DCAT.inSeries, URIRef("urn:iso19139:parent:abc-1234")))
        g.add((node, DCAT.inSeries, URIRef("urn:iso19139:parent:too-late")))

        assert custom_iso19139_parent_record_id_from_rdf(g, node) == "abc-1234"


@pytest.mark.options(HARVESTER_BACKENDS=["csw*"])
class CswDcatBackendTest(PytestOnlyDBTestCase):
    @pytest.mark.parametrize(
        "schema_name, schema_uri",
        argvalues(
            ("dcat", "http://www.w3.org/ns/dcat#"),
            ("geodcatap", "http://data.europa.eu/930/"),
            ids=lambda values: values[0],
        ),
    )
    def test_geonetwork(self, rmock, schema_name, schema_uri):
        geodcatap = schema_name == "geodcatap"

        url = mock_csw_pagination(
            rmock, "geonetwork/srv/fre/csw", f"geonetwork-{schema_name}-page-{{page}}.xml"
        )
        source = HarvestSourceFactory(
            backend="csw-dcat",
            url=url,
            config={"features": {"geodcatap": geodcatap}},
            organization=OrganizationFactory(),
        )

        backend = get_backend(source.backend)(source)
        assert isinstance(backend, CswDcatBackend)
        assert backend.output_schema == schema_uri

        actions.run(source)
        source.reload()

        job = source.get_last_job()
        assert len(job.items) == 6

        datasets = {d.harvest.dct_identifier: d for d in Dataset.objects}
        assert len(datasets) == 6

        # First dataset
        dataset = datasets["https://www.geo2france.fr/insee/partmenage5ans"]
        assert (
            dataset.title
            == "INSEE - Part des ménages présents depuis 5 ans ou plus dans leur logement actuel (2010)"
        )
        assert dataset.description.startswith(
            "Part des ménages présents depuis 5 ans ou plus dans leur logement actuel"
        )

        contact = dataset.contact_points[0]
        assert contact.email == "contact@geo2france.fr"
        if geodcatap:
            assert contact.name == "Géo2France (Géo2France)"
        else:
            assert contact.name == "Géo2France"

        keywords = {
            "logement",
            "institut-national-de-la-statistique-et-des-etudes-economiques",
            "menage",
            "population",
            "insee",
            "donnee-ouverte",
        }
        if geodcatap:
            # hauts-de-france is a dcat:keyword; population-et-societe comes from
            # the data-theme SOCI label
            assert set(dataset.tags) == keywords | {"hauts-de-france", "population-et-societe"}
        else:
            # hauts-de-france comes from the région HAUTS-DE-FRANCE theme label
            assert set(dataset.tags) == keywords | {"hauts-de-france"}

        if geodcatap:
            assert {t.uri for t in dataset.themes} == {
                "http://publications.europa.eu/resource/authority/data-theme/SOCI"
            }
            assert dataset.themes[0].label == "Population et société"
        else:
            assert {t.uri for t in dataset.themes} == {
                "https://www.geo2france.fr/geonetwork/srv/resources/registries/vocabularies/R%C3%A9gion/concepts/HAUTS-DE-FRANCE",
                "https://inspire.ec.europa.eu/metadata-codelist/TopicCategory/society",
            }
            assert dataset.themes[0].label == "HAUTS-DE-FRANCE"

        assert dataset.harvest.issued_at.date() == date(2020, 9, 22)
        assert dataset.harvest.created_at is None

        resources = {r.url: r for r in dataset.resources}
        # FIXME: len(resources) should be 2 in geodcatap, but they have the same url => last wins
        assert len(resources) == (1 if geodcatap else 5)
        resource = resources["https://www.geo2france.fr/geoserver/insee/ows"]
        assert resource.description == "INSEE - Part des ménages présents depuis plus de 5 ans"
        if geodcatap:
            assert resource.title == "insee:rectangles_200m_menage_erbm"
            assert resource.type == "api"
        else:
            assert resource.title == "rectangles_200m_menage_erbm"
            assert resource.type == "main"
            assert resource.format == "ogc:wms"

        # Another dataset with several types of contacts
        contacts = {
            (c.name, c.email, c.contact_form, c.role)
            for c in datasets["0ae299e7-10d6-4290-944e-c6c62e2aeabf"].contact_points
        }
        if geodcatap:
            assert contacts == {
                ("Géo2France", "contact@geo2france.fr", None, "contact"),
                ("Géo2France", "contact@geo2france.fr", None, "custodian"),
                ("Odema", "odema@cerdd.org", None, "contact"),
            }
        else:
            assert contacts == {
                ("Géo2France", "contact@geo2france.fr", None, "contact"),
                ("Géo2France", "contact@geo2france.fr", None, "publisher"),
                ("Odema", "odema@cerdd.org", None, "contact"),
                ("Odema", "odema@cerdd.org", None, "publisher"),
            }

    def test_dataservice_serves_dataset_from_another_record(self, rmock):
        """Each CSW record is parsed as its own graph, so a dataservice never shares a graph
        with the datasets it serves: only the URI of the `dcat:servesDataset` node links them.

        The second served dataset reproduces what data.ofb.fr returns for
        https://id.eaufrance.fr/meta/ODP_WFS: a reference to another catalog, which used to
        raise `TypeError: endswith first arg must be str` and fail the whole dataservice."""

        url = mock_csw(rmock, "dataservice-serves-dataset.xml", path="geonetwork/srv/fre/csw")
        source = HarvestSourceFactory(
            backend="csw-dcat", url=url, organization=OrganizationFactory()
        )

        actions.run(source)

        source.reload()
        assert [item.status for item in source.get_last_job().items] == ["done", "done"]

        dataservice = Dataservice.objects.first()
        assert [dataset.title for dataset in dataservice.datasets] == ["Dataset 1"]

    def test_user_agent_post(self, rmock):
        url = mock_csw_pagination(
            rmock, "geonetwork/srv/fre/csw", "geonetwork-dcat-page-{page}.xml"
        )
        get_mock = rmock.post(url)
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="csw-dcat", url=url, organization=org)

        actions.run(source)

        assert "User-Agent" in get_mock.last_request.headers
        assert get_mock.last_request.headers["User-Agent"] == f"{USER_AGENT} csw-dcat"

    @pytest.mark.options(HARVEST_MAX_ITEMS=2)
    def test_max_items(self, rmock):
        mock_xslt(rmock)
        url = mock_csw_pagination(
            rmock, "geonetwork/srv/fre/csw", "geonetwork-dcat-page-{page}.xml"
        )
        source = HarvestSourceFactory(
            backend="csw-dcat", url=url, organization=OrganizationFactory()
        )

        actions.run(source)
        source.reload()

        job = source.get_last_job()
        assert len(job.items) == 2

    @pytest.mark.options(HARVEST_MAX_ITEMS=2)
    def test_max_items_errors(self, rmock, mocker):
        mock_xslt(rmock)
        url = mock_csw_pagination(
            rmock, "geonetwork/srv/fre/csw", "geonetwork-dcat-page-{page}.xml"
        )
        backend = CswDcatBackend(HarvestSourceFactory(url=url))

        backend.as_dcat = mocker.Mock(side_effect=Exception("boom"))

        job = backend.harvest()
        assert len(job.items) == 2

    def test_csw_error(self, rmock):
        exception_report = """<?xml version="1.0" encoding="UTF-8"?>
        <ows:ExceptionReport xmlns:ows="http://www.opengis.net/ows/1.1"
                             xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
                             xsi:schemaLocation="http://www.opengis.net/ows/1.1 http://schemas.opengis.net/ows/1.1.0/owsExceptionReport.xsd">
          <ows:Exception exceptionCode="MissingParameterValue" locator="request">
            <ows:ExceptionText>Mandatory parameter &lt;request&gt; was not specified</ows:ExceptionText>
          </ows:Exception>
        </ows:ExceptionReport>
        """
        rmock.head(rmock.ANY, headers={"Content-Type": "application/xml"})
        rmock.post(rmock.ANY, text=exception_report)
        source = HarvestSourceFactory(backend="csw-dcat")

        actions.run(source)

        source.reload()
        job = source.get_last_job()

        assert len(job.errors) == 1
        assert "Failed to query CSW" in job.errors[0].message
        assert job.status == "failed"

    def test_disallow_external_entities(self, rmock):
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <!DOCTYPE root [
          <!ENTITY entity SYSTEM "data:text/plain,EXTERNAL">
        ]>
        <csw:GetRecordsResponse xmlns:csw="http://www.opengis.net/cat/csw/2.0.2"
                                xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
                                xsi:schemaLocation="http://www.opengis.net/cat/csw/2.0.2 http://schemas.opengis.net/csw/2.0.2/CSW-discovery.xsd">
          <csw:SearchStatus timestamp="2023-03-03T16:09:50.697645Z" />
          <csw:SearchResults numberOfRecordsMatched="1" numberOfRecordsReturned="1" elementSet="full" nextRecord="0">
            <rdf:RDF xmlns:dct="http://purl.org/dc/terms/" xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
              <rdf:Description rdf:about="https://example.com/test/">
                <dct:identifier>https://example.com/test/</dct:identifier>
                <rdf:type rdf:resource="http://www.w3.org/ns/dcat#Dataset"/>
                <dct:title>test&entity;</dct:title>
              </rdf:Description>
            </rdf:RDF>
          </csw:SearchResults>
        </csw:GetRecordsResponse>
        """

        rmock.head(rmock.ANY, headers={"Content-Type": "application/xml"})
        rmock.post(rmock.ANY, text=xml)
        source = HarvestSourceFactory(backend="csw-dcat")

        actions.run(source)

        source.reload()
        job = source.get_last_job()

        assert job.status == "done"
        assert Dataset.objects.first().title == "test"

    def test_disallow_external_dtd(self, rmock):
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <!DOCTYPE root SYSTEM "http://www.example.com/evil.dtd">
        <csw:GetRecordsResponse xmlns:csw="http://www.opengis.net/cat/csw/2.0.2"
                                xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
                                xsi:schemaLocation="http://www.opengis.net/cat/csw/2.0.2 http://schemas.opengis.net/csw/2.0.2/CSW-discovery.xsd">
          <csw:SearchStatus timestamp="2023-03-03T16:09:50.697645Z" />
          <csw:SearchResults numberOfRecordsMatched="1" numberOfRecordsReturned="1" elementSet="full" nextRecord="0">
            <rdf:RDF xmlns:dct="http://purl.org/dc/terms/" xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
              <rdf:Description rdf:about="https://example.com/test/">
                <dct:identifier>https://example.com/test/</dct:identifier>
                <rdf:type rdf:resource="http://www.w3.org/ns/dcat#Dataset"/>
                <dct:title>test</dct:title>
              </rdf:Description>
            </rdf:RDF>
          </csw:SearchResults>
        </csw:GetRecordsResponse>
        """

        rmock.get("http://www.example.com/evil.dtd", status_code=404)
        rmock.head(rmock.ANY, headers={"Content-Type": "application/xml"})
        rmock.post(rmock.ANY, text=xml)
        source = HarvestSourceFactory(backend="csw-dcat")

        actions.run(source)

        source.reload()
        job = source.get_last_job()

        assert not any(h.method == "GET" for h in rmock.request_history)
        assert job.status == "done"
        assert len(job.items) == 1

    def test_ignore_xml_comments(self, rmock):
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <csw:GetRecordsResponse xmlns:csw="http://www.opengis.net/cat/csw/2.0.2"
                                xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
                                xsi:schemaLocation="http://www.opengis.net/cat/csw/2.0.2 http://schemas.opengis.net/csw/2.0.2/CSW-discovery.xsd">
          <csw:SearchStatus timestamp="2023-03-03T16:09:50.697645Z" />
          <csw:SearchResults numberOfRecordsMatched="1" numberOfRecordsReturned="1" elementSet="full" nextRecord="0">
            <rdf:RDF xmlns:dct="http://purl.org/dc/terms/" xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
              <rdf:Description rdf:about="https://example.com/test/">
                <dct:identifier>https://example.com/test/</dct:identifier>
                <rdf:type rdf:resource="http://www.w3.org/ns/dcat#Dataset"/>
                <dct:title>test</dct:title>
              </rdf:Description>
            </rdf:RDF>
            <!-- this should be ignored -->
          </csw:SearchResults>
        </csw:GetRecordsResponse>
        """

        rmock.head(rmock.ANY, headers={"Content-Type": "application/xml"})
        rmock.post(rmock.ANY, text=xml)
        source = HarvestSourceFactory(backend="csw-dcat")

        actions.run(source)

        source.reload()
        job = source.get_last_job()

        assert job.status == "done"
        assert len(job.items) == 1

    @pytest.mark.parametrize(
        "remote_url_prefix",
        argvalues(
            (None, "none"),
            ("http://catalog.example.com/", "trailing-slash"),
            ("http://catalog.example.com", "no-trailing-slash"),
        ),
    )
    def test_url_prefix(self, rmock, remote_url_prefix: str):
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <csw:GetRecordsResponse xmlns:csw="http://www.opengis.net/cat/csw/2.0.2"
                                xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
                                xsi:schemaLocation="http://www.opengis.net/cat/csw/2.0.2 http://schemas.opengis.net/csw/2.0.2/CSW-discovery.xsd">
          <csw:SearchStatus timestamp="2023-03-03T16:09:50.697645Z" />
          <csw:SearchResults numberOfRecordsMatched="1" numberOfRecordsReturned="1" elementSet="full" nextRecord="0">
            <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
                     xmlns:dct="http://purl.org/dc/terms/"
                     xmlns:dcat="http://www.w3.org/ns/dcat#"
                     xmlns:foaf="http://xmlns.com/foaf/0.1/">
              <dcat:CatalogRecord rdf:about="record-1">
                <foaf:primaryTopic rdf:resource="dataset-1"/>
                <dct:identifier>id-1</dct:identifier>
              </dcat:CatalogRecord>
              <dcat:Dataset rdf:about="dataset-1">
                <dct:identifier>dataset-1</dct:identifier>
                <dct:title>Dataset 1</dct:title>
                <dcat:landingPage rdf:resource="http://data.example.com/datasets/dataset-1"/>
              </dcat:Dataset>
            </rdf:RDF>
          </csw:SearchResults>
        </csw:GetRecordsResponse>
        """
        rmock.get("http://data.example.com/datasets/dataset-1", status_code=200)
        rmock.head(rmock.ANY, headers={"Content-Type": "application/xml"})
        rmock.post(rmock.ANY, text=xml)

        source = HarvestSourceFactory(
            backend="csw-dcat",
            config={"extra_configs": [{"key": "remote_url_prefix", "value": remote_url_prefix}]},
        )

        actions.run(source)
        source.reload()
        job = source.get_last_job()
        assert len(job.items) == 1

        dataset = Dataset.objects[0]
        if remote_url_prefix:
            # Computed from source config `remote_url_prefix` + metadata `dct:identifier`.
            assert dataset.harvest.remote_url == "http://catalog.example.com/id-1"
        else:
            # First `dct:landingPage` found in the resource.
            # If it breaks, it's not necessarily a bug — this acts as a demonstration of current behavior.
            assert dataset.harvest.remote_url == "http://data.example.com/datasets/dataset-1"

    def test_parsing_error(self, rmock):
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <csw:GetRecordsResponse xmlns:csw="http://www.opengis.net/cat/csw/2.0.2"
                                xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
                                xsi:schemaLocation="http://www.opengis.net/cat/csw/2.0.2 http://schemas.opengis.net/csw/2.0.2/CSW-discovery.xsd">
          <csw:SearchStatus timestamp="2023-03-03T16:09:50.697645Z" />
          <csw:SearchResults numberOfRecordsMatched="2" numberOfRecordsReturned="2" elementSet="full" nextRecord="0">
            <rdf:RDF xmlns:dct="http://purl.org/dc/terms/" xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
              <rdf:Description rdf:about="https://example.com/item1/">
                <dct:identifier>https://example.com/item1/</dct:identifier>
                <rdf:type rdf:resource="http://www.w3.org/ns/dcat#Dataset"/>
                <dct:title xml:lang="***">invalid xml:lang</dct:title>
              </rdf:Description>
            </rdf:RDF>
            <rdf:RDF xmlns:dct="http://purl.org/dc/terms/" xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
              <rdf:Description rdf:about="https://example.com/item2/">
                <dct:identifier>https://example.com/item2/</dct:identifier>
                <rdf:type rdf:resource="http://www.w3.org/ns/dcat#Dataset"/>
                <dct:title>valid item</dct:title>
              </rdf:Description>
            </rdf:RDF>
          </csw:SearchResults>
        </csw:GetRecordsResponse>
        """

        rmock.head(rmock.ANY, headers={"Content-Type": "application/xml"})
        rmock.post(rmock.ANY, text=xml)
        source = HarvestSourceFactory(backend="csw-dcat")

        actions.run(source)
        source.reload()
        job = source.get_last_job()

        assert job.status == "done-errors"
        assert len(job.items) == 2

        item = job.items[0]
        assert item.status == "failed"
        error = item.errors[0]
        assert "'***' is not a valid language tag!" in error.message
        assert '<dct:title xml:lang="***">invalid xml:lang</dct:title>' in error.details

        assert job.items[1].status == "done"


@pytest.mark.options(HARVESTER_BACKENDS=["csw*"])
class CswIso19139DcatBackendTest(PytestOnlyDBTestCase):
    @pytest.mark.parametrize(
        "remote_url_prefix",
        argvalues(
            (None, "none"),
            (
                "http://catalogue.geo-ide.developpement-durable.gouv.fr/catalogue/srv/fre/catalog.search#/metadata/",
                "trailing-slash",
            ),
            (
                "http://catalogue.geo-ide.developpement-durable.gouv.fr/catalogue/srv/fre/catalog.search#/metadata",
                "no-trailing-slash",
            ),
        ),
    )
    def test_geo2france(self, rmock, remote_url_prefix: str):
        mock_xslt(rmock)
        url = mock_csw_pagination(
            rmock, "geonetwork/srv/fre/csw", "geonetwork-iso19139-page-{page}.xml"
        )
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="csw-iso-19139", url=url, organization=org)

        actions.run(source)

        source.reload()

        job = source.get_last_job()
        assert len(job.items) == 6

        datasets = {d.harvest.dct_identifier: d for d in Dataset.objects}

        assert len(datasets) == 6

        # First dataset
        # dataset identifier is gmd:RS_Identifier > gmd:codeSpace + gmd:code
        dataset = datasets[
            "http://catalogue.geo-ide.developpement-durable.gouv.fr/fr-120066022-orphan-residentifier-140d31c6-643d-42a9-85df-2737a118e144"
        ]
        assert dataset.title == "Plan local d'urbanisme de la commune de Cartigny"
        assert (
            dataset.description
            == "Le présent standard de données COVADIS concerne les documents de plans locaux d'urbanisme (PLU) et les plans d'occupation des sols (POS qui valent PLU)."
        )
        assert set(dataset.tags) == {
            "amenagement-urbanisme-zonages-planification",
            "cartigny",
            "document-durbanisme",
            "donnees-ouvertes",
            "plu",
            "usage-des-sols",
            "inspire",
        }
        assert dataset.themes == []  # concepts are blank-node encoded
        assert dataset.harvest.issued_at.date() == date(2017, 10, 7)
        assert dataset.harvest.created_at.date() == date(2013, 3, 8)
        assert dataset.spatial.geom == {
            "type": "MultiPolygon",
            "coordinates": [
                [
                    [
                        [3.28133559, 50.48188019],
                        [1.31279111, 50.48188019],
                        [1.31279111, 49.38547516],
                        [3.28133559, 49.38547516],
                        [3.28133559, 50.48188019],
                    ]
                ]
            ],
        }
        assert (
            dataset.contact_points[0].name
            == "DDTM 80 (Direction Départementale des Territoires et de la Mer de la Somme)"
        )
        assert dataset.contact_points[0].email == "ddtm-sap-bsig@somme.gouv.fr"

        # License is not properly mapped in XSLT conversion
        assert dataset.license is None

        # dataset rights inherited from the iso resources converted to dcat distributions (when all resources agree)
        rights = dataset.extras["dcat"]["rights"]
        assert len(rights) == 6
        assert (
            "L124-4-I-1 du code de l'environnement (Directive 2007/2/CE (INSPIRE), Article 13.1.d)"
            in rights
        )

        # SEMIC puts non-URI license/accessRights in rights
        assert dataset.extras["dcat"].get("license") is None
        assert dataset.extras["dcat"].get("accessRights") is None

        # rights interpreted as a known INSPIRE restriction
        assert dataset.access_type == AccessType.RESTRICTED
        assert (
            dataset.access_type_reason_category
            == InspireLimitationCategory.COMMERCIAL_CONFIDENTIALITY
        )

        # Distributions don't get properly mapped to distribution with this XSLT if missing CI_OnLineFunctionCode.
        # A CI_OnLineFunctionCode was added explicitely on one of the Online Resources.
        # (See mapping at: https://semiceu.github.io/GeoDCAT-AP/releases/2.0.0/#resource-locator---on-line-resource)
        assert len(dataset.resources) == 1
        resource = dataset.resources[0]
        assert resource.title == "Téléchargement direct du lot et des documents associés"
        assert (
            resource.url
            == "http://atom.geo-ide.developpement-durable.gouv.fr/atomArchive/GetResource?id=fr-120066022-ldd-cab63273-b3ae-4e8a-ae1c-6192e45faa94&datasetAggregate=true"
        )
        assert resource.type == "main"
        assert resource.format == "mapinfo tab"
        # rights also present at the resource level
        assert resource.extras["dcat"]["rights"] == rights

    def test_geoide(self, rmock):
        # this is the string used in geo-ide for now
        lov1 = LicenseFactory(
            id="lov1",
            url="http://www.data.gouv.fr/Licence-Ouverte-Open-Licence",
        )

        mock_xslt(rmock)
        url = mock_csw(rmock, "geoide-iso19139-single-dataset.xml")
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="csw-iso-19139", url=url, organization=org)

        actions.run(source)
        source.reload()

        job = source.get_last_job()
        assert len(job.items) == 1

        dataset = Dataset.objects.first()

        assert dataset.title == "Plan local d'urbanisme de la commune de Combles"

        assert dataset.license == lov1

        # dataset rights inherited from the iso resources converted to dcat distributions
        rights = dataset.extras["dcat"]["rights"]
        assert len(rights) == 6

        # SEMIC puts non-URI license/accessRights in rights
        assert "Pas de restriction d'accès public selon INSPIRE" in rights
        assert "Licence Ouverte 1.0 http://www.data.gouv.fr/Licence-Ouverte-Open-Licence." in rights

        assert dataset.extras["dcat"].get("license") is None
        assert dataset.extras["dcat"].get("accessRights") is None

        assert dataset.access_type == AccessType.OPEN
        assert dataset.access_type_reason_category is None

        # Additional INSPIRE tag due to the dataset having a GEMET INSPIRE theme
        assert "inspire" in dataset.tags
        assert dataset.themes == []  # concepts are blank-node encoded

        assert len(dataset.resources) == 6
        # rights also present at the resource level
        for resource in dataset.resources:
            assert resource.extras["dcat"]["rights"] == rights

    def test_geoplateforme(self, rmock):
        mock_xslt(rmock)
        url = mock_csw(rmock, "geoplateforme-iso19139-IGNF_RPG.xml")
        org = OrganizationFactory()
        source = HarvestSourceFactory(backend="csw-iso-19139", url=url, organization=org)

        actions.run(source)
        source.reload()

        job = source.get_last_job()
        assert len(job.items) == 1

        dataset = Dataset.objects.first()

        assert dataset.title == "RPG"
        assert len(dataset.resources) == 70  # 24 WFS + 23 WMS + 23 WMTS

    def test_url_prefix(self, rmock):
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <csw:GetRecordsResponse xmlns:csw="http://www.opengis.net/cat/csw/2.0.2"
                                xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
                                xsi:schemaLocation="http://www.opengis.net/cat/csw/2.0.2 http://schemas.opengis.net/csw/2.0.2/CSW-discovery.xsd">
          <csw:SearchStatus timestamp="2023-03-03T16:09:50.697645Z" />
          <csw:SearchResults numberOfRecordsMatched="1" numberOfRecordsReturned="1" elementSet="full" nextRecord="0">
            <gmd:MD_Metadata xmlns:gmd="http://www.isotc211.org/2005/gmd" xmlns:gco="http://www.isotc211.org/2005/gco" xmlns:srv="http://www.isotc211.org/2005/srv" xmlns:gmx="http://www.isotc211.org/2005/gmx" xmlns:gts="http://www.isotc211.org/2005/gts" xmlns:gsr="http://www.isotc211.org/2005/gsr" xmlns:gmi="http://www.isotc211.org/2005/gmi" xmlns:gml="http://www.opengis.net/gml/3.2" xmlns:xlink="http://www.w3.org/1999/xlink">
              <gmd:fileIdentifier>
                <gco:CharacterString>id-1</gco:CharacterString>
              </gmd:fileIdentifier>
              <gmd:hierarchyLevel>
                <gmd:MD_ScopeCode codeListValue="dataset" codeList="http://standards.iso.org/ittf/PubliclyAvailableStandards/ISO_19139_Schemas/resources/codelist/gmxCodelists.xml#MD_ScopeCode">dataset</gmd:MD_ScopeCode>
              </gmd:hierarchyLevel>
              <gmd:identificationInfo>
                <gmd:MD_DataIdentification>
                  <gmd:citation>
                    <gmd:CI_Citation>
                      <gmd:title>
                         <gco:CharacterString>Dataset 1</gco:CharacterString>
                       </gmd:title>
                       <gmd:identifier>
                        <gmd:MD_Identifier>
                          <gmd:code>
                            <gco:CharacterString>dataset-1</gco:CharacterString>
                          </gmd:code>
                        </gmd:MD_Identifier>
                      </gmd:identifier>
                    </gmd:CI_Citation>
                  </gmd:citation>
                </gmd:MD_DataIdentification>
              </gmd:identificationInfo>
            </gmd:MD_Metadata>
          </csw:SearchResults>
        </csw:GetRecordsResponse>
        """
        mock_xslt(rmock)
        rmock.head(rmock.ANY, headers={"Content-Type": "application/xml"})
        rmock.post(rmock.ANY, text=xml)

        source = HarvestSourceFactory(
            backend="csw-iso-19139",
            config={
                "extra_configs": [
                    {"key": "remote_url_prefix", "value": "http://catalog.example.com"}
                ]
            },
        )

        actions.run(source)
        source.reload()
        job = source.get_last_job()
        assert len(job.items) == 1

        dataset = Dataset.objects[0]
        assert dataset.harvest.remote_url == "http://catalog.example.com/id-1"

    def test_parent_id_csw_iso19139(self, rmock):
        """A child ISO-19139 dataset records its parent `dataset.id` in `extras["dcat"]["parent"]`."""
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <csw:GetRecordsResponse xmlns:csw="http://www.opengis.net/cat/csw/2.0.2"
                                xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
                                xsi:schemaLocation="http://www.opengis.net/cat/csw/2.0.2 http://schemas.opengis.net/csw/2.0.2/CSW-discovery.xsd">
          <csw:SearchStatus timestamp="2023-03-03T16:09:50.697645Z" />
          <csw:SearchResults numberOfRecordsMatched="1" numberOfRecordsReturned="1" elementSet="full" nextRecord="0">
            <gmd:MD_Metadata xmlns:gmd="http://www.isotc211.org/2005/gmd" xmlns:gco="http://www.isotc211.org/2005/gco" xmlns:srv="http://www.isotc211.org/2005/srv" xmlns:gmx="http://www.isotc211.org/2005/gmx" xmlns:gts="http://www.isotc211.org/2005/gts" xmlns:gsr="http://www.isotc211.org/2005/gsr" xmlns:gmi="http://www.isotc211.org/2005/gmi" xmlns:gml="http://www.opengis.net/gml/3.2" xmlns:xlink="http://www.w3.org/1999/xlink">
              <gmd:fileIdentifier>
                <gco:CharacterString>child-record-id</gco:CharacterString>
              </gmd:fileIdentifier>
              <gmd:parentIdentifier>
                <gco:CharacterString>
                  parent-record-id
                </gco:CharacterString>
              </gmd:parentIdentifier>
              <gmd:hierarchyLevel>
                <gmd:MD_ScopeCode codeListValue="dataset" codeList="http://standards.iso.org/ittf/PubliclyAvailableStandards/ISO_19139_Schemas/resources/codelist/gmxCodelists.xml#MD_ScopeCode">dataset</gmd:MD_ScopeCode>
              </gmd:hierarchyLevel>
              <gmd:identificationInfo>
                <gmd:MD_DataIdentification>
                  <gmd:citation>
                    <gmd:CI_Citation>
                      <gmd:title>
                         <gco:CharacterString>Child</gco:CharacterString>
                       </gmd:title>
                       <gmd:identifier>
                        <gmd:MD_Identifier>
                          <gmd:code>
                            <gco:CharacterString>child-id</gco:CharacterString>
                          </gmd:code>
                        </gmd:MD_Identifier>
                      </gmd:identifier>
                    </gmd:CI_Citation>
                  </gmd:citation>
                </gmd:MD_DataIdentification>
              </gmd:identificationInfo>
            </gmd:MD_Metadata>
            <gmd:MD_Metadata xmlns:gmd="http://www.isotc211.org/2005/gmd" xmlns:gco="http://www.isotc211.org/2005/gco" xmlns:srv="http://www.isotc211.org/2005/srv" xmlns:gmx="http://www.isotc211.org/2005/gmx" xmlns:gts="http://www.isotc211.org/2005/gts" xmlns:gsr="http://www.isotc211.org/2005/gsr" xmlns:gmi="http://www.isotc211.org/2005/gmi" xmlns:gml="http://www.opengis.net/gml/3.2" xmlns:xlink="http://www.w3.org/1999/xlink">
              <gmd:fileIdentifier>
                <gco:CharacterString>parent-record-id</gco:CharacterString>
              </gmd:fileIdentifier>
              <gmd:hierarchyLevel>
                <gmd:MD_ScopeCode codeListValue="dataset" codeList="http://standards.iso.org/ittf/PubliclyAvailableStandards/ISO_19139_Schemas/resources/codelist/gmxCodelists.xml#MD_ScopeCode">dataset</gmd:MD_ScopeCode>
              </gmd:hierarchyLevel>
              <gmd:identificationInfo>
                <gmd:MD_DataIdentification>
                  <gmd:citation>
                    <gmd:CI_Citation>
                      <gmd:title>
                         <gco:CharacterString>Parent</gco:CharacterString>
                       </gmd:title>
                       <gmd:identifier>
                        <gmd:MD_Identifier>
                          <gmd:code>
                            <gco:CharacterString>parent-id</gco:CharacterString>
                          </gmd:code>
                        </gmd:MD_Identifier>
                      </gmd:identifier>
                    </gmd:CI_Citation>
                  </gmd:citation>
                </gmd:MD_DataIdentification>
              </gmd:identificationInfo>
            </gmd:MD_Metadata>
          </csw:SearchResults>
        </csw:GetRecordsResponse>
        """
        mock_xslt(rmock)
        rmock.head(rmock.ANY, headers={"Content-Type": "application/xml"})
        rmock.post(rmock.ANY, text=xml)

        source = HarvestSourceFactory(
            backend="csw-iso-19139",
            config={
                "extra_configs": [
                    {"key": "remote_url_prefix", "value": "http://catalog.example.com"}
                ]
            },
        )

        actions.run(source)
        source.reload()
        job = source.get_last_job()
        assert len(job.items) == 2

        parent = _get_dataset(harvest__remote_id="parent-id")
        child = _get_dataset(harvest__remote_id="child-id")
        assert get_dcat_extra(parent, DCAT_EXTRAS_PARENT_KEY) is None
        assert get_dcat_extra(child, DCAT_EXTRAS_PARENT_KEY) == str(parent.id)


@pytest.mark.options(HARVESTER_BACKENDS=["csw-dcat"])
class CswDcatBackendI18nTest(PytestOnlyAPITestCase):
    def test_backends_endpoint_translates_labels(self):
        """Features and extra configs are built when the backend class is defined, outside of any
        request: their labels must be lazily translated, otherwise they keep the language that was
        active at import time for the whole process lifetime.

        This test relies on `CswDcatBackend` being imported at module level, i.e. before any
        request: an eagerly translated label would be stuck to the untranslated message."""
        response = self.get(url_for("api.harvest_backends", lang="fr"))
        assert200(response)

        (backend,) = response.json
        assert [(c["label"], c["description"]) for c in backend["extra_configs"]] == [
            (
                "Préfixe d'URL distante",
                "Un préfixe utilisé pour construire l'URL distante des éléments récoltés.",
            )
        ]
        assert [f["description"] for f in backend["features"]] == [
            "Requêter GeoDCAT-AP auprès du serveur CSW (doit être supporté par le serveur)."
        ]
