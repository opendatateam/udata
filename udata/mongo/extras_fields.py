import logging
from collections.abc import Callable
from datetime import date, datetime
from fnmatch import fnmatchcase

from mongoengine import EmbeddedDocument
from mongoengine.fields import BaseField, DateField, DateTimeField, DictField

log = logging.getLogger(__name__)


ALLOWED_TYPES = (str, int, float, bool, datetime, date, list, dict)


class ExtrasField(DictField):
    def __init__(self, keys_types=None, reserved=(), **kwargs):
        self.registered = {}
        self.reserved = reserved
        for key, dbtype in (keys_types or {}).items():
            self.register(key, dbtype)
        super().__init__()

    def register(self, key, dbtype):
        """Register a DB type to add constraint on a given extra key"""
        if not issubclass(dbtype, (BaseField, EmbeddedDocument)):
            raise TypeError("ExtrasField can only register MongoEngine fields")
        self.registered[key] = dbtype

    def is_reserved(self, key: str) -> bool:
        """Whether this key is written by platform services rather than by users.

        Enforced by the write paths that know the caller (forms, apiv2 extras
        endpoints), not by `validate`, which sees neither the identity nor the
        previous value.
        """
        return any(fnmatchcase(key, pattern) for pattern in self.reserved)

    def merge_input(
        self, stored: dict, payload: dict, can_write_reserved: Callable[[], bool]
    ) -> dict:
        """The extras a full-object update writes, given the ones already stored.

        A caller who may not write the reserved keys has them dropped from its payload,
        and keeps the stored ones: a full-object update replaces the whole dict, and
        legitimately echoes the reserved extras it just read (or omits them).
        `can_write_reserved` is only called when a reserved key is involved, so that
        writing plain extras does not depend on an authenticated request.
        """
        if not any(self.is_reserved(key) for key in (*stored, *payload)):
            return payload
        if can_write_reserved():
            return payload
        writable = {key: value for key, value in payload.items() if not self.is_reserved(key)}
        return writable | {key: value for key, value in stored.items() if self.is_reserved(key)}

    def from_input(self, value):
        """Parse the registered date keys of an API payload, which JSON sends as strings.

        The other types arrive typed from JSON and are left to `validate`: converting them
        would turn the string `"false"` into `True`.
        """
        if not isinstance(value, dict):
            return value
        return {key: self._parse_date(key, item) for key, item in value.items()}

    def _parse_date(self, key, item):
        field_class = self.registered.get(key)
        if not isinstance(item, str) or not (
            field_class and issubclass(field_class, (DateTimeField, DateField))
        ):
            return item
        parsed = field_class().to_mongo(item)
        # An unparsable string is kept, so that `validate` names it in its error.
        return item if parsed is None else parsed

    def validate(self, values):
        super().validate(values)

        errors = {}
        for key, value in values.items():
            extra_cls = self.registered.get(key)

            if not extra_cls:
                if not isinstance(value, ALLOWED_TYPES):
                    types = ", ".join(t.__name__ for t in ALLOWED_TYPES)
                    msg = "Value should be an instance of: {types}"
                    errors[key] = msg.format(types=types)
                continue

            try:
                if issubclass(extra_cls, EmbeddedDocument):
                    (
                        value.validate()
                        if isinstance(value, extra_cls)
                        else extra_cls(**value).validate()
                    )
                else:
                    extra_cls().validate(value)
            except Exception as e:  # noqa: BLE001 (every extra's error is reported below)
                errors[key] = getattr(e, "message", str(e))

        if errors:
            self.error("Unsupported types", errors=errors)

    def __call__(self, key):
        def inner(cls):
            self.register(key, cls)
            return cls

        return inner

    def to_python(self, value):
        if isinstance(value, EmbeddedDocument):
            return value
        return super().to_python(value)


class OrganizationExtrasField(ExtrasField):
    def __init__(self, **kwargs):
        super().__init__()

    def validate(self, values):
        super(ExtrasField, self).validate(values)

        errors = {}

        mandatory_keys = ["title", "description", "type"]
        optional_keys = ["choices"]
        valid_types = ["str", "int", "float", "bool", "datetime", "date", "choice"]

        for elem in values.get("custom", []):
            # Check if all mandatory keys are in the dictionary
            if not all(key in elem for key in mandatory_keys):
                errors["custom"] = (
                    "The dictionary does not contain the mandatory keys: 'title', 'description', 'type'."
                )

            # Check if the dictionary contains only keys that are either mandatory or optional
            if not all(key in mandatory_keys + optional_keys for key in elem):
                errors["custom"] = "The dictionary does contains extra keys than allowed ones."

            # Check if the "type" value is one of the valid types
            if elem.get("type") not in valid_types:
                errors["type"] = "Type '{type}' of '{title}' should be one of: {types}".format(
                    type=elem.get("type"), title=elem.get("title"), types=valid_types
                )

            # Check if the "choices" key is present only if the type is "choice" and it's not an empty list
            is_choices_valid = True
            if elem.get("type") == "choice":
                is_choices_valid = (
                    "choices" in elem
                    and isinstance(elem["choices"], list)
                    and len(elem["choices"]) > 0
                )
            elif "choices" in elem:
                is_choices_valid = False
            if not is_choices_valid:
                errors["choices"] = (
                    "The 'choices' key must be an non empty list and can only be present when type 'choice' is selected."
                )

        if errors:
            self.error("Custom extras error", errors=errors)
