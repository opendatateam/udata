"""
This module centralize udata-wide RDF helpers and configuration
"""

import logging
import re
from collections.abc import Iterator
from email.message import Message
from html.parser import HTMLParser
from io import BytesIO
from typing import BinaryIO, TextIO, cast
from urllib.parse import quote, urlsplit
from urllib.request import Request
from urllib.response import addinfourl

import mongoengine
from flask import abort, current_app, request, url_for
from rdflib import BNode, Graph, Literal, URIRef
from rdflib import parser as rdflib_parser
from rdflib.namespace import (
    DCTERMS,
    FOAF,
    ORG,
    RDF,
    RDFS,
    SKOS,
    XSD,
    Namespace,
    NamespaceManager,
    split_uri,
)
from rdflib.parser import InputSource
from rdflib.resource import Resource as RdfResource
from rdflib.term import _is_valid_uri
from rdflib.util import SUFFIX_FORMAT_MAP
from rdflib.util import guess_format as raw_guess_format

from udata import uris
from udata.core.contact_point.models import ContactPoint
from udata.core.organization.models import Organization
from udata.core.owned import ownership_filter
from udata.core.themes import (
    INSPIRE_SCHEME_URIS,
    INSPIRE_THEME_NAMESPACE,
    is_known_scheme,
    is_known_theme,
)
from udata.core.themes import scheme_label as vocab_scheme_label
from udata.core.themes import theme as vocab_theme
from udata.core.user.models import User
from udata.frontend.markdown import parse_html
from udata.harvest.filters import normalize_tag
from udata.http import ssrf_policy, ssrf_session
from udata.models import Schema
from udata.mongo.errors import FieldValidationError
from udata.mongo.theme_list_field import Theme
from udata.ssrf import BlockedAddressError
from udata.tags import slug as slugify_tag
from udata.utils import uniquify

log = logging.getLogger(__name__)

# Extra Namespaces
ADMS = Namespace("http://www.w3.org/ns/adms#")
DCAT = Namespace("http://www.w3.org/ns/dcat#")
DCATAP = Namespace("http://data.europa.eu/r5r/")
DCT = DCTERMS  # More common usage
DQV = Namespace("http://www.w3.org/ns/dqv#")
EUFORMAT = Namespace("http://publications.europa.eu/resource/authority/file-type/")
EUFREQ = Namespace("http://publications.europa.eu/resource/authority/frequency/")
FREQ = Namespace("http://purl.org/cld/freq/")
GEODCAT = Namespace("http://data.europa.eu/930/")
GEOSPARQL = Namespace("http://www.opengis.net/ont/geosparql#")
HYDRA = Namespace("http://www.w3.org/ns/hydra/core#")
IANAFORMAT = Namespace("https://www.iana.org/assignments/media-types/")
LOCN = Namespace("http://www.w3.org/ns/locn#")
OGC = Namespace("http://www.opengeospatial.org/standards/")
QUDT = Namespace("http://www.qudt.org/vocab/unit/")
SCHEMA = Namespace("http://schema.org/")
SCV = Namespace("http://purl.org/NET/scovo#")
SDMXA = Namespace("http://purl.org/linked-data/sdmx/2009/attribute#")
SPDX = Namespace("http://spdx.org/rdf/terms#")
VCARD = Namespace("http://www.w3.org/2006/vcard/ns#")

namespace_manager = NamespaceManager(Graph())
namespace_manager.bind("adms", ADMS)
namespace_manager.bind("dcat", DCAT)
namespace_manager.bind("dcatap", DCATAP)
namespace_manager.bind("dct", DCT)
namespace_manager.bind("foaf", FOAF)
namespace_manager.bind("freq", FREQ)
namespace_manager.bind("hydra", HYDRA)
namespace_manager.bind("rdfs", RDFS)
namespace_manager.bind("scv", SCV)
namespace_manager.bind("skos", SKOS)
namespace_manager.bind("vcard", VCARD)
namespace_manager.bind("xsd", XSD)

# Support JSON-LD in format detection
FORMAT_MAP = SUFFIX_FORMAT_MAP.copy()
FORMAT_MAP["json"] = "json-ld"
FORMAT_MAP["jsonld"] = "json-ld"
FORMAT_MAP["xml"] = "xml"


