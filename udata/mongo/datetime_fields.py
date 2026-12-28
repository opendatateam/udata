import logging
from datetime import UTC, date, datetime

from dateutil.parser import parse
from mongoengine import EmbeddedDocument
from mongoengine.fields import BaseField, DateTimeField
from mongoengine.signals import pre_save

from udata.api import fields
from udata.api_fields import field, generate_fields
from udata.i18n import lazy_gettext as _

log = logging.getLogger(__name__)


class DateField(BaseField):
    """
    Store date in iso format
    """

    def to_python(self, value):
        if isinstance(value, date):
            return value
        try:
            value = parse(value, yearfirst=True).date()
        except (ValueError, OverflowError, TypeError):
            # Not a parsable date: leave the value as is for validation to report it.
            pass
        return value

    def to_mongo(self, value):
        if not value:
            return None
        # Read before the validation to compare two versions of a document: an unreadable
        # date is left as is for `validate` to refuse.
        return value.isoformat() if isinstance(value, date) else value

    def prepare_query_value(self, op, value):
        if isinstance(value, date):
            return value.isoformat()
        elif isinstance(value, datetime):
            return value.date.isoformat()
        return value

    def validate(self, value):
        if not isinstance(value, date):
            self.error("DateField only accepts date values")

    def from_input(self, value):
        # An empty string is no date, not an invalid one.
        return self.to_python(value) if value else None


@generate_fields()
class DateRange(EmbeddedDocument):
    start = field(
        DateField(),
        convert_to=fields.ISODateTime(description="The temporal coverage start date"),
    )
    end = field(
        DateField(),
        convert_to=fields.ISODateTime(description="The temporal coverage end date"),
    )

    def to_dict(self):
        return {"start": self.start, "end": self.end}

    def clean(self):
        # `clean()` runs before the fields are validated: an unparsable date is still the
        # value sent, which validation reports.
        if isinstance(self.start, date) and isinstance(self.end, date) and self.start > self.end:
            self.start, self.end = self.end, self.start


class Datetimed:
    created_at = field(
        DateTimeField(
            verbose_name=_("Creation date"), default=lambda: datetime.now(UTC), required=True
        ),
        sortable="created",
        readonly=True,
    )
    last_modified = field(
        DateTimeField(
            verbose_name=_("Last modification date"),
            default=lambda: datetime.now(UTC),
            required=True,
        ),
        sortable=True,
        readonly=True,
        auditable=False,
    )


@pre_save.connect
def set_modified_datetime(sender, document, **kwargs):
    changed = document._get_changed_fields()
    if isinstance(document, Datetimed) and "last_modified" not in changed:
        document.last_modified = datetime.now(UTC)
