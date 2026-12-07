"""Constants for the themes module."""

# Short-lived cache duration for the themes catalog, in seconds.
THEME_CACHE_DURATION = 60 * 5

# Key of the long-lived cache layer storing the fetched catalog objects.
THEME_CACHE_KEY = "theme-catalog-objects"

# URIs identifying the INSPIRE GEMET theme scheme hosted by the INSPIRE registry.
# Mirrors udata.rdf.INSPIRE_GEMET_THEME_NAMESPACE, duplicated here to avoid a
# circular import between udata.core.themes and udata.rdf/udata.models.
INSPIRE_THEME_NAMESPACE = "http://inspire.ec.europa.eu/theme"
INSPIRE_THEME_URI_PREFIX = f"{INSPIRE_THEME_NAMESPACE}/"
INSPIRE_GEMET_SCHEME_URIS = (
    INSPIRE_THEME_NAMESPACE,
    "http://www.eionet.europa.eu/gemet/inspire_themes",
)

# Where a `themes` entry comes from.
THEME_SOURCE_MANUAL = "manual"
THEME_SOURCE_HARVEST = "harvest"
THEME_SOURCES = (THEME_SOURCE_MANUAL, THEME_SOURCE_HARVEST)

# Default display language priority for catalog labels.
LANG_DISPLAY_PRIORITY = ("fr", "en")
