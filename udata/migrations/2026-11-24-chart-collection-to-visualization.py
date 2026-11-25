"""
This migration moves the charts from the `chart` collection to `visualization`,
where `Chart` is now stored as a subclass of `Visualization`.

The renamed collection keeps the indexes of `chart`, which lack the `_cls` prefix:
they are dropped so that MongoEngine recreates them (a collection holds a single
text index, so the stale one would block the new one). Slug redirections move to the
`Visualization` namespace, where `SlugField` now looks for them.
"""

import logging

log = logging.getLogger(__name__)


def migrate(db):
    collections = db.list_collection_names()
    charts = db.chart.count_documents({}) if "chart" in collections else 0
    visualizations = db.visualization.count_documents({}) if "visualization" in collections else 0
    # A partial deploy wrote to both collections: merging them is a manual decision.
    conflict = charts and visualizations
    if conflict:
        log.warning(
            f"\tBoth `chart` ({charts}) and `visualization` ({visualizations}) hold "
            "documents: `chart` and its slug redirections are left as is"
        )
    elif charts:
        # `visualization` is empty here: dropping it only drops its indexes
        db.chart.rename("visualization", dropTarget=True)
        db.visualization.drop_indexes()
        log.info(f"\tMoved {charts} chart(s) to the visualization collection")
    elif "chart" in collections:
        # An empty `chart` (left behind or recreated by an old worker) must never replace
        # the visualizations
        db.drop_collection("chart")
        log.info("\tDropped the empty chart collection")

    typed = db.visualization.update_many(
        {"_cls": {"$exists": False}}, {"$set": {"_cls": "Visualization.Chart"}}
    )
    log.info(f"\tSet _cls on {typed.modified_count} visualization(s)")

    if not conflict:
        followed = db.slug_follow.update_many(
            {"namespace": "Chart"}, {"$set": {"namespace": "Visualization"}}
        )
        log.info(f"\tMoved {followed.modified_count} slug redirection(s) to Visualization")
