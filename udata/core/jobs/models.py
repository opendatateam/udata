from __future__ import annotations

from mongoengine import EmbeddedDocument
from mongoengine.errors import ValidationError
from mongoengine.fields import (
    BooleanField,
    DateTimeField,
    DictField,
    EmbeddedDocumentField,
    IntField,
    ListField,
    StringField,
)

from udata.i18n import lazy_gettext as _
from udata.mongo.document import UDataDocument as Document

__all__ = ("PERIODS", "PeriodicTask")

CRON = "{minute} {hour} {day_of_month} {month_of_year} {day_of_week}"

#: Authorized values for `PeriodicTask.Interval.period`
PERIODS = ("days", "hours", "minutes", "seconds", "microseconds")


class PeriodicTask(Document):
    # Existing jobs are stored in this collection.
    meta = {"collection": "schedules"}

    class Interval(EmbeddedDocument):
        every = IntField(min_value=0, default=0, required=True)
        period = StringField(choices=PERIODS, required=True)

        @property
        def period_singular(self):
            return self.period[:-1]

        def __str__(self):
            if self.every == 1:
                return _("every {0.period_singular}").format(self)
            return _("every {0.every} {0.period}").format(self)

    class Crontab(EmbeddedDocument):
        minute = StringField(default="*", required=True)
        hour = StringField(default="*", required=True)
        day_of_week = StringField(default="*", required=True)
        day_of_month = StringField(default="*", required=True)
        month_of_year = StringField(default="*", required=True)

        def __str__(self):
            return CRON.format(**self._data)

        @classmethod
        def parse(cls, cron):
            m, h, d, M, W = cron.split()
            return cls(
                minute=m,
                hour=h,
                day_of_month=d,
                month_of_year=M,
                day_of_week=W,
            )

    name = StringField(unique=True, required=True)
    description = StringField()
    task = StringField(required=True)
    crontab = EmbeddedDocumentField(Crontab)
    interval = EmbeddedDocumentField(Interval)
    args = ListField()
    kwargs = DictField()
    enabled = BooleanField(default=False)
    last_run_at = DateTimeField()

    def clean(self):
        """Ensure the task carries exactly one of an interval or a crontab schedule."""
        if self.interval and self.crontab:
            raise ValidationError("Cannot define both interval and crontab schedule.")
        if not (self.interval or self.crontab):
            raise ValidationError("Must define either interval or crontab schedule.")

    @property
    def schedule_display(self) -> str:
        return str(self.interval) if self.interval else str(self.crontab)
