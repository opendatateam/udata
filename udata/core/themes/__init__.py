"""
Helpers over the bundled theme vocabularies (INSPIRE themes, EU High-Value
Dataset categories), shipped as static JSON (`data/themes.json`). Both the
INSPIRE and the EU HVD schemes are active for concept enrichment; the
HVD/INSPIRE badge and export flows are still tag-based.
"""

import json
from functools import lru_cache
from pathlib import Path

from flask import current_app
from mongoengine import Q

_DATA_PATH = Path(__file__).parent / "data" / "themes.json"

HVD_SCHEME_URI = "http://data.europa.eu/bna/asd487ae75"
INSPIRE_THEME_NAMESPACE = "http://inspire.ec.europa.eu/theme"
INSPIRE_GEMET_SCHEME_URI = "http://www.eionet.europa.eu/gemet/inspire_themes"

# RDF import detection: feeds may encode INSPIRE themes under the GEMET
# thesaurus scheme (not bundled in themes.json) — recognized here by alias.
INSPIRE_SCHEME_URIS = frozenset([INSPIRE_THEME_NAMESPACE, INSPIRE_GEMET_SCHEME_URI])


@lru_cache
def _data() -> dict:
    with open(_DATA_PATH, encoding="utf-8") as f:
        return json.load(f)


@lru_cache
def _concepts() -> dict[str, dict]:
    """Map `concept uri -> {"label": {lang: label}, "scheme": scheme uri}`."""
    concepts = {}
    for scheme in _data()["schemes"].values():
        for uri, labels in scheme["concepts"].items():
            concepts[uri] = {"label": labels, "scheme": scheme["uri"]}
    return concepts


@lru_cache
def _schemes() -> dict[str, dict]:
    return {uri: scheme for uri, scheme in _data()["schemes"].items()}


def resolve_label(labels: dict[str, str], lang: str | None = None) -> str | None:
    """Resolve labels in `DEFAULT_LANGUAGE → en → any` order."""
    if not labels:
        return None
    if lang is None:
        lang = current_app.config.get("DEFAULT_LANGUAGE", "en")
    if labels.get(lang):
        return labels[lang]
    if labels.get("en"):
        return labels["en"]
    return next(iter(labels.values()), None)


def is_known_scheme(uri: str) -> bool:
    return uri in _schemes() or uri == INSPIRE_GEMET_SCHEME_URI


def is_known_theme(uri: str) -> bool:
    return uri in _concepts()


def theme_label(uri: str, lang: str | None = None) -> str | None:
    concept = _concepts().get(uri)
    return resolve_label(concept["label"], lang) if concept else None


def theme_scheme_uri(uri: str) -> str | None:
    concept = _concepts().get(uri)
    return concept["scheme"] if concept else None


def scheme_label(uri: str, lang: str | None = None) -> str | None:
    scheme = _schemes().get(uri)
    if not scheme and uri == INSPIRE_GEMET_SCHEME_URI:
        scheme = _schemes().get(INSPIRE_THEME_NAMESPACE)
    return resolve_label(scheme["label"], lang) if scheme else None


def theme(uri: str, lang: str | None = None) -> dict | None:
    """Return the enriched `{uri, label, scheme: {uri, label}}` for a known concept."""
    if not is_known_theme(uri):
        return None
    scheme_uri = theme_scheme_uri(uri)
    return {
        "uri": uri,
        "label": theme_label(uri, lang),
        "scheme": {"uri": scheme_uri, "label": scheme_label(scheme_uri, lang)},
    }


def inspire_themes_query() -> Q:
    """Documents carrying an INSPIRE-scheme theme."""
    return Q(themes__scheme__uri__in=INSPIRE_SCHEME_URIS)


def inspire_no_themes_query() -> Q:
    """Documents carrying no INSPIRE-scheme theme."""
    return Q(themes__scheme__uri__nin=INSPIRE_SCHEME_URIS)
