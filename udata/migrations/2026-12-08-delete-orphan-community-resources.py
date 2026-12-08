"""
Delete the community resources without a dataset, along with their file.

They come from two paths, both closed in 2020:
- purging a dataset nullified its community resources instead of deleting them, until
  `purge_datasets` deleted them too (July 2020);
- uploading a community resource created it without a dataset, which the PUT sent right
  after set: an upload abandoned in between left an orphan, until the upload set the
  dataset itself (udata 2.4, October 2020).

No page shows them, and their datasets no longer exist. They are deleted here so that a
community resource always has a dataset.
"""

import logging

from udata.core import storages

log = logging.getLogger(__name__)


def migrate(db):
    orphans = list(
        db.community_resource.find({"dataset": None}, {"fs_filename": 1, "created_at_internal": 1})
    )
    for orphan in orphans:
        if orphan.get("fs_filename"):
            storages.resources.delete(orphan["fs_filename"])
        log.info(
            f"Deleted orphan community resource {orphan['_id']} "
            f"created at {orphan.get('created_at_internal')}, "
            f"fs_filename {orphan.get('fs_filename')}"
        )
    result = db.community_resource.delete_many({"_id": {"$in": [o["_id"] for o in orphans]}})
    log.info(f"Deleted {result.deleted_count} orphan community resources")
