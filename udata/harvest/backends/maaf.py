import logging
import os
import re
from collections import OrderedDict
from datetime import UTC, datetime
from urllib.parse import urljoin

from lxml import etree, html
from typing_extensions import override
from voluptuous import All, Any, In, Length, Lower, Optional, Schema

from udata.core.dataset.constants import UpdateFrequency
from udata.core.dataset.models import Dataset, HarvestResourceMetadata
from udata.harvest.backends import BaseBackend
from udata.harvest.exceptions import HarvestValidationError
from udata.harvest.filters import (
    boolean,
    email,
    force_list,
    is_url,
    normalize_string,
    normalize_tag,
    taglist,
)
from udata.harvest.models import HarvestItem
from udata.models import Checksum, License, Resource, SpatialCoverage
from udata.mongo.datetime_fields import DateRange
from udata.utils import get_by, safe_harvest_datetime

log = logging.getLogger(__name__)

GRANULARITIES = {
    "commune": "fr/town",
    "france": "country",
    "pays": "country",
}

RE_NAME = re.compile(r"(\{(?P<url>.+)\})?(?P<name>.+)$")

ZONES = {
    "country/fr": "country/fr",
    "country/monde": "country-group/world",
}


FREQUENCIES = {
    "ponctuelle": UpdateFrequency.PUNCTUAL,
    "temps réel": UpdateFrequency.CONTINUOUS,
    "quotidienne": UpdateFrequency.DAILY,
    "hebdomadaire": UpdateFrequency.WEEKLY,
    "bimensuelle": UpdateFrequency.SEMIMONTHLY,
    "mensuelle": UpdateFrequency.MONTHLY,
    "bimestrielle": UpdateFrequency.BIMONTHLY,
    "trimestrielle": UpdateFrequency.QUARTERLY,
    "semestrielle": UpdateFrequency.SEMIANNUAL,
    "annuelle": UpdateFrequency.ANNUAL,
    "triennale": UpdateFrequency.TRIENNIAL,
    "quinquennale": UpdateFrequency.QUINQUENNIAL,
    "aucune": UpdateFrequency.UNKNOWN,
}

XSD_PATH = os.path.join(os.path.dirname(__file__), "maaf.xsd")

# Descriptors come from a remote, user-supplied URL: entities must never be resolved.
# Relying on lxml's defaults is not enough, they only block *general* external entities:
# a parameter entity declared in the internal subset used to be fetched anyway, which is
# enough to read a local file and smuggle its content back into the document (XXE).
XML_PARSER = etree.XMLParser(
    resolve_entities=False, load_dtd=False, no_network=True, huge_tree=False
)

SSL_COMMENT = """
Le site exposant les données est protégé par un certificat délivré par
l'IGC/A (IGC officielle de l'État).
Une exception de sécurité peut apparaître si votre navigateur ne reconnait
pas cette autorité :
vous trouverez  la procédure à suivre pour éviter une telle alerte
à l'adresse :
http://www.ssi.gouv.fr/fr/anssi/services-securises/igc-a/\
modalites-de-verification-du-certificat-de-l-igc-a-rsa-4096.html
"""

schema = Schema(
    {
        Optional("digest"): All(str, Length(min=1)),
        "metadata": {
            "author": str,
            "author_email": Any(All(str, email), None),
            "extras": [{"key": str, "value": str}],
            "frequency": All(Lower, In(FREQUENCIES.keys())),
            "groups": Any(None, All(Lower, "agriculture et alimentation")),
            "id": str,
            "license_id": Any("fr-lo"),
            "maintainer": Any(str, None),
            "maintainer_email": Any(All(str, email), None),
            "notes": All(str, normalize_string),
            "organization": str,
            "private": boolean,
            "resources": All(
                force_list,
                [
                    {
                        "name": str,
                        "description": All(str, normalize_string),
                        "format": All(str, Lower, Any("cle", "csv", "pdf", "txt")),
                        # Parsed in `process_dataset`: here, a bad date would reject the dataset.
                        Optional("last_modified"): str,
                        "url": All(str, is_url(full=True)),
                    }
                ],
            ),
            "state": Any(str, None),
            "supplier": str,
            "tags": All(str, taglist),
            "temporal_coverage_from": None,
            "temporal_coverage_to": None,
            "territorial_coverage": {
                "territorial_coverage_code": All(str, Lower, In(ZONES.keys())),
                "territorial_coverage_granularity": All(str, Lower, In(GRANULARITIES.keys())),
            },
            "title": str,
        },
    },
    required=True,
    extra=True,
)


LIST_KEYS = "extras", "resources"


def extract(element):
    lst = [r for r in map(dictize, element) if isinstance(r[0], str)]
    for key in LIST_KEYS:
        values = [v for k, v in [r for r in lst if r[0] == key]]
        if values:
            lst = [r for r in lst if r[0] != key] + [(key, values)]
    return lst


def dictize(element):
    return element.tag, OrderedDict(extract(element)) or element.text


