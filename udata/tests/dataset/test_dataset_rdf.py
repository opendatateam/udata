from datetime import UTC, date, datetime, timedelta
from xml.etree.ElementTree import XML

import pytest
from flask import url_for
from rdflib import BNode, Graph, Literal, URIRef
from rdflib.namespace import FOAF, OWL, RDF, RDFS, XSD, Namespace
from rdflib.resource import Resource as RdfResource

from udata.core.access_type.constants import AccessType, InspireLimitationCategory
from udata.core.constants import HVD
from udata.core.contact_point.factories import ContactPointFactory
from udata.core.dataservices.factories import DataserviceFactory
from udata.core.dataset.constants import OGC_SERVICE_FORMATS, UpdateFrequency
from udata.core.dataset.factories import DatasetFactory, LicenseFactory, ResourceFactory
from udata.core.dataset.models import (
    Checksum,
    Dataset,
    HarvestDatasetMetadata,
    HarvestResourceMetadata,
    License,
    Resource,
    SpatialCoverage,
)
from udata.core.dataset.rdf import (
    EUFREQ_TERM_TO_UDATA,
    FREQ_TERM_TO_UDATA,
    access_right_to_rdf,
    access_rights_from_rdf,
    add_legal_info_to_rdf,
    dataset_from_rdf,
    dataset_to_rdf,
    format_from_rdf,
    frequency_from_rdf,
    frequency_to_rdf,
    get_dcat_extra,
    get_unanimous_dcat_extra,
    inspire_category_from_rights,
    license_to_rdf,
    licenses_from_rdf,
    provenances_from_rdf,
    resource_from_rdf,
    resource_to_rdf,
    rights_from_rdf,
    rights_to_rdf,
    set_dcat_extra,
    spatial_from_rdf,
    spatial_resolution_from_rdf,
    temporal_from_rdf,
    unset_dcat_extra,
)
from udata.core.organization.factories import OrganizationFactory
from udata.core.themes import theme_label
from udata.i18n import gettext as _
from udata.mongo.datetime_fields import DateRange
from udata.rdf import (
    ADMS,
    DCAT,
    DCATAP,
    DCT,
    DQV,
    EUFREQ,
    FREQ,
    GEODCAT,
    GEOSPARQL,
    HVD_LEGISLATION,
    LOCN,
    QUDT,
    SCHEMA,
    SDMXA,
    SKOS,
    SPDX,
    TAG_TO_EU_HVD_CATEGORIES,
    VCARD,
    default_lang_value,
    record_id_from_rdf,
    remote_url_from_rdf,
    slugify_tag,
    themes_from_rdf,
)
from udata.tests.api import PytestOnlyAPITestCase, PytestOnlyDBTestCase
from udata.tests.helpers import argvalues, assert200, assert_redirects
from udata.utils import faker

XML_RDF_TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<rdf:RDF xmlns:dcat="http://www.w3.org/ns/dcat#"
         xmlns:dct="http://purl.org/dc/terms/"
         xmlns:geodcatap="http://data.europa.eu/930/"
         xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
         xmlns:rdfs="http://www.w3.org/2000/01/rdf-schema#">

   <rdf:Description rdf:about="http://example.org/dataset">
      <dct:title>Example dataset</dct:title>
      {xml_fragment}
   </rdf:Description>
