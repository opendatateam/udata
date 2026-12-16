"""
Generate `udata/core/themes/data/themes.json` from the official EU RDF dumps.

Run by maintainers when the source vocabularies change; the generated JSON is
committed to the repository.

Sources:

- INSPIRE themes:  http://publications.europa.eu/resource/distribution/inspire-theme/rdf/skos_core/inspire-theme.rdf
- HVD categories:  http://publications.europa.eu/resource/distribution/high-value-dataset-category/rdf/skos_core/high-value-dataset-category.rdf

Usage::

    udata themes refresh INSPIRE_RDF HVD_RDF [--out PATH]

`INSPIRE_RDF` and `HVD_RDF` are local paths or http(s) URLs to the official
SKOS dumps.
"""

import json
from pathlib import Path

import click
from rdflib import Graph, Literal, URIRef
from rdflib.namespace import RDF, SKOS

from udata.commands import cli
from udata.core.themes import HVD_SCHEME_URI, INSPIRE_THEME_NAMESPACE

HVD_CONCEPT_PREFIX = "http://data.europa.eu/bna/c_"

# Languages shipped in `themes.json`: the instance default and the fallback.
# Other EU languages from the source RDF dumps are dropped at refresh time.
SHIPPED_LANGS = ("en", "fr")


def _collect_labels(graph: Graph, uri: URIRef) -> dict[str, str]:
    labels = {}
    for label in graph.objects(uri, SKOS.prefLabel):
        if isinstance(label, Literal) and label.language and str(label):
            labels[str(label.language)] = str(label)
    return {lang: label for lang, label in labels.items() if lang in SHIPPED_LANGS}


def _parse_scheme(graph: Graph, scheme_uri: str, concept_prefix: str) -> dict:
    """Collect a SKOS scheme's concepts into the bundled-JSON shape."""
    scheme = {
        "uri": scheme_uri,
        "label": _collect_labels(graph, URIRef(scheme_uri)),
        "concepts": {},
    }
    concepts = [
        str(c)
        for c in graph.subjects(RDF.type, SKOS.Concept)
        if isinstance(c, URIRef) and c.startswith(concept_prefix)
    ]
    for uri in sorted(concepts):
        labels = _collect_labels(graph, URIRef(uri))
        if labels:
            scheme["concepts"][uri] = labels
    return scheme


def parse_inspire(graph: Graph) -> dict:
    """Collect the INSPIRE themes from the official SKOS dump."""
    return _parse_scheme(graph, INSPIRE_THEME_NAMESPACE, INSPIRE_THEME_NAMESPACE + "/")


def parse_hvd(graph: Graph) -> dict:
    """Collect the High-Value Dataset categories from the official SKOS dump."""
    return _parse_scheme(graph, HVD_SCHEME_URI, HVD_CONCEPT_PREFIX)


def _load_graph(location: str) -> Graph:
    """Parse an RDF dump from a local path or an http(s) URL.

    udata hardens rdflib's location-based loader so only http(s) schemes get
    through (SSRF guard); local paths therefore can't use `Graph.parse(<path>)`.
    Remote sources still go through that guarded loader, local files are read
    directly and handed to rdflib as a file object, bypassing the location path.
    """
    graph = Graph()
    if location.startswith(("http://", "https://")):
        graph.parse(location)
    else:
        with open(location, "rb") as f:
            graph.parse(file=f)
    return graph


@cli.group("themes")
def themes_group():
    """Manage the bundled themes vocabulary data"""


@themes_group.command("refresh")
@click.argument("inspire_rdf", type=click.STRING)
@click.argument("hvd_rdf", type=click.STRING)
@click.option(
    "--out",
    default=str(Path(__file__).parent / "data" / "themes.json"),
    help="Output JSON path",
)
def refresh(inspire_rdf, hvd_rdf, out):
    """Regenerate `data/themes.json` from the INSPIRE and HVD RDF dumps

    INSPIRE_RDF and HVD_RDF accept a local path or an http(s) URL to the
    official SKOS dumps.
    """
    inspire_graph = _load_graph(inspire_rdf)
    hvd_graph = _load_graph(hvd_rdf)

    inspire_scheme = parse_inspire(inspire_graph)
    hvd_scheme = parse_hvd(hvd_graph)

    for name, scheme in (("INSPIRE", inspire_scheme), ("HVD", hvd_scheme)):
        if not scheme["concepts"]:
            raise ValueError(
                f"No concepts found in the {name} dump: refusing to write an empty scheme"
            )

    data = {
        "schemes": {inspire_scheme["uri"]: inspire_scheme, hvd_scheme["uri"]: hvd_scheme},
    }

    out_path = Path(out)
    out_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    n_inspire = len(inspire_scheme["concepts"])
    n_hvd = len(hvd_scheme["concepts"])
    print(f"Wrote {out_path}")
    print(f"  INSPIRE: {n_inspire} concepts")
    print(f"  HVD: {n_hvd} concepts")
