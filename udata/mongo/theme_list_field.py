"""
MongoEngine field for a list of `dcat:theme`-like concepts.

`Theme = {uri, label?, scheme?: {uri, label?}}`, deduplicated by `uri`.
"""

from urllib.parse import urlparse

from mongoengine import EmbeddedDocument
from mongoengine.fields import EmbeddedDocumentField, ListField, StringField

from udata.api_fields import field, generate_fields
from udata.core.themes import theme as vocab_theme
from udata.mongo.errors import FieldValidationError


def _is_valid_uri(value: str) -> bool:
    """A non-blank, whitespace-free absolute URI (a scheme is required)."""
    if not isinstance(value, str) or not value.strip():
        return False
    if any(char.isspace() for char in value):
        return False
    parsed = urlparse(value)
    return bool(parsed.scheme) and bool(
        parsed.netloc or parsed.path or parsed.query or parsed.fragment or parsed.params
    )


@generate_fields()
class ThemeScheme(EmbeddedDocument):
    uri = field(StringField())
    label = field(StringField())


@generate_fields()
class Theme(EmbeddedDocument):
    uri = field(StringField(required=True))
    label = field(StringField())
    scheme = field(EmbeddedDocumentField(ThemeScheme))


class ThemeListField(ListField):
    def __init__(self, **kwargs):
        super().__init__(EmbeddedDocumentField(Theme), **kwargs)

    @staticmethod
    def from_input(input):
        """Normalize and validate an API payload of `{uri, label?, scheme: {uri, label?}}` objects."""
        if input is None:
            return []
        if not isinstance(input, (list, tuple, set)):
            raise FieldValidationError("Expected a list of themes", field="themes")

        themes = []
        for value in input:
            if isinstance(value, Theme):
                if not _is_valid_uri(value.uri):
                    raise FieldValidationError("Each theme requires a valid `uri`", field="themes")
                themes.append(value)
                continue
            if not isinstance(value, dict):
                raise FieldValidationError(
                    "Each theme must be an object `{uri, label?, scheme: {uri, label?}}`",
                    field="themes",
                )
            uri = value.get("uri")
            if not _is_valid_uri(uri):
                raise FieldValidationError(
                    "Each theme's `uri` must be a valid absolute URI", field="themes"
                )

            if enriched := vocab_theme(uri):
                themes.append(Theme(**enriched))
                continue

            scheme = value.get("scheme")
            if scheme is not None and not isinstance(scheme, dict):
                raise FieldValidationError(
                    "Each theme's `scheme` must be an object `{uri, label?}`",
                    field="themes",
                )
            scheme = scheme or {}
            scheme_uri = scheme.get("uri")
            if scheme_uri is not None and not _is_valid_uri(scheme_uri):
                raise FieldValidationError(
                    "Each theme's `scheme.uri` must be a valid absolute URI", field="themes"
                )
            label = value.get("label")
            if label is not None and not isinstance(label, str):
                raise FieldValidationError("Each theme's `label` must be a string", field="themes")
            scheme_label = scheme.get("label")
            if scheme_label is not None and not isinstance(scheme_label, str):
                raise FieldValidationError(
                    "Each theme's `scheme.label` must be a string", field="themes"
                )
            theme = Theme(uri=uri, label=label)
            if any(scheme.values()):
                theme.scheme = ThemeScheme(uri=scheme_uri, label=scheme_label)
            themes.append(theme)
        return themes

    @staticmethod
    def _uri(theme):
        return theme.uri if isinstance(theme, Theme) else (theme or {}).get("uri")

    def clean(self, values):
        cleaned, seen = [], set()
        for theme in values or []:
            uri = self._uri(theme)
            if not uri or uri in seen:
                continue
            seen.add(uri)
            cleaned.append(theme)
        return cleaned

    def to_python(self, value):
        return super().to_python(self.clean(value))

    def to_mongo(self, value):
        return super().to_mongo(self.clean(value))

    def validate(self, values):
        super().validate(values)
        for theme in values:
            if not self._uri(theme):
                self.error("Themes must have a `uri`")
