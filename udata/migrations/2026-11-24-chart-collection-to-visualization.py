"""
This migration moves the charts from the `chart` collection to `visualization`,
where `Chart` is now stored as a subclass of `Visualization`. It fails without changing
anything when both collections hold documents: merge them, then run it again.

The renamed collection keeps the indexes of `chart`, which lack the `_cls` prefix:
they are dropped so that MongoEngine recreates them (a collection holds a single
text index, so the stale one would block the new one). Slug redirections move to the
`Visualization` namespace, where `SlugField` now looks for them.
"""

import logging

from udata.core.visualizations.constants import MAX_CHART_SERIES

log = logging.getLogger(__name__)

ASIDE = "visualization_before_chart_move"


def migrate(db):
    collections = db.list_collection_names()
    if ASIDE in collections:
        message = (
            f"`{ASIDE}` is left from an earlier run: merge it into `visualization`, drop it, "
            "then run this migration again"
        )
        log.error(f"\t{message}")
        raise RuntimeError(message)

    charts = db.chart.count_documents({}) if "chart" in collections else 0
    visualizations = db.visualization.count_documents({}) if "visualization" in collections else 0
    if charts and visualizations:
        # A partial deploy wrote to both collections: merging them is a manual decision.
        message = (
            f"Both `chart` ({charts}) and `visualization` ({visualizations}) hold documents: "
            "merge them, then run this migration again"
        )
        log.error(f"\t{message}")
        raise RuntimeError(message)

    aside = 0
    if charts:
        # Set aside rather than dropped: a document written since the count must survive
        if "visualization" in collections:
            db.visualization.rename(ASIDE)
        # No dropTarget: a `visualization` recreated meanwhile makes the rename fail
        db.chart.rename("visualization")
        db.visualization.drop_indexes()
        log.info(f"\tMoved {charts} chart(s) to the visualization collection")
        if "visualization" in collections:
            aside = db[ASIDE].count_documents({})
            if not aside:
                db.drop_collection(ASIDE)
    elif "chart" in collections:
        # An empty `chart` (left behind or recreated by an old worker) must never replace
        # the visualizations
        db.drop_collection("chart")
        log.info("\tDropped the empty chart collection")

    typed = db.visualization.update_many(
        {"_cls": {"$exists": False}}, {"$set": {"_cls": "Visualization.Chart"}}
    )
    log.info(f"\tSet _cls on {typed.modified_count} visualization(s)")

    over_limit = [
        str(document["_id"])
        for document in db.visualization.find(
            {f"series.{MAX_CHART_SERIES}": {"$exists": True}}, {"_id": 1}
        )
    ]
    if over_limit:
        log.warning(
            f"\t{len(over_limit)} visualization(s) hold more than {MAX_CHART_SERIES} series "
            f"and fail validation until some are removed: {', '.join(over_limit)}"
        )

    followed = db.slug_follow.update_many(
        {"namespace": "Chart"}, {"$set": {"namespace": "Visualization"}}
    )
    log.info(f"\tMoved {followed.modified_count} slug redirection(s) to Visualization")

    # Raised last: the moved charts must be typed and redirected even then
    if aside:
        message = (
            f"{aside} document(s) reached `visualization` during the move: they are "
            f"kept in `{ASIDE}`, merge them into `visualization`"
        )
        log.error(f"\t{message}")
        raise RuntimeError(message)