# Whenever rdflib is handed a location instead of data (`Graph.parse(<url>)`, a remote JSON-LD
# `@context` or `@import`), it opens it itself. Those locations come from harvested catalogs, so
# rdflib's two ways of opening them are guarded, and the rest of its loader is left untouched:
# - `_create_input_source_from_location` reads local paths and `file://` URIs with `open()`:
#   only the schemes the SSRF policy allows get through to it;
# - `_urlopen`, its only network call, fetches the request rdflib built through the
#   SSRF-guarded session.
_create_input_source_from_location = rdflib_parser._create_input_source_from_location


def _create_input_source_from_allowed_location(
    file: BinaryIO | TextIO | None,
    format: str | None,
    input_source: InputSource | None,
    location: str,
) -> tuple[URIRef, bool, BinaryIO | TextIO | None, InputSource | None]:
    scheme = urlsplit(location).scheme
    if scheme not in ssrf_policy().allowed_schemes:
        raise BlockedAddressError(f"scheme {scheme!r} is not allowed")
    return _create_input_source_from_location(file, format, input_source, location)


def _guarded_urlopen(request: Request) -> addinfourl:
    response = ssrf_session().request(
        request.get_method(),
        request.full_url,
        headers=dict(request.header_items()),
        data=request.data,
    )
    response.raise_for_status()
    headers = Message()
    for name, value in response.headers.items():
        headers[name] = value
    return addinfourl(BytesIO(response.content), headers, response.url, response.status_code)


rdflib_parser._create_input_source_from_location = _create_input_source_from_allowed_location
rdflib_parser._urlopen = _guarded_urlopen  # pyright: ignore[reportPrivateImportUsage]

# Map serialization formats to MIME types
RDF_MIME_TYPES = {
    "xml": "application/rdf+xml",
    "n3": "text/n3",
    "turtle": "application/x-turtle",
    "nt": "application/n-triples",
    "json-ld": "application/ld+json",
    "trig": "application/trig",
    # Available but not activated
    # 'nquads': 'application/n-quads',
    # 'trix': 'text/xml',
}

# Map accepted MIME types to known formats
ACCEPTED_MIME_TYPES = {
    "application/rdf+xml": "xml",
    "application/xml": "xml",
    "text/n3": "n3",
    "application/x-turtle": "turtle",
    "text/turtle": "turtle",
    "application/n-triples": "nt",
    "application/ld+json": "json-ld",
    "application/json": "json-ld",
    "application/trig": "trig",
    "text/xml": "xml",
    # Available but not activated
    # 'application/n-quads': 'nquads',
    # 'text/xml': 'trix',
}

# Map formats to default used extensions
RDF_EXTENSIONS = {
    "xml": "xml",
    "n3": "n3",
    "turtle": "ttl",
    "nt": "nt",
    "trig": "trig",
    "json-ld": "json",
    # Available but not activated
    # 'nquads': 'nq',
    # 'trix': 'trix',
}

# Includes control characters, unicode surrogate characters and unicode end-of-plane non-characters
ILLEGAL_XML_CHARS = "[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]"

# Map High Value Datasets URIs to keyword categories
EU_HVD_CATEGORIES = {
    "http://data.europa.eu/bna/c_164e0bf5": "Météorologiques",
    "http://data.europa.eu/bna/c_a9135398": "Entreprises et propriété d'entreprises",
    "http://data.europa.eu/bna/c_ac64a52d": "Géospatiales",
    "http://data.europa.eu/bna/c_b79e35eb": "Mobilité",
    "http://data.europa.eu/bna/c_dd313021": "Observation de la terre et environnement",
    "http://data.europa.eu/bna/c_e1da4e07": "Statistiques",
}
HVD_LEGISLATION = "http://data.europa.eu/eli/reg_impl/2023/138/oj"
TAG_TO_EU_HVD_CATEGORIES = {slugify_tag(EU_HVD_CATEGORIES[uri]): uri for uri in EU_HVD_CATEGORIES}

AGENT_ROLE_TO_RDF_PREDICATE = {
    "contact": DCAT.contactPoint,
    "creator": DCT.creator,
    "publisher": DCT.publisher,
    "rightsHolder": DCT.rightsHolder,
    "custodian": GEODCAT.custodian,
    "distributor": GEODCAT.distributor,
    "originator": GEODCAT.originator,
    "principalInvestigator": GEODCAT.principalInvestigator,
    "processor": GEODCAT.processor,
    "resourceProvider": GEODCAT.resourceProvider,
    "user": GEODCAT.user,
}

