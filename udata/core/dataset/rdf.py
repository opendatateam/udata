"""
This module centralize dataset helpers for RDF/DCAT serialization and parsing
"""

import calendar
import json
import logging
import re
from collections.abc import Collection
from datetime import UTC, date, datetime
from fractions import Fraction
from itertools import chain
from typing import TYPE_CHECKING

from dateutil.parser import parse as parse_dt
from flask import current_app
from geomet import wkt
from mongoengine.errors import ValidationError
from rdflib import BNode, Graph, Literal, Node, URIRef
from rdflib.namespace import OWL, RDF
from rdflib.resource import Resource as RdfResource

from udata import i18n, uris
from udata.core.access_type.constants import AccessType, InspireLimitationCategory
from udata.core.constants import HVD
from udata.core.dataset.models import HarvestResourceMetadata
from udata.core.spatial.models import SpatialCoverage
from udata.harvest.exceptions import HarvestSkipException
from udata.mongo.datetime_fields import DateRange
from udata.mongo.theme_list_field import Theme
from udata.rdf import (
    ADMS,
    CONTACT_POINT_ENTITY_TO_ROLE,
    DCAT,
    DCATAP,
    DCT,
    DQV,
    EUFORMAT,
    EUFREQ,
    FOAF,
    FREQ,
    GEODCAT,
    GEOSPARQL,
    HVD_LEGISLATION,
    IANAFORMAT,
    OGC,
    QUDT,
    RDFS,
    SCHEMA,
    SCV,
    SDMXA,
    SKOS,
    SPDX,
    TAG_TO_EU_HVD_CATEGORIES,
    contact_points_from_rdf,
    contact_points_to_rdf,
    default_lang_value,
    keywords_from_rdf,
    localname,
    namespace_manager,
    rdf_unique_values,
    rdf_value,
    record_id_from_rdf,
    remote_url_from_rdf,
    sanitize_html,
    schema_from_rdf,
    set_harvested_date,
    theme_to_rdf,
    themes_from_rdf,
    url_from_rdf,
    vocabulary_key,
)
from udata.utils import get_by, safe_harvest_datetime, safe_unicode, uniquify

from .constants import DCAT_EXTRAS_KEY, OGC_SERVICE_FORMATS, DistanceUom, UpdateFrequency
from .models import Checksum, Dataset, License, Resource

if TYPE_CHECKING:
    from udata.core.dataservices.models import Dataservice

log = logging.getLogger(__name__)

FREQ_TERM_TO_UDATA = {
    FREQ.continuous: UpdateFrequency.CONTINUOUS,
    FREQ.daily: UpdateFrequency.DAILY,
    FREQ.threeTimesAWeek: UpdateFrequency.THREE_TIMES_A_WEEK,
    FREQ.semiweekly: UpdateFrequency.SEMIWEEKLY,
    FREQ.weekly: UpdateFrequency.WEEKLY,
    FREQ.biweekly: UpdateFrequency.BIWEEKLY,
    FREQ.threeTimesAMonth: UpdateFrequency.THREE_TIMES_A_MONTH,
    FREQ.semimonthly: UpdateFrequency.SEMIMONTHLY,
    FREQ.monthly: UpdateFrequency.MONTHLY,
    FREQ.bimonthly: UpdateFrequency.BIMONTHLY,
    FREQ.quarterly: UpdateFrequency.QUARTERLY,
    FREQ.threeTimesAYear: UpdateFrequency.THREE_TIMES_A_YEAR,
    FREQ.semiannual: UpdateFrequency.SEMIANNUAL,
    FREQ.annual: UpdateFrequency.ANNUAL,
    FREQ.biennial: UpdateFrequency.BIENNIAL,
    FREQ.triennial: UpdateFrequency.TRIENNIAL,
    FREQ.irregular: UpdateFrequency.IRREGULAR,
}
FREQ_ID_TO_UDATA = {
    namespace_manager.compute_qname(k)[2].lower(): v for k, v in FREQ_TERM_TO_UDATA.items()
}

EUFREQ_TERM_TO_UDATA = {
    EUFREQ.UNKNOWN: UpdateFrequency.UNKNOWN,
    EUFREQ.UPDATE_CONT: UpdateFrequency.CONTINUOUS,
    getattr(EUFREQ, "1MIN"): UpdateFrequency.ONE_MINUTE,
    getattr(EUFREQ, "5MIN"): UpdateFrequency.FIVE_MINUTES,
    getattr(EUFREQ, "10MIN"): UpdateFrequency.TEN_MINUTES,
    getattr(EUFREQ, "15MIN"): UpdateFrequency.FIFTEEN_MINUTES,
    getattr(EUFREQ, "30MIN"): UpdateFrequency.THIRTY_MINUTES,
    EUFREQ.HOURLY: UpdateFrequency.HOURLY,
    EUFREQ.BIHOURLY: UpdateFrequency.BIHOURLY,
    EUFREQ.TRIHOURLY: UpdateFrequency.TRIHOURLY,
    getattr(EUFREQ, "12HRS"): UpdateFrequency.TWELVE_HOURS,
    EUFREQ.CONT: UpdateFrequency.SEVERAL_TIMES_A_DAY,
    EUFREQ.DAILY_3: UpdateFrequency.THREE_TIMES_A_DAY,
    EUFREQ.DAILY_2: UpdateFrequency.SEMIDAILY,
    EUFREQ.DAILY: UpdateFrequency.DAILY,
    EUFREQ.WEEKLY_5: UpdateFrequency.FIVE_TIMES_A_WEEK,
    EUFREQ.WEEKLY_3: UpdateFrequency.THREE_TIMES_A_WEEK,
    EUFREQ.WEEKLY_2: UpdateFrequency.SEMIWEEKLY,
    EUFREQ.WEEKLY: UpdateFrequency.WEEKLY,
    EUFREQ.BIWEEKLY: UpdateFrequency.BIWEEKLY,
    EUFREQ.MONTHLY_3: UpdateFrequency.THREE_TIMES_A_MONTH,
    EUFREQ.MONTHLY_2: UpdateFrequency.SEMIMONTHLY,
    EUFREQ.MONTHLY: UpdateFrequency.MONTHLY,
    EUFREQ.BIMONTHLY: UpdateFrequency.BIMONTHLY,
    EUFREQ.QUARTERLY: UpdateFrequency.QUARTERLY,
    EUFREQ.ANNUAL_3: UpdateFrequency.THREE_TIMES_A_YEAR,
    EUFREQ.ANNUAL_2: UpdateFrequency.SEMIANNUAL,
    EUFREQ.ANNUAL: UpdateFrequency.ANNUAL,
    EUFREQ.BIENNIAL: UpdateFrequency.BIENNIAL,
    EUFREQ.TRIENNIAL: UpdateFrequency.TRIENNIAL,
    EUFREQ.QUADRENNIAL: UpdateFrequency.QUADRENNIAL,
    EUFREQ.QUINQUENNIAL: UpdateFrequency.QUINQUENNIAL,
    EUFREQ.DECENNIAL: UpdateFrequency.DECENNIAL,
    EUFREQ.BIDECENNIAL: UpdateFrequency.BIDECENNIAL,
    EUFREQ.TRIDECENNIAL: UpdateFrequency.TRIDECENNIAL,
    EUFREQ.AS_NEEDED: UpdateFrequency.PUNCTUAL,
    EUFREQ.IRREG: UpdateFrequency.IRREGULAR,
    EUFREQ.NEVER: UpdateFrequency.NEVER,
    EUFREQ.NOT_PLANNED: UpdateFrequency.NOT_PLANNED,
    EUFREQ.OTHER: UpdateFrequency.OTHER,
}
EUFREQ_ID_TO_UDATA = {
    namespace_manager.compute_qname(k)[2].lower(): v for k, v in EUFREQ_TERM_TO_UDATA.items()
}

