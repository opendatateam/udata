from mongoengine.fields import EmbeddedDocumentField, ListField

from .helpers import themes_from_input
from .models import Theme

__all__ = ("ThemeListField",)


class ThemeListField(ListField):
    """A mongodb `ListField` of `Theme`, with write-path normalization.

    The `from_input` hook is picked up by `udata.api_fields.patch()` (and any
    caller calling a model attribute's `from_input`) so JSON payloads carrying
    raw theme dicts are validated and normalized before being stored.
    """

    def __init__(self, **kwargs):
        super().__init__(EmbeddedDocumentField(Theme), **kwargs)

    @staticmethod
    def from_input(input):
        return themes_from_input(input) or []
