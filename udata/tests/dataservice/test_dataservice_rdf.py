from xml.etree.ElementTree import XML

import pytest
from flask import url_for
from rdflib import BNode, Graph, Literal, URIRef
from rdflib.namespace import RDF
from rdflib.resource import Resource as RdfResource

from udata.core.access_type.constants import AccessType, InspireLimitationCategory
from udata.core.constants import HVD
from udata.core.dataservices.factories import DataserviceFactory, HarvestMetadataFactory
from udata.core.dataservices.rdf import dataservice_from_rdf, dataservice_to_rdf
from udata.core.dataset.factories import DatasetFactory, LicenseFactory
from udata.core.dataset.models import HarvestDatasetMetadata
from udata.core.themes import theme_label
from udata.rdf import (
    DCAT,
    DCATAP,
    DCT,
    FOAF,
    HVD_LEGISLATION,
    SKOS,
    TAG_TO_EU_HVD_CATEGORIES,
    themes_from_rdf,
)
from udata.tests.api import PytestOnlyAPITestCase
from udata.tests.helpers import assert200, assert_redirects


class DataserviceToRdfTest(PytestOnlyAPITestCase):
    def test_minimal(self):
        dataservice = DataserviceFactory.build()  # Does not have an URL
        d = dataservice_to_rdf(dataservice)
        g = d.graph

        assert isinstance(d, RdfResource)

        assert g.value(d.identifier, RDF.type) == DCAT.DataService

        assert isinstance(d.identifier, BNode)
        assert d.value(DCT.identifier) == Literal(dataservice.id)
        assert d.value(DCT.title) == Literal(dataservice.title)

        # no harvest extras, fallback to internal values for dates
        assert d.value(DCT.created) == Literal(dataservice.created_at)
        assert d.value(DCT.issued) == Literal(dataservice.created_at)
        assert d.value(DCT.modified) == Literal(dataservice.metadata_modified_at)

    def test_reharvest_preserves_manual_themes_when_rdf_has_none(self):
        original = DataserviceFactory(
            themes=[
                {
                    "uri": "http://example.org/theme/manual",
                    "label": "Manual",
                    "scheme": {"uri": "http://example.org/scheme", "label": "Custom"},
                }
            ]
        )

        node = URIRef("https://test.org/dataservice")
        g = Graph()
        g.add((node, RDF.type, DCAT.DataService))
        g.add((node, DCT.title, Literal("Service title")))
        g.add((node, DCT.description, Literal("Service description")))
        g.add((node, DCAT.keyword, Literal("tag-1")))

        dataservice = dataservice_from_rdf(g, original, node, [])
        dataservice.validate()

        assert dataservice.id == original.id
        assert [t.uri for t in dataservice.themes] == ["http://example.org/theme/manual"]
        assert dataservice.tags == ["tag-1"]

    def test_harvested_dates(self):
        dataservice = DataserviceFactory(harvest=HarvestMetadataFactory())
        d = dataservice_to_rdf(dataservice)
        assert d.value(DCT.created) == Literal(dataservice.harvest.created_at)
        assert d.value(DCT.issued) == Literal(dataservice.harvest.issued_at)
        assert d.value(DCT.modified) == Literal(dataservice.metadata_modified_at)

    def test_harvest_without_remote_id_falls_back_to_internal_id(self):
        dataservice = DataserviceFactory(harvest=HarvestMetadataFactory(remote_id=None))
        d = dataservice_to_rdf(dataservice)
        assert d.value(DCT.identifier) == Literal(dataservice.id)

    def test_served_datasets(self):
        dataset = DatasetFactory()
        harvested_dataset = DatasetFactory(
            harvest=HarvestDatasetMetadata(uri="https://remote.example.org/datasets/1")
        )
        dataservice = DataserviceFactory(datasets=[dataset, harvested_dataset])

        d = dataservice_to_rdf(dataservice)

        assert {served.identifier for served in d.objects(DCAT.servesDataset)} == {
            URIRef(dataset.url_for(_useId=True)),
            URIRef("https://remote.example.org/datasets/1"),
        }

    def test_license(self):
        dataservice = DataserviceFactory(
            license=LicenseFactory(
                title="the license title",
                url="https://example.com/license",
                skos_exact_match="http://publications.europa.eu/resource/authority/licence/CC_BY_4_0",
            )
        )
        d = dataservice_to_rdf(dataservice)
        g = d.graph

        license = URIRef("https://example.com/license")
        assert d.value(DCT.license).identifier == license
        # the license node is typed and mapped to the EU NAL through skos:exactMatch
        assert (license, RDF.type, DCT.LicenseDocument) in g
        assert (
            license,
            SKOS.exactMatch,
            URIRef("http://publications.europa.eu/resource/authority/licence/CC_BY_4_0"),
        ) in g

    def test_no_license(self):
        dataservice = DataserviceFactory()
        d = dataservice_to_rdf(dataservice)
        assert d.value(DCT.license) is None

    def test_license_without_url_emitted_as_rights(self):
        """A license without a url is exposed as dct:rights, like for resources"""
        dataservice = DataserviceFactory(
            license=LicenseFactory(title="custom terms", url=None),
        )
        d = dataservice_to_rdf(dataservice)

        assert d.value(DCT.license) is None
        assert d.value(DCT.rights) == Literal("custom terms")

    def test_access_rights(self):
        """Access rights are exposed on the dataservice node"""
        dataservice = DataserviceFactory(access_type=AccessType.OPEN)
        d = dataservice_to_rdf(dataservice)

        assert d.value(DCT.accessRights).identifier == URIRef(AccessType.OPEN.url)

    def test_access_rights_restricted(self):
        """A restricted dataservice exposes its access rights and INSPIRE limitation"""
        dataservice = DataserviceFactory(
            access_type=AccessType.RESTRICTED,
            access_type_reason_category=InspireLimitationCategory.PUBLIC_AUTHORITIES,
        )
        d = dataservice_to_rdf(dataservice)

        assert d.value(DCT.accessRights).identifier == URIRef(AccessType.RESTRICTED.url)
        rights = list(d.objects(DCT.rights))
        assert len(rights) == 1
        assert rights[0].identifier == URIRef(InspireLimitationCategory.PUBLIC_AUTHORITIES.url)

    def test_documentation_urls(self):
        dataservice = DataserviceFactory.build(
            technical_documentation_url="https://api.example.com/docs",
            business_documentation_url="https://example.com/about",
        )

        d = dataservice_to_rdf(dataservice)

        assert {page.identifier for page in d.objects(FOAF.page)} == {
            URIRef("https://api.example.com/docs"),
            URIRef("https://example.com/about"),
        }

    def test_documented_urls_deduped(self):
        dataservice = DataserviceFactory.build(
            technical_documentation_url="https://api.example.com/docs",
            business_documentation_url="https://api.example.com/docs",
        )

        d = dataservice_to_rdf(dataservice)

        assert [page.identifier for page in d.objects(FOAF.page)] == [
            URIRef("https://api.example.com/docs")
        ]

    def test_machine_documentation_is_endpoint_description(self):
        dataservice = DataserviceFactory.build(
            machine_documentation_url="https://api.example.com/openapi.json"
        )

        d = dataservice_to_rdf(dataservice)

        assert d.value(DCAT.endpointDescription).identifier == URIRef(
            "https://api.example.com/openapi.json"
        )
        assert list(d.objects(FOAF.page)) == []

    def test_hvd_dataservice(self):
        """Test that a dataservice tagged hvd has appropriate DCAT-AP HVD properties"""
        dataservice = DataserviceFactory(tags=["hvd", "mobilite", "test"])
        dataservice.add_badge(HVD)
        d = dataservice_to_rdf(dataservice)

        assert d.value(DCATAP.applicableLegislation).identifier == URIRef(HVD_LEGISLATION)
        assert d.value(DCATAP.hvdCategory).identifier == URIRef(
            TAG_TO_EU_HVD_CATEGORIES["mobilite"]
        )
        for distrib in d.objects(DCAT.distribution):
            assert distrib.value(DCATAP.applicableLegislation).identifier == URIRef(HVD_LEGISLATION)

    def test_hvd_dataservice_with_hvd_datasets(self):
        """Test that a dataservice tagged hvd has its datasets' HVD categories"""
        dataset = DatasetFactory(tags=["meteorologiques"])
        dataset_hvd_1 = DatasetFactory(tags=["hvd", "statistiques", "not-a-hvd-category"])
        dataset_hvd_2 = DatasetFactory(
            tags=["hvd", "statistiques", "mobilite", "geospatiales", "not-a-hvd-category"]
        )
        dataset_hvd_1.add_badge(HVD)
        dataset_hvd_2.add_badge(HVD)
        dataservice = DataserviceFactory(
            datasets=[dataset, dataset_hvd_1, dataset_hvd_2], tags=["hvd", "mobilite", "test"]
        )
        dataservice.add_badge(HVD)
        d = dataservice_to_rdf(dataservice)

        assert d.value(DCATAP.applicableLegislation).identifier == URIRef(HVD_LEGISLATION)
        hvd_categories = [cat.identifier for cat in d.objects(DCATAP.hvdCategory)]
        assert len(hvd_categories) == 3
        assert URIRef(TAG_TO_EU_HVD_CATEGORIES["mobilite"]) in hvd_categories
        assert URIRef(TAG_TO_EU_HVD_CATEGORIES["geospatiales"]) in hvd_categories
        assert URIRef(TAG_TO_EU_HVD_CATEGORIES["statistiques"]) in hvd_categories
        assert URIRef(TAG_TO_EU_HVD_CATEGORIES["meteorologiques"]) not in hvd_categories
        for distrib in d.objects(DCAT.distribution):
            assert distrib.value(DCATAP.applicableLegislation).identifier == URIRef(HVD_LEGISLATION)

    def test_export_themes_roundtrip(self):
        dataservice = DataserviceFactory(themes=[{"uri": "http://inspire.ec.europa.eu/theme/lu"}])

        d = dataservice_to_rdf(dataservice)
        themes = themes_from_rdf(d)

        assert [t["uri"] for t in themes] == ["http://inspire.ec.europa.eu/theme/lu"]
        assert themes[0]["label"] == theme_label("http://inspire.ec.europa.eu/theme/lu")
        assert themes[0]["scheme"]["uri"] == "http://inspire.ec.europa.eu/theme"