# Map rdf contact point entity to role
CONTACT_POINT_ENTITY_TO_ROLE = {
    predicate: role for role, predicate in AGENT_ROLE_TO_RDF_PREDICATE.items()
}

URN_UUID_PREFIX = "urn:uuid:"


def localname(uriref: URIRef) -> str:
    return split_uri(uriref)[1]


def guess_format(string):
    """Guess format given an extension or a mime-type"""
    if string in ACCEPTED_MIME_TYPES:
        return ACCEPTED_MIME_TYPES[string]
    return raw_guess_format(string, FORMAT_MAP)


def negociate_content(default="json-ld"):
    """Perform a content negociation on the format given the Accept header"""
    mimetype = request.accept_mimetypes.best_match(ACCEPTED_MIME_TYPES.keys())
    return ACCEPTED_MIME_TYPES.get(mimetype, default)


def want_rdf():
    """Check wether client prefer RDF over the default HTML"""
    mimetype = request.accept_mimetypes.best
    return mimetype in ACCEPTED_MIME_TYPES


# JSON-LD context used for udata DCAT representation
CONTEXT = {
    # Namespaces
    "@vocab": "http://www.w3.org/ns/dcat#",
    "dcat": "http://www.w3.org/ns/dcat#",
    "dct": "http://purl.org/dc/terms/",
    "foaf": "http://xmlns.com/foaf/0.1/",
    "org": "http://www.w3.org/ns/org#",
    "rdfs": "http://www.w3.org/2000/01/rdf-schema#",
    "skos": "http://www.w3.org/2004/02/skos/core#",
    "spdx": "http://spdx.org/rdf/terms#",
    "vcard": "http://www.w3.org/2006/vcard/ns#",
    "schema": "http://schema.org/",
    "hydra": "http://www.w3.org/ns/hydra/core#",
    "freq": "http://purl.org/cld/freq/",
    # Aliased field
    "downloadURL": {"@id": "dcat:downloadURL", "@type": "@id"},
    "accessURL": {"@id": "dcat:accessURL", "@type": "@id"},
    "dataset": {"@id": "dcat:dataset", "@type": "@id"},
    "distribution": {"@id": "dcat:distribution", "@type": "@id"},
    "title": "dct:title",
    "description": "dct:description",
    "issued": {"@id": "dct:issued", "@type": "http://www.w3.org/2001/XMLSchema#dateTime"},
    "modified": {"@id": "dct:modified", "@type": "http://www.w3.org/2001/XMLSchema#dateTime"},
    "language": "dct:language",
    "license": "dct:license",
    "exactMatch": {"@id": "skos:exactMatch", "@type": "@id"},
    "narrowMatch": {"@id": "skos:narrowMatch", "@type": "@id"},
    "rights": "dct:rights",
    "spatial": "dct:spatial",
    "identifier": "dct:identifier",
    "temporal": "dct:temporal",
    "format": "dct:format",
    "accrualPeriodicity": "dct:accrualPeriodicity",
    "homepage": {"@id": "foaf:homepage", "@type": "@id"},
    "publisher": {"@id": "dct:publisher", "@type": "@id"},
    "fn": "vcard:fn",
    "hasEmail": "vcard:email",
    "subOrganizationOf": "org:subOrganizationOf",
    "checksum": "spdx:checksum",
    "algorithm": {"@id": "spdx:algorithm", "@type": "@id"},
    "checksumValue": "spdx:checksumValue",
    "label": "rdfs:label",
    "name": "foaf:name",
    "startDate": "schema:startDate",
    "endDate": "schema:endDate",
    "view": {"@id": "hydra:view", "@type": "@id"},
    "first": {"@id": "hydra:first", "@type": "@id"},
    "last": {"@id": "hydra:last", "@type": "@id"},
    "next": {"@id": "hydra:next", "@type": "@id"},
    "previous": {"@id": "hydra:previous", "@type": "@id"},
    "totalItems": "hydra:totalItems",
}


def serialize_value(value: RdfResource | URIRef | Literal, unwrap: list[URIRef] | None = None):
    """
    If the value is a URIRef or a Literal, return it as a string.
    If the value is a RdfResource:
        - if `unwrap` is set, look for children of the RdfResource in the order they are listed in
          `unwrap`, and return the value of the first matching element (if any),
        - else if the RdfResource identifier is a URIRef or a Literal, return it as a string.
    """
    if isinstance(value, RdfResource):
        for uriref in unwrap or []:
            if val := rdf_value(value, uriref):
                return val
        value = value.identifier
    if isinstance(value, (URIRef, Literal)):
        return value.toPython()
    return None