# Merge order matters: we want FREQ to win over EUFREQ
UDATA_FREQ_ID_TO_TERM = {v: k for k, v in {**EUFREQ_TERM_TO_UDATA, **FREQ_TERM_TO_UDATA}.items()}

QUDT_TO_UDATA = {
    QUDT.FT: DistanceUom.FOOT,
    QUDT.KiloM: DistanceUom.KILOMETER,
    QUDT.M: DistanceUom.METER,
}

# A DOI as sources write it: bare, as a `doi:` or `info:doi/` URI, or as a resolver URL.
DOI_IDENTIFIER_RE = re.compile(
    r"^(?:doi:|info:doi/|https?://(?:dx\.)?doi\.org/)?(10\.\d{4,9}/\S+)$", re.IGNORECASE
)


def temporal_to_rdf(daterange: DateRange, graph: Graph | None = None) -> RdfResource | None:
    if not daterange:
        return
    graph = graph or Graph(namespace_manager=namespace_manager)
    pot = graph.resource(BNode())
    pot.set(RDF.type, DCT.PeriodOfTime)
    if daterange.start:
        pot.set(DCAT.startDate, Literal(daterange.start))
    if daterange.end:
        pot.set(DCAT.endDate, Literal(daterange.end))
    return pot


def frequency_to_rdf(frequency: UpdateFrequency | None, graph: Graph | None = None) -> str | None:
    return UDATA_FREQ_ID_TO_TERM.get(frequency)


def access_right_to_rdf(obj: "Dataset | Dataservice", graph: Graph | None = None):
    """
    Build the access rights from a dataset or dataservice.
    Cardinality is 0..1 for accessRights.
    """
    if obj.access_type:
        graph = graph or Graph(namespace_manager=namespace_manager)
        node = graph.resource(URIRef(AccessType(obj.access_type).url))
        node.set(RDF.type, DCT.RightsStatement)
        return node


def license_to_rdf(obj: "Dataset | Dataservice", graph: Graph) -> URIRef | None:
    """
    Build the license from a dataset or dataservice.
    Cardinality is 0..1 for license.

    The license node is typed as ``dct:LicenseDocument``.

    When the license carries a mapping to EU Vocabularies Licence NAL concepts,
    the matching triples (skos:exactMatch / skos:narrowMatch) are added to the graph
    as well.

    See also `rights_to_rdf` for license without a url.
    """
    if obj.license and obj.license.url:
        license = URIRef(obj.license.url)
        rdf_license = graph.resource(license)
        rdf_license.add(RDF.type, DCT.LicenseDocument)
        if obj.license.skos_exact_match:
            rdf_license.add(SKOS.exactMatch, URIRef(obj.license.skos_exact_match))
        if obj.license.skos_narrow_match:
            rdf_license.add(SKOS.narrowMatch, URIRef(obj.license.skos_narrow_match))
        return license


def rights_to_rdf(obj: "Dataset | Dataservice", graph: Graph | None = None):
    """
    Build the rights from a dataset or dataservice to a RdfResource.
    Cardinality is 0..* for rights.
    See also `license_to_rdf` for license with a url.
    """
    graph = graph or Graph(namespace_manager=namespace_manager)
    if obj.license and not obj.license.url:
        yield Literal(obj.license.title)
    if obj.access_type_reason_category:
        category = InspireLimitationCategory(obj.access_type_reason_category)
        node = graph.resource(URIRef(category.url))
        node.set(RDF.type, DCT.RightsStatement)
        node.set(
            DCT.description,
            Literal(category.definition),
        )
        yield node


def add_legal_info_to_rdf(
    node: RdfResource,
    obj: "Dataset | Dataservice",
    graph: Graph,
    with_access_rights: bool = False,
) -> None:
    """
    Add the legal information (dct:accessRights, dct:rights, dct:license) of a
    dataset or dataservice to an RDF node.

    `dct:accessRights` is only added when explicitly requested, to preserve the
    existing behavior of distribution-like nodes (resources, OGC services,
    accessService distributions).

    `dct:license` is 0..1 cardinality: `set` (not `add`) is used so that a
    pre-existing license on the node is replaced rather than duplicated.
    """
    if with_access_rights and (access_right := access_right_to_rdf(obj, graph)):
        node.set(DCT.accessRights, access_right)
    for right in rights_to_rdf(obj, graph):
        node.add(DCT.rights, right)
    if license := license_to_rdf(obj, graph):
        node.set(DCT.license, license)