class MaafBackend(BaseBackend):
    name = "maaf"
    display_name = "MAAF"
    verify_ssl = False

    @override
    def inner_harvest(self):
        """Parse the index pages HTML to find link to dataset descriptors"""
        directories = [self.source.url]
        while directories:
            directory = directories.pop(0)
            response = self.get(directory)
            root = html.fromstring(response.text)
            for link in root.xpath("//ul/li/a")[1:]:  # Skip parent directory.
                href = link.get("href")
                if href.endswith("/"):
                    directories.append(urljoin(directory, href))
                elif href.lower().endswith(".xml"):
                    # We use the URL as `remote_id` for now, we'll be replace at
                    # the beginning of the process
                    self.process_item(urljoin(directory, href), self.process_dataset)
                else:
                    log.debug("Skip %s", href)

    def process_dataset(self, harvest_item: HarvestItem) -> Dataset:
        response = self.get(harvest_item.remote_id)
        xml = self.parse_xml(response.content)
        metadata = xml["metadata"]

        # Replace the `remote_id` from the URL to `id`.
        harvest_item.remote_id = metadata["id"]
        dataset = self.get_item(harvest_item.remote_id, Dataset)

        dataset.title = metadata["title"]
        dataset.frequency = FREQUENCIES.get(metadata["frequency"], UpdateFrequency.UNKNOWN)
        dataset.description = metadata["notes"]
        dataset.private = metadata["private"]
        dataset.tags = sorted({normalize_tag(t) for t in metadata["tags"] if normalize_tag(t)})

        if metadata.get("license_id"):
            dataset.license = License.objects.get(id=metadata["license_id"])

        if metadata.get("temporal_coverage_from") and metadata.get("temporal_coverage_to"):
            dataset.temporal_coverage = DateRange(
                start=metadata["temporal_coverage_from"], end=metadata["temporal_coverage_to"]
            )

        if metadata.get("territorial_coverage_code") or metadata.get(
            "territorial_coverage_granularity"
        ):
            dataset.spatial = SpatialCoverage()

            if metadata.get("territorial_coverage_granularity"):
                dataset.spatial.granularity = GRANULARITIES.get(
                    metadata["territorial_coverage_granularity"]
                )

            if metadata.get("territorial_coverage_code"):
                dataset.spatial.zones = [ZONES[metadata["territorial_coverage_code"]]]

        cle = get_by(metadata["resources"], format="cle")
        sha256 = self.get(cle["url"]).text if cle else None
        # The descriptors give their resources no id: a harvested resource is found by its url.
        published = set()
        for row in metadata["resources"]:
            if row["format"] == "cle":
                continue
            resource = get_by(dataset.resources, url=row["url"])
            if not resource:
                resource = Resource()
                dataset.resources.append(resource)
            if not resource.harvest:
                resource.harvest = HarvestResourceMetadata()
            resource.title = row["name"]
            resource.description = (row["description"] + "\n\n" + SSL_COMMENT).strip()
            resource.filetype = "remote"
            resource.url = row["url"]
            resource.format = row["format"]
            resource.checksum = (
                Checksum(type="sha256", value=sha256)
                if resource.format == "csv" and sha256
                else None
            )
            resource.harvest.modified_at = safe_harvest_datetime(
                row.get("last_modified"), "last_modified (resource)", refuse_future=True
            )
            resource.harvest.last_update = datetime.now(UTC)
            published.add(resource.id)
        # A harvested resource the source no longer publishes is removed, as is one whose url
        # changed (it comes back under a new id): without ids, the two cannot be told apart.
        # Resources without `harvest` stay.
        dataset.resources = [r for r in dataset.resources if not r.harvest or r.id in published]

        if metadata.get("author"):
            dataset.extras["author"] = metadata["author"]
        if metadata.get("author_email"):
            dataset.extras["author_email"] = metadata["author_email"]
        if metadata.get("maintainer"):
            dataset.extras["maintainer"] = metadata["maintainer"]
        if metadata.get("maintainer_email"):
            dataset.extras["maintainer_email"] = metadata["maintainer_email"]
        for extra in metadata["extras"]:
            dataset.extras[extra["key"]] = extra["value"]

        return dataset

    def parse_xml(self, xml):
        root = etree.fromstring(xml, parser=XML_PARSER)
        # MAAF descriptors have no DTD: refuse the ones that do rather than import a descriptor
        # silently stripped of its optional fields. `extract` drops unresolved entity references,
        # and the optional fields of `schema` accept the resulting None without complaining.
        if root.getroottree().docinfo.internalDTD is not None:
            raise HarvestValidationError("Descriptor declares a DTD, which is not allowed")
        self.xsd.validate(root)
        _, tree = dictize(root)
        return self.validate(tree, schema)

    @property
    def xsd(self):
        if not getattr(self, "_xsd", None):
            with open(XSD_PATH) as f:
                doc = etree.parse(f, parser=XML_PARSER)
            self._xsd = etree.XMLSchema(doc)
        return self._xsd