def rdf_unique_values(
    obj: RdfResource, predicate: URIRef, unwrap: list[URIRef] | None = None
) -> list[str]:
    """Returns a list of unique serialized values for a predicate from a RdfResource"""
    return uniquify(
        value
        for o in obj.objects(predicate=predicate)
        if (value := serialize_value(o, unwrap=unwrap))
    )


def rdf_value(
    obj: RdfResource, predicate: URIRef, default=None, unwrap: list[URIRef] | None = None
):
    """
    Serialize the value for a predicate on a RdfResource,
    expecting one value only or (at most) one per language for Literals.
    """
    value = default_lang_value(obj, predicate)
    return serialize_value(value, unwrap=unwrap) if value else default


def rdf_resource(obj: RdfResource, predicate: URIRef) -> RdfResource | None:
    value = obj.value(predicate)
    return value if isinstance(value, RdfResource) else None


def vocabulary_key(uri: str, vocabulary: Namespace) -> str | None:
    if uri.startswith(vocabulary):
        return uri.removeprefix(vocabulary)


def default_lang_value(obj: RdfResource, predicate: URIRef):
    """
    Return the value with the default language if multiple Literal values exist in different languages.
    """
    candidate_values = list(obj.objects(predicate))
    if not candidate_values:
        return None
    for val in candidate_values:
        if isinstance(val, Literal) and val.language == current_app.config["DEFAULT_LANGUAGE"]:
            return val
    # Defaulting to the first value found
    return candidate_values[0]


class HTMLDetector(HTMLParser):
    def __init__(self, *args, **kwargs):
        HTMLParser.__init__(self, *args, **kwargs)
        self.elements = set()

    def handle_starttag(self, tag, attrs):
        self.elements.add(tag)

    def handle_endtag(self, tag):
        self.elements.add(tag)


def is_html(text):
    parser = HTMLDetector()
    parser.feed(text)
    return bool(parser.elements)


def sanitize_html(text):
    text = text.toPython() if isinstance(text, Literal) else ""
    if is_html(text):
        return parse_html(text)
    else:
        return text.strip()


def url_from_rdf(rdf, prop):
    """
    Try to extract An URL from a resource property.
    It can be expressed in many forms as a URIRef or a Literal
    """
    value = rdf.value(prop)
    return serialize_value(value)


def keywords_from_rdf(rdf):
    """Extract `dcat:keyword` values and theme-derived tags as normalized tags.

    In addition to `dcat:keyword` literals, DCAT theme labels are kept as tags
    for continuity with the tag-based HVD/INSPIRE flows (badges, search, export):
    - the `hvd` tag and the HVD category label when the theme is a known HVD
      category and HVD support is enabled;
    - the `inspire` tag for INSPIRE-scheme themes when INSPIRE support is
      enabled;
    - the theme `skos:prefLabel` (or the literal value) as a label tag.
    The structured themes field is populated separately by `themes_from_rdf`.
    """
    tags = []
    for tag in rdf.objects(DCAT.keyword):
        if isinstance(tag, RdfResource):
            # dcat:keyword should be Literal, not a Resource/URIRef
            log.warning(f"Ignoring dcat:keyword with URI value: {tag.identifier}")
            continue
        tags.append(tag.toPython())
    for theme in rdf.objects(DCAT.theme):
        if isinstance(theme, RdfResource):
            label = rdf_value(theme, SKOS.prefLabel)
            uri = theme.identifier.toPython()
            if current_app.config["HVD_SUPPORT"] and uri in EU_HVD_CATEGORIES:
                # Map label from EU HVD categories
                label = EU_HVD_CATEGORIES[uri]
                # Additionally yield hvd keyword
                tags.append("hvd")
            if current_app.config["INSPIRE_SUPPORT"]:
                if uri.startswith(INSPIRE_THEME_NAMESPACE):
                    tags.append("inspire")
                else:
                    # Check if the theme belongs to the GEMET INSPIRE scheme
                    if scheme := theme.value(SKOS.inScheme):
                        scheme_title = (
                            rdf_value(scheme, DCT.title)
                            or rdf_value(scheme, SKOS.prefLabel)
                            or rdf_value(scheme, RDFS.label)
                        )
                        scheme_uri = scheme.identifier.toPython()
                        if (
                            scheme_title
                            and scheme_title.lower() == "gemet - inspire themes, version 1.0"
                        ) or scheme_uri in INSPIRE_SCHEME_URIS:
                            tags.append("inspire")
        else:
            label = theme.toPython()
        if label:
            tags.append(label)
    return sorted({normalize_tag(tag) for tag in tags if normalize_tag(tag)})