</rdf:RDF>
"""


def _to_geojson(coords):
    return f"""{{"type": "Polygon", "coordinates": [{coords!s}]}}"""


def _to_wkt(coords):
    return f"""Polygon(({", ".join([f"{x} {y}" for x, y in coords])}))"""


class DatasetToRdfTest(PytestOnlyAPITestCase):
    def test_minimal(self):
        dataset = DatasetFactory.build()  # Does not have an URL
        d = dataset_to_rdf(dataset)
        g = d.graph

        assert isinstance(d, RdfResource)
        assert len(list(g.subjects(RDF.type, DCAT.Dataset))) == 1

        assert g.value(d.identifier, RDF.type) == DCAT.Dataset

        assert isinstance(d.identifier, BNode)
        assert d.value(DCT.identifier) == Literal(dataset.id)
        assert d.value(DCT.title) == Literal(dataset.title)
        assert d.value(DCT.issued) == Literal(dataset.created_at)
        assert d.value(DCT.created) == Literal(dataset.created_at)
        assert d.value(DCT.modified) == Literal(dataset.last_modified)
        assert d.value(DCAT.landingPage) is None

    def test_export_themes_roundtrip(self, app):
        dataset = DatasetFactory(
            themes=[
                {
                    "uri": "http://inspire.ec.europa.eu/theme/lu",
                    "scheme": {"uri": "http://inspire.ec.europa.eu/theme"},
                },
                {
                    "uri": "http://www.eionet.europa.eu/gemet/concept/834",
                    "label": "Environmental management",
                    "scheme": {"uri": "http://example.org/scheme", "label": "Custom themes"},
                },
            ]
        )

        d = dataset_to_rdf(dataset)
        themes = themes_from_rdf(d)

        assert [t["uri"] for t in themes] == [
            "http://inspire.ec.europa.eu/theme/lu",
            "http://www.eionet.europa.eu/gemet/concept/834",
        ]
        assert themes[0]["label"] == theme_label("http://inspire.ec.europa.eu/theme/lu")
        assert themes[0]["scheme"]["uri"] == "http://inspire.ec.europa.eu/theme"
        # Unknown concepts are exported as bare `dcat:theme` references, so
        # round-tripping loses their label and scheme.
        assert themes[1]["uri"] == "http://www.eionet.europa.eu/gemet/concept/834"
        assert themes[1]["label"] is None
        assert themes[1]["scheme"] is None

    def test_all_dataset_fields(self, app):
        resources = ResourceFactory.build_batch(3)
        org = OrganizationFactory(name="organization")
        contact = ContactPointFactory(
            name="Organization contact",
            email="hello@its.me",
            contact_form="https://data.support.com",
            role="contact",
            organization=org,
        )
        remote_url = "https://somewhere.org/dataset"
        dataset = DatasetFactory(
            tags=faker.tags(nb=3),
            resources=resources,
            frequency=UpdateFrequency.DAILY,
            acronym="acro",
            organization=org,
            contact_points=[contact],
            harvest=HarvestDatasetMetadata(
                remote_url=remote_url,
                dct_identifier="foobar-identifier",
                created_at=faker.date_time_between(start_date="-30y", end_date="-1y"),
                modified_at=faker.date_time_between(start_date="-30y", end_date="-1y"),
                issued_at=faker.date_time_between(start_date="-30y", end_date="-1y"),
            ),
        )
        app.config["SITE_TITLE"] = "Test site title"
        d = dataset_to_rdf(dataset)
        g = d.graph

        assert isinstance(d, RdfResource)
        assert len(list(g.subjects(RDF.type, DCAT.Dataset))) == 1

        assert g.value(d.identifier, RDF.type) == DCAT.Dataset

        assert isinstance(d.identifier, URIRef)
        uri = url_for("api.dataset", dataset=dataset.id, _external=True)
        assert str(d.identifier) == uri
        assert d.value(DCT.identifier) == Literal("foobar-identifier")
        alternate_identifier = d.value(ADMS.identifier)
        assert alternate_identifier.value(RDF.type).identifier == ADMS.Identifier
        assert f"datasets/{dataset.id}" in alternate_identifier.value(SKOS.notation)
        assert alternate_identifier.value(DCT.creator) == Literal("Test site title")
        assert d.value(DCT.title) == Literal(dataset.title)
        assert d.value(SKOS.altLabel) == Literal(dataset.acronym)
        assert d.value(DCT.description) == Literal(dataset.description)
        assert d.value(DCT.issued) == Literal(dataset.harvest.issued_at)
        assert d.value(DCT.created) == Literal(dataset.harvest.created_at)
        assert d.value(DCT.modified) == Literal(dataset.harvest.modified_at)
        assert d.value(DCT.accrualPeriodicity).identifier == FREQ.daily
        assert d.value(DCAT.landingPage).identifier == URIRef(remote_url)
        expected_tags = {Literal(t) for t in dataset.tags}
        assert set(d.objects(DCAT.keyword)) == expected_tags
        assert len(list(d.objects(DCAT.distribution))) == len(resources)
        org = d.value(DCT.publisher)
        assert org.value(RDF.type).identifier == FOAF.Organization
        assert org.value(FOAF.name) == Literal("organization")
        contact_rdf = d.value(DCAT.contactPoint)
        assert contact_rdf.value(RDF.type).identifier == VCARD.Kind
        assert contact_rdf.value(VCARD.fn) == Literal("Organization contact")
        assert contact_rdf.value(VCARD.hasEmail).identifier == URIRef("mailto:hello@its.me")
        assert contact_rdf.value(VCARD.hasURL).identifier == URIRef("https://data.support.com")

    def test_dataset_with_publisher_contact_point(self, app):
        org = OrganizationFactory(name="organization")
        contact = ContactPointFactory(
            name="Publisher Contact",
            role="publisher",
            organization=org,
        )
        remote_url = "https://somewhere.org/dataset"
        dataset = DatasetFactory(
            organization=org,
            contact_points=[contact],
            harvest=HarvestDatasetMetadata(
                remote_url=remote_url, dct_identifier="foobar-identifier"
            ),
        )
        app.config["SITE_TITLE"] = "Test site title"
        d = dataset_to_rdf(dataset)

        contact_rdf = d.value(DCT.publisher)
        assert contact_rdf.value(RDF.type).identifier == FOAF.Agent
        assert contact_rdf.value(FOAF.name) == Literal("Publisher Contact")

        org_rdf = d.value(GEODCAT.distributor)
        assert org_rdf.value(RDF.type).identifier == FOAF.Organization
        assert org_rdf.value(FOAF.name) == Literal("organization")

    def test_map_null_frequency(self):
        assert frequency_to_rdf(None) is None

    @pytest.mark.parametrize("term,freq", FREQ_TERM_TO_UDATA.items())
    def test_map_dublin_core_frequencies(self, term, freq):
        assert frequency_to_rdf(freq) == term

    @pytest.mark.parametrize(
        "term,freq",
        [(k, v) for k, v in EUFREQ_TERM_TO_UDATA.items() if v not in FREQ_TERM_TO_UDATA.values()],
    )
    def test_map_european_frequencies(self, term, freq):
        assert frequency_to_rdf(freq) == term

    def test_minimal_resource_fields(self):
        resource = ResourceFactory()

        r = resource_to_rdf(resource)
        graph = r.graph
        distribs = graph.subjects(RDF.type, DCAT.Distribution)

        assert isinstance(r, RdfResource)
        assert len(list(distribs)) == 1

        assert graph.value(r.identifier, RDF.type) == DCAT.Distribution
        assert r.value(DCT.title) == Literal(resource.title)
        assert r.value(DCAT.downloadURL).identifier == URIRef(resource.url)
        assert r.value(DCT.issued) == Literal(resource.created_at)
        assert r.value(DCT.modified) == Literal(resource.last_modified)

    def test_all_resource_fields(self):
        license = LicenseFactory()
        resource = ResourceFactory(
            format="csv",
            harvest=HarvestResourceMetadata(
                modified_at=faker.date_time_between(start_date="-30y", end_date="-1y"),
                issued_at=faker.date_time_between(start_date="-30y", end_date="-1y"),
            ),
        )
        dataset = DatasetFactory(resources=[resource], license=license)
        permalink = url_for("api.resource_redirect", id=resource.id, _external=True)

        r = resource_to_rdf(resource, dataset)

        assert r.value(DCT.title) == Literal(resource.title)
        assert r.value(DCT.description) == Literal(resource.description)
        assert r.value(DCT.issued) == Literal(resource.harvest.issued_at)
        assert r.value(DCT.modified) == Literal(resource.harvest.modified_at)
        assert r.value(DCT.license).identifier == URIRef(license.url)
        assert r.value(DCAT.downloadURL).identifier == URIRef(resource.url)
        assert r.value(DCAT.accessURL).identifier == URIRef(permalink)
        assert r.value(DCAT.byteSize) == Literal(resource.filesize)
        assert r.value(DCAT.mediaType) == Literal(resource.mime)
        assert r.value(DCT.format) == Literal(resource.format)

        checksum = r.value(SPDX.checksum)
        assert r.graph.value(checksum.identifier, RDF.type) == SPDX.Checksum
        assert r.graph.value(checksum.identifier, SPDX.algorithm) == SPDX.checksumAlgorithm_sha1
        assert checksum.value(SPDX.checksumValue) == Literal(resource.checksum.value)

    def test_ogc_resource_access_service(self):
        license = LicenseFactory()
        # A resource with an explicit OGC service format
        resource_1 = ResourceFactory(
            format="ogc:wms",
            url="https://services.data.shom.fr/INSPIRE/wms/",
        )
        # A resource with an URL with a REQUEST=GetCapabilities param
        resource_2 = ResourceFactory(
            url="https://services.data.shom.fr/INSPIRE/wms/r?service=WMS&request=GetCapabilities&version=1.3.0",
        )
        contact = ContactPointFactory(role="contact")
        dataset = DatasetFactory(
            resources=[resource_1, resource_2], license=license, contact_points=[contact]
        )

        r = resource_to_rdf(resource_1, dataset)
        service = r.value(DCAT.accessService)
        assert service is not None
        assert service.value(DCT.title) == Literal(resource_1.title)
        # An OGC resource detected by its format only exposes the base endpoint:
        # there is no capabilities URL, hence no service documentation page
        # (foaf:page) nor endpoint description is emitted.
        assert service.value(FOAF.page) is None
        assert service.value(DCAT.endpointDescription) is None
        assert service.value(DCAT.endpointURL).identifier == URIRef(
            "https://services.data.shom.fr/INSPIRE/wms/"
        )
        assert service.value(DCT.conformsTo).identifier == URIRef(
            "http://www.opengeospatial.org/standards/wms"
        )

        r = resource_to_rdf(resource_2, dataset)
        service = r.value(DCAT.accessService)
        assert service is not None
        assert service.value(RDF.type).identifier == DCAT.DataService
        assert service.value(DCT.title) == Literal(resource_2.title)
        assert service.value(FOAF.page).identifier == URIRef(
            "https://services.data.shom.fr/INSPIRE/wms/r?service=WMS&request=GetCapabilities&version=1.3.0"
        )
        assert service.value(DCAT.endpointDescription).identifier == URIRef(
            "https://services.data.shom.fr/INSPIRE/wms/r?service=WMS&request=GetCapabilities&version=1.3.0"
        )
        assert service.value(DCAT.endpointURL).identifier == URIRef(
            "https://services.data.shom.fr/INSPIRE/wms/r"
        )
        assert service.value(DCT.conformsTo).identifier == URIRef(
            "http://www.opengeospatial.org/standards/wms"
        )
        assert service.value(DCT.license).identifier == URIRef(license.url)

        contact_rdf = service.value(DCAT.contactPoint)
        assert contact_rdf.value(RDF.type).identifier == VCARD.Kind

    def test_ogc_lookalike_format_is_not_an_access_service(self):
        resource = ResourceFactory(format="wmsc", url="https://example.org/wmsc/")
        dataset = DatasetFactory(resources=[resource])

        r = resource_to_rdf(resource, dataset)

        assert r.value(DCAT.accessService) is None

    def test_temporal_coverage(self):
        start = faker.past_date(start_date="-30d")
        end = faker.future_date(end_date="+30d")
        temporal_coverage = DateRange(start=start, end=end)
        dataset = DatasetFactory(temporal_coverage=temporal_coverage)

        d = dataset_to_rdf(dataset)

        pot = d.value(DCT.temporal)

        assert pot.value(RDF.type).identifier == DCT.PeriodOfTime
        assert pot.value(DCAT.startDate).toPython() == start
        assert pot.value(DCAT.endDate).toPython() == end

    def test_temporal_coverage_only_start(self):
        start = faker.past_date(start_date="-30d")
        temporal_coverage = DateRange(start=start)
        dataset = DatasetFactory(temporal_coverage=temporal_coverage)

        d = dataset_to_rdf(dataset)

        pot = d.value(DCT.temporal)

        assert pot.value(RDF.type).identifier == DCT.PeriodOfTime
        assert pot.value(DCAT.startDate).toPython() == start
        assert pot.value(DCAT.endDate) is None

    def test_temporal_coverage_only_end(self):
        end = faker.future_date(end_date="+30d")
        temporal_coverage = DateRange(end=end)
        dataset = DatasetFactory(temporal_coverage=temporal_coverage)

        d = dataset_to_rdf(dataset)

        pot = d.value(DCT.temporal)

        assert pot.value(RDF.type).identifier == DCT.PeriodOfTime
        assert pot.value(DCAT.startDate) is None
        assert pot.value(DCAT.endDate).toPython() == end

    def test_from_external_repository(self):
        dataset = DatasetFactory(
            harvest=HarvestDatasetMetadata(
                dct_identifier="an-identifier", uri="https://somewhere.org/dataset"
            )
        )

        d = dataset_to_rdf(dataset)

        assert isinstance(d.identifier, URIRef)
        assert str(d.identifier) == "https://somewhere.org/dataset"
        assert d.value(DCT.identifier) == Literal("an-identifier")

    def test_hvd_dataset(self):
        """Test that a dataset tagged hvd has appropriate DCAT-AP HVD properties"""
        dataset = DatasetFactory(
            resources=ResourceFactory.build_batch(3), tags=["hvd", "mobilite", "test"]
        )
        dataset.add_badge(HVD)
        d = dataset_to_rdf(dataset)

        assert d.value(DCATAP.applicableLegislation).identifier == URIRef(HVD_LEGISLATION)
        assert d.value(DCATAP.hvdCategory).identifier == URIRef(
            TAG_TO_EU_HVD_CATEGORIES["mobilite"]
        )
        for distrib in d.objects(DCAT.distribution):
            assert distrib.value(DCATAP.applicableLegislation).identifier == URIRef(HVD_LEGISLATION)

    def test_dataset_with_dataservice_as_distribution(self):
        """
        Test that a dataset tagged hvd served by an hvd dataservice has an additional distribution
        with a DCAT.accessService and appropriate DCAT-AP HVD properties
        """
        dataset = DatasetFactory(
            resources=ResourceFactory.build_batch(3),
            tags=["hvd", "mobilite", "test"],
            license=LicenseFactory(
                title="the license title",
                url="https://example.com/license",
                skos_exact_match="http://publications.europa.eu/resource/authority/licence/CC_BY_4_0",
            ),
        )
        dataset.add_badge(HVD)
        dataservice = DataserviceFactory(datasets=[dataset], tags=["hvd"])
        dataservice.add_badge(HVD)
        d = dataset_to_rdf(dataset)
        g = d.graph

        assert len(list(g.subjects(RDF.type, DCAT.Distribution))) == 4
        assert len(list(g.subjects(RDF.type, DCAT.DataService))) == 1
        dataservice_as_distribution = g.resource(next(g.subjects(DCAT.accessService)))
        dataservice_uri = URIRef(dataservice.url_for(_useId=True))
        assert dataservice_as_distribution.value(DCAT.accessURL).identifier == URIRef(
            dataservice.base_api_url
        )
        assert dataservice_as_distribution.value(DCT.title) == Literal(dataservice.title)
        assert dataservice_as_distribution.value(DCATAP.applicableLegislation).identifier == URIRef(
            HVD_LEGISLATION
        )
        assert dataservice_as_distribution.value(DCAT.accessService).identifier == dataservice_uri
        # legal information: the access distribution carries the dataset license
        license = URIRef("https://example.com/license")
        assert dataservice_as_distribution.value(DCT.license).identifier == license
        for distrib in d.objects(DCAT.distribution):
            assert distrib.value(DCT.license).identifier == license

    def test_resource_to_rdf_serializes_license_skos_mapping(self):
        """SKOS license mapping is exposed through the distribution serialization path"""
        license = LicenseFactory(
            url="https://example.com/license",
            skos_exact_match="http://publications.europa.eu/resource/authority/licence/CC_BY_4_0",
            skos_narrow_match=(
                "http://publications.europa.eu/resource/authority/licence/CC_BY_NC_4_0"
            ),
        )
        dataset = DatasetFactory(
            resources=[ResourceFactory(url="https://example.com/data.csv")], license=license
        )
        graph = Graph()
        r = resource_to_rdf(dataset.resources[0], dataset, graph)
        g = r.graph

        assert (r.identifier, DCT.license, URIRef(license.url)) in g
        assert (
            URIRef(license.url),
            RDF.type,
            DCT.LicenseDocument,
        ) in g
        assert (
            URIRef(license.url),
            SKOS.exactMatch,
            URIRef("http://publications.europa.eu/resource/authority/licence/CC_BY_4_0"),
        ) in g
        assert (
            URIRef(license.url),
            SKOS.narrowMatch,
            URIRef("http://publications.europa.eu/resource/authority/licence/CC_BY_NC_4_0"),
        ) in g

    def test_dataservice_as_distribution_with_own_license(self):
        """
        The access distribution always carries the dataset legal information, like any
        other distribution. The dataservice own terms of use are exposed on the
        DataService node, not on the distribution.
        """
        dataset = DatasetFactory(
            resources=ResourceFactory.build_batch(1),
            tags=["hvd", "mobilite"],
            license=LicenseFactory(
                title="dataset license", url="https://example.com/dataset-license"
            ),
        )
        dataset.add_badge(HVD)
        dataservice = DataserviceFactory(
            datasets=[dataset],
            tags=["hvd"],
            license=LicenseFactory(
                title="service license", url="https://example.com/service-license"
            ),
        )
        dataservice.add_badge(HVD)
        d = dataset_to_rdf(dataset)
        g = d.graph

        service_license = URIRef("https://example.com/service-license")
        dataset_license = URIRef("https://example.com/dataset-license")
        dataservice_as_distribution = g.resource(next(g.subjects(DCAT.accessService)))
        # the access distribution carries the dataset license, like any other distribution
        assert dataservice_as_distribution.value(DCT.license).identifier == dataset_license
        for distrib in g.subjects(RDF.type, DCAT.Distribution):
            assert g.value(distrib, DCT.license) == dataset_license
        assert (dataset_license, RDF.type, DCT.LicenseDocument) in g
        assert (service_license, RDF.type, DCT.LicenseDocument) in g
        # the dataservice own terms of use are exposed on the DataService node
        dataservice_node = g.resource(next(g.subjects(RDF.type, DCAT.DataService)))
        assert dataservice_node.value(DCT.license).identifier == service_license

    def test_dataservice_as_distribution_with_license_without_url(self):
        """
        A dataservice license without a url does not mask the dataset license: the access
        distribution still carries the dataset license. The dataservice own terms of use
        are exposed as dct:rights on the DataService node.
        """
        dataset = DatasetFactory(
            resources=ResourceFactory.build_batch(1),
            tags=["hvd", "mobilite"],
            license=LicenseFactory(
                title="dataset license", url="https://example.com/dataset-license"
            ),
        )
        dataset.add_badge(HVD)
        dataservice = DataserviceFactory(
            datasets=[dataset],
            tags=["hvd"],
            license=LicenseFactory(title="custom terms", url=None),
        )
        dataservice.add_badge(HVD)
        d = dataset_to_rdf(dataset)
        g = d.graph

        dataset_license = URIRef("https://example.com/dataset-license")
        dataservice_as_distribution = g.resource(next(g.subjects(DCAT.accessService)))
        # the access distribution never loses the dataset license
        assert dataservice_as_distribution.value(DCT.license).identifier == dataset_license
        for distrib in g.subjects(RDF.type, DCAT.Distribution):
            assert g.value(distrib, DCT.license) == dataset_license
        # the dataservice own terms of use are exposed on the DataService node
        dataservice_node = g.resource(next(g.subjects(RDF.type, DCAT.DataService)))
        assert dataservice_node.value(DCT.rights) == Literal("custom terms")
        assert dataservice_node.value(DCT.license) is None


class RdfToDatasetTest(PytestOnlyDBTestCase):
    def test_minimal(self):
        node = BNode()
        g = Graph()

        title = faker.sentence()
        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCT.title, Literal(title)))

        dataset = dataset_from_rdf(g)
        dataset.validate()

        assert isinstance(dataset, Dataset)
        assert dataset.title == title

    def test_update(self):
        original = DatasetFactory()

        node = URIRef("https://test.org/dataset")
        g = Graph()

        new_title = faker.sentence()
        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCT.title, Literal(new_title)))

        dataset = dataset_from_rdf(g, dataset=original)
        dataset.validate()

        assert isinstance(dataset, Dataset)
        assert dataset.id == original.id
        assert dataset.title == new_title

    def test_minimal_from_multiple(self):
        node = BNode()
        g = Graph()

        title = faker.sentence()
        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCT.title, Literal(title)))

        for i in range(3):
            other = BNode()
            g.add((other, RDF.type, DCAT.Dataset))
            g.add((other, DCT.title, Literal(faker.sentence())))

        dataset = dataset_from_rdf(g, node=node)
        dataset.validate()

        assert isinstance(dataset, Dataset)
        assert dataset.title == title

    def test_update_from_multiple(self):
        original = DatasetFactory()

        node = URIRef("https://test.org/dataset")
        g = Graph()

        new_title = faker.sentence()
        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCT.title, Literal(new_title)))

        for i in range(3):
            other = BNode()
            g.add((other, RDF.type, DCAT.Dataset))
            g.add((other, DCT.title, Literal(faker.sentence())))

        dataset = dataset_from_rdf(g, dataset=original, node=node)
        dataset.validate()

        assert isinstance(dataset, Dataset)
        assert dataset.id == original.id
        assert dataset.title == new_title

    def test_all_fields(self):
        uri = "https://test.org/dataset"
        node = URIRef(uri)
        g = Graph()

        id = faker.uuid4()
        title = faker.sentence()
        acronym = faker.word()
        description = faker.paragraph()
        tags = faker.tags(nb=3)
        start = faker.past_date(start_date="-30d")
        end = faker.future_date(end_date="+30d")
        contact_name = faker.sentence(2)
        contact_email = faker.email()
        publisher_name = faker.sentence(2)
        publisher_email = faker.email()
        g.set((node, RDF.type, DCAT.Dataset))
        g.set((node, DCT.identifier, Literal(id)))
        g.set((node, DCT.title, Literal(title)))
        g.set((node, SKOS.altLabel, Literal(acronym)))
        g.set((node, DCT.description, Literal(description)))
        g.set((node, DCT.accrualPeriodicity, EUFREQ.DAILY))
        pot = BNode()
        g.add((node, DCT.temporal, pot))
        g.set((pot, RDF.type, DCT.PeriodOfTime))
        g.set((pot, DCAT.startDate, Literal(start)))
        g.set((pot, DCAT.endDate, Literal(end)))
        for tag in tags:
            g.add((node, DCAT.keyword, Literal(tag)))
        contact = BNode()
        g.add((contact, RDF.type, VCARD.Individual))
        g.add((contact, VCARD.fn, Literal(contact_name)))
        g.add((contact, VCARD.hasEmail, Literal(contact_email)))
        g.add((node, DCAT.contactPoint, contact))
        publisher = BNode()
        g.add((publisher, RDF.type, VCARD.Organization))
        g.add((publisher, VCARD.fn, Literal(publisher_name)))
        g.add((publisher, VCARD.hasEmail, Literal(publisher_email)))
        g.add((node, DCT.publisher, publisher))

        record_id = faker.uuid4()
        record = BNode()
        g.add((record, DCT.identifier, Literal(record_id)))
        g.add((record, FOAF.primaryTopic, node))

        # Dataset needs an owner/organization for contact_points_from_rdf() to work
        d = DatasetFactory.build()
        d.organization = OrganizationFactory(name="organization")

        dataset = dataset_from_rdf(g, d)
        dataset.validate()

        assert isinstance(dataset, Dataset)
        assert dataset.title == title
        assert dataset.acronym == acronym
        assert dataset.description == description
        assert dataset.frequency == UpdateFrequency.DAILY
        assert set(dataset.tags) == {slugify_tag(t) for t in tags}

        assert isinstance(dataset.temporal_coverage, DateRange)
        assert dataset.temporal_coverage.start == start
        assert dataset.temporal_coverage.end == end

        contacts = {c.role: (c.name, c.email) for c in dataset.contact_points}
        assert len(contacts) == 2
        assert contacts["contact"] == (contact_name, contact_email)
        assert contacts["publisher"] == (publisher_name, publisher_email)

        assert dataset.harvest.record_id == record_id
        assert dataset.harvest.dct_identifier == id
        assert dataset.harvest.uri == uri

    def test_html_description(self):
        node = BNode()
        g = Graph()

        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCT.identifier, Literal(faker.uuid4())))
        g.add((node, DCT.title, Literal(faker.sentence())))
        g.add((node, DCT.description, Literal("<div>a description</div>")))

        dataset = dataset_from_rdf(g)
        dataset.validate()

        assert isinstance(dataset, Dataset)
        assert dataset.description == "a description"

    @pytest.mark.parametrize(
        "identifier,expected",
        [
            ("10.15148/762d02eb-82dc", "10.15148/762d02eb-82dc"),
            ("https://doi.org/10.25519/HYHX-NE30", "10.25519/HYHX-NE30"),
            ("http://dx.doi.org/10.12770/0d177ff9", "10.12770/0d177ff9"),
            ("doi:10.5281/zenodo.123", "10.5281/zenodo.123"),
            ("info:doi/10.1109/5.771073", "10.1109/5.771073"),
            (" 10.15148/762d02eb-82dc\n", "10.15148/762d02eb-82dc"),
            ("0437a976-cff1-4fa6-807a-c23006df2f8f", None),
            ("https://example.org/dataset/10.15148/762d02eb", None),
            ("FR-330-715-368-00362_IFR_DOI_SPECTRHABENT_MNT", None),
        ],
    )
    def test_doi_from_identifier(self, identifier, expected):
        node = BNode()
        g = Graph()
        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCT.identifier, Literal(identifier)))
        g.add((node, DCT.title, Literal(faker.sentence())))

        dataset = dataset_from_rdf(g)

        assert dataset.harvest.doi == expected

    def test_doi_from_adms_identifier(self):
        # The form DCAT 3 recommends for external identifiers (§8, example 15).
        node = BNode()
        g = Graph()
        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCT.identifier, Literal(faker.uuid4())))
        g.add((node, DCT.title, Literal(faker.sentence())))
        local_id = BNode()
        g.add((local_id, RDF.type, ADMS.Identifier))
        g.add((local_id, SKOS.notation, Literal("https://www.example.org/datasets/42")))
        g.add((node, ADMS.identifier, local_id))
        doi_id = BNode()
        g.add((doi_id, RDF.type, ADMS.Identifier))
        g.add(
            (
                doi_id,
                SKOS.notation,
                Literal("https://doi.org/10.5281/zenodo.1486279", datatype=XSD.anyURI),
            )
        )
        g.add((doi_id, ADMS.schemaAgency, Literal("International DOI Foundation")))
        g.add((node, ADMS.identifier, doi_id))

        dataset = dataset_from_rdf(g)

        assert dataset.harvest.doi == "10.5281/zenodo.1486279"

    @pytest.mark.parametrize(
        "adms_identifier",
        [
            Literal("https://doi.org/10.5281/zenodo.1486279"),
            URIRef("https://doi.org/10.5281/zenodo.1486279"),
        ],
    )
    def test_doi_from_adms_identifier_without_identifier_node(self, adms_identifier):
        node = BNode()
        g = Graph()
        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCT.identifier, Literal(faker.uuid4())))
        g.add((node, DCT.title, Literal(faker.sentence())))
        g.add((node, ADMS.identifier, adms_identifier))

        dataset = dataset_from_rdf(g)

        assert dataset.harvest.doi == "10.5281/zenodo.1486279"

    def test_doi_from_owl_same_as(self):
        node = BNode()
        g = Graph()
        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCT.identifier, Literal(faker.uuid4())))
        g.add((node, DCT.title, Literal(faker.sentence())))
        g.add((node, OWL.sameAs, URIRef("https://doi.org/10.5281/zenodo.1486279")))

        dataset = dataset_from_rdf(g)

        assert dataset.harvest.doi == "10.5281/zenodo.1486279"

    def test_same_doi_in_several_places_is_kept(self):
        node = BNode()
        g = Graph()
        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCT.identifier, Literal("10.25519/5S7X-X334")))
        g.add((node, DCT.title, Literal(faker.sentence())))
        g.add((node, OWL.sameAs, URIRef("https://doi.org/10.25519/5s7x-x334")))

        dataset = dataset_from_rdf(g)

        assert dataset.harvest.doi == "10.25519/5S7X-X334"

    def test_doi_removed_from_source(self):
        node = BNode()
        g = Graph()
        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCT.identifier, Literal(faker.uuid4())))
        g.add((node, DCT.title, Literal(faker.sentence())))
        existing = DatasetFactory.build(harvest=HarvestDatasetMetadata(doi="10.15148/762d02eb"))

        dataset = dataset_from_rdf(g, existing)

        assert dataset.harvest.doi is None

    def test_future_modified_at(self):
        node = BNode()
        g = Graph()

        modified = faker.future_datetime()

        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCT.identifier, Literal(faker.uuid4())))
        g.add((node, DCT.title, Literal(faker.sentence())))
        g.add((node, DCT.description, Literal("<div>a description</div>")))
        g.add((node, DCT.modified, Literal(modified)))

        dataset = dataset_from_rdf(g)
        dataset.validate()

        assert isinstance(dataset, Dataset)
        assert dataset.harvest.modified_at is None

    def test_unparseable_modified_at(self):
        """Regression test: template strings like {{modified:toISO}} should not crash parsing."""
        node = BNode()
        g = Graph()

        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCT.identifier, Literal(faker.uuid4())))
        g.add((node, DCT.title, Literal(faker.sentence())))
        g.add((node, DCT.modified, Literal("{{modified:toISO}}")))

        dataset = dataset_from_rdf(g)
        dataset.validate()

        assert isinstance(dataset, Dataset)
        assert dataset.harvest.modified_at is None

    def test_theme_and_tags(self):
        node = BNode()
        g = Graph()

        tags = faker.tags(nb=3)
        themes = faker.tags(nb=3)
        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCT.title, Literal(faker.sentence())))
        for tag in tags:
            g.add((node, DCAT.keyword, Literal(tag)))
        for theme in themes:
            g.add((node, DCAT.theme, Literal(theme)))

        dataset = dataset_from_rdf(g)
        dataset.validate()

        assert isinstance(dataset, Dataset)
        assert set(dataset.tags) == {slugify_tag(t) for t in tags + themes}
        assert dataset.themes == []

    def test_harvest_themes_from_concepts(self):
        node = BNode()
        g = Graph()
        theme_uri = "http://inspire.ec.europa.eu/theme/lu"
        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCT.title, Literal(faker.sentence())))
        g.add((node, DCAT.theme, URIRef(theme_uri)))

        dataset = dataset_from_rdf(g)
        dataset.validate()

        assert isinstance(dataset, Dataset)
        assert [t.uri for t in dataset.themes] == [theme_uri]
        assert dataset.themes[0].label is not None
        assert dataset.themes[0].scheme.uri == "http://inspire.ec.europa.eu/theme"
        assert dataset.themes[0].scheme.label is not None

    def test_reharvest_preserves_manual_themes_when_rdf_has_none(self):
        original = DatasetFactory(
            themes=[
                {
                    "uri": "http://example.org/theme/manual",
                    "label": "Manual",
                    "scheme": {"uri": "http://example.org/scheme", "label": "Custom"},
                }
            ]
        )

        node = URIRef("https://test.org/dataset")
        g = Graph()
        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCT.title, Literal(faker.sentence())))
        g.add((node, DCAT.keyword, Literal("tag-1")))

        dataset = dataset_from_rdf(g, dataset=original)
        dataset.validate()

        assert dataset.id == original.id
        assert [t.uri for t in dataset.themes] == ["http://example.org/theme/manual"]
        assert dataset.tags == ["tag-1"]

    def test_keyword_as_uriref(self):
        """Regression test: keywords can be URIRef instead of Literal in some DCAT feeds."""
        node = BNode()
        g = Graph()

        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCT.title, Literal(faker.sentence())))
        g.add((node, DCAT.keyword, Literal("literal-tag")))
        g.add((node, DCAT.keyword, URIRef("http://example.org/keyword/uriref-tag")))

        dataset = dataset_from_rdf(g)
        dataset.validate()

        assert isinstance(dataset, Dataset)
        assert "literal-tag" in dataset.tags

    @pytest.mark.options(TAG_MIN_LENGTH=3, TAG_MAX_LENGTH=10)
    def test_dirty_keyword_does_not_abort_validation(self, app):
        """Regression test: a dirty dcat:keyword (punctuation-only, too short or
        too long) must be normalized away instead of aborting the whole document.

        Harvesters set keywords by attribute (`dataset.tags = keywords_from_rdf(d)`),
        which bypasses TagListField.clean(). Before the fix, a single bad keyword
        raised at the Mongo-level validator, losing the dataset and its resources.
        """
        node = BNode()
        g = Graph()

        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCT.title, Literal(faker.sentence())))
        for keyword in ["valid-tag", "&", "df", "waytoolongkeyword"]:
            g.add((node, DCAT.keyword, Literal(keyword)))

        dataset = dataset_from_rdf(g)
        dataset.validate()  # Must not raise.

        assert set(dataset.tags) == {"valid-tag", "waytoolong"}

    def test_parse_null_frequency(self):
        assert frequency_from_rdf(None) is None

    @pytest.mark.parametrize("freq,expected", FREQ_TERM_TO_UDATA.items())
    def test_parse_dublin_core_frequencies(self, freq, expected):
        assert frequency_from_rdf(freq) == expected

    @pytest.mark.parametrize("freq,expected", FREQ_TERM_TO_UDATA.items())
    def test_parse_dublin_core_frequencies_as_resource(self, freq, expected):
        g = Graph()
        resource = RdfResource(g, freq)
        assert frequency_from_rdf(resource) == expected

    @pytest.mark.parametrize("freq,expected", FREQ_TERM_TO_UDATA.items())
    def test_parse_dublin_core_frequencies_as_url(self, freq, expected):
        assert frequency_from_rdf(str(freq)) == expected

    @pytest.mark.parametrize("freq,expected", EUFREQ_TERM_TO_UDATA.items())
    def test_parse_european_frequencies(self, freq, expected):
        assert frequency_from_rdf(freq) == expected

    @pytest.mark.parametrize("freq,expected", EUFREQ_TERM_TO_UDATA.items())
    def test_parse_european_frequencies_as_resource(self, freq, expected):
        g = Graph()
        resource = RdfResource(g, freq)
        assert frequency_from_rdf(resource) == expected

    @pytest.mark.parametrize("freq,expected", EUFREQ_TERM_TO_UDATA.items())
    def test_parse_european_frequencies_as_url(self, freq, expected):
        assert frequency_from_rdf(str(freq)) == expected

    def test_minimal_resource_fields(self):
        node = BNode()
        g = Graph()

        title = faker.sentence()
        url = faker.uri()
        g.add((node, RDF.type, DCAT.Distribution))
        g.add((node, DCT.title, Literal(title)))
        g.add((node, DCAT.downloadURL, Literal(url)))

        resource = resource_from_rdf(g)
        resource.validate()

        assert isinstance(resource, Resource)
        assert resource.title == title
        assert resource.url == url

    def test_all_resource_fields(self):
        node = BNode()
        g = Graph()

        title = faker.sentence()
        url = faker.uri()
        description = faker.paragraph()
        filesize = faker.pyint()
        issued = faker.date_time_between(start_date="-60d", end_date="-30d")
        modified = faker.past_datetime(start_date="-30d")
        mime = faker.mime_type()
        sha1 = faker.sha1()

        g.add((node, RDF.type, DCAT.Distribution))
        g.add((node, DCT.title, Literal(title)))
        g.add((node, DCT.description, Literal(description)))
        g.add((node, DCAT.downloadURL, Literal(url)))
        g.add((node, DCT.issued, Literal(issued)))
        g.add((node, DCT.modified, Literal(modified)))
        g.add((node, DCAT.byteSize, Literal(filesize)))
        g.add((node, DCAT.mediaType, Literal(mime)))
        g.add((node, DCT.format, Literal("CSV")))

        checksum = BNode()
        g.add((node, SPDX.checksum, checksum))
        g.add((checksum, RDF.type, SPDX.Checksum))
        g.add((checksum, SPDX.algorithm, SPDX.checksumAlgorithm_sha1))
        g.add((checksum, SPDX.checksumValue, Literal(sha1)))

        resource = resource_from_rdf(g)
        resource.validate()

        assert isinstance(resource, Resource)
        assert resource.title == title
        assert resource.url == url
        assert resource.description == description
        assert resource.filesize == filesize
        assert resource.mime == mime
        assert isinstance(resource.checksum, Checksum)
        assert resource.checksum.type == "sha1"
        assert resource.checksum.value == sha1
        assert resource.harvest.issued_at.date() == issued.date()
        assert resource.harvest.modified_at.date() == modified.date()
        assert resource.harvest.last_update - datetime.now(UTC) < timedelta(seconds=1)
        assert resource.format == "csv"

    def test_resource_future_modified_at(self):
        node = BNode()
        g = Graph()

        modified = faker.future_datetime()

        g.add((node, RDF.type, DCAT.Distribution))
        g.add((node, DCT.title, Literal(faker.sentence())))
        g.add((node, DCAT.downloadURL, Literal(faker.uri())))
        g.add((node, DCT.modified, Literal(modified)))

        resource = resource_from_rdf(g)
        resource.validate()

        assert isinstance(resource, Resource)
        assert resource.harvest.modified_at is None

    def test_resource_unparseable_modified_at(self):
        """Regression test: template strings like {{modified:toISO}} should not crash parsing."""
        node = BNode()
        g = Graph()

        g.add((node, RDF.type, DCAT.Distribution))
        g.add((node, DCT.title, Literal(faker.sentence())))
        g.add((node, DCAT.downloadURL, Literal(faker.uri())))
        g.add((node, DCT.modified, Literal("{{modified:toISO}}")))

        resource = resource_from_rdf(g)
        resource.validate()

        assert isinstance(resource, Resource)
        assert resource.harvest.modified_at is None

    def test_download_url_over_access_url(self):
        node = BNode()
        g = Graph()

        access_url = faker.uri()
        g.add((node, RDF.type, DCAT.Distribution))
        g.add((node, DCT.title, Literal(faker.sentence())))
        g.add((node, DCAT.accessURL, Literal(access_url)))

        resource = resource_from_rdf(g)
        resource.validate()
        assert resource.url == access_url

        download_url = faker.uri()
        g.add((node, DCAT.downloadURL, Literal(download_url)))

        resource = resource_from_rdf(g)
        resource.validate()
        assert resource.url == download_url

    def test_resource_html_description(self):
        node = BNode()
        g = Graph()

        description = faker.paragraph()
        html_description = f"<div>{description}</div>"
        g.add((node, RDF.type, DCAT.Distribution))
        g.add((node, DCT.title, Literal(faker.sentence())))
        g.add((node, DCT.description, Literal(html_description)))
        g.add((node, DCAT.downloadURL, Literal(faker.uri())))

        resource = resource_from_rdf(g)
        resource.validate()

        assert resource.description == description

    def test_resource_title_from_url(self):
        node = BNode()
        g = Graph()
        url = "https://www.somewhere.com/somefile.csv"

        g.set((node, RDF.type, DCAT.Distribution))
        g.set((node, DCAT.downloadURL, URIRef(url)))

        resource = resource_from_rdf(g)
        resource.validate()

        assert resource.title == "somefile.csv"

    def test_resource_title_from_format_value(self):
        node = BNode()
        g = Graph()
        url = "https://www.somewhere.com/no-extension/"

        g.set((node, RDF.type, DCAT.Distribution))
        g.set((node, DCAT.downloadURL, URIRef(url)))
        g.set((node, DCT.format, Literal("CSV")))

        resource = resource_from_rdf(g)
        resource.validate()

        assert resource.title == _("{format} resource").format(format="csv")

    def test_resource_title_from_format_label(self):
        node = BNode()
        g = Graph()
        url = "https://www.somewhere.com/no-extension/"

        g.set((node, RDF.type, DCAT.Distribution))
        g.set((node, DCAT.downloadURL, URIRef(url)))
        format = BNode()
        g.add((node, DCT.format, format))
        g.add((format, RDF.type, DCT.MediaType))
        g.add((format, RDFS.label, Literal("CSV")))

        resource = resource_from_rdf(g)
        resource.validate()

        assert resource.title == _("{format} resource").format(format="csv")

    def test_resource_generic_title(self):
        node = BNode()
        g = Graph()
        url = "https://www.somewhere.com/no-extension/"

        g.set((node, RDF.type, DCAT.Distribution))
        g.set((node, DCAT.downloadURL, URIRef(url)))

        resource = resource_from_rdf(g)
        resource.validate()

        assert resource.title == _("Nameless resource")

    def test_resource_title_ignore_dynamic_url(self):
        node = BNode()
        g = Graph()
        url = "https://www.somewhere.com/endpoint.json?param=value"

        g.set((node, RDF.type, DCAT.Distribution))
        g.set((node, DCAT.downloadURL, URIRef(url)))

        resource = resource_from_rdf(g)
        resource.validate()

        assert resource.title == _("Nameless resource")

    def test_match_existing_resource_by_url(self):
        dataset = DatasetFactory(resources=ResourceFactory.build_batch(3))
        existing_resource = dataset.resources[1]
        node = BNode()
        g = Graph()

        new_title = faker.sentence()
        g.add((node, RDF.type, DCAT.Distribution))
        g.add((node, DCT.title, Literal(new_title)))
        g.add((node, DCAT.downloadURL, Literal(existing_resource.url)))

        resource = resource_from_rdf(g, dataset)
        resource.validate()

        assert isinstance(resource, Resource)
        assert resource.title == new_title
        assert resource.id == existing_resource.id

    def test_match_existing_ogc_resource_by_url_and_title(self):
        dataset = DatasetFactory(resources=ResourceFactory.build_batch(3))
        existing_resource = dataset.resources[1]

        g = Graph()
        distrib = BNode()
        g.add((distrib, RDF.type, DCAT.Distribution))
        g.add((distrib, DCT.title, Literal(existing_resource.title)))
        g.add((distrib, DCAT.accessURL, Literal(existing_resource.url)))
        service = BNode()
        g.add((service, RDF.type, DCAT.DataService))
        g.add((service, DCT.conformsTo, URIRef("http://www.opengeospatial.org/standards/wfs")))
        g.add((distrib, DCAT.accessService, service))

        resource = resource_from_rdf(g, dataset)
        resource.validate()

        assert isinstance(resource, Resource)
        assert resource.format in OGC_SERVICE_FORMATS
        assert resource.id == existing_resource.id

    def test_match_existing_ogc_resource_by_url_only(self):
        dataset = DatasetFactory(resources=ResourceFactory.build_batch(3))
        existing_resource = dataset.resources[1]

        g = Graph()
        distrib = BNode()
        g.add((distrib, RDF.type, DCAT.Distribution))
        g.add((distrib, DCT.title, Literal(faker.sentence())))
        g.add((distrib, DCAT.accessURL, Literal(existing_resource.url)))
        service = BNode()
        g.add((service, RDF.type, DCAT.DataService))
        g.add((service, DCT.conformsTo, URIRef("http://www.opengeospatial.org/standards/wfs")))
        g.add((distrib, DCAT.accessService, service))

        resource = resource_from_rdf(g, dataset)
        resource.validate()

        assert isinstance(resource, Resource)
        assert resource.format in OGC_SERVICE_FORMATS
        assert resource.id != existing_resource.id

    def test_can_extract_from_rdf_resource(self):
        node = BNode()
        g = Graph()

        title = faker.sentence()
        url = faker.uri()
        g.add((node, RDF.type, DCAT.Distribution))
        g.add((node, DCT.title, Literal(title)))
        g.add((node, DCAT.downloadURL, Literal(url)))

        resource = resource_from_rdf(g.resource(node))
        resource.validate()

        assert isinstance(resource, Resource)
        assert resource.title == title
        assert resource.url == url

    def test_dataset_has_resources(self):
        node = BNode()
        g = Graph()

        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCT.title, Literal(faker.sentence())))
        for i in range(3):
            rnode = BNode()
            g.set((rnode, RDF.type, DCAT.Distribution))
            g.set((rnode, DCAT.downloadURL, URIRef(faker.uri())))
            g.add((node, DCAT.distribution, rnode))

        dataset = dataset_from_rdf(g)
        dataset.validate()

        assert isinstance(dataset, Dataset)
        assert len(dataset.resources) == 3

    def test_dataset_has_resources_from_buggy_plural_distribution(self):
        """Try to extract resources from the wrong distributions attribute"""
        node = BNode()
        g = Graph()

        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCT.title, Literal(faker.sentence())))
        rnode = BNode()
        g.set((rnode, RDF.type, DCAT.Distribution))
        g.set((rnode, DCAT.downloadURL, URIRef(faker.uri())))
        g.add((node, DCAT.distributions, rnode))  # use plural name

        dataset = dataset_from_rdf(g)
        dataset.validate()

        assert isinstance(dataset, Dataset)
        assert len(dataset.resources) == 1

    def test_dataset_has_resources_from_literal_instead_of_uriref(self):
        node = BNode()
        g = Graph()

        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCT.title, Literal(faker.sentence())))
        rnode = BNode()
        g.set((rnode, RDF.type, DCAT.Distribution))
        # Resource URL is expressed as a Literal
        g.set((rnode, DCAT.downloadURL, Literal(faker.uri())))
        g.add((node, DCAT.distribution, rnode))

        dataset = dataset_from_rdf(g)
        dataset.validate()

        assert isinstance(dataset, Dataset)
        assert len(dataset.resources) == 1

    def test_resource_format_from_mediatype_uriref(self):
        node = BNode()
        g = Graph()
        url = "https://www.somewhere.com/no-extension/"

        g.set((node, RDF.type, DCAT.Distribution))
        g.set((node, DCAT.downloadURL, URIRef(url)))
        format = URIRef("http://publications.europa.eu/resource/authority/file-type/CSV")
        g.add((format, RDF.type, DCT.MediaType))
        g.add((node, DCT.format, format))

        resource = resource_from_rdf(g)
        resource.validate()

        assert resource.format == "csv"

    def test_resource_format_from_mediatype_label(self):
        node = BNode()
        g = Graph()
        url = "https://www.somewhere.com/no-extension/"

        g.set((node, RDF.type, DCAT.Distribution))
        g.set((node, DCAT.downloadURL, URIRef(url)))
        format = BNode()
        g.add((node, DCT.format, format))
        g.add((format, RDF.type, DCT.MediaType))
        g.add((format, RDFS.label, Literal("CSV")))

        resource = resource_from_rdf(g)
        resource.validate()

        assert resource.format == "csv"

    def test_resource_format_from_mediatype_uriref_and_label(self):
        node = BNode()
        g = Graph()
        url = "https://www.somewhere.com/no-extension/"

        g.set((node, RDF.type, DCAT.Distribution))
        g.set((node, DCAT.downloadURL, URIRef(url)))
        format = URIRef("http://publications.europa.eu/resource/authority/file-type/SHP")
        g.add((format, RDF.type, DCT.MediaType))
        g.add((format, RDFS.label, Literal("ESRI Shapefile")))
        g.add((node, DCT.format, format))

        resource = resource_from_rdf(g)
        resource.validate()

        assert resource.format == "esri shapefile"

    def test_match_license_from_license_uri(self):
        license = LicenseFactory()
        node = BNode()
        g = Graph()

        g.set((node, RDF.type, DCAT.Dataset))
        g.set((node, DCT.title, Literal(faker.sentence())))
        rnode = BNode()
        g.set((rnode, RDF.type, DCAT.Distribution))
        g.set((rnode, DCAT.downloadURL, URIRef(faker.uri())))
        g.set((rnode, DCT.license, URIRef(license.url)))
        g.add((node, DCAT.distribution, rnode))

        dataset = dataset_from_rdf(g)
        dataset.validate()

        assert isinstance(dataset.license, License)
        assert dataset.license == license

    def test_match_license_from_rights_uri(self):
        license = LicenseFactory()
        node = BNode()
        g = Graph()

        g.set((node, RDF.type, DCAT.Dataset))
        g.set((node, DCT.title, Literal(faker.sentence())))
        rnode = BNode()
        g.set((rnode, RDF.type, DCAT.Distribution))
        g.set((rnode, DCAT.downloadURL, URIRef(faker.uri())))
        g.set((rnode, DCT.rights, URIRef(license.url)))
        g.add((node, DCAT.distribution, rnode))

        dataset = dataset_from_rdf(g)

        assert isinstance(dataset.license, License)
        assert dataset.license == license

    def test_match_license_from_license_uri_literal(self):
        license = LicenseFactory()
        node = BNode()
        g = Graph()

        g.set((node, RDF.type, DCAT.Dataset))
        g.set((node, DCT.title, Literal(faker.sentence())))
        rnode = BNode()
        g.set((rnode, RDF.type, DCAT.Distribution))
        g.set((rnode, DCAT.downloadURL, URIRef(faker.uri())))
        g.set((rnode, DCT.license, Literal(license.url)))
        g.add((node, DCAT.distribution, rnode))

        dataset = dataset_from_rdf(g)
        dataset.validate()

        assert isinstance(dataset.license, License)
        assert dataset.license == license

    def test_match_license_from_license_title(self):
        license = LicenseFactory()
        node = BNode()
        g = Graph()

        g.set((node, RDF.type, DCAT.Dataset))
        g.set((node, DCT.title, Literal(faker.sentence())))
        rnode = BNode()
        g.set((rnode, RDF.type, DCAT.Distribution))
        g.set((rnode, DCAT.downloadURL, URIRef(faker.uri())))
        g.set((rnode, DCT.license, Literal(license.title)))
        g.add((node, DCAT.distribution, rnode))

        dataset = dataset_from_rdf(g)
        dataset.validate()

        assert isinstance(dataset.license, License)
        assert dataset.license == license

    def test_parse_temporal_as_schema_format(self):
        node = BNode()
        g = Graph()
        start = faker.past_date(start_date="-30d")
        end = faker.future_date(end_date="+30d")

        g.set((node, RDF.type, DCT.PeriodOfTime))
        g.set((node, SCHEMA.startDate, Literal(start)))
        g.set((node, SCHEMA.endDate, Literal(end)))

        daterange = temporal_from_rdf(g.resource(node))

        assert isinstance(daterange, DateRange)
        assert daterange.start == start
        assert daterange.end == end

    def test_parse_temporal_as_schema_format_only_start_date(self):
        node = BNode()
        g = Graph()
        start = faker.past_date(start_date="-30d")

        g.set((node, RDF.type, DCT.PeriodOfTime))
        g.set((node, SCHEMA.startDate, Literal(start)))

        daterange = temporal_from_rdf(g.resource(node))

        assert isinstance(daterange, DateRange)
        assert daterange.start == start
        assert daterange.end is None

    def test_parse_temporal_as_schema_format_only_end_date(self):
        node = BNode()
        g = Graph()
        end = faker.future_date(end_date="+30d")

        g.set((node, RDF.type, DCT.PeriodOfTime))
        g.set((node, SCHEMA.endDate, Literal(end)))

        daterange = temporal_from_rdf(g.resource(node))

        assert isinstance(daterange, DateRange)
        assert daterange.start is None
        assert daterange.end == end

    def test_parse_temporal_as_iso_interval(self):
        start = faker.past_date(start_date="-30d")
        end = faker.future_date(end_date="+30d")

        pot = Literal(f"{start.isoformat()}/{end.isoformat()}")

        daterange = temporal_from_rdf(pot)

        assert isinstance(daterange, DateRange)
        assert daterange.start == start
        assert daterange.end == end

    def test_parse_temporal_as_iso_year(self):
        pot = Literal("2017")

        daterange = temporal_from_rdf(pot)

        assert isinstance(daterange, DateRange)
        assert daterange.start == date(2017, 1, 1)
        assert daterange.end == date(2017, 12, 31)

    def test_parse_temporal_as_iso_month(self):
        pot = Literal("2017-06")

        daterange = temporal_from_rdf(pot)

        assert isinstance(daterange, DateRange)
        assert daterange.start == date(2017, 6, 1)
        assert daterange.end == date(2017, 6, 30)

    def test_parse_temporal_from_named_node(self):
        node = URIRef("http://data.test.org/periods/2017")
        g = Graph()

        g.set((node, RDF.type, DCT.PeriodOfTime))
        g.set((node, DCAT.startDate, Literal(date(2017, 1, 1))))
        g.set((node, DCAT.endDate, Literal(date(2017, 12, 31))))

        daterange = temporal_from_rdf(g.resource(node))

        assert isinstance(daterange, DateRange)
        assert daterange.start == date(2017, 1, 1)
        assert daterange.end == date(2017, 12, 31)

    def test_parse_temporal_does_not_dereference_uri(self, rmock):
        # The URI comes from the harvested catalog: fetching it would let anyone make the
        # server request an arbitrary public target, which the SSRF guard lets through.
        node = URIRef("http://data.test.org/periods/2017")
        rmock.get(
            str(node),
            text=f'<{node}> <{DCAT.startDate}> "2017-01-01"^^<{XSD.date}> ;'
            f' <{DCAT.endDate}> "2017-12-31"^^<{XSD.date}> .',
            headers={"Content-Type": "text/turtle"},
        )
        g = Graph()
        g.set((node, RDF.type, DCT.PeriodOfTime))

        assert temporal_from_rdf(g.resource(node)) is None
        assert not rmock.called

    def test_parse_temporal_is_failsafe(self):
        node = URIRef("http://nowhere.org")
        g = Graph()

        g.set((node, RDF.type, DCT.PeriodOfTime))

        assert temporal_from_rdf(g.resource(node)) is None
        assert temporal_from_rdf(Literal("unparseable")) is None

    @pytest.mark.parametrize(
        "node_type, geom_type, datatype, serialize",
        argvalues(
            (
                DCT.Location,
                DCAT.bbox,
                GEOSPARQL.geoJSONLiteral,
                _to_geojson,
                "bbox-geojson",
            ),
            (  # replaced by GEOSPARQL.geoJSONLiteral
                DCT.Location,
                DCAT.bbox,
                "https://www.iana.org/assignments/media-types/application/vnd.geo+json",
                _to_geojson,
                "bbox-geojson-deprecated",
            ),
            (
                DCT.Location,
                DCAT.bbox,
                GEOSPARQL.wktLiteral,
                _to_wkt,
                "bbox-wkt",
            ),
            (
                DCT.Location,
                LOCN.geometry,
                GEOSPARQL.geoJSONLiteral,
                _to_geojson,
                "geometry-geojson",
            ),
            (
                DCT.Location,
                LOCN.geometry,
                GEOSPARQL.wktLiteral,
                _to_wkt,
                "geometry-wkt",
            ),
            (  # old GeoNetwork dcat exposition
                Namespace("http://www.opengis.net/rdf#").Polygon,
                LOCN.geometry,
                "http://www.opengis.net/rdf#wktLiteral",
                _to_wkt,
                "polygon-geometry",
            ),
            (  # old GeoNetwork dcat exposition
                Namespace("http://www.opengis.net/rdf#").Polygon,
                GEOSPARQL.asWKT,
                "http://www.opengis.net/rdf#wktLiteral",
                _to_wkt,
                "polygon-aswkt",
            ),
        ),
    )
    def test_parse_spatial_geometry(self, node_type, geom_type, datatype, serialize):
        g = Graph()
        dataset = URIRef("http://example.org/dataset")

        coords = [
            [-5.27136, 51.04675],
            [8.44351, 51.04675],
            [8.44351, 41.90351],
            [-5.27136, 41.90351],
            [-5.27136, 51.04675],
        ]

        spatial = BNode()
        g.add((spatial, RDF.type, node_type))
        g.add((spatial, geom_type, Literal(serialize(coords), datatype=datatype)))
        g.add((dataset, DCT.spatial, spatial))

        assert spatial_from_rdf(g.resource(dataset)) == SpatialCoverage(
            geom={"type": "MultiPolygon", "coordinates": [[coords]]}
        )

    def test_parse_spatial_geometry_redundant(self):
        """
        The same coordinates should only occur once in the result, even if they are represented
        multiple times (in different formats) in the input.
        """
        g = Graph()
        dataset = URIRef("http://example.org/dataset")

        coords = [
            [-5.27136, 51.04675],
            [8.44351, 51.04675],
            [8.44351, 41.90351],
            [-5.27136, 41.90351],
            [-5.27136, 51.04675],
        ]

        for geom_type in [DCAT.bbox, LOCN.geometry]:
            for geom_coords in [
                Literal(_to_geojson(coords), datatype=GEOSPARQL.geoJSONLiteral),
                Literal(_to_wkt(coords), datatype=GEOSPARQL.wktLiteral),
            ]:
                geom = BNode()
                g.add((geom, RDF.type, DCT.Location))
                g.add((geom, geom_type, geom_coords))
                g.add((dataset, DCT.spatial, geom))

        assert spatial_from_rdf(g.resource(dataset)) == SpatialCoverage(
            geom={"type": "MultiPolygon", "coordinates": [[coords]]}
        )

    @pytest.mark.parametrize(
        "coords",
        [
            # A ring of three positions is no polygon.
            [[0.0, 0.0], [1.0, 1.0], [0.0, 0.0]],
            # A stored geometry is two-dimensional.
            [[0.0, 0.0, 1.0], [1.0, 0.0, 1.0], [1.0, 1.0, 1.0], [0.0, 0.0, 1.0]],
        ],
    )
    def test_parse_spatial_geometry_invalid_is_dropped(self, coords):
        """The dataset is harvested without its unusable geometry."""
        g = Graph()
        dataset = URIRef("http://example.org/dataset")
        spatial = BNode()
        g.add((spatial, RDF.type, DCT.Location))
        g.add(
            (
                spatial,
                LOCN.geometry,
                Literal(_to_geojson(coords), datatype=GEOSPARQL.geoJSONLiteral),
            )
        )
        g.add((dataset, DCT.spatial, spatial))

        assert spatial_from_rdf(g.resource(dataset)) is None

    @pytest.mark.parametrize(
        "geojson", ["{}", "[1, 2]", '{"type": "Point", "coordinates": [0, 0]}']
    )
    def test_parse_spatial_geometry_without_polygon_is_dropped(self, geojson):
        """The dataset is harvested without a geometry that is no `Polygon` or `MultiPolygon`."""
        g = Graph()
        dataset = URIRef("http://example.org/dataset")
        spatial = BNode()
        g.add((spatial, RDF.type, DCT.Location))
        g.add((spatial, LOCN.geometry, Literal(geojson, datatype=GEOSPARQL.geoJSONLiteral)))
        g.add((dataset, DCT.spatial, spatial))

        assert spatial_from_rdf(g.resource(dataset)) is None

    @pytest.mark.parametrize(
        "value, datatype",
        [
            ("50.0", None),
            ("50.0", XSD.string),
            ("50.0", XSD.decimal),
            ("50.0", XSD.double),
            ("50", XSD.integer),
        ],
    )
    def test_parse_spatial_resolution_in_meters_datatype(self, value, datatype):
        g = Graph()
        dataset = URIRef("http://example.org/dataset")

        g.add((dataset, DCAT.spatialResolutionInMeters, Literal(value, datatype=datatype)))

        assert spatial_resolution_from_rdf(g.resource(dataset)) == f"{value} m"

    def test_parse_spatial_resolution_in_meters_interval(self):
        g = Graph()
        dataset = URIRef("http://example.org/dataset")

        g.add((dataset, DCAT.spatialResolutionInMeters, Literal("49.0", datatype=XSD.decimal)))
        g.add((dataset, DCAT.spatialResolutionInMeters, Literal("51.0", datatype=XSD.decimal)))

        assert spatial_resolution_from_rdf(g.resource(dataset)) == "51.0 m"

    @pytest.mark.parametrize(
        "value, datatype",
        [
            ("50.0", None),
            ("50.0", XSD.string),
            ("50.0", XSD.decimal),
            ("50.0", XSD.double),
            ("50", XSD.integer),
        ],
    )
    def test_parse_spatial_resolution_as_distance_datatype(self, value, datatype):
        g = Graph()
        dataset = URIRef("http://example.org/dataset")

        qm = BNode()
        g.add((qm, RDF.type, DQV.QualityMeasurement))
        g.add((qm, DQV.isMeasurementOf, GEODCAT.spatialResolutionAsDistance))
        g.add((qm, DQV.value, Literal(value, datatype=datatype)))
        g.add((qm, SDMXA.unitMeasure, QUDT.M))
        g.add((dataset, DQV.hasQualityMeasurement, qm))

        assert spatial_resolution_from_rdf(g.resource(dataset)) == f"{value} m"

    @pytest.mark.parametrize("uom, uom_str", [(QUDT.FT, "ft"), (QUDT.KiloM, "km"), (QUDT.M, "m")])
    def test_parse_spatial_resolution_as_distance_uom(self, uom, uom_str):
        g = Graph()
        dataset = URIRef("http://example.org/dataset")

        qm = BNode()
        g.add((qm, RDF.type, DQV.QualityMeasurement))
        g.add((qm, DQV.isMeasurementOf, GEODCAT.spatialResolutionAsDistance))
        g.add((qm, DQV.value, Literal("50.0", datatype=XSD.decimal)))
        g.add((qm, SDMXA.unitMeasure, uom))
        g.add((dataset, DQV.hasQualityMeasurement, qm))

        assert spatial_resolution_from_rdf(g.resource(dataset)) == f"50.0 {uom_str}"

    def test_parse_spatial_resolution_as_distance_interval(self):
        g = Graph()
        dataset = URIRef("http://example.org/dataset")

        qm1 = BNode()
        g.add((qm1, RDF.type, DQV.QualityMeasurement))
        g.add((qm1, DQV.isMeasurementOf, GEODCAT.spatialResolutionAsDistance))
        g.add((qm1, DQV.value, Literal("200.0", datatype=XSD.decimal)))
        g.add((qm1, SDMXA.unitMeasure, QUDT.M))
        g.add((dataset, DQV.hasQualityMeasurement, qm1))

        qm2 = BNode()
        g.add((qm2, RDF.type, DQV.QualityMeasurement))
        g.add((qm2, DQV.isMeasurementOf, GEODCAT.spatialResolutionAsDistance))
        g.add((qm2, DQV.value, Literal("1.0", datatype=XSD.decimal)))
        g.add((qm2, SDMXA.unitMeasure, QUDT.KiloM))
        g.add((dataset, DQV.hasQualityMeasurement, qm2))

        assert spatial_resolution_from_rdf(g.resource(dataset)) == "1.0 km"

    def test_parse_spatial_resolution_as_distance_missing_kind(self):
        g = Graph()
        dataset = URIRef("http://example.org/dataset")

        qm = BNode()
        g.add((qm, RDF.type, DQV.QualityMeasurement))
        g.add((qm, DQV.value, Literal("50.0", datatype=XSD.decimal)))
        g.add((qm, SDMXA.unitMeasure, QUDT.M))
        g.add((dataset, DQV.hasQualityMeasurement, qm))

        assert spatial_resolution_from_rdf(g.resource(dataset)) is None

    def test_parse_spatial_resolution_as_distance_missing_unit(self):
        g = Graph()
        dataset = URIRef("http://example.org/dataset")

        qm = BNode()
        g.add((qm, RDF.type, DQV.QualityMeasurement))
        g.add((qm, DQV.isMeasurementOf, GEODCAT.spatialResolutionAsDistance))
        g.add((qm, DQV.value, Literal("50.0", datatype=XSD.decimal)))
        g.add((dataset, DQV.hasQualityMeasurement, qm))

        assert spatial_resolution_from_rdf(g.resource(dataset)) is None

    def test_parse_spatial_resolution_as_distance_missing_value(self):
        g = Graph()
        dataset = URIRef("http://example.org/dataset")

        qm = BNode()
        g.add((qm, RDF.type, DQV.QualityMeasurement))
        g.add((qm, DQV.isMeasurementOf, GEODCAT.spatialResolutionAsDistance))
        g.add((qm, SDMXA.unitMeasure, QUDT.M))
        g.add((dataset, DQV.hasQualityMeasurement, qm))

        assert spatial_resolution_from_rdf(g.resource(dataset)) is None

    @pytest.mark.parametrize(
        "value, datatype, expected",
        [
            ("0.00004", None, "1/25000"),
            ("0.00004", XSD.string, "1/25000"),
            ("0.00004", XSD.decimal, "1/25000"),
            ("0.00004", XSD.double, "1/25000"),
            ("1", XSD.integer, "1"),  # unlikely here, but test it anyway
        ],
    )
    def test_parse_spatial_resolution_as_scale_datatype(self, value, datatype, expected):
        g = Graph()
        dataset = URIRef("http://example.org/dataset")

        qm = BNode()
        g.add((qm, RDF.type, DQV.QualityMeasurement))
        g.add((qm, DQV.isMeasurementOf, GEODCAT.spatialResolutionAsScale))
        g.add((qm, DQV.value, Literal(value, datatype=datatype)))
        g.add((dataset, DQV.hasQualityMeasurement, qm))

        assert spatial_resolution_from_rdf(g.resource(dataset)) == expected

    @pytest.mark.parametrize(
        "value, expected",
        [
            ("0.001", "1/1000"),
            ("0.0005", "1/2000"),
            ("0.0002", "1/5000"),
            ("0.0001", "1/10000"),
            ("0.00004", "1/25000"),
            ("0.00002", "1/50000"),
            ("0.0000125", "1/80000"),
            ("0.00001", "1/100000"),
            ("0.000005", "1/200000"),
            ("0.000004", "1/250000"),
            ("0.000002", "1/500000"),
            ("0.000001", "1/1000000"),
            ("0.0000001", "1/10000000"),
        ],
    )
    def test_parse_spatial_resolution_as_scale_common_scales(self, value, expected):
        g = Graph()
        dataset = URIRef("http://example.org/dataset")

        qm = BNode()
        g.add((qm, RDF.type, DQV.QualityMeasurement))
        g.add((qm, DQV.isMeasurementOf, GEODCAT.spatialResolutionAsScale))
        g.add((qm, DQV.value, Literal(value, datatype=XSD.double)))
        g.add((dataset, DQV.hasQualityMeasurement, qm))

        assert spatial_resolution_from_rdf(g.resource(dataset)) == expected

    def test_parse_spatial_resolution_as_scale_interval(self):
        g = Graph()
        dataset = URIRef("http://example.org/dataset")

        qm1 = BNode()
        g.add((qm1, RDF.type, DQV.QualityMeasurement))
        g.add((qm1, DQV.isMeasurementOf, GEODCAT.spatialResolutionAsScale))
        g.add((qm1, DQV.value, Literal("0.00004", datatype=XSD.decimal)))
        g.add((dataset, DQV.hasQualityMeasurement, qm1))

        qm2 = BNode()
        g.add((qm2, RDF.type, DQV.QualityMeasurement))
        g.add((qm2, DQV.isMeasurementOf, GEODCAT.spatialResolutionAsScale))
        g.add((qm2, DQV.value, Literal("0.00002", datatype=XSD.decimal)))
        g.add((dataset, DQV.hasQualityMeasurement, qm2))

        assert spatial_resolution_from_rdf(g.resource(dataset)) == "1/50000"

    def test_parse_spatial_resolution_as_scale_missing_kind(self):
        g = Graph()
        dataset = URIRef("http://example.org/dataset")

        qm = BNode()
        g.add((qm, RDF.type, DQV.QualityMeasurement))
        g.add((qm, DQV.value, Literal("0.00004", datatype=XSD.decimal)))
        g.add((dataset, DQV.hasQualityMeasurement, qm))

        assert spatial_resolution_from_rdf(g.resource(dataset)) is None

    def test_parse_spatial_resolution_as_scale_missing_value(self):
        g = Graph()
        dataset = URIRef("http://example.org/dataset")

        qm = BNode()
        g.add((qm, RDF.type, DQV.QualityMeasurement))
        g.add((qm, DQV.isMeasurementOf, GEODCAT.spatialResolutionAsScale))
        g.add((dataset, DQV.hasQualityMeasurement, qm))

        assert spatial_resolution_from_rdf(g.resource(dataset)) is None

    def test_parse_spatial_resolution_conflicting(self):
        g = Graph()
        dataset = URIRef("http://example.org/dataset")

        g.add((dataset, DCAT.spatialResolutionInMeters, Literal("1.0", datatype=XSD.decimal)))

        qm = BNode()
        g.add((qm, RDF.type, DQV.QualityMeasurement))
        g.add((qm, DQV.isMeasurementOf, GEODCAT.spatialResolutionAsScale))
        g.add((qm, DQV.value, Literal("0.00004", datatype=XSD.decimal)))
        g.add((dataset, DQV.hasQualityMeasurement, qm))

        # distance always win (arbitrary)
        assert spatial_resolution_from_rdf(g.resource(dataset)) == "1.0 m"

    def test_unicode(self):
        g = Graph()
        title = "ééé"
        description = "éééé"

        node = BNode()
        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCT.title, Literal(title)))
        g.add((node, DCT.description, Literal(description)))

        rnode = BNode()
        g.add((rnode, RDF.type, DCAT.Distribution))
        g.add((rnode, DCT.title, Literal(title)))
        g.add((rnode, DCT.description, Literal(description)))
        g.add((rnode, DCAT.downloadURL, URIRef(faker.uri())))
        g.add((node, DCAT.distribution, rnode))

        dataset = dataset_from_rdf(g)
        dataset.validate()
        assert dataset.title == title
        assert dataset.description == description

        resource = dataset.resources[0]
        assert resource.title == title
        assert resource.description == description

    def test_record_id_from_rdf_outer(self):
        """Check that a CatalogRecord node that is primaryTopic of a dataset is found and parsed"""
        node = BNode()
        g = Graph()

        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCT.title, Literal(faker.sentence())))

        primary_topic_node = BNode()
        g.add((primary_topic_node, RDF.type, DCAT.CatalogRecord))
        g.add((primary_topic_node, DCT.identifier, Literal("primary-topic-identifier")))
        g.add((primary_topic_node, FOAF.primaryTopic, node))

        assert record_id_from_rdf(g.resource(node)) == "primary-topic-identifier"

    def test_record_id_from_rdf_inner(self):
        """Check that a nested isPrimaryTopicOf of a dataset is found and parsed"""
        node = BNode()
        g = Graph()

        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCT.title, Literal(faker.sentence())))

        primary_topic_node = BNode()
        g.add((primary_topic_node, RDF.type, DCAT.CatalogRecord))
        g.add((primary_topic_node, DCT.identifier, Literal("primary-topic-identifier")))

        g.add((node, FOAF.isPrimaryTopicOf, primary_topic_node))

        assert record_id_from_rdf(g.resource(node)) == "primary-topic-identifier"

    def test_record_id_from_rdf_none(self):
        """A resource without any `CatalogRecord` primary topic has no record id."""
        g = Graph()

        node = BNode()
        g.add((node, RDF.type, DCAT.Dataset))

        assert record_id_from_rdf(g.resource(node)) is None

    def test_record_id_from_rdf_uriref(self):
        """A `URIRef`-valued `dct:identifier` is returned as-is."""
        g = Graph()

        node = BNode()
        g.add((node, RDF.type, DCAT.Dataset))

        primary_topic_node = BNode()
        g.add((primary_topic_node, DCT.identifier, URIRef("http://example.org/record")))
        g.add((primary_topic_node, FOAF.primaryTopic, node))

        assert record_id_from_rdf(g.resource(node)) == "http://example.org/record"

    def test_record_id_from_rdf_strip(self):
        """A string record id is stripped."""
        g = Graph()

        node = BNode()

        primary_topic_node = BNode()
        g.add((primary_topic_node, DCT.identifier, Literal(" abc-1234\n")))
        g.add((primary_topic_node, FOAF.primaryTopic, node))

        assert record_id_from_rdf(g.resource(node)) == "abc-1234"

    def test_record_id_from_rdf_urnuuid(self):
        """An `anyURI` record id with a `urn:uuid:` prefix returns the id stripped of its prefix."""
        g = Graph()

        node = BNode()

        primary_topic_node = BNode()
        g.add(
            (primary_topic_node, DCT.identifier, Literal("urn:uuid:abc-1234", datatype=XSD.anyURI))
        )
        g.add((primary_topic_node, FOAF.primaryTopic, node))

        assert record_id_from_rdf(g.resource(node)) == "abc-1234"

    def test_record_id_from_rdf_urnuuid_strip(self):
        """An `anyURI` record id with a `urn:uuid:` prefix is stripped before the prefix check."""
        g = Graph()

        node = BNode()

        primary_topic_node = BNode()
        g.add(
            (
                primary_topic_node,
                DCT.identifier,
                Literal(" urn:uuid:abc-1234\n", datatype=XSD.anyURI),
            )
        )
        g.add((primary_topic_node, FOAF.primaryTopic, node))

        assert record_id_from_rdf(g.resource(node)) == "abc-1234"

    def test_remote_url_from_rdf_urnuuid_iso191153(self):
        """
        Check that ISO-19115-3 records with a "urn:uuid" codeSpace return their ID *without* the codeSpace.
        See remote_url_from_rdf() for details.
        """
        g = Graph()

        node = BNode()
        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCT.title, Literal(faker.sentence())))

        primary_topic_node = BNode()
        g.add((primary_topic_node, RDF.type, DCAT.CatalogRecord))
        g.add(
            (
                primary_topic_node,
                DCT.identifier,
                Literal("urn:uuid:ff685ba4-587e-4bb3-bc87-eae919b56857", datatype=XSD.anyURI),
            )
        )
        g.add((primary_topic_node, FOAF.primaryTopic, node))

        remote_url = remote_url_from_rdf(g.resource(node), "http://example.com/dataset")
        assert remote_url == "http://example.com/dataset/ff685ba4-587e-4bb3-bc87-eae919b56857"

    def test_remote_url_from_rdf_urnuuid_iso19139(self):
        """
        Check that ISO-19139 records with a "urn:uuid" prefix return their ID *with* the prefix.
        See remote_url_from_rdf() for details.
        """
        g = Graph()

        node = BNode()
        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCT.title, Literal(faker.sentence())))

        primary_topic_node = BNode()
        g.add((primary_topic_node, RDF.type, DCAT.CatalogRecord))
        g.add(
            (
                primary_topic_node,
                DCT.identifier,
                Literal("urn:uuid:ff685ba4-587e-4bb3-bc87-eae919b56857", datatype=XSD.string),
            )
        )
        g.add((primary_topic_node, FOAF.primaryTopic, node))

        remote_url = remote_url_from_rdf(g.resource(node), "http://example.com/dataset")
        assert (
            remote_url == "http://example.com/dataset/urn:uuid:ff685ba4-587e-4bb3-bc87-eae919b56857"
        )

    def test_remote_url_from_rdf_falls_back_to_landing_page(self):
        """A resource without any `CatalogRecord` returns the landing page when available,
        independent of prefix."""
        g = Graph()

        landing = "https://example.com/landing"
        node = URIRef("https://id.example.com/ds-1")
        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCAT.landingPage, URIRef(landing)))

        assert remote_url_from_rdf(g.resource(node)) == landing
        assert remote_url_from_rdf(g.resource(node), "http://prefix.example.com/") == landing

    def test_remote_url_from_rdf_falls_back_to_identifier(self):
        """A resource with no record and no landing page returns the resource id, independent of
        prefix."""
        g = Graph()

        uriref = "https://id.example.com/ds-1"
        node = URIRef(uriref)
        g.add((node, RDF.type, DCAT.Dataset))

        assert remote_url_from_rdf(g.resource(node)) == uriref
        assert remote_url_from_rdf(g.resource(node), "http://prefix.example.com/dataset") == uriref

    def test_remote_url_from_rdf_nothing_valid(self):
        """A resource with nothing at all returns None."""
        g = Graph()

        node = BNode()
        g.add((node, RDF.type, DCAT.Dataset))

        assert remote_url_from_rdf(g.resource(node)) is None

    def test_rdf_value_with_preferred_language(self, app):
        """Check that rdf_value gets the Literal with preferred language if multiple exists"""

        app.config["DEFAULT_LANGUAGE"] = "es"

        node = BNode()
        g = Graph()

        g.add((node, RDF.type, DCAT.Dataset))
        g.add((node, DCT.title, Literal("Deutscher Titel", lang="de")))
        g.add((node, DCT.title, Literal("Titolo italiano ", lang="it")))
        g.add((node, DCT.title, Literal("Title in English", lang="en")))
        g.add((node, DCT.title, Literal("Título en español", lang="es")))
        g.add((node, DCT.title, Literal("中文标题", lang="zh")))

        value = default_lang_value(g.resource(node), DCT.title)
        assert value.language == "es"


class DatasetRdfViewsTest(PytestOnlyAPITestCase):
    def test_rdf_default_to_jsonld(self, client):
        dataset = DatasetFactory()
        expected = url_for("api.dataset_rdf_format", dataset=dataset.id, _format="json")
        response = client.get(url_for("api.dataset_rdf", dataset=dataset))
        assert_redirects(response, expected)

    def test_rdf_perform_content_negociation(self, client):
        dataset = DatasetFactory()
        expected = url_for("api.dataset_rdf_format", dataset=dataset.id, _format="xml")
        url = url_for("api.dataset_rdf", dataset=dataset)
        headers = {"accept": "application/xml"}
        response = client.get(url, headers=headers)
        assert_redirects(response, expected)

    def test_rdf_perform_content_negociation_response(self, client):
        """Check we have valid XML as output"""
        dataset = DatasetFactory()
        url = url_for("api.dataset_rdf", dataset=dataset)
        headers = {"accept": "application/xml"}
        response = client.get(url, headers=headers, follow_redirects=True)
        element = XML(response.data)
        assert element.tag == "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}RDF"

    def test_dataset_rdf_json_ld(self, client):
        dataset = DatasetFactory()
        for fmt in "json", "jsonld":
            url = url_for("api.dataset_rdf_format", dataset=dataset, _format=fmt)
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
    def test_dataset_rdf_formats(self, client, fmt, mime):
        dataset = DatasetFactory()
        url = url_for("api.dataset_rdf_format", dataset=dataset, _format=fmt)
        response = client.get(url, headers={"Accept": mime})
        assert200(response)
        assert response.content_type == mime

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
    def test_dont_fail_with_invalid_uri(self, client, fmt, mime):
        """Invalid URIs (with spaces or curly brackets) shouldn't make rdf export fail in any format"""
        invalid_uri_with_quote = 'https://test.org/dataset_with"quote"'
        invalid_uri_with_curly_bracket = 'http://opendata-sig.saintdenis.re/datasets/identifiant.kml?outSR={"latestWkid":2975,"wkid":2975}'
        invalid_uri_with_space = "https://catalogue.opendata-ligair.fr/geonetwork/srv/60678572-36e5-4e78-9af3-48f726670dfd fr-modelisation-sirane-vacarm_no2"
        dataset = DatasetFactory(
            resources=[
                ResourceFactory(url=invalid_uri_with_quote),
                ResourceFactory(url=invalid_uri_with_curly_bracket),
            ],
            harvest=HarvestDatasetMetadata(uri=invalid_uri_with_space),
        )

        url = url_for("api.dataset_rdf_format", dataset=dataset, _format=fmt)
        response = client.get(url, headers={"Accept": mime})
        assert200(response)

    @pytest.mark.parametrize(
        "fmt,mime",
        [
            ("n3", "text/n3"),
            ("nt", "application/n-triples"),
            ("ttl", "application/x-turtle"),
            ("trig", "application/trig"),
        ],
    )
    def test_invalid_uri_escape_in_n3_turtle_format(self, client, fmt, mime):
        """Invalid URIs (with spaces or curly brackets) should be escaped in N3/turtle formats"""
        invalid_uri_with_quote = 'https://test.org/dataset_with"quote"'
        invalid_uri_with_curly_bracket = 'http://opendata-sig.saintdenis.re/datasets/identifiant.kml?outSR={"latestWkid":2975,"wkid":2975}'
        invalid_uri_with_space = "https://catalogue.opendata-ligair.fr/geonetwork/srv/60678572-36e5-4e78-9af3-48f726670dfd fr-modelisation-sirane-vacarm_no2"
        dataset = DatasetFactory(
            resources=[
                ResourceFactory(url=invalid_uri_with_quote),
                ResourceFactory(url=invalid_uri_with_curly_bracket),
            ],
            harvest=HarvestDatasetMetadata(uri=invalid_uri_with_space),
        )

        url = url_for("api.dataset_rdf_format", dataset=dataset, _format=fmt)
        response = client.get(url, headers={"Accept": mime})
        assert200(response)
        assert "https://test.org/dataset_with%22quote%22" in response.text
        assert (
            "http://opendata-sig.saintdenis.re/datasets/identifiant.kml?outSR=%7B%22latestWkid%22:2975,%22wkid%22:2975%7D"
            in response.text
        )
        assert (
            "https://catalogue.opendata-ligair.fr/geonetwork/srv/60678572-36e5-4e78-9af3-48f726670dfd%20fr-modelisation-sirane-vacarm_no2"
            in response.text
        )


