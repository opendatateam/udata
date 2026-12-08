"""
This migration moves what a chart shows (`x_axis`, `y_axis`, `series`) into `content`, a `ChartContent`,
now that a visualization holds one type among several in that field. The documents stay in
the `chart` collection. Slug redirections move to the `Visualization` namespace, the class
`SlugField` now records them under.
"""

import logging

log = logging.getLogger(__name__)


def migrate(db):
    moved = db.chart.update_many(
        {"content": {"$exists": False}},
        [
            # A missing `y_axis` stays missing: `$y_axis` adds nothing then.
            {
                "$set": {
                    "content": {
                        "_cls": "ChartContent",
                        "x_axis": "$x_axis",
                        "y_axis": "$y_axis",
                        "series": "$series",
                    }
                }
            },
            {"$unset": ["x_axis", "y_axis", "series"]},
        ],
    )
    log.info(f"\tMoved {moved.modified_count} chart(s) into their content")

    followed = db.slug_follow.update_many(
        {"namespace": "Chart"}, {"$set": {"namespace": "Visualization"}}
    )
    log.info(f"\tMoved {followed.modified_count} slug redirection(s) to Visualization")