def theme_from_rdf(obj: RdfResource) -> dict | None:
    """Build a `{uri, label, scheme: {uri, label}}` theme from a `dcat:theme` concept node."""
    if isinstance(obj.identifier, BNode):
        return None
    uri = obj.identifier.toPython()
    label = rdf_value(obj, SKOS.prefLabel)
    in_scheme = obj.value(SKOS.inScheme)
    if isinstance(in_scheme, RdfResource) and not isinstance(in_scheme.identifier, BNode):
        scheme_uri = in_scheme.identifier.toPython()
    else:
        scheme_uri = None
    scheme_label_value = None
    if scheme_uri and is_known_scheme(scheme_uri):
        scheme_label_value = vocab_scheme_label(scheme_uri)
    elif isinstance(in_scheme, RdfResource):
        # A scheme may only carry a label (e.g. a blank node written out by
        # `theme_to_rdf` when no scheme URI is known).
        scheme_label_value = (
            rdf_value(in_scheme, DCT.title)
            or rdf_value(in_scheme, SKOS.prefLabel)
            or rdf_value(in_scheme, RDFS.label)
        )
    if not uri:
        return None
    if enriched := vocab_theme(uri):
        return enriched
    return {
        "uri": uri,
        "label": label,
        "scheme": (
            {"uri": scheme_uri, "label": scheme_label_value}
            if scheme_uri or scheme_label_value
            else None
        ),
    }


def themes_from_rdf(rdf) -> list[dict]:
    """Extract structured themes from `dcat:theme` values."""
    themes: dict[str, dict] = {}
    for obj in rdf.objects(DCAT.theme):
        if not isinstance(obj, RdfResource):
            continue
        if theme := theme_from_rdf(obj):
            # Skip themes whose URI fails the SSRF policy (private/local hosts,
            # exotic schemes or unknown TLDs): such identifiers are not stored.
            try:
                uris.validate(theme["uri"], resolve=False)
            except uris.ValidationError:
                log.warning(f"Skipping theme with invalid URI: {theme['uri']}")
                continue
            themes.setdefault(theme["uri"], theme)
    return list(themes.values())


def theme_to_rdf(theme: Theme, graph) -> RdfResource:
    """Serialize a theme to a `dcat:theme` value.

    Only concepts of the bundled vocabularies are described in-line; any other
    URI is emitted as a bare `dcat:theme` reference so a shared graph is not
    clobbered with unrelated triples.
    """
    uri = theme.uri
    node = graph.resource(uri)
    if not is_known_theme(uri):
        return node

    label = theme.label
    scheme = theme.scheme
    scheme_uri = scheme.uri if scheme else None
    scheme_label = scheme.label if scheme else None

    node.set(RDF.type, SKOS.Concept)
    if label:
        node.set(SKOS.prefLabel, Literal(label))
    if scheme_uri or scheme_label:
        # The scheme may only carry a label (e.g. `{"scheme": {"label": ...}}`
        # from the form API): emit it even when no scheme URI is available.
        scheme_node = graph.resource(scheme_uri) if scheme_uri else graph.resource(BNode())
        scheme_node.set(RDF.type, SKOS.ConceptScheme)
        if scheme_label:
            scheme_node.set(SKOS.prefLabel, Literal(scheme_label))
        node.set(SKOS.inScheme, scheme_node)
    return node


def contact_point_name(agent_name: str | None, org_name: str | None) -> str | None:
    if agent_name and org_name:
        return f"{agent_name} ({org_name})"
    return agent_name or org_name or None


def contact_point_email(mbox: str | None) -> str | None:
    """A `mailto:` with nothing behind it announces an address it does not carry."""
    return (mbox or "").removeprefix("mailto:").strip() or None