def owner_to_rdf(dataset: Dataset, graph: Graph | None = None) -> RdfResource | None:
    from udata.core.organization.rdf import organization_to_rdf
    from udata.core.user.rdf import user_to_rdf

    if dataset.owner:
        return user_to_rdf(dataset.owner, graph)
    elif dataset.organization:
        return organization_to_rdf(dataset.organization, graph)
    return


def detect_ogc_service(resource: Resource) -> str | None:
    """
    Detect if the resource points towards an OGC Service based on either
    * a known OGC Service format
    * a REQUEST=GetCapabilities param in url
    It returns the OGC service type or None
    """
    if resource.format and (format := resource.format.removeprefix("ogc:")) in OGC_SERVICE_FORMATS:
        return format
    url = resource.url.lower()
    if "request=getcapabilities" in url and any(
        f"service={format}" in url for format in OGC_SERVICE_FORMATS
    ):
        return next(format for format in OGC_SERVICE_FORMATS if f"service={format}" in url)


def ogc_service_to_rdf(
    dataset: Dataset,
    resource: Resource,
    ogc_service_type: str | None = None,
    graph: Graph | None = None,
    is_hvd: bool = False,
) -> RdfResource:
    """
    Build a dataservice on the fly for OGC services distributions
    Inspired from https://github.com/SEMICeu/iso-19139-to-dcat-ap/blob/f61b2921dd398b90b2dd2db14085e75687f7616b/iso-19139-to-dcat-ap.xsl#L1419
    """
    graph = graph or Graph(namespace_manager=namespace_manager)
    service = graph.resource(BNode())
    service.set(RDF.type, DCAT.DataService)
    service.set(DCT.title, Literal(resource.title))
    service.set(DCAT.endpointURL, URIRef(resource.url.split("?")[0]))
    if "request=getcapabilities" in resource.url.lower():
        service.set(DCAT.endpointDescription, URIRef(resource.url))
        # DCAT-AP-HVD makes the documentation property (`foaf:page`) mandatory
        # for (HVD) data services, and a Resource has no dedicated
        # documentation field, so the capabilities document is the closest
        # thing we can point to. Reusing it as the documentation page is the
        # practice of Czech INSPIRE geoportals on data.europa.eu. It is only
        # emitted for capabilities URLs, not for generic OGC endpoints.
        service.set(FOAF.page, URIRef(resource.url))
    if ogc_service_type:
        service.set(
            DCT.conformsTo,
            URIRef("http://www.opengeospatial.org/standards/" + ogc_service_type),
        )

    if dataset:
        # The OGC service is an access route to the dataset: it carries the dataset
        # legal info (license + rights) but deliberately no `dct:accessRights` of its
        # own, unlike first-class dataservices (see `add_legal_info_to_rdf`).
        add_legal_info_to_rdf(service, dataset, graph)

        if dataset.contact_points:
            for contact_point, predicate in contact_points_to_rdf(dataset.contact_points, graph):
                service.set(predicate, contact_point)

    if is_hvd:
        # DCAT-AP HVD applicable legislation is also expected at the distribution > accessService level
        service.add(DCATAP.applicableLegislation, URIRef(HVD_LEGISLATION))
        for tag in dataset.tags:
            # Add HVD category if this dataset is tagged HVD
            if tag in TAG_TO_EU_HVD_CATEGORIES:
                service.add(DCATAP.hvdCategory, URIRef(TAG_TO_EU_HVD_CATEGORIES[tag]))

    return service


def resource_to_rdf(
    resource: Resource,
    dataset: Dataset | None = None,
    graph: Graph | None = None,
    is_hvd: bool = False,
) -> RdfResource:
    """
    Map a Resource domain model to a DCAT/RDF graph
    """
    graph = graph or Graph(namespace_manager=namespace_manager)
    if dataset and dataset.id:
        id = URIRef(resource.url_for(_useId=True))
    else:
        id = BNode(resource.id)
    r = graph.resource(id)
    r.set(RDF.type, DCAT.Distribution)
    r.set(DCT.identifier, Literal(resource.id))
    r.add(DCT.title, Literal(resource.title))
    r.add(DCT.description, Literal(resource.description))
    r.add(DCAT.downloadURL, URIRef(resource.url))
    r.add(DCAT.accessURL, URIRef(resource.latest))
    # issued
    set_harvested_date(resource, r, DCT.issued, "issued_at", fallback=resource.created_at)
    # modified
    set_harvested_date(resource, r, DCT.modified, "modified_at", fallback=resource.last_modified)
    # add appropriate rights and license
    if dataset:
        add_legal_info_to_rdf(r, dataset, graph)
    if resource.filesize is not None:
        r.add(DCAT.byteSize, Literal(resource.filesize))
    if resource.mime:
        r.add(DCAT.mediaType, Literal(resource.mime))
    if resource.format:
        r.add(DCT.format, Literal(resource.format))
    if resource.checksum:
        checksum = graph.resource(BNode())
        checksum.set(RDF.type, SPDX.Checksum)
        algorithm = f"checksumAlgorithm_{resource.checksum.type}"
        checksum.add(SPDX.algorithm, getattr(SPDX, algorithm))
        checksum.add(SPDX.checksumValue, Literal(resource.checksum.value))
        r.add(SPDX.checksum, checksum)
    if is_hvd:
        # DCAT-AP HVD applicable legislation is also expected at the distribution level
        r.add(DCATAP.applicableLegislation, URIRef(HVD_LEGISLATION))

    # Add access service for known OGC resources
    if ogc_service_type := detect_ogc_service(resource):
        r.add(
            DCAT.accessService,
            ogc_service_to_rdf(dataset, resource, ogc_service_type, graph, is_hvd),
        )

    return r


def dataset_to_graph_id(dataset: Dataset) -> URIRef | BNode:
    if dataset.harvest and dataset.harvest.uri:
        return URIRef(dataset.harvest.uri)
    elif dataset.id:
        return URIRef(dataset.url_for(_useId=True))
    else:
        # Should not happen in production. Some test only
        # `build()` a dataset without saving it to the DB.
        return BNode()


