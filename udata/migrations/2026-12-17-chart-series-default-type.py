"""
A chart series now requires a `type`: the series stored without one (missing or null) were
drawn as lines, so they get `line`.
"""

import logging

log = logging.getLogger(__name__)


def migrate(db):
    result = db.chart.update_many(
        {"content.series": {"$elemMatch": {"type": None}}},
        {"$set": {"content.series.$[typeless].type": "line"}},
        array_filters=[{"typeless.type": None}],
    )
    log.info(f"Gave the line type to the typeless series of {result.modified_count} chart(s)")