class DatasetToRdfUtilsTest(PytestOnlyDBTestCase):
    def test_rights_to_rdf_with_license_with_url_and_access_type_open(self, app):
        dataset = DatasetFactory(
            license=LicenseFactory(title="the license title", url="https://example.com/license"),
            access_type=AccessType.OPEN,
        )
        graph = Graph()
        rights = list(rights_to_rdf(dataset, graph))
        access_right = access_right_to_rdf(dataset, graph)
        license = license_to_rdf(dataset, graph)

        assert len(rights) == 0  # the license is exposed as DCT.license
        assert access_right and access_right.identifier == URIRef(AccessType.OPEN.url)
        assert license == URIRef("https://example.com/license")

    def test_license_to_rdf_with_skos_exact_match(self, app):
        dataset = DatasetFactory(
            license=LicenseFactory(
                title="the license title",
                url="https://example.com/license",
                skos_exact_match="http://publications.europa.eu/resource/authority/licence/CC_BY_4_0",
            ),
        )
        graph = Graph()
        license = license_to_rdf(dataset, graph)

        assert license == URIRef("https://example.com/license")
        assert (license, RDF.type, DCT.LicenseDocument) in graph
        assert (
            license,
            SKOS.exactMatch,
            URIRef("http://publications.europa.eu/resource/authority/licence/CC_BY_4_0"),
        ) in graph

    def test_license_to_rdf_with_skos_narrow_match(self, app):
        dataset = DatasetFactory(
            license=LicenseFactory(
                title="the license title",
                url="https://example.com/license",
                skos_narrow_match="http://publications.europa.eu/resource/authority/licence/CC_BY_4_0",
            ),
        )
        graph = Graph()
        license = license_to_rdf(dataset, graph)

        assert license == URIRef("https://example.com/license")
        assert (
            license,
            SKOS.narrowMatch,
            URIRef("http://publications.europa.eu/resource/authority/licence/CC_BY_4_0"),
        ) in graph

    def test_license_to_rdf_types_license_document_even_without_skos(self, app):
        """The license node is always typed dct:LicenseDocument (DCAT-AP 3.0 range of dct:license)"""
        dataset = DatasetFactory(
            license=LicenseFactory(title="the license title", url="https://example.com/license"),
        )
        graph = Graph()
        license = license_to_rdf(dataset, graph)

        assert license == URIRef("https://example.com/license")
        assert (license, RDF.type, DCT.LicenseDocument) in graph
        assert list(graph.triples((license, SKOS.exactMatch, None))) == []
        assert list(graph.triples((license, SKOS.narrowMatch, None))) == []

    def test_rights_to_rdf_with_license_without_url_and_access_type_open(self, app):
        license_without_url = LicenseFactory(url=None)
        dataset = DatasetFactory(license=license_without_url, access_type=AccessType.OPEN)
        graph = Graph()
        rights = list(rights_to_rdf(dataset, graph))
        access_right = access_right_to_rdf(dataset, graph)
        license = license_to_rdf(dataset, graph)

        assert len(rights) == 1
        assert rights[0] == Literal(license_without_url.title)
        assert access_right and access_right.identifier == URIRef(AccessType.OPEN.url)
        assert license is None

    def test_rights_to_rdf_with_access_type_restricted(self, app):
        dataset = DatasetFactory(license=None, access_type=AccessType.RESTRICTED)
        graph = Graph()
        rights = list(rights_to_rdf(dataset, graph))
        access_right = access_right_to_rdf(dataset, graph)

        assert len(rights) == 0
        assert access_right and access_right.identifier == URIRef(AccessType.RESTRICTED.url)

    def test_rights_to_rdf_with_access_type_restricted_and_reason_category(self, app):
        dataset = DatasetFactory(
            license=None,
            access_type=AccessType.RESTRICTED,
            access_type_reason_category=InspireLimitationCategory.PUBLIC_AUTHORITIES,
        )
        graph = Graph()
        rights = list(rights_to_rdf(dataset, graph))
        access_right = access_right_to_rdf(dataset, graph)

        assert len(rights) == 1
        assert rights[0].identifier == URIRef(InspireLimitationCategory.PUBLIC_AUTHORITIES.url)
        assert access_right and access_right.identifier == URIRef(AccessType.RESTRICTED.url)

    def test_rights_to_rdf_with_dataservice_access_type_reason_category(self, app):
        dataservice = DataserviceFactory(
            license=None,
            access_type=AccessType.RESTRICTED,
            access_type_reason_category=InspireLimitationCategory.PUBLIC_AUTHORITIES,
        )
        graph = Graph()
        rights = list(rights_to_rdf(dataservice, graph))

        assert len(rights) == 1
        assert rights[0].identifier == URIRef(InspireLimitationCategory.PUBLIC_AUTHORITIES.url)

    def test_add_legal_info_to_rdf_without_access_rights(self, app):
        """The helper does not emit dct:accessRights by default (resource-like nodes)"""
        dataset = DatasetFactory(
            license=LicenseFactory(
                title="the license title",
                url="https://example.com/license",
                skos_exact_match="http://publications.europa.eu/resource/authority/licence/CC_BY_4_0",
            ),
        )
        graph = Graph()
        node = graph.resource(BNode())
        add_legal_info_to_rdf(node, dataset, graph)

        assert node.value(DCT.license).identifier == URIRef("https://example.com/license")
        assert (
            node.value(DCT.license).identifier,
            RDF.type,
            DCT.LicenseDocument,
        ) in graph
        assert (
            node.value(DCT.license).identifier,
            SKOS.exactMatch,
            URIRef("http://publications.europa.eu/resource/authority/licence/CC_BY_4_0"),
        ) in graph
        # dct:accessRights is not emitted by default, even though the access type is set
        assert node.value(DCT.accessRights) is None

    def test_add_legal_info_to_rdf_with_access_rights(self, app):
        """dct:accessRights is emitted when with_access_rights=True (dataservice nodes)"""
        dataservice = DataserviceFactory(
            license=LicenseFactory(title="custom terms", url=None),
            access_type=AccessType.RESTRICTED,
        )
        graph = Graph()
        node = graph.resource(BNode())
        add_legal_info_to_rdf(node, dataservice, graph, with_access_rights=True)

        assert node.value(DCT.accessRights).identifier == URIRef(AccessType.RESTRICTED.url)
        assert node.value(DCT.license) is None
        assert node.value(DCT.rights) == Literal("custom terms")


