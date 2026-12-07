import pytest
import requests

from udata.app import cache
from udata.core.themes.exceptions import ThemeLabelRequired, ThemeLiteralNotAllowed
from udata.core.themes.helpers import (
    deduplicate_themes,
    is_uri,
    process_uri,
    resolve_theme,
)
from udata.core.themes.models import Theme, ThemeCatalog
from udata.tests import PytestOnlyTestCase

GEOLOGY_URI = "http://inspire.ec.europa.eu/theme/ge"
UNKNOWN_URI = "https://example.org/unknown-concept"
CATALOG_URL = "https://example.com/themes"

MOCK_THEME = {
    "uri": GEOLOGY_URI,
    "label": {"fr": "Géologie", "en": "Geology"},
    "scheme": "http://inspire.ec.europa.eu/theme",
    "scheme_label": {"fr": "INSPIRE", "en": "INSPIRE"},
}

MOCK_CATALOG = {"themes": [MOCK_THEME]}


class ThemeCatalogTest(PytestOnlyTestCase):
    @pytest.mark.options(THEME_CATALOG_URL=CATALOG_URL)
    def test_fetch_catalog(self, rmock):
        rmock.get(CATALOG_URL, json=MOCK_CATALOG)
        assert ThemeCatalog.all.uncached() == [MOCK_THEME]

    @pytest.mark.options(THEME_CATALOG_URL=CATALOG_URL)
    def test_fetch_success_caches(self, rmock, mocker):
        cache_mock_set = mocker.patch.object(cache, "set")
        rmock.get(CATALOG_URL, json=MOCK_CATALOG)
        assert ThemeCatalog.all.uncached() == [MOCK_THEME]
        cache_mock_set.assert_called_once()

    @pytest.mark.options(THEME_CATALOG_URL=CATALOG_URL)
    def test_fetch_error_uses_long_term_cache(self, rmock, mocker):
        mocker.patch.object(cache, "get", return_value=[MOCK_THEME])
        rmock.get(CATALOG_URL, status_code=500)
        assert ThemeCatalog.all.uncached() == [MOCK_THEME]

    @pytest.mark.options(THEME_CATALOG_URL=CATALOG_URL)
    def test_fetch_error_timeout_falls_back_to_embedded(self, rmock, mocker):
        mocker.patch.object(cache, "get", return_value=None)
        rmock.get(CATALOG_URL, exc=requests.exceptions.ConnectTimeout)
        themes = ThemeCatalog.all.uncached()
        assert GEOLOGY_URI in {theme["uri"] for theme in themes}

    @pytest.mark.options(THEME_CATALOG_URL=None)
    def test_no_catalog_url_uses_embedded_fallback(self):
        themes = ThemeCatalog.all.uncached()
        assert GEOLOGY_URI in {theme["uri"] for theme in themes}

    @pytest.mark.options(THEME_CATALOG_URL=None)
    def test_get_known_theme(self):
        entry = ThemeCatalog.get(GEOLOGY_URI)
        assert entry is not None
        assert entry["uri"] == GEOLOGY_URI

    @pytest.mark.options(THEME_CATALOG_URL=None)
    def test_get_unknown_theme(self):
        assert ThemeCatalog.get(UNKNOWN_URI) is None

    @pytest.mark.options(THEME_CATALOG_URL=None)
    def test_get_by_label(self):
        entry = ThemeCatalog.get_by_label("Géologie")
        assert entry is not None
        assert entry["uri"] == GEOLOGY_URI


class ThemeTest(PytestOnlyTestCase):
    @pytest.mark.options(THEME_CATALOG_URL=None)
    def test_process_known_uri_normalizes_label_and_scheme(self):
        theme = process_uri(GEOLOGY_URI)
        assert isinstance(theme, Theme)
        assert theme.uri == GEOLOGY_URI
        assert theme.label == "Géologie"
        assert theme.scheme == "http://inspire.ec.europa.eu/theme"
        assert theme.source == "manual"

    @pytest.mark.options(THEME_CATALOG_URL=None)
    def test_process_unknown_uri_keeps_provided_label(self):
        theme = process_uri(UNKNOWN_URI, label="Mon concept")
        assert theme is not None
        assert theme.label == "Mon concept"
        assert theme.source == "manual"

    @pytest.mark.options(THEME_CATALOG_URL=None)
    def test_process_literal_returns_none(self):
        assert process_uri("Géologie") is None

    @pytest.mark.options(THEME_CATALOG_URL=None)
    def test_is_uri(self):
        assert is_uri("http://inspire.ec.europa.eu/theme/ge")
        assert is_uri("urn:concept:ge")
        assert not is_uri("Géologie")
        assert not is_uri(None)

    @pytest.mark.options(THEME_CATALOG_URL=None)
    def test_resolve_theme_unknown_without_label_raises(self):
        with pytest.raises(ThemeLabelRequired):
            resolve_theme({"uri": UNKNOWN_URI})

    @pytest.mark.options(THEME_CATALOG_URL=None)
    def test_resolve_theme_literal_raises(self):
        with pytest.raises(ThemeLiteralNotAllowed):
            resolve_theme({"uri": "Géologie"})

    @pytest.mark.options(THEME_CATALOG_URL=None)
    def test_resolve_theme_unknown_with_label_ok(self):
        theme = resolve_theme({"uri": UNKNOWN_URI, "label": "Mon concept"})
        assert theme.uri == UNKNOWN_URI
        assert theme.label == "Mon concept"

    @pytest.mark.options(THEME_CATALOG_URL=None)
    def test_deduplicate_themes(self):
        theme_a = process_uri(GEOLOGY_URI)
        theme_b = process_uri(UNKNOWN_URI, label="B")
        result = deduplicate_themes([theme_a, theme_b, theme_a])
        assert [theme.uri for theme in result] == [GEOLOGY_URI, UNKNOWN_URI]