def dataset_to_rdf(dataset: Dataset, graph: Graph | None = None) -> RdfResource:
    """
    Map a dataset domain model to a DCAT/RDF graph
    """
    # Use the unlocalized permalink to the dataset as URI when available
    # unless there is already an upstream URI
    id = dataset_to_graph_id(dataset)

    graph = graph or Graph(namespace_manager=namespace_manager)
    d = graph.resource(id)

    # Expose upstream identifier if present
    if dataset.harvest and dataset.harvest.dct_identifier:
        d.set(DCT.identifier, Literal(dataset.harvest.dct_identifier))

        alt = graph.resource(BNode())
        alternate_identifier = Literal(dataset.url_for(_useId=True))
        alt.set(RDF.type, ADMS.Identifier)
        alt.set(DCT.creator, Literal(current_app.config["SITE_TITLE"]))
        alt.set(SKOS.notation, alternate_identifier)
        d.set(ADMS.identifier, alt)
    else:
        d.set(DCT.identifier, Literal(dataset.id))

    d.set(RDF.type, DCAT.Dataset)
    d.set(DCT.title, Literal(dataset.title))
    d.set(DCT.description, Literal(dataset.description))

    # created
    set_harvested_date(dataset, d, DCT.created, "created_at", fallback=dataset.created_at)
    # issued
    set_harvested_date(dataset, d, DCT.issued, "issued_at", fallback=dataset.created_at)
    # modified
    set_harvested_date(dataset, d, DCT.modified, "modified_at", fallback=dataset.last_modified)

    if dataset.harvest and dataset.harvest.remote_url:
        d.set(DCAT.landingPage, URIRef(dataset.harvest.remote_url))
    elif dataset.id:
        d.set(DCAT.landingPage, URIRef(dataset.url_for()))

    if dataset.acronym:
        d.set(SKOS.altLabel, Literal(dataset.acronym))

    # Add DCAT-AP HVD properties if the dataset is tagged hvd.
    # See https://semiceu.github.io/DCAT-AP/releases/2.2.0-hvd/
    is_hvd = current_app.config["HVD_SUPPORT"] and any(b.kind == HVD for b in dataset.badges)
    if is_hvd:
        d.add(DCATAP.applicableLegislation, URIRef(HVD_LEGISLATION))

    for tag in dataset.tags:
        d.add(DCAT.keyword, Literal(tag))
        # Add HVD category if this dataset is tagged HVD
        if is_hvd and tag in TAG_TO_EU_HVD_CATEGORIES:
            d.add(DCATAP.hvdCategory, URIRef(TAG_TO_EU_HVD_CATEGORIES[tag]))

    for theme in dataset.themes:
        d.add(DCAT.theme, theme_to_rdf(theme, graph))

    for resource in dataset.resources:
        d.add(DCAT.distribution, resource_to_rdf(resource, dataset, graph, is_hvd))

    if is_hvd:
        from udata.core.dataservices.models import Dataservice
        from udata.core.dataservices.rdf import dataservice_as_distribution_to_rdf

        # Add a blank distribution pointing to a DataService using the distribution DCAT.accessService.
        # Useful for HVD reporting since DataService are not currently harvested by
        # data.europa.eu as first class entities.
        # Should be removed once supported by data.europa.eu harvesting.
        for service in Dataservice.objects.filter(datasets=dataset, tags="hvd"):
            d.add(
                DCAT.distribution,
                dataservice_as_distribution_to_rdf(service, graph, dataset=dataset),
            )

    if dataset.temporal_coverage:
        d.set(DCT.temporal, temporal_to_rdf(dataset.temporal_coverage, graph))

    if frequency := frequency_to_rdf(dataset.frequency):
        d.set(DCT.accrualPeriodicity, frequency)

    if access_right := access_right_to_rdf(dataset, graph):
        d.add(DCT.accessRights, access_right)

    owner_role = DCT.publisher
    if any(contact_point.role == "publisher" for contact_point in dataset.contact_points):
        # There's already a publisher, so the owner should instead be a distributor.
        owner_role = GEODCAT.distributor
    owner = owner_to_rdf(dataset, graph)
    if owner:
        d.set(owner_role, owner)

    for contact_point, predicate in contact_points_to_rdf(dataset.contact_points, graph):
        d.set(predicate, contact_point)

    return d


CHECKSUM_ALGORITHMS = {
    SPDX.checksumAlgorithm_md5: "md5",
    SPDX.checksumAlgorithm_sha1: "sha1",
    SPDX.checksumAlgorithm_sha256: "sha256",
}


def temporal_from_literal(text):
    """
    Parse a temporal coverage from a literal ie. either:
    - an ISO date range
    - a single ISO date period (month,year)
    """
    if text.count("/") == 1:
        # This is an ISO date range as preconized by Gov.uk
        # http://guidance.data.gov.uk/dcat_fields.html
        start, end = text.split("/")
        return DateRange(start=parse_dt(start).date(), end=parse_dt(end).date())
    else:
        separators = text.count("-")
        if separators == 0:
            # this is a year
            return DateRange(start=date(int(text), 1, 1), end=date(int(text), 12, 31))
        elif separators == 1:
            # this is a month
            dt = parse_dt(text).date()
            return DateRange(
                start=dt.replace(day=1),
                end=dt.replace(day=calendar.monthrange(dt.year, dt.month)[1]),
            )


def maybe_date_range(start, end):
    if start or end:
        return DateRange(
            start=start.toPython() if start else None,
            end=end.toPython() if end else None,
        )


def temporal_from_resource(resource):
    """
    Parse a temporal coverage from a RDF class/resource ie. either:
    - a `dct:PeriodOfTime` with schema.org `startDate` and `endDate` properties
    - a `dct:PeriodOfTime` with DCAT `startDate` and `endDate` properties
    - an inline gov.uk Time Interval value

    Only the triples present in the harvested graph are read: the resource URI is never
    dereferenced, as it is attacker-controlled and would make the server fetch it.
    """
    return (
        maybe_date_range(resource.value(SCHEMA.startDate), resource.value(SCHEMA.endDate))
        or maybe_date_range(resource.value(DCAT.startDate), resource.value(DCAT.endDate))
        or maybe_date_range(resource.value(SCV.min), resource.value(SCV.max))
    )