def contact_points_from_rdf(
    resource: RdfResource,
    predicate: URIRef,
    role: str,
    owner: Organization | User | None,
    dryrun: bool = False,
) -> Iterator[ContactPoint]:
    if not owner:
        return

    for obj in resource.objects(predicate):
        # Parse contact point information
        if isinstance(obj, Literal):
            log.warning(
                f"Found a `Literal` inside {predicate}, `foaf:Agent` or `vcard:Kind` expected."
            )
            infos = obj.toPython(), None, None
        elif predicate == DCAT.contactPoint:
            infos = contact_point_from_vcard(obj)
            if not any(infos):
                infos = contact_point_from_foaf(obj)
        else:
            infos = contact_point_from_foaf(obj)
            if not any(infos):
                infos = contact_point_from_vcard(obj)
        if not any(infos):
            log.warning(f"Empty contact point with role={role}")
            continue
        name, email, contact_form = infos

        # Create of get contact point object
        filters = {
            "name": name,
            "email": email,
            "contact_form": contact_form,
            "role": role,
            **ownership_filter(owner),
        }
        try:
            if dryrun:
                # In dryrun mode, only reuse existing contact points, don't create new ones.
                # Mongoengine doesn't allow referencing unsaved documents.
                contact = ContactPoint.objects.filter(**filters).first()
                if not contact:
                    continue
            else:
                contact, _ = ContactPoint.objects.get_or_create(**filters)
        except mongoengine.errors.ValidationError as validation_error:
            log.warning(f"Unable to validate contact point: {validation_error}", exc_info=True)
            continue

        yield cast(ContactPoint, contact)


def contact_point_from_vcard(obj: RdfResource) -> tuple[str | None, str | None, str | None]:
    contact_point_org = rdf_resource(obj, VCARD.org)  # deprecated vcard:org spec
    name = contact_point_name(
        rdf_value(obj, VCARD.fn),
        rdf_value(obj, VCARD["organization-name"])
        or (
            (
                rdf_value(contact_point_org, VCARD["organization-name"])
                # GeoNetwork incorrectly uses UK spelling
                or rdf_value(contact_point_org, VCARD["organisation-name"])
            )
            if contact_point_org
            else None
        ),
    )
    email = contact_point_email(rdf_value(obj, VCARD.hasEmail) or rdf_value(obj, VCARD.email))
    contact_form = (
        rdf_value(obj, VCARD.hasURL)
        or rdf_value(obj, VCARD.url)
        or rdf_value(obj, VCARD.hasUrl)  # udata previously used incorrect case
        or None
    )
    return name, email, contact_form


def contact_point_from_foaf(obj: RdfResource) -> tuple[str | None, str | None, str | None]:
    if org := rdf_resource(obj, ORG.memberOf):
        name = contact_point_name(
            rdf_value(obj, FOAF.name) or rdf_value(obj, SKOS.prefLabel),
            rdf_value(org, FOAF.name),
        )
        email = rdf_value(obj, FOAF.mbox) or rdf_value(org, FOAF.mbox)
    elif member := rdf_resource(obj, FOAF.member):
        name = contact_point_name(
            rdf_value(member, FOAF.name),
            rdf_value(obj, FOAF.name) or rdf_value(obj, SKOS.prefLabel),
        )
        email = rdf_value(member, FOAF.mbox) or rdf_value(obj, FOAF.mbox)
    else:
        name = contact_point_name(
            rdf_value(obj, FOAF.name) or rdf_value(obj, SKOS.prefLabel),
            None,
        )
        email = rdf_value(obj, FOAF.mbox)
    return name, contact_point_email(email), None


def contact_points_to_rdf(contacts, graph=None):
    """
    Map a contact point to a DCAT/RDF graph
    """
    graph = graph or Graph(namespace_manager=namespace_manager)

    for contact in contacts:
        if contact.id:
            id = URIRef(
                url_for(
                    "api.contact_point",
                    contact_point=contact.id,
                    _external=True,
                )
            )
        else:
            id = BNode()

        node = graph.resource(id)
        role = AGENT_ROLE_TO_RDF_PREDICATE.get(contact.role, DCAT.contactPoint)
        # GeoDCAT-AP spec: Only contactPoint is a VCARD.Kind (like in DCAT). Other roles are FOAF.Agent.
        if role == DCAT.contactPoint:
            node.set(RDF.type, VCARD.Kind)
            if contact.name:
                node.set(VCARD.fn, Literal(contact.name))
            if contact.email:
                node.set(VCARD.hasEmail, URIRef(f"mailto:{contact.email}"))
            if contact.contact_form:
                node.set(VCARD.hasURL, URIRef(contact.contact_form))
        else:
            node.set(RDF.type, FOAF.Agent)
            if contact.name:
                node.set(FOAF.name, Literal(contact.name))
            if contact.email:
                node.set(FOAF.mbox, URIRef(f"mailto:{contact.email}"))
            if contact.contact_form:
                node.set(FOAF.page, URIRef(contact.contact_form))

        yield node, role


