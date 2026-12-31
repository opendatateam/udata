from __future__ import annotations

from mongoengine import EmbeddedDocument
from mongoengine.fields import (
    DateTimeField,
    DictField,
    EmbeddedDocumentField,
    ListField,
    StringField,
)

from udata.mongo.document import UDataDocument as Document

__all__ = ("PeriodicTask",)

CRON = "{minute} {hour} {day_of_month} {month_of_year} {day_of_week}"


class PeriodicTask(Document):
    # Existing jobs are stored in this collection.
    meta = {"collection": "schedules"}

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
    crontab = EmbeddedDocumentField(Crontab, required=True)
    args = ListField()
    kwargs = DictField()
    last_run_at = DateTimeField()