class RdfToDatasetUtilsTest(PytestOnlyDBTestCase):
    @pytest.mark.parametrize(
        "xml, expected_licenses",
        [
            pytest.param(XML_RDF_TEMPLATE.format(xml_fragment=t[0]), t[1], id=t[2])
            for t in [
                (
                    """
                    <dct:license rdf:resource="https://www.etalab.gouv.fr/wp-content/uploads/2014/05/Licence_Ouverte.pdf"/>
                    """,
                    ["https://www.etalab.gouv.fr/wp-content/uploads/2014/05/Licence_Ouverte.pdf"],
                    "uri",
                ),
                (
                    """
                    <dct:license>
                      <dct:LicenseDocument rdf:about="https://www.etalab.gouv.fr/wp-content/uploads/2014/05/Licence_Ouverte.pdf"/>
                    </dct:license>
                    """,
                    ["https://www.etalab.gouv.fr/wp-content/uploads/2014/05/Licence_Ouverte.pdf"],
                    "uri_strict",
                ),
                (
                    """
                    <dct:license>
                      <dct:LicenseDocument rdf:about="https://www.etalab.gouv.fr/wp-content/uploads/2014/05/Licence_Ouverte.pdf"/>
                    </dct:license>
                    <dct:license>
                      <dct:LicenseDocument rdf:about="http://creativecommons.org/licenses/by-sa/3.0/"/>
                    </dct:license>
                    """,
                    [
                        "https://www.etalab.gouv.fr/wp-content/uploads/2014/05/Licence_Ouverte.pdf",
                        "http://creativecommons.org/licenses/by-sa/3.0/",
                    ],
                    "multiple",
                ),
                # degenerate cases
                (
                    """
                    <dct:license>License from value</dct:license>
                    """,
                    ["License from value"],
                    "lenient_value",
                ),
                (
                    """
                    <dct:license>
                      <rdf:Description>
                        <rdfs:label>License from label</rdfs:label>
                      </rdf:Description>
                    </dct:license>
                    """,
                    ["License from label"],
                    "lenient_label",
                ),
                (
                    """
                    <dct:license rdf:resource="http://inspire.ec.europa.eu/metadata-codelist/ConditionsApplyingToAccessAndUse/noConditionsApply">
                      License from value
                    </dct:license>
                    """,
                    [
                        "http://inspire.ec.europa.eu/metadata-codelist/ConditionsApplyingToAccessAndUse/noConditionsApply"
                    ],
                    "lenient_uri_wins",
                ),
                (
                    """
                       <dct:license rdf:resource="http://example.org/custom-license"/>
                    </rdf:Description>
                    <rdf:Description rdf:about="http://example.org/custom-license">
                       <rdfs:label>License from resource</rdfs:label>
                       <dct:description>A license specific to our organization</dct:description>
                    """,
                    ["License from resource"],
                    "lenient_label_wins",
                ),
            ]
        ],
    )
    def test_license_from_rdf(self, xml: str, expected_licenses: list[str]):
        graph = Graph()
        graph.parse(data=xml, format="xml")
        dataset = graph.resource(URIRef("http://example.org/dataset"))
        licenses = licenses_from_rdf(dataset)
        assert licenses == expected_licenses

    @pytest.mark.parametrize(
        "xml, expected_access_rights",
        [
            pytest.param(XML_RDF_TEMPLATE.format(xml_fragment=t[0]), t[1], id=t[2])
            for t in [
                (
                    """
                    <dct:accessRights rdf:resource="http://inspire.ec.europa.eu/metadata-codelist/LimitationsOnPublicAccess/noLimitations"/>
                    """,
                    [
                        "http://inspire.ec.europa.eu/metadata-codelist/LimitationsOnPublicAccess/noLimitations"
                    ],
                    "uri",
                ),
                (
                    """
                    <dct:accessRights>
                      <dct:RightsStatement rdf:about="http://inspire.ec.europa.eu/metadata-codelist/LimitationsOnPublicAccess/noLimitations"/>
                    </dct:accessRights>
                    """,
                    [
                        "http://inspire.ec.europa.eu/metadata-codelist/LimitationsOnPublicAccess/noLimitations"
                    ],
                    "uri_strict",
                ),
                (
                    """
                    <dct:accessRights>
                      <dct:RightsStatement>
                        <dct:description>Access rights from statement</dct:description>
                      </dct:RightsStatement>
                    </dct:accessRights>
                    """,
                    ["Access rights from statement"],
                    "text",
                ),
                (
                    """
                    <dct:accessRights>
                      <dct:RightsStatement>
                        <dct:description>Access rights 1</dct:description>
                      </dct:RightsStatement>
                    </dct:accessRights>
                    <dct:accessRights>
                      <dct:RightsStatement>
                        <dct:description>Access rights 2</dct:description>
                      </dct:RightsStatement>
                    </dct:accessRights>
                    """,
                    ["Access rights 1", "Access rights 2"],
                    "multiple",
                ),
                # degenerate cases
                (
                    """
                    <dct:accessRights>Access rights from value</dct:accessRights>
                    """,
                    ["Access rights from value"],
                    "lenient_value",
                ),
                (
                    """
                    <dct:accessRights>
                      <rdf:Description>
                        <rdfs:label>Access rights from label</rdfs:label>
                      </rdf:Description>
                    </dct:accessRights>
                    """,
                    ["Access rights from label"],
                    "lenient_label",
                ),
                (
                    """
                    <dct:accessRights rdf:resource="http://inspire.ec.europa.eu/metadata-codelist/LimitationsOnPublicAccess/noLimitations">
                      Access rights from value
                    </dct:accessRights>
                    """,
                    [
                        "http://inspire.ec.europa.eu/metadata-codelist/LimitationsOnPublicAccess/noLimitations"
                    ],
                    "lenient_uri_wins",
                ),
                (
                    """
                    <dct:accessRights>
                      <rdf:Description>
                        <dct:description>Access rights from description</dct:description>
                        <rdfs:label>Access rights from label</rdfs:label>
                      </rdf:Description>
                    </dct:accessRights>
                    """,
                    ["Access rights from label"],
                    "lenient_label_wins",
                ),
            ]
        ],
    )
    def test_access_rights_from_rdf(self, xml: str, expected_access_rights: list[str]):
        graph = Graph()
        graph.parse(data=xml, format="xml")
        dataset = graph.resource(URIRef("http://example.org/dataset"))
        access_rights = access_rights_from_rdf(dataset)
        assert access_rights == expected_access_rights

    @pytest.mark.parametrize(
        "xml, expected_rights",
        [
            pytest.param(XML_RDF_TEMPLATE.format(xml_fragment=t[0]), t[1], id=t[2])
            for t in [
                (
                    """
                    <dct:rights>
                      <rdf:RightsStatement>
                        <dct:description>Rights from statement</dct:description>
                      </rdf:RightsStatement>
                    </dct:rights>
                    """,
                    ["Rights from statement"],
                    "text",
                ),
                (
                    """
                    <dct:rights>
                      <rdf:RightsStatement>
                        <dct:description>Rights 1</dct:description>
                      </rdf:RightsStatement>
                    </dct:rights>
                    <dct:rights>
                      <rdf:RightsStatement>
                        <dct:description>Rights 2</dct:description>
                      </rdf:RightsStatement>
                    </dct:rights>
                    """,
                    ["Rights 1", "Rights 2"],
                    "multiple",
                ),
                # degenerate cases
                (
                    """
                    <dct:rights>Rights from value</dct:rights>
                    """,
                    ["Rights from value"],
                    "lenient_value",
                ),
                (
                    """
                    <dct:rights>
                       <rdf:Description>
                          <rdfs:label>Rights from label</rdfs:label>
                       </rdf:Description>
                    </dct:rights>
                    """,
                    ["Rights from label"],
                    "lenient_label",
                ),
                (
                    """
                    <dct:rights>
                      <rdf:Description>
                        <dct:description>Rights from description</dct:description>
                        <rdfs:label>Rights from label</rdfs:label>
                      </rdf:Description>
                    </dct:rights>
                    """,
                    ["Rights from label"],
                    "lenient_label_wins",
                ),
            ]
        ],
    )
    def test_rights_from_rdf(self, xml: str, expected_rights: list[str]):
        graph = Graph()
        graph.parse(data=xml, format="xml")
        dataset = graph.resource(URIRef("http://example.org/dataset"))
        rights = rights_from_rdf(dataset)
        assert rights == expected_rights

    @pytest.mark.parametrize(
        "inspire_support, input_strings, expected_category",
        argvalues(
            (
                True,
                [
                    "http://inspire.ec.europa.eu/metadata-codelist/LimitationsOnPublicAccess/INSPIRE_Directive_Article13_1b"
                ],
                InspireLimitationCategory.INTERNATIONAL_RELATIONS,
                "single_inspire_restriction",
            ),
            (
                True,
                [
                    "L124-5-II-1 du code de l'environnement (Directive 2007/2/CE (INSPIRE), Article 13.1.b)",
                    "L124-5-II-2 du code de l'environnement (Directive 2007/2/CE (INSPIRE), Article 13.1.c)",
                ],
                InspireLimitationCategory.INTERNATIONAL_RELATIONS,
                "multiple_inspire_restrictions",
            ),
            (
                True,
                ["Pas de restriction d'accès public selon INSPIRE"],
                None,
                "inspire_no_restriction",
            ),
            (
                True,
                ["Some unknown rights"],
                None,
                "unknown_rights",
            ),
            (
                # don't detect a valid restriction when INSPIRE_SUPPORT is disabled
                False,
                [
                    "L124-5-II-1 du code de l'environnement (Directive 2007/2/CE (INSPIRE), Article 13.1.b)"
                ],
                None,
                "inspire_off",
            ),
        ),
    )
    def test_inspire_category(self, app, inspire_support, input_strings, expected_category):
        app.config["INSPIRE_SUPPORT"] = inspire_support
        app.config["DEFAULT_COUNTRY_CODE"] = "fr"

        category = inspire_category_from_rights(input_strings)

        assert category is expected_category

    @pytest.mark.parametrize(
        "xml, expected_provenances",
        [
            pytest.param(XML_RDF_TEMPLATE.format(xml_fragment=t[0]), t[1], id=t[2])
            for t in [
                # Old DCAT* specs
                (
                    """
                    <dct:provenance>
                       <dct:ProvenanceStatement>
                          <rdfs:label>Provenance from label</rdfs:label>
                       </dct:ProvenanceStatement>
                    </dct:provenance>
                    """,
                    ["Provenance from label"],
                    "label",
                ),
                # New DCAT* specs
                (
                    """
                    <dct:provenance>
                       <dct:ProvenanceStatement>
                          <dct:description>Provenance from description</dct:description>
                       </dct:ProvenanceStatement>
                    </dct:provenance>
                    """,
                    ["Provenance from description"],
                    "description",
                ),
                (
                    """
                    <dct:provenance>
                       <dct:ProvenanceStatement>
                          <dct:description>Statement 1</dct:description>
                       </dct:ProvenanceStatement>
                    </dct:provenance>
                    <dct:provenance>
                       <dct:ProvenanceStatement>
                          <dct:description>Statement 2</dct:description>
                       </dct:ProvenanceStatement>
                    </dct:provenance>
                    """,
                    ["Statement 1", "Statement 2"],
                    "multiple",
                ),
                # Supported theoretical(?) cases
                (
                    """
                    <dct:provenance>Provenance from value</dct:provenance>
                    """,
                    ["Provenance from value"],
                    "value",
                ),
                (
                    """
                       <dct:provenance rdf:resource="http://example.org/provenance"/>
                    </rdf:Description>
                    <rdf:Description rdf:about="http://example.org/provenance">
                       <dct:description>Provenance from separate resource</dct:description>
                    """,
                    ["Provenance from separate resource"],
                    "resource",
                ),
            ]
        ],
    )
    def test_provenances_from_rdf(self, xml: str, expected_provenances: list[str]):
        graph = Graph()
        graph.parse(data=xml, format="xml")
        dataset = graph.resource(URIRef("http://example.org/dataset"))
        provenances = provenances_from_rdf(dataset)
        assert provenances == expected_provenances

    @pytest.mark.parametrize(
        "xml, expected_format",
        [
            pytest.param(XML_RDF_TEMPLATE.format(xml_fragment=t[0]), t[1], id=t[2])
            for t in [
                (  # DCAT* and GeoDCAT-AP for distributions other than services
                    """
                    <dcat:distribution>
                       <dcat:Distribution>
                          <dct:title xml:lang="fr">Accès au téléchargement des données</dct:title>
                          <dcat:accessURL rdf:resource="https://telechargement-test.open-datara.fr/download/e4e022e0-bb65-402c-82f1-131c2dfee7a7"/>
                          <dct:format>
                             <dct:MediaType rdf:about="http://publications.europa.eu/resource/authority/file-type/ZIP"/>
                          </dct:format>
                       </dcat:Distribution>
                    </dcat:distribution>
                    """,
                    "zip",
                    "dct:format",
                ),
                (  # DCAT* and older GeoDCAT-AP for service distributions
                    """
                    <dcat:distribution>
                       <dcat:Distribution>
                          <dct:title>IFR_GRA_HAL_R_NOU</dct:title>
                          <dcat:accessURL rdf:resource="https://sextant.ifremer.fr/services/wms/granulats_marins"/>
                          <dcat:accessService>
                             <rdf:Description>
                                <rdf:type rdf:resource="http://www.w3.org/ns/dcat#DataService"/>
                                <dct:title>IFR_GRA_HAL_R_NOU</dct:title>
                                <dcat:endpointURL rdf:resource="https://sextant.ifremer.fr/services/wms/granulats_marins"/>
                                <dct:conformsTo>
                                   <dct:Standard rdf:about="http://www.opengeospatial.org/standards/wms"/>
                                </dct:conformsTo>
                             </rdf:Description>
                          </dcat:accessService>
                       </dcat:Distribution>
                    </dcat:distribution>
                    """,
                    "wms",
                    "dct:conformsTo",
                ),
                (  # GeoDCAT-AP 3+ for service distributions
                    """
                    <dcat:distribution>
                       <dcat:Distribution>
                          <dct:title>habitat:eco_atl_n2000_carte_habitats_simplifies_version2_ofb_pol_3857</dct:title>
                          <dcat:accessService rdf:parseType="Resource">
                             <rdf:type rdf:resource="http://www.w3.org/ns/dcat#DataService"/>
                             <dct:title>habitat:eco_atl_n2000_carte_habitats_simplifies_version2_ofb_pol_3857</dct:title>
                             <dcat:endpointURL rdf:resource="https://wxs.ofb.fr/geoserver/habitat/ows"/>
                             <geodcatap:serviceProtocol>
                                <dct:Standard rdf:about="http://www.opengeospatial.org/standards/wfs"/>
                             </geodcatap:serviceProtocol>
                          </dcat:accessService>
                          <dcat:accessURL rdf:resource="https://wxs.ofb.fr/geoserver/habitat/ows?version=2.0.0&amp;service=WFS&amp;request=GetCapabilities"/>
                          <dct:format>
                             <dct:MediaType>
                                <rdfs:label>OGC:OWS-C</rdfs:label>
                             </dct:MediaType>
                          </dct:format>
                       </dcat:Distribution>
                    </dcat:distribution>
                    """,
                    "wfs",
                    "geodcatap:serviceProtocol",
                ),
            ]
        ],
    )
    def test_format_from_rdf(self, xml: str, expected_format: str):
        graph = Graph()
        graph.parse(data=xml, format="xml")
        distribution = graph.value(predicate=RDF.type, object=DCAT.Distribution)
        resource = graph.resource(distribution)
        format = format_from_rdf(resource)
        assert format == expected_format


