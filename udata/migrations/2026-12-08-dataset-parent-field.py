"""
Move `Dataset.extras["dcat"]["parent"]` to `Dataset.parent` field.

Invalid parents in extras (not in db, bad id, self-reference) are dropped.
Section `extras["dcat"]` is removed if "parent" was the only key present.
"""

import logging

from bson import ObjectId
from pymongo import UpdateOne

log = logging.getLogger(__name__)


def to_object_id(value):
    return ObjectId(value) if ObjectId.is_valid(value) else None


def migrate(db):
    documents = list(db.dataset.find({"extras.dcat.parent": {"$exists": True}}, {"extras.dcat": 1}))
    parent_ids = {doc["_id"]: to_object_id(doc["extras"]["dcat"]["parent"]) for doc in documents}

    candidates = {pid for pid in parent_ids.values() if pid is not None}
    existing = (
        {d["_id"] for d in db.dataset.find({"_id": {"$in": list(candidates)}}, {"_id": 1})}
        if candidates
        else set()
    )

    operations = []
    moved = dropped = 0
    for doc in documents:
        parent_id = parent_ids[doc["_id"]]
        update = {}
        if parent_id is not None and parent_id != doc["_id"] and parent_id in existing:
            update["$set"] = {"parent": parent_id}
            moved += 1
        else:
            log.info(f"ignoring parent={doc['extras']['dcat']['parent']!r} for doc={doc['_id']}")
            dropped += 1
        has_other = len(doc["extras"]["dcat"]) > 1  # "parent" + other
        unset_key = "extras.dcat.parent" if has_other else "extras.dcat"
        update["$unset"] = {unset_key: ""}
        operations.append(UpdateOne({"_id": doc["_id"]}, update))

    if operations:
        db.dataset.bulk_write(operations, ordered=False)

    log.info(f"{moved} valid dataset parents moved.")
    log.info(f"{dropped} invalid dataset parents dropped.")
