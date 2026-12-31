from datetime import datetime

import pytest
from lxml import etree

from udata.core.dataset.factories import LicenseFactory, ResourceFactory
from udata.harvest.backends.maaf import XML_PARSER, MaafBackend
from udata.harvest.exceptions import HarvestValidationError
from udata.models import Dataset
from udata.tests.api import PytestOnlyDBTestCase

from .. import actions
from .factories import HarvestSourceFactory

MAAF_XML = """<?xml version="1.0" encoding="UTF-8"?>
{doctype}
<ETALAB>
    <metadata>
        <author>Service de publication des données ouvertes</author>
        <author_email/>
        <extras>
            <key>Quartier</key>
            <value>SIAL</value>
        </extras>
        <frequency>annuelle</frequency>
        <groups/>
        <id>MINAGRI-SIAL-EPHY-Test</id>
        <license_id>fr-lo</license_id>
        <maintainer/>
        <maintainer_email/>
        <notes>{notes}</notes>
        <organization>Ministère de l’Agriculture</organization>
        <private>0</private>
        {resources}
        <state>active</state>
        <supplier>Ministère de l’Agriculture</supplier>
        <tags>test</tags>
        <temporal_coverage_from/>
        <temporal_coverage_to/>
        <territorial_coverage>
            <territorial_coverage_code>country/fr</territorial_coverage_code>
            <territorial_coverage_granularity>france</territorial_coverage_granularity>
        </territorial_coverage>
        <title>Test</title>
    </metadata>
</ETALAB>
"""

RESOURCE_XML = """<resources>
            <description>Données brutes</description>
            <format>{format}</format>
            <last_modified>{last_modified}</last_modified>
            <name>{name}</name>
            <url>{url}</url>
        </resources>"""

SOURCE_URL = "https://fichiers-publics.agriculture.gouv.fr/etalab/"
CSV_URL = f"{SOURCE_URL}test.csv"
PDF_URL = f"{SOURCE_URL}test.pdf"

SECRET = "s3cr3t-content-that-must-not-leak"


def build_xml(doctype="", notes="A description", urls=(CSV_URL,), last_modified="2018-10-22"):
    """Build a MAAF descriptor as bytes, the way the backend receives it over HTTP."""
    resources = "\n".join(
        RESOURCE_XML.format(
            format=url.rsplit(".", 1)[1],
            last_modified=last_modified,
            name=url.rsplit("/", 1)[1],
            url=url,
        )
        for url in urls
    )
    return MAAF_XML.format(doctype=doctype, notes=notes, resources=resources).encode("utf-8")


def mock_source(rmock, urls, last_modified="2018-10-22"):
    """Serve the source index, listing a single descriptor that publishes `urls`."""
    rmock.get(
        SOURCE_URL,
        text='<ul><li><a href="../">Parent</a></li><li><a href="test.xml">test.xml</a></li></ul>',
    )
    rmock.get(f"{SOURCE_URL}test.xml", content=build_xml(urls=urls, last_modified=last_modified))


@pytest.fixture
def secret_file(tmp_path):
    path = tmp_path / "secret.txt"
    path.write_text(SECRET)
    return path


@pytest.fixture
def exfiltrating_dtd(tmp_path, secret_file):
    """A DTD wrapping a local file into a general entity, the second stage of an XXE.

    The attacker plants it on the server filesystem (e.g. as a community resource) so
    that it can be referenced with `file://`, since the parser refuses network access.
    """
    path = tmp_path / "payload.dtd"
    path.write_text(
        f'<!ENTITY % target SYSTEM "file://{secret_file}">\n'
        "<!ENTITY % wrapper \"<!ENTITY leak '%target;'>\">\n"
        "%wrapper;\n"
    )
    return path


class MaafBackendTest(PytestOnlyDBTestCase):
    def test_parse_xml(self):
        metadata = MaafBackend(HarvestSourceFactory()).parse_xml(build_xml())["metadata"]

        assert metadata["notes"] == "A description"
        assert metadata["id"] == "MINAGRI-SIAL-EPHY-Test"

    def test_parse_xml_rejects_dtd(self, exfiltrating_dtd):
        """A harvested descriptor must not be able to read the server filesystem."""
        backend = MaafBackend(HarvestSourceFactory())
        doctype = (
            f'<!DOCTYPE ETALAB [\n  <!ENTITY % remote SYSTEM "file://{exfiltrating_dtd}">\n'
            "  %remote;\n]>"
        )

        with pytest.raises(HarvestValidationError) as excinfo:
            backend.parse_xml(build_xml(doctype=doctype, notes="&leak;"))

        assert SECRET not in str(excinfo.value)