def record_id_from_rdf(resource: RdfResource) -> str | None:
    """Extract the record ID of a DCAT resource, if any.

    The record's `dct:identifier` is looked up through its primary topic: either an inner
    `foaf:isPrimaryTopicOf` on the resource pointing to the CatalogRecord, or an outer
    `foaf:primaryTopic` from the CatalogRecord back to the resource. In DCAT, the primary topic
    should be a unique CatalogRecord (if any), but nothing here prevents it from being something
    else.
    """
    graph = resource.graph
    identifier = None
    if is_primary_topic_of := graph.value(
        subject=resource.identifier, predicate=FOAF.isPrimaryTopicOf
    ):
        identifier = graph.value(is_primary_topic_of, DCT.identifier)
    elif primary_topic := graph.value(predicate=FOAF.primaryTopic, object=resource.identifier):
        identifier = graph.value(primary_topic, DCT.identifier)

    if identifier is None:
        return None

    # Some ISO-19115-3 GeoNetwork templates set a codeSpace for the record ID (e.g. the
    # geodata-multilingual.xml template), meaning we have:
    # - mdb:metadataIdentifier/mcc:MD_Identifier/mcc:code = the record ID,
    # - mdb:metadataIdentifier/mcc:MD_Identifier/mcc:codeSpace = "urn:uuid".
    #
    # That codeSpace ends up collapsed in the record dct:identifier. This means dct:identifier
    # differs (by the codeSpace) from the record ID that GeoNetwork uses internally, including for
    # its URLs. So we need to extract the original record ID from dct:identifier to expose a stable
    # record id (e.g. for parent resolution) and build a valid remote_url in remote_url_from_rdf.
    #
    # URN parsing rules depend on the namespace of the URN (urn:<namespace>:...), so there is no
    # generic way to extract the codeSpace. Here we only handle the "uuid" namespace (RFC-4122),
    # which is used in the wild by GeoNetwork (e.g. OFB, Sextant, and likely most future
    # ISO-19115-3 catalogs that use the default templates).
    #
    # Note that the `datatype == xsd:anyURI` test is important. Some *ISO-19139* catalogs are
    # using "urn:...:" prefixes in their gmd:fileIdentifier (e.g. Geo2France), but ISO-19139 has
    # no concept of codeSpace, it's simply a string. So in ISO-19139, what looks like a "prefix"
    # is just an arbitrary part the plain string identifier, with no special meaning.
    if isinstance(identifier, Literal):  # GeoNetwork uses `Literal`
        val = str(identifier).strip()
        if identifier.datatype == XSD.anyURI and val.startswith(URN_UUID_PREFIX):
            val = val.removeprefix(URN_UUID_PREFIX)
        identifier = val

    return str(identifier)


def remote_url_from_rdf(resource: RdfResource, remote_url_prefix: str | None = None) -> str | None:
    """Compute from `remote_url_prefix` if provided and primaryTopic identifier if found.
    Otherwise, use DCAT.landingPage if found and uri validation succeeds.
    In this latter case, use RDF identifier as fallback if uri validation succeeds.
    """
    if remote_url_prefix and (identifier := record_id_from_rdf(resource)):
        return f"{remote_url_prefix.rstrip('/')}/{identifier}"

    landing_page = url_from_rdf(resource, DCAT.landingPage)
    uri = resource.identifier.toPython()
    for candidate in [landing_page, uri]:
        if candidate:
            try:
                uris.validate(candidate)
                return str(candidate)
            except uris.ValidationError:
                continue
    return None