def temporal_from_rdf(period_of_time):
    """Failsafe parsing of a temporal coverage"""
    try:
        if isinstance(period_of_time, Literal):
            return temporal_from_literal(str(period_of_time))
        elif isinstance(period_of_time, RdfResource):
            return temporal_from_resource(period_of_time)
    except Exception:
        # There are a lot of cases where parsing could/should fail
        # but we never want to break the whole dataset parsing
        # so we log the error for future investigation and improvement
        log.warning("Unable to parse temporal coverage", exc_info=True)


def spatial_from_rdf(resource: RdfResource) -> SpatialCoverage | None:
    geojsons = []
    for term in resource.objects(DCT.spatial):
        try:
            # This may not be official in the norm but some ArcGis return
            # bbox as literal directly in DCT.spatial.
            if isinstance(term, Literal):
                geojson = bbox_to_geojson_multipolygon(term.toPython())
                if geojson is not None:
                    geojsons.append(geojson)

                continue

            for object in term.objects():
                if isinstance(object, Literal):
                    if object.datatype in (
                        GEOSPARQL.geoJSONLiteral,
                        IANAFORMAT["application/vnd.geo+json"],  # older
                    ):
                        try:
                            geojson = json.loads(object.toPython())
                        except ValueError as e:
                            log.warning(f"Invalid JSON in spatial GeoJSON {object.toPython()} {e}")
                            continue
                    elif object.datatype in (
                        GEOSPARQL.wktLiteral,
                        URIRef("http://www.opengis.net/rdf#wktLiteral"),  # old OGC prefix
                    ):
                        try:
                            # .upper() si here because geomet doesn't support Polygon but only POLYGON
                            geojson = wkt.loads(object.toPython().strip().upper())
                        except ValueError as e:
                            log.warning(f"Invalid JSON in spatial WKT {object.toPython()} {e}")
                            continue
                    else:
                        continue

                    geojsons.append(geojson)

        except Exception as e:
            log.exception(
                f"Exception during `spatial_from_rdf` for term {term}: {e}", stack_info=True
            )

    if not geojsons:
        return None

    # We first try to build a big MultiPolygon with all the spatial coverages found in RDF.
    # We deduplicate the coordinates because some backend provides the same coordinates multiple
    # times in different format. We only support in this first pass Polygons and MultiPolygons. Not sure
    # if there are other types of spatial coverage worth integrating (points? line strings?). But these other
    # formats are not compatible to be merged in the unique stored representation in MongoDB, we'll deal with them in a second pass.
    # The merging lose the properties and other information inside the GeoJSON…
    # Note that having multiple `Polygon` is not really the DCAT way of doing things, the standard require that you use
    # a `MultiPolygon` in this case. We support this right now, and wait and see if it raises problems in the future for
    # people following the standard. (see https://github.com/datagouv/data.gouv.fr/issues/1362#issuecomment-2112774115)
    polygons = []
    for geojson in geojsons:
        if geojson["type"] == "Polygon":
            if geojson["coordinates"] not in polygons:
                polygons.append(geojson["coordinates"])
        elif geojson["type"] == "MultiPolygon":
            for coordinates in geojson["coordinates"]:
                if coordinates not in polygons:
                    polygons.append(coordinates)
        else:
            log.warning(f"Unsupported GeoJSON type '{geojson['type']}'")
            continue

    if not polygons:
        log.warning("No supported types found in the GeoJSON data.")
        return None

    spatial_coverage = SpatialCoverage(
        geom={
            "type": "MultiPolygon",
            "coordinates": polygons,
        }
    )

    try:
        spatial_coverage.clean()
        return spatial_coverage
    except ValidationError as e:
        log.warning(f"Cannot save the spatial coverage {polygons} (error was {e})")
        return None


def spatial_resolution_from_rdf(resource: RdfResource) -> str | None:
    # Spatial resolution refers to the level of detail of the dataset.
    #
    # ISO-19139 (INSPIRE) supports the following two representations:
    # - Resolution distance [0..n]: `//gmd:MD_Resolution/gmd:distance`.
    # - Equivalent scale [0..n]: `//gmd:MD_Resolution/gmd:equivalentScale`.
    #
    # GeoDCAT-AP supports the above two:
    # - Distance [0..n]: `dcat:spatialResolutionInMeters`.
    # - Scale [0..n]: `dqv:hasQualityMeasurement` with `dqv:isMeasurementOf` set to
    #   `geodcatap:spatialResolutionAsScale`.
    # plus:
    # - Other distance units [0..n]: `dqv:isMeasurementOf` set to either:
    #   - `geodcatap:spatialResolutionAsDistance` (configurable UOM, somewhat redundant with
    #     `dcat:spatialResolutionInMeters`),
    #   - `geodcatap:spatialResolutionAsAngularDistance` (angles not in ISO-19139),
    #   - `geodcatap:spatialResolutionAsVerticalDistance` (?).
    # - Free text [0..1]: `geodcatap:spatialResolutionAsText`.
    #
    # Why the 0..n cardinality?
    # - INSPIRE TG only provide description for 0..2, with 2 being an interval of bounding values.
    #   It is not clear if intervals only apply to distance, or to scales as well.
    # - GeoDCAT-AP doesn't explain cardinality at all.
    #
    # We implement the following minimalist heuristic:
    # - Only support INSPIRE representations (no practical examples for others so far).
    # - Return an acceptable textual representation instead of a typed object (which would require
    #   storing a type+value tuple).
    # - If several representations are present, we pick distance over scale (arbitrary).
    # - If cardinality > 1, we use the largest value we find. We don't go for the smallest to avoid
    #   giving a false sense of precision.
    try:
        if resolutions_in_meters := [
            value.toPython()
            for value in resource.objects(DCAT.spatialResolutionInMeters)
            if isinstance(value, Literal)
        ]:
            resolution = max(resolutions_in_meters)
            return f"{resolution} {DistanceUom.METER.symbol}"

        if resolutions_as_distance := [
            (value.toPython(), unit)
            for obj in resource.objects(DQV.hasQualityMeasurement)
            if obj.value(DQV.isMeasurementOf).identifier == GEODCAT.spatialResolutionAsDistance
            and (unit := QUDT_TO_UDATA.get(obj.value(SDMXA.unitMeasure).identifier))
            and isinstance(value := obj.value(DQV.value), Literal)
        ]:
            resolution = max(resolutions_as_distance, key=lambda x: x[1].in_meters(x[0]))
            return f"{resolution[0]} {resolution[1].symbol}"

        if resolutions_as_scale := [
            value.toPython()
            for obj in resource.objects(DQV.hasQualityMeasurement)
            if obj.value(DQV.isMeasurementOf).identifier == GEODCAT.spatialResolutionAsScale
            and isinstance(value := obj.value(DQV.value), Literal)
        ]:
            resolution = min(resolutions_as_scale)
            # str(Fraction) should look ok as we're only dealing with geographical scales (1/x with
            # a fairly limited set of "round" denominator values), which hopefully survive the
            # decimal-to-fraction conversion reasonably well.
            # max_denominator is picked to be larger than existing scales, but still small enough
            # that we limit the risk of non-Decimal floats causing crazy fractions:
            # Fraction(0.00004) would otherwise return 5902958103587057/147573952589676412928
            # instead of 1/25000.
            return str(Fraction(resolution).limit_denominator(max_denominator=100_000_000))
    except Exception:
        log.warning("Unable to parse spatial resolution", exc_info=True)
        return


