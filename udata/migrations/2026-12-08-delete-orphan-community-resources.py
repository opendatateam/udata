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
    deleted_files = 0
    for orphan in orphans:
        # The document goes first: an interrupted run leaves at worst a file nothing
        # points to, never a resource whose file is gone.
        db.community_resource.delete_one({"_id": orphan["_id"]})
        fs_filename = orphan.get("fs_filename")
        if fs_filename:
            try:
                storages.resources.delete(fs_filename)
                deleted_files += 1
            except FileNotFoundError:
                log.warning(f"File already missing for orphan {orphan['_id']}: {fs_filename}")
        log.info(
            f"Deleted orphan community resource {orphan['_id']} "
            f"created at {orphan.get('created_at_internal')}"
            + (f", file {fs_filename}" if fs_filename else "")
        )
    log.info(f"Deleted {len(orphans)} orphan community resources and {deleted_files} files")
