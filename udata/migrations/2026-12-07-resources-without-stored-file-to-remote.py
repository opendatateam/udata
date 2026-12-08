"""
Switch to remote the file resources holding no stored file.

A file resource is the local resource of a file on our storage, kept in its
`fs_filename`. Some have none: links to third-party portals harvested before
harvesting set them remote, links created through the API without a filetype,
links to pages of the former site, and files of the former platforms that were
lost. The files that could be recovered for datasets not harvested were restored
in production from 2026-12-03 to 2026-12-07. Each remaining resource is a link,
to a third-party file, to a page or to a lost file: it becomes a remote
resource, its url left untouched.

An empty `fs_filename` is not a stored file either, but deleting its resource
asks the storage to delete an empty key: it is unset on every resource first,
which is also what makes the switch below, matching an absent `fs_filename`,
take these resources.

A remote resource takes its last modification date from the analysis of its url
when it has one (a harvested modification date still comes first), and its
availability counts in the dataset quality: the `last_update` and
`quality_cached` of each dataset are computed with its resources switched, then
written along with the switch, and the dataset reindexed. A dataset whose
computation fails is left untouched and logged. The migration is still recorded
as applied: once the dataset is fixed, `udata db unrecord` this migration, then
`udata db migrate` switches it.
"""

import logging
from pathlib import Path

from udata.models import Dataset

log = logging.getLogger(__name__)

# `None` matches an absent field as well as an explicit null. The model reads an
# absent `filetype` as "file".
WITHOUT_STORED_FILE = {"filetype": {"$in": ["file", None]}, "fs_filename": None}


def migrate(db):
    result = db.dataset.update_many(
        {"resources.fs_filename": ""},
        {"$unset": {"resources.$[empty].fs_filename": ""}},
        array_filters=[{"empty.fs_filename": ""}],
    )
    log.info(f"Empty fs_filename unset in {result.modified_count} datasets.")
    result = db.community_resource.update_many({"fs_filename": ""}, {"$unset": {"fs_filename": ""}})
    log.info(f"Empty fs_filename unset on {result.modified_count} community resources.")

    switched_count = 0
    dataset_count = 0
    failed_count = 0
    datasets = Dataset.objects(__raw__={"resources": {"$elemMatch": WITHOUT_STORED_FILE}})
    for dataset in datasets.no_cache().timeout(False):
        switched = [r for r in dataset.resources if r.filetype == "file" and r.fs_filename is None]
        for resource in switched:
            resource.filetype = "remote"
        # Only the computation is guarded: once the update below is written, a
        # failure to queue the reindexing must not report the dataset unchanged.
        try:
            dataset.last_update = dataset.compute_last_update()
            dataset.compute_quality()
        except Exception:
            log.exception(f"Kept dataset {dataset.id} unchanged")
            failed_count += 1
            continue
        # Not save(): it would validate the whole dataset, which legacy data can
        # fail, and emit post_save (spam detection, activities). This writes
        # last_update and quality_cached with the switch in a single update, then
        # reindexes the dataset.
        dataset._atomic_resources_update(
            __raw__={"$set": {"resources.$[link].filetype": "remote"}},
            array_filters=[{f"link.{key}": value for key, value in WITHOUT_STORED_FILE.items()}],
        )
        log.info(f"Turned remote: dataset {dataset.id}, resources {[str(r.id) for r in switched]}")
        switched_count += len(switched)
        dataset_count += 1
    log.info(f"{switched_count} dataset resources turned remote in {dataset_count} datasets.")
    if failed_count:
        log.warning(
            f"{failed_count} datasets kept unchanged, listed above: fix them, then run "
            f"`udata db unrecord {Path(__file__).name}` and `udata db migrate`."
        )

    community_ids = db.community_resource.distinct("_id", WITHOUT_STORED_FILE)
    db.community_resource.update_many(
        {"_id": {"$in": community_ids}, **WITHOUT_STORED_FILE}, {"$set": {"filetype": "remote"}}
    )
    log.info(f"Turned remote: community resources {[str(id) for id in community_ids]}")
    log.info(f"{len(community_ids)} community resources turned remote.")