def frequency_from_rdf(term) -> UpdateFrequency | None:
    if isinstance(term, str):
        try:
            term = URIRef(uris.validate(term))
        except uris.ValidationError:
            pass
    if isinstance(term, Literal):
        term = term.toPython().lower()
        return FREQ_ID_TO_UDATA.get(term) or EUFREQ_ID_TO_UDATA.get(term)
    if isinstance(term, RdfResource):
        term = term.identifier
    if isinstance(term, URIRef):
        return FREQ_TERM_TO_UDATA.get(term) or EUFREQ_TERM_TO_UDATA.get(term)


def mime_from_rdf(resource):
    # DCAT.mediaType *should* only be used when defined as IANA
    mime = rdf_value(resource, DCAT.mediaType, unwrap=[RDFS.label])
    if not mime:
        return
    if key := vocabulary_key(mime, IANAFORMAT):
        return key
    if isinstance(mime, str):
        return mime


def format_from_rdf(resource: RdfResource):
    """
    Return what udata considers to be the format.
    - For services, return the service protocol if available, otherwise the distribution format.
    - For other distribution types, return the distribution format.
    """
    # DCAT.accessService is 0..n, but since other 0..n distribution properties such as accessURL or
    # downloadURL are treated as 0..1, we do the same here to stay consistent.
    if service := resource.value(DCAT.accessService):
        # Support both GEODCAT.serviceProtocol (GeoDCAT-AP 3+) and DCT.conformsTo (DCAT and older
        # GeoDCAT-AP) mappings. Using chain() instead of objects(...|...) to enforce deterministic
        # order.
        for standard in chain(
            service.objects(GEODCAT.serviceProtocol), service.objects(DCT.conformsTo)
        ):
            if key := vocabulary_key(standard.identifier, OGC):
                return key.lower()

    if format := rdf_value(resource, DCT.format, unwrap=[RDFS.label]):
        if key := vocabulary_key(format, EUFORMAT):
            return key.lower()
        if key := vocabulary_key(format, IANAFORMAT):
            return key.split("/")[-1].lower()
        return format.lower()


def title_from_rdf(resource: RdfResource, url: str | None = None, format: str | None = None) -> str:
    """
    Try to extract a distribution title from a property.
    As it's not a mandatory property,
    it fallback on building a title from the URL
    then the format and in last ressort a generic resource name.
    """
    title = rdf_value(resource, DCT.title)
    if title:
        return title
    if url:
        last_part = url.split("/")[-1]
        if "." in last_part and "?" not in last_part:
            return last_part
    lang = current_app.config["DEFAULT_LANGUAGE"]
    with i18n.language(lang):
        if format:
            return i18n._("{format} resource").format(format=format.lower())
        else:
            return i18n._("Nameless resource")


def access_rights_from_rdf(resource: RdfResource) -> list[str]:
    """
    Extract the access rights from a RdfResource
    Cardinality is 0..n (although it should be 0..1 per the spec).
    """
    return rdf_unique_values(resource, DCT.accessRights, unwrap=[RDFS.label, DCT.description])


def licenses_from_rdf(resource: RdfResource) -> list[str]:
    """
    Extract licences from a RDF distribution.
    See `test_dataset_rdf.py > test_licenses_from_rdf` for examples of supported formats.
    Cardinality is 0..n (although it should be 0..1 per the spec).
    """
    return rdf_unique_values(resource, DCT.license, unwrap=[RDFS.label, DCT.description])


def rights_from_rdf(resource: RdfResource) -> list[str]:
    """
    Extract rights from a RDF distribution.
    Cardinality is 0..n.
    """
    return rdf_unique_values(resource, DCT.rights, unwrap=[RDFS.label, DCT.description])


def provenances_from_rdf(resource: RdfResource) -> list[str]:
    """
    Extract provenance from a RDF distribution.
    Cardinality is 0..n.
    """
    return rdf_unique_values(resource, DCT.provenance, unwrap=[RDFS.label, DCT.description])


def inspire_category_from_rights(rights: Collection[str]) -> InspireLimitationCategory | None:
    """
    Identify INSPIRE access limitation category from a list of rights.
    When multiple limitations are present, only the first one is returned.
    """
    if not current_app.config["INSPIRE_SUPPORT"]:
        return None

    country = current_app.config["DEFAULT_COUNTRY_CODE"]

    for right in rights:
        category = InspireLimitationCategory.lookup(right, country)
        if category:
            return category

    return None


def set_dcat_extra(
    obj: Dataset | Resource, property: URIRef | str, value: str | Collection
) -> None:
    key = localname(property) if isinstance(property, URIRef) else property
    if not isinstance(value, str):
        value = list(value)
    obj.extras[DCAT_EXTRAS_KEY] = {
        **obj.extras.get(DCAT_EXTRAS_KEY, {}),
        key: value,
    }


def get_dcat_extra(obj: Dataset | Resource, property: URIRef | str) -> str | list | None:
    key = localname(property) if isinstance(property, URIRef) else property
    if dcat := obj.extras.get(DCAT_EXTRAS_KEY):
        return dcat.get(key)