def schema_from_rdf(rdf):
    """
    Try to extract a schema from a conformsTo property.
    Currently the "issued" property is not harvest.
    """
    resource = rdf.value(DCT.conformsTo)
    if not resource:
        return None

    schema = Schema()
    if isinstance(resource, (URIRef, Literal)):
        schema.url = resource.toPython()
    elif isinstance(resource, RdfResource):
        # We try to get the schema "correct" URL.
        # 1. The identifier of the DCT.conformsTo
        # 2. The DCT.type inside the DCT.conformsTo (from some example it's the most precise one)
        # (other not currently used RDF.type)
        url = None
        try:
            url = uris.validate(resource.identifier.toPython())
        except uris.ValidationError:
            try:
                type = resource.value(DCT.type)
                if type is not None:
                    url = uris.validate(type.identifier.toPython())
            except uris.ValidationError:
                pass

        if url is None:
            return None

        schema.url = url
        schema.name = resource.value(DCT.title)
    else:
        return None

    try:
        schema.clean()
        return schema
    except FieldValidationError as e:
        log.warning(f"Invalid schema inside RDF {e}")
        return None


def escape_xml_illegal_chars(val, replacement="?"):
    illegal_xml_chars_RE = re.compile(ILLEGAL_XML_CHARS)
    return illegal_xml_chars_RE.sub(replacement, val)


def paginate_catalog(catalog, graph, datasets, _format, rdf_catalog_endpoint, **values):
    if not format:
        raise ValueError("Pagination requires format")
    catalog.add(RDF.type, HYDRA.Collection)
    catalog.set(HYDRA.totalItems, Literal(datasets.total))
    kwargs = {
        "_format": _format,
        "page_size": datasets.page_size,
        "_external": True,
    }
    values.pop("page", None)
    values.pop("page_size", None)
    kwargs.update(values)

    first_url = url_for(rdf_catalog_endpoint, page=1, **kwargs)
    page_url = url_for(rdf_catalog_endpoint, page=datasets.page, **kwargs)
    last_url = url_for(rdf_catalog_endpoint, page=datasets.pages, **kwargs)
    pagination = graph.resource(URIRef(page_url))
    pagination.set(RDF.type, HYDRA.PartialCollectionView)

    pagination.set(HYDRA.first, URIRef(first_url))
    pagination.set(HYDRA.last, URIRef(last_url))
    if datasets.has_next:
        next_url = url_for(rdf_catalog_endpoint, page=datasets.page + 1, **kwargs)
        pagination.set(HYDRA.next, URIRef(next_url))
    if datasets.has_prev:
        prev_url = url_for(rdf_catalog_endpoint, page=datasets.page - 1, **kwargs)
        pagination.set(HYDRA.previous, URIRef(prev_url))

    catalog.set(HYDRA.view, pagination)

    return catalog


def escape_uri_in_graph(graph: Graph) -> Graph:
    """
    Some invalid uri could exist in the graph and they can't be serialized in N3/Turtle.
    We use a urllib.parse.quote to escape these at best for invalid URIRef.
    """
    escaped_graph = Graph()
    for s, p, o in graph:
        try:
            if isinstance(s, URIRef) and not _is_valid_uri(str(s)):
                encoded_uri = quote(str(s), safe=":/?#[]@!$&'()*+,;=")
                s = URIRef(encoded_uri)
            if isinstance(o, URIRef) and not _is_valid_uri(str(o)):
                encoded_uri = quote(str(o), safe=":/?#[]@!$&'()*+,;=")
                o = URIRef(encoded_uri)
            escaped_graph.add((s, p, o))
        except Exception as e:
            log.exception(f"Failing to escape uri on triplet {s} {p} {o} : {e}")
            continue
    return escaped_graph


def graph_response(graph, format):
    """
    Return a proper flask response for a RDF resource given an expected format.
    """
    fmt = guess_format(format)
    if not fmt:
        abort(404)
    headers = {"Content-Type": RDF_MIME_TYPES[fmt]}
    kwargs = {}
    if fmt == "json-ld":
        kwargs["context"] = CONTEXT
    if isinstance(graph, RdfResource):
        graph = graph.graph
    if fmt in ["n3", "nt", "turtle", "trig"]:
        graph = escape_uri_in_graph(graph)
    return escape_xml_illegal_chars(graph.serialize(format=fmt, **kwargs)), 200, headers


def set_harvested_date(obj, rdf_resource, rdf_term, harvest_attr, fallback=None) -> None:
    """
    Add a date to the RDF resource from the harvest metadata if available.
    Use the fallback value for non harvested objects.
    """
    if obj.harvest and (harvest_attr_value := getattr(obj.harvest, harvest_attr)):
        rdf_resource.set(rdf_term, Literal(harvest_attr_value))
    elif not obj.harvest and fallback:
        rdf_resource.set(rdf_term, Literal(fallback))
