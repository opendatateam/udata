"""Exceptions for the themes module."""


class ThemeError(Exception):
    """Base exception for themes errors."""


class ThemesCatalogNotFoundException(ThemeError):
    """The themes catalog endpoint does not exist (HTTP 404)."""


class ThemesCacheUnavailableException(ThemeError):
    """No themes content is available, not even from the long-term cache."""


class ThemeLiteralNotAllowed(ThemeError):
    """A literal (non-URI) value cannot be stored in `themes`."""


class ThemeLabelRequired(ThemeError):
    """A theme with an unknown URI requires an explicit label."""