def unset_dcat_extra(obj: Dataset | Resource, property: URIRef | str) -> None:
    key = localname(property) if isinstance(property, URIRef) else property
    if dcat := obj.extras.get(DCAT_EXTRAS_KEY):
        remaining = {k: v for k, v in dcat.items() if k != key}
        if remaining:
            obj.extras[DCAT_EXTRAS_KEY] = remaining
        else:
            del obj.extras[DCAT_EXTRAS_KEY]


def get_unanimous_dcat_extra(
    resources: list[Resource], property: URIRef | str
) -> str | list | None:
    if not resources:
        return None
    key = localname(property) if isinstance(property, URIRef) else property
    value = get_dcat_extra(resources[0], key)
    for resource in resources[1:]:
        if value != get_dcat_extra(resource, key):
            return None
    return value


def resource_from_rdf(graph_or_distrib, dataset=None, is_additionnal=False) -> Resource | None:
    """
    Map a Resource domain model to a DCAT/RDF graph
    """
    if isinstance(graph_or_distrib, RdfResource):
        distrib = graph_or_distrib
    else:
        node = graph_or_distrib.value(predicate=RDF.type, object=DCAT.Distribution)
        distrib = graph_or_distrib.resource(node)

    if not is_additionnal:
        download_url = url_from_rdf(distrib, DCAT.downloadURL)
        access_url = url_from_rdf(distrib, DCAT.accessURL)
        url = safe_unicode(download_url or access_url)
    else:
        url = distrib.identifier.toPython() if isinstance(distrib.identifier, URIRef) else None
    # we shouldn't create resources without URLs
    if not url:
        log.warning(f"Resource without url: {distrib}")
        return

    format = format_from_rdf(distrib)
    title = title_from_rdf(distrib, url, format)

    if dataset:
        fields = {"url": url}
        if format in OGC_SERVICE_FORMATS:
            # In ISO-19139/19115-3, GeoNetwork generates per-layer resources for OGC services, all
            # with the same GetCapabilities URL. So we have to use a composite key to retrieve the
            # correct resource.
            # GeoNetwork uses the layer name as title, so it should be stable enough that we can
            # use it in our composite key. If the layer name changes, it's OK to treat it as a
            # different resource.
            # We however don't use the title for other types of resources, because it is more
            # likely to be editorialized, and therefore change over time while still describing
            # the same resource.
            fields["title"] = title
        resource = get_by(dataset.resources, **fields)
    if not dataset or not resource:
        resource = Resource()
        if dataset:
            dataset.resources.append(resource)

    resource.filetype = "remote"
    resource.title = title
    resource.url = url
    resource.description = sanitize_html(default_lang_value(distrib, DCT.description))
    resource.filesize = rdf_value(distrib, DCAT.byteSize)
    resource.format = format
    resource.mime = mime_from_rdf(distrib)
    schema = schema_from_rdf(distrib)
    if schema:
        resource.schema = schema

    access_rights = access_rights_from_rdf(distrib)
    if access_rights:
        set_dcat_extra(resource, DCT.accessRights, access_rights)

    licenses = licenses_from_rdf(distrib)
    if licenses:
        set_dcat_extra(resource, DCT.license, licenses)

    rights = rights_from_rdf(distrib)
    if rights:
        set_dcat_extra(resource, DCT.rights, rights)

    checksum = distrib.value(SPDX.checksum)
    if checksum:
        algorithm = checksum.value(SPDX.algorithm).identifier
        algorithm = CHECKSUM_ALGORITHMS.get(algorithm)
        if algorithm:
            resource.checksum = Checksum()
            resource.checksum.value = rdf_value(checksum, SPDX.checksumValue)
            resource.checksum.type = algorithm

    if is_additionnal:
        resource.type = "other"
    elif distrib.value(DCAT.accessService):
        # The distribution has a DCAT.accessService property, we deduce
        # that the distribution is of type API
        resource.type = "api"

    identifier = rdf_value(distrib, DCT.identifier)
    uri = distrib.identifier.toPython() if isinstance(distrib.identifier, URIRef) else None
    issued_at = rdf_value(distrib, DCT.issued)
    modified_at = rdf_value(distrib, DCT.modified)

    if not resource.harvest:
        resource.harvest = HarvestResourceMetadata()
    resource.harvest.issued_at = issued_at
    resource.harvest.last_update = datetime.now(UTC)

    # :FutureHarvestModifiedAt
    resource.harvest.modified_at = safe_harvest_datetime(
        modified_at, "DCT.modified (resource)", refuse_future=True
    )

    resource.harvest.dct_identifier = identifier
    resource.harvest.uri = uri

    return resource


def doi_from_rdf(d: RdfResource) -> str | None:
    """The DOI identifying the dataset, from the properties DCAT gives for identifiers.

    Sources also publish DOIs as distributions, but most of them point to related objects
    (cruises, papers, other datasets), with nothing generic to tell the dataset's own DOI apart.
    """
    candidates = [
        *rdf_unique_values(d, DCT.identifier),
        *rdf_unique_values(d, ADMS.identifier, unwrap=[SKOS.notation]),
        *rdf_unique_values(d, OWL.sameAs),
    ]
    # DOIs are case-insensitive: the same DOI written twice must not look like a conflict.
    dois: dict[str, str] = {}
    for candidate in candidates:
        if match := DOI_IDENTIFIER_RE.match(str(candidate).strip()):
            dois.setdefault(match.group(1).lower(), match.group(1))
    if len(dois) > 1:
        # A dataset has a single DOI, so several of them is a source error. Picking one would
        # depend on the RDF parsing order and could change from one harvest to the next.
        log.warning(
            f"Several DOIs identify this dataset, none is kept: {', '.join(sorted(dois.values()))}"
        )
        return None
    return next(iter(dois.values()), None)


