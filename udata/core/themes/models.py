import json
import logging
from importlib.resources import files

import requests
from flask import current_app
from mongoengine import EmbeddedDocument
from mongoengine.fields import StringField

from udata.api_fields import field, generate_fields
from udata.app import cache
from udata.http import http_session

from .constants import (
    INSPIRE_THEME_NAMESPACE,
    INSPIRE_THEME_URI_PREFIX,
    THEME_CACHE_DURATION,
    THEME_CACHE_KEY,
    THEME_SOURCE_MANUAL,
    THEME_SOURCES,
)

log = logging.getLogger(__name__)

__all__ = ("Theme", "ThemeCatalog")


@generate_fields()
class Theme(EmbeddedDocument):
    """A structured theme reference, based on a concept URI.

    `label` and `scheme` are denormalized read/display hints: the URI is the
    source of truth, enriched from the catalog when it is a known concept.
    """

    uri = field(StringField(required=True, min_length=1))
    label = field(StringField())
    scheme = field(StringField())
    source = field(StringField(choices=THEME_SOURCES, default=THEME_SOURCE_MANUAL))

    def __str__(self):
        return self.label or self.uri

    def __repr__(self):
        return f"<Theme uri={self.uri} label={self.label!r}>"


def _load_fallback():
    """Load the embedded themes catalog shipped with the module.

    The file is generated from the official vocabularies (INSPIRE GEMET) and
    carries its own version/source metadata.
    """
    path = files("udata.core.themes") / "data" / "themes.json"
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


# Memoized without a timeout: the fallback is static (generated data), and a
# per-process memo avoids re-reading the file on every call (even with cache
# backends disabled, such as NullCache in tests).
@cache.memoize(timeout=None)
def _fallback_catalog():
    return _load_fallback()


class ThemeCatalog:
    """Access to the themes catalog, cache-first with an embedded fallback.

    Modeled after `ResourceSchema` (udata.core.dataset.models): a short-lived
    memoized layer for normal operations and a long-lived cache (key
    `theme-catalog-objects`) to always be able to serve some content even when
    the catalog endpoint is down.

    Unlike `ResourceSchema`, the catalog is optional: when there is no endpoint
    configured, or every fetch (and cache) fails, the embedded fallback shipped
    in `udata/core/themes/data/themes.json` is returned.
    """

    @staticmethod
    @cache.memoize(timeout=THEME_CACHE_DURATION)
    def all() -> list[dict]:
        """Return the collection of catalog themes as plain dicts.

        Total function: it never raises, so themes resolution can never block a
        write. When the catalog endpoint is reachable, its content is stored in
        a long-lived cache; otherwise (no endpoint, network error, empty or
        malformed content) the long-lived cache is served, falling back to the
        embedded catalog.
        """
        endpoint = current_app.config.get("THEME_CATALOG_URL")
        cache_hit = cache.get(THEME_CACHE_KEY)

        if endpoint is None:
            return cache_hit or _fallback_catalog()["themes"]

        try:
            response = http_session().get(endpoint, timeout=5)
            response.raise_for_status()
            data = response.json()
        except (requests.exceptions.RequestException, ValueError) as err:
            log.warning(f"Error while getting themes catalog from {endpoint}: {err}")
            themes = cache_hit
        else:
            themes = data.get("themes", []) if isinstance(data, dict) else []
            if themes:
                cache.set(THEME_CACHE_KEY, themes)
            else:
                log.warning(f"No themes content found in catalog at {endpoint}")
                themes = cache_hit

        if not themes:
            log.warning("No cached themes catalog content, using embedded fallback")
            return _fallback_catalog()["themes"]

        return themes

    @staticmethod
    def get(uri: str) -> dict | None:
        """Return the catalog entry matching a concept URI, if known."""
        for theme in ThemeCatalog.all():
            if theme.get("uri") == uri:
                return theme
        return None

    @staticmethod
    def get_by_label(label: str) -> dict | None:
        """Resolve a theme by one of its catalog labels (GEMET/GeoNetwork alias).

        Labels are compared case-insensitively.
        """
        label = label.lower()
        for theme in ThemeCatalog.all():
            theme_label = theme.get("label")
            candidates = theme_label.values() if isinstance(theme_label, dict) else []
            if any(str(value).lower() == label for value in candidates):
                return theme
        return None

    @staticmethod
    def is_inspire(uri: str) -> bool:
        """Whether a URI belongs to the INSPIRE GEMET theme scheme."""
        return uri.startswith(INSPIRE_THEME_URI_PREFIX) or uri in (f"{INSPIRE_THEME_NAMESPACE}",)
