"""
Remove `interval` and `enabled` from the `schedules` documents: only the jobs API could set an
interval or disable a job. A scheduled job now always has a crontab, and unscheduling it is the
way to stop it.

The only interval used on data.gouv.fr is "every hour". The migration stops on any other one, and
on a disabled job, rather than dropping a schedule or starting a job someone had stopped.
"""

import logging

log = logging.getLogger(__name__)

HOURLY = {"minute": "0", "hour": "*", "day_of_week": "*", "day_of_month": "*", "month_of_year": "*"}


def migrate(db):
    converted = db.schedules.update_many(
        {"interval.every": 1, "interval.period": "hours"},
        {"$set": {"crontab": HOURLY}, "$unset": {"interval": ""}},
    ).modified_count
    log.info(f"Converted {converted} PeriodicTask objects from an hourly interval to a crontab")

    unsupported = db.schedules.distinct(
        "name", {"$or": [{"interval": {"$ne": None}}, {"enabled": False}]}
    )
    if unsupported:
        # This version can not load these documents, so its job commands fail on them.
        raise ValueError(
            "With the previous version of udata, unschedule these jobs, then schedule again with "
            f"a cron the ones to keep: {unsupported}"
        )

    db.schedules.update_many({}, {"$unset": {"interval": "", "enabled": ""}})