def dataset_from_rdf(
    graph: Graph,
    dataset: Dataset | None = None,
    node: Node | None = None,
    remote_url_prefix: str | None = None,
    dryrun: bool = False,
):
    """
    Create or update a dataset from a RDF/DCAT graph
    """
    dataset = dataset or Dataset()

    if node is None:  # Assume first match is the only match
        node = graph.value(predicate=RDF.type, object=DCAT.Dataset)
        if node is None:
            raise RuntimeError("graph contains no dataset")

    d = graph.resource(node)

    dataset.title = rdf_value(d, DCT.title)
    if not dataset.title:
        # If the dataset is externaly defined (so without title and just with a link to the dataset XML)
        # we should have skipped it way before in :ExcludeExternalyDefinedDataset
        raise HarvestSkipException("missing title on dataset")

    # Support dct:abstract if dct:description is missing (sometimes used instead)
    description = default_lang_value(d, DCT.description) or default_lang_value(d, DCT.abstract)
    dataset.description = sanitize_html(description)
    dataset.frequency = frequency_from_rdf(d.value(DCT.accrualPeriodicity)) or dataset.frequency
    owner = dataset.organization or dataset.owner
    roles = [  # Imbricated list of contact points for each role
        contact_points_from_rdf(d, rdf_entity, role, owner, dryrun=dryrun)
        for rdf_entity, role in CONTACT_POINT_ENTITY_TO_ROLE.items()
    ]
    dataset.contact_points = [  # Flattened list of contact points
        contact_point for role in roles for contact_point in role
    ] or dataset.contact_points
    schema = schema_from_rdf(d)
    if schema:
        dataset.schema = schema

    spatial_coverage = spatial_from_rdf(d)
    if spatial_coverage:
        dataset.spatial = spatial_coverage

    spatial_resolution = spatial_resolution_from_rdf(d)
    if spatial_resolution:
        set_dcat_extra(dataset, "spatial_resolution", spatial_resolution)

    acronym = rdf_value(d, SKOS.altLabel)
    if acronym:
        dataset.acronym = acronym

    dataset.tags = keywords_from_rdf(d)

    themes = [Theme(**theme) for theme in themes_from_rdf(d)]
    # Keep manually-set themes when the remote record carries none as fallback
    # while proper theme exposition is missing from harvested catalogs.
    if themes:
        dataset.themes = themes

    temporal_coverage = temporal_from_rdf(d.value(DCT.temporal))
    if temporal_coverage:
        dataset.temporal_coverage = temporal_coverage

    provenances = provenances_from_rdf(d)
    if provenances:
        set_dcat_extra(dataset, "provenance", provenances)

    # list of harvested distributions, possibly only a subset of dataset.resources
    distributions = []

    for distrib in d.objects(DCAT.distribution | DCAT.distributions):
        resource = resource_from_rdf(distrib, dataset)
        if resource:
            distributions.append(resource)

    for additionnal in d.objects(DCT.hasPart):
        resource_from_rdf(additionnal, dataset, is_additionnal=True)

    # dataset.extras["dcat"]["rights"] is set from (in order, first match wins):
    # 1. Dataset dct:rights metadata.
    # 2. Distributions dct:rights metadata, but only if all distributions carry the same metadata.
    #    This heuristic is needed to "reverse" the ISO-to-DCAT conversion from SEMIC, which moves
    #    the dataset-level ISO metadata at the distribution level in DCAT.
    rights = rights_from_rdf(d) or get_unanimous_dcat_extra(distributions, DCT.rights) or []
    if rights:
        set_dcat_extra(dataset, DCT.rights, rights)

    # same heuristic as dataset.extras["dcat"]["rights"] above
    access_rights = (
        access_rights_from_rdf(d) or get_unanimous_dcat_extra(distributions, DCT.accessRights) or []
    )
    if access_rights:
        set_dcat_extra(dataset, DCT.accessRights, access_rights)

    inspire_category = inspire_category_from_rights(access_rights + rights)
    if inspire_category:
        dataset.access_type = AccessType.RESTRICTED
        dataset.access_type_reason_category = inspire_category

    # same heuristic as dataset.extras["dcat"]["rights"] above
    licenses = licenses_from_rdf(d) or get_unanimous_dcat_extra(distributions, DCT.license) or []
    if licenses:
        set_dcat_extra(dataset, DCT.license, licenses)

    # dataset.license is set from (in order, first match wins):
    # 1. Dataset dct:license.
    # 2. Dataset dct:rights (SEMIC outputs non-URI licenses as rights).
    # 3. Distributions dct:license (contrary to dataset.extras["dcat"]["license"], not all
    #    distributions have to carry the same metadata).
    default_license = dataset.license or License.default()
    resources_licenses = uniquify(
        license
        for distrib in distributions
        for license in (get_dcat_extra(distrib, DCT.license) or [])
    )
    dataset.license = License.guess(
        *(licenses + rights + resources_licenses), default=default_license
    )

    record_id = record_id_from_rdf(d)
    dct_identifier = rdf_value(d, DCT.identifier)
    uri = d.identifier.toPython() if isinstance(d.identifier, URIRef) else None

    remote_url = remote_url_from_rdf(d, remote_url_prefix=remote_url_prefix)

    created_at = rdf_value(d, DCT.created)
    issued_at = rdf_value(d, DCT.issued)
    modified_at = rdf_value(d, DCT.modified)

    dataset.set_harvested()
    dataset.harvest.record_id = record_id
    dataset.harvest.dct_identifier = dct_identifier
    dataset.harvest.doi = doi_from_rdf(d)
    dataset.harvest.uri = uri
    dataset.harvest.remote_url = remote_url
    dataset.harvest.created_at = created_at
    dataset.harvest.issued_at = issued_at

    # :FutureHarvestModifiedAt
    dataset.harvest.modified_at = safe_harvest_datetime(
        modified_at, "DCT.modified (dataset)", refuse_future=True
    )

    return dataset


def bbox_to_geojson_multipolygon(bbox_as_str: str) -> dict | None:
    bbox = bbox_as_str.strip().split(",")
    if len(bbox) != 4:
        return None

    west = float(bbox[0])
    south = float(bbox[1])
    east = float(bbox[2])
    north = float(bbox[3])

    low_left = [west, south]
    top_left = [west, north]
    top_right = [east, north]
    low_right = [east, south]

    return {
        "type": "MultiPolygon",
        "coordinates": [
            [
                [low_left, low_right, top_right, top_left, low_left],
            ],
        ],
    }