class DataserviceRdfViewsTest(PytestOnlyAPITestCase):
    def test_rdf_default_to_jsonld(self, client):
        dataservice = DataserviceFactory()
        expected = url_for("api.dataservice_rdf_format", dataservice=dataservice.id, _format="json")
        response = client.get(url_for("api.dataservice_rdf", dataservice=dataservice))
        assert_redirects(response, expected)

    def test_rdf_perform_content_negociation(self, client):
        dataservice = DataserviceFactory()
        expected = url_for("api.dataservice_rdf_format", dataservice=dataservice.id, _format="xml")
        url = url_for("api.dataservice_rdf", dataservice=dataservice)
        headers = {"accept": "application/xml"}
        response = client.get(url, headers=headers)
        assert_redirects(response, expected)

    def test_rdf_perform_content_negociation_response(self, client):
        """Check we have valid XML as output"""
        dataservice = DataserviceFactory()
        url = url_for("api.dataservice_rdf", dataservice=dataservice)
        headers = {"accept": "application/xml"}
        response = client.get(url, headers=headers, follow_redirects=True)
        element = XML(response.data)
        assert element.tag == "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}RDF"

    def test_dataservice_rdf_json_ld(self, client):
        dataservice = DataserviceFactory()
        for fmt in "json", "jsonld":
            url = url_for("api.dataservice_rdf_format", dataservice=dataservice, _format=fmt)
            response = client.get(url, headers={"Accept": "application/ld+json"})
            assert200(response)
            assert response.content_type == "application/ld+json"
            assert response.json["@context"]["@vocab"] == "http://www.w3.org/ns/dcat#"

    @pytest.mark.parametrize(
        "fmt,mime",
        [
            ("n3", "text/n3"),
            ("nt", "application/n-triples"),
            ("ttl", "application/x-turtle"),
            ("xml", "application/rdf+xml"),
            ("rdf", "application/rdf+xml"),
            ("owl", "application/rdf+xml"),
            ("trig", "application/trig"),
        ],
    )
    def test_dataservice_rdf_formats(self, client, fmt, mime):
        dataservice = DataserviceFactory()
        url = url_for("api.dataservice_rdf_format", dataservice=dataservice, _format=fmt)
        response = client.get(url, headers={"Accept": mime})
        assert200(response)
        assert response.content_type == mime
