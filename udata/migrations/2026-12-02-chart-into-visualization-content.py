"""
This migration moves what a chart shows (`x_axis`, `y_axis`, `series`) into `content`, a `Chart`,
now that a visualization holds one type among several in that field. The documents stay in
the `chart` collection. Slug redirections move to the `Visualization` namespace, the class
`SlugField` now records them under.

Charts over `MAX_CHART_SERIES` series keep their first `MAX_CHART_SERIES` series, logged with
their ids and the number of series dropped.
"""

import logging

from udata.core.visualizations.constants import MAX_CHART_SERIES

log = logging.getLogger(__name__)

NOT_MIGRATED = {"content": {"$exists": False}}


def migrate(db):
    if "chart" not in db.list_collection_names():
        log.info("No chart collection, nothing to migrate")
        return

    truncate_series(db)

    moved = db.chart.update_many(
        NOT_MIGRATED,
        [
            # A missing `y_axis` stays missing: `$y_axis` adds nothing then.
            {
                "$set": {
                    "content": {
                        "_cls": "Chart",
                        "x_axis": "$x_axis",
                        "y_axis": "$y_axis",
                        "series": "$series",
                    }
                }
            },
            {"$unset": ["x_axis", "y_axis", "series"]},
        ],
    )
    log.info(f"Moved {moved.modified_count} chart(s) into their content")

    followed = db.slug_follow.update_many(
        {"namespace": "Chart"}, {"$set": {"namespace": "Visualization"}}
    )
    log.info(f"Moved {followed.modified_count} slug redirection(s) to Visualization")


def truncate_series(db):
    over_cap = {**NOT_MIGRATED, f"series.{MAX_CHART_SERIES}": {"$exists": True}}
    dropped = [
        f"{doc['_id']} ({doc['count'] - MAX_CHART_SERIES} dropped)"
        for doc in db.chart.find(over_cap, {"count": {"$size": "$series"}}).sort("_id")
    ]
    if not dropped:
        return
    db.chart.update_many(
        over_cap, [{"$set": {"series": {"$slice": ["$series", MAX_CHART_SERIES]}}}]
    )
    log.warning(
        f"{len(dropped)} chart(s) over {MAX_CHART_SERIES} series, truncated to the first "
        f"{MAX_CHART_SERIES}: {', '.join(dropped)}"
    )
