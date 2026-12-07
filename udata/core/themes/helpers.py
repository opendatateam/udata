import json
import re
from functools import lru_cache
from importlib.resources import files

from udata.i18n import get_locale

from .constants import (
    INSPIRE_THEME_NAMESPACE,
    INSPIRE_THEME_URI_PREFIX,
    LANG_DISPLAY_PRIORITY,
    THEME_SOURCE_MANUAL,
)
from .exceptions import ThemeLabelRequired, ThemeLiteralNotAllowed
from .models import Theme, ThemeCatalog

__all__ = (
    "deduplicate_themes",
    "get_theme_label",
    "hvd_aligned_category_uri",
    "infer_scheme",
    "is_inspire_uri",
    "is_uri",
    "process_uri",
    "resolve_theme",
    "themes_from_input",
)

_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*:")


def is_uri(value) -> bool:
    """Whether a value is a dereferenceable URI (i.e. carries a scheme)."""
    return isinstance(value, str) and bool(_SCHEME_RE.match(value))


def is_inspire_uri(uri: str) -> bool:
    """Whether a URI belongs to the INSPIRE GEMET theme scheme."""
    return uri.startswith(INSPIRE_THEME_URI_PREFIX) and len(uri) > len(INSPIRE_THEME_URI_PREFIX)


def infer_scheme(uri: str) -> str | None:
    """Best-effort scheme URI for a concept URI."""
    if is_inspire_uri(uri):
        return INSPIRE_THEME_NAMESPACE
    head, sep, _ = uri.rpartition("/")
    if head:
        return head
    scheme, sep, _ = uri.partition(":")
    if sep:
        return f"{scheme}:"
    return None


def get_theme_label(data, lang: str | None = None) -> str | None:
    """Best localized label for a catalog entry (a plain dict)."""
    if not isinstance(data, dict):
        return None
    label = data.get("label")
    if isinstance(label, str):
        return label
    if not isinstance(label, dict):
        return None
    if lang is None:
        try:
            lang = get_locale()
        except RuntimeError:
            lang = None
    for candidate in (lang, *LANG_DISPLAY_PRIORITY):
        if not candidate:
            continue
        value = label.get(candidate)
        if value:
            return value
    return None


def process_uri(
    uri: str,
    label: str | None = None,
    source: str = THEME_SOURCE_MANUAL,
) -> Theme | None:
    """Build a Theme for a concept URI, enriching known URIs from the catalog.

    Returns ``None`` when the value is not a URI: themes only hold concepts,
    literals must stay in ``tags``.

    A URI known by the catalog is normalized (label and scheme recomputed).
    An unknown URI keeps the provided label (optional, e.g. for harvest).
    """
    if not is_uri(uri):
        return None
    known = ThemeCatalog.get(uri)
    if known is not None:
        label = get_theme_label(known) or label
        scheme = known.get("scheme") or infer_scheme(uri)
    else:
        scheme = infer_scheme(uri)
    return Theme(uri=uri, label=label, scheme=scheme, source=source)


def resolve_theme(data: dict, source: str = THEME_SOURCE_MANUAL) -> Theme:
    """Validate and build a Theme from a raw API/import entry.

    - refuses literals (a value without a URI scheme);
    - refuses an unknown URI without a label.
    """
    uri = data.get("uri")
    theme = process_uri(uri, label=data.get("label"), source=source)
    if theme is None:
        raise ThemeLiteralNotAllowed(f"Theme without a URI rejected: {uri!r}")
    if not theme.label:
        raise ThemeLabelRequired(f"Label required for unknown theme URI: {uri}")
    return theme


def deduplicate_themes(themes: list[Theme]) -> list[Theme]:
    """Deduplicate themes by URI, first occurrence wins."""
    seen: set[str] = set()
    result: list[Theme] = []
    for theme in themes:
        if theme.uri in seen:
            continue
        seen.add(theme.uri)
        result.append(theme)
    return result


def themes_from_input(items, source: str = THEME_SOURCE_MANUAL) -> list[Theme]:
    """Validate and normalize raw theme entries into a list of `Theme`.

    Strict API/form/import path: refuses literals (a value without a URI
    scheme) and unknown URIs without a label. Raises `ValueError` with a
    human-readable message on the first invalid entry.

    `source` is trusted input (set by the caller), the source of the call
    itself: client-provided entries cannot override it, so API users can never
    self-label themes as harvested.
    """
    if not items:
        return []
    if isinstance(items, (str, bytes)):
        raise TypeError("Themes must be a list of objects")
    themes: list[Theme] = []
    for item in items:
        if isinstance(item, Theme):
            themes.append(item)
            continue
        if not isinstance(item, dict):
            raise TypeError("A theme must be an object with at least a `uri` key")
        try:
            themes.append(resolve_theme(item, source=source))
        except (ThemeLabelRequired, ThemeLiteralNotAllowed) as err:
            raise ValueError(str(err)) from err
    return deduplicate_themes(themes)


@lru_cache
def _load_inspire_hvd_alignments() -> dict:
    """Load the INSPIRE→HVD alignment file once per process (static data)."""
    path = files("udata.core.themes") / "data" / "alignments" / "inspire-hvd.json"
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def hvd_aligned_category_uri(theme_uri: str) -> str | None:
    """Return the HVD category URI aligned with an INSPIRE theme, if any.

    Internal alignment only: never exposed as `skos:closeMatch` in RDF.
    """
    for entry in _load_inspire_hvd_alignments()["alignments"]:
        if entry["theme"] == theme_uri:
            return entry["hvd"]
    return None