class DcatHelpersTest:
    def test_set_dcat_extra(self):
        dataset = Dataset()

        # assign
        set_dcat_extra(dataset, "foo", "aa")
        assert dataset.extras["dcat"]["foo"] == "aa"

        # override
        set_dcat_extra(dataset, "foo", "bb")
        assert dataset.extras["dcat"]["foo"] == "bb"

        # extend
        set_dcat_extra(dataset, "bar", "cc")
        assert dataset.extras["dcat"]["foo"] == "bb"
        assert dataset.extras["dcat"]["bar"] == "cc"

        # list type
        set_dcat_extra(dataset, "foo", ["aa", "bb"])
        assert dataset.extras["dcat"]["foo"] == ["aa", "bb"]
        set_dcat_extra(dataset, "foo", ["aa"])
        assert dataset.extras["dcat"]["foo"] == ["aa"]  # != "aa"

        # set type
        set_dcat_extra(dataset, "foo", {"aa", "bb"})
        val = dataset.extras["dcat"]["foo"]
        assert isinstance(val, list)
        assert sorted(val) == ["aa", "bb"]

        # uriref
        set_dcat_extra(dataset, DCT.accessRights, "xx")
        assert dataset.extras["dcat"]["accessRights"] == "xx"

        # empty
        set_dcat_extra(dataset, "foo", "")
        assert dataset.extras["dcat"]["foo"] == ""
        set_dcat_extra(dataset, "foo", [])
        assert dataset.extras["dcat"]["foo"] == []

    def test_get_dcat_extra(self):
        dataset = Dataset()

        # missing
        assert get_dcat_extra(dataset, "missing") is None

        # str
        set_dcat_extra(dataset, DCT.accessRights, "xx")
        assert get_dcat_extra(dataset, DCT.accessRights) == "xx"
        assert get_dcat_extra(dataset, "accessRights") == "xx"

        # list
        set_dcat_extra(dataset, "foo", ["aa", "bb"])
        assert get_dcat_extra(dataset, "foo") == ["aa", "bb"]

        # set
        set_dcat_extra(dataset, "foo", {"aa", "bb"})
        val = get_dcat_extra(dataset, "foo")
        assert isinstance(val, list)
        assert sorted(val) == ["aa", "bb"]

        # empty
        set_dcat_extra(dataset, "foo", "")
        assert get_dcat_extra(dataset, "foo") == ""
        set_dcat_extra(dataset, "foo", [])
        assert get_dcat_extra(dataset, "foo") == []

    def test_unset_dcat_extra_removes_empty_dict(self):
        dataset = Dataset()

        set_dcat_extra(dataset, "foo", "aa")
        set_dcat_extra(dataset, "bar", "bb")

        # Unsetting one key keeps the remaining dcat extras.
        unset_dcat_extra(dataset, "foo")
        assert dataset.extras["dcat"]["bar"] == "bb"
        assert "foo" not in dataset.extras["dcat"]

        # Unsetting the last key removes the whole `dcat` dict.
        unset_dcat_extra(dataset, "bar")
        assert "dcat" not in dataset.extras

        # Unsetting a missing key on a dict without dcat extras is a no-op.
        unset_dcat_extra(dataset, "missing")
        assert "dcat" not in dataset.extras

    def test_get_unanimous_dcat_extra(self):
        r1 = Resource(extras={"dcat": {"accessRights": "aa"}})
        r2 = Resource(extras={"dcat": {"accessRights": "aa"}})
        r3 = Resource(extras={"dcat": {"accessRights": "bb"}})
        r4 = Resource(extras={"dcat": {}})
        r5 = Resource()

        assert get_unanimous_dcat_extra([r1, r2], "accessRights") == "aa"
        assert get_unanimous_dcat_extra([r1, r2], DCT.accessRights) == "aa"

        assert get_unanimous_dcat_extra([r1, r3], DCT.accessRights) is None
        assert get_unanimous_dcat_extra([r1, r4], DCT.accessRights) is None
        assert get_unanimous_dcat_extra([r1, r5], DCT.accessRights) is None
        assert get_unanimous_dcat_extra([r4, r5], DCT.accessRights) is None

        assert get_unanimous_dcat_extra([], DCT.accessRights) is None
        assert get_unanimous_dcat_extra([r1, r2], "foo") is None