@pytest.mark.options(HARVESTER_BACKENDS=["maaf"])
class MaafResourcesTest(PytestOnlyDBTestCase):
    @pytest.fixture(autouse=True)
    def license(self):
        return LicenseFactory(id="fr-lo")

    def test_reharvest_keeps_the_resources(self, rmock):
        source = HarvestSourceFactory(backend="maaf", url=SOURCE_URL)
        mock_source(rmock, [CSV_URL, PDF_URL])
        actions.run(source)
        ids = [resource.id for resource in Dataset.objects.get().resources]
        assert len(ids) == 2

        actions.run(source)

        resources = Dataset.objects.get().resources
        assert [resource.id for resource in resources] == ids
        assert all(resource.harvest for resource in resources)

    def test_the_date_of_the_descriptor_wins_over_the_analysis(self, rmock):
        source = HarvestSourceFactory(backend="maaf", url=SOURCE_URL)
        mock_source(rmock, [CSV_URL])
        actions.run(source)
        dataset = Dataset.objects.get()
        dataset.resources[0].extras["analysis:last-modified-at"] = "2026-12-30T03:25:23+00:00"
        dataset.save()

        actions.run(source)

        resource = Dataset.objects.get().resources[0]
        assert resource.harvest.modified_at == datetime(2018, 10, 22)
        assert resource.last_modified == datetime(2018, 10, 22)

    @pytest.mark.parametrize("last_modified", ["2999-01-01", "not a date"])
    def test_an_unusable_date_is_ignored(self, rmock, last_modified):
        source = HarvestSourceFactory(backend="maaf", url=SOURCE_URL)
        mock_source(rmock, [CSV_URL], last_modified=last_modified)

        actions.run(source)

        resource = Dataset.objects.get().resources[0]
        assert resource.url == CSV_URL
        assert resource.harvest.modified_at is None

    def test_the_checksum_file_is_downloaded_once(self, rmock):
        source = HarvestSourceFactory(backend="maaf", url=SOURCE_URL)
        cle_url = f"{SOURCE_URL}test.cle"
        checksum = "a" * 64
        mock_source(rmock, [CSV_URL, f"{SOURCE_URL}other.csv", PDF_URL, cle_url])
        cle = rmock.get(cle_url, text=checksum)

        actions.run(source)

        csv, other_csv, pdf = Dataset.objects.get().resources
        assert csv.checksum.value == checksum
        assert other_csv.checksum.value == checksum
        assert pdf.checksum is None
        assert cle.call_count == 1

    def test_reharvest_updates_a_resource_without_harvest_metadata(self, rmock):
        """The resources harvested before the backend set `harvest` are found by their url too."""
        source = HarvestSourceFactory(backend="maaf", url=SOURCE_URL)
        mock_source(rmock, [CSV_URL])
        actions.run(source)
        dataset = Dataset.objects.get()
        known = dataset.resources[0]
        known.harvest = None
        known.title = "Previous title"
        dataset.save()

        actions.run(source)

        resources = Dataset.objects.get().resources
        assert [resource.id for resource in resources] == [known.id]
        assert resources[0].title == "test.csv"
        assert resources[0].harvest

    def test_reharvest_drops_what_the_source_no_longer_publishes_and_keeps_the_rest(self, rmock):
        source = HarvestSourceFactory(backend="maaf", url=SOURCE_URL)
        mock_source(rmock, [CSV_URL])
        actions.run(source)
        dataset = Dataset.objects.get()
        added = ResourceFactory()
        dataset.resources.append(added)
        dataset.save()

        mock_source(rmock, [PDF_URL])
        actions.run(source)

        resources = Dataset.objects.get().resources
        assert [resource.url for resource in resources] == [added.url, PDF_URL]
        assert resources[0].id == added.id


class XmlParserTest:
    """The hardened parser is the actual guard: it holds even without the DTD check.

    lxml's default parser blocks general external entities but not parameter entities
    declared in the internal subset, which are enough to smuggle a local file in.
    """

    def test_does_not_resolve_external_general_entity(self, secret_file):
        xml = (
            f'<!DOCTYPE root [<!ENTITY leak SYSTEM "file://{secret_file}">]><root>&leak;</root>'
        ).encode()

        root = etree.fromstring(xml, parser=XML_PARSER)

        assert SECRET not in etree.tostring(root, encoding="unicode")

    def test_does_not_resolve_external_parameter_entity(self, exfiltrating_dtd):
        xml = (
            f'<!DOCTYPE root [<!ENTITY % remote SYSTEM "file://{exfiltrating_dtd}"> %remote;]>'
            "<root>&leak;</root>"
        ).encode()

        root = etree.fromstring(xml, parser=XML_PARSER)

        assert SECRET not in etree.tostring(root, encoding="unicode")
