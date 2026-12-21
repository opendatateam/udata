"""Copy editor assignments into the owning organization's membership records.

Stop old web and worker processes before running this migration. Their Member
model rejects the new field even on reads. See SCOPED_PERMISSIONS.md for rollback.
"""

import logging

from mongoengine.connection import get_db

from udata.auth.grants import Grant, Role, Scope
from udata.core.organization.constants import ASSIGNABLE_OBJECT_TYPES
from udata.core.organization.models import Organization
from udata.mongo import db as models

log = logging.getLogger(__name__)


def migrate(db):
    copied = skipped = 0
    for row in get_db().assignment.find():
        subject = row["subject"]
        kind = subject["_cls"]
        target = subject["_ref"].id
        if (
            kind not in ASSIGNABLE_OBJECT_TYPES
            or not models.resolve_model(kind)
            .objects(id=target, organization=row["organization"])
            .only("id")
            .first()
        ):
            skipped += 1
            continue
        grant = Grant(
            id=row["_id"],
            created_at=row.get("created_at"),
            scope=Scope(kind.lower()),
            target=target,
            roles=[Role.EDITOR],
        )
        result = Organization._get_collection().update_one(
            {
                "_id": row["organization"],
                "members": {
                    "$elemMatch": {
                        "user": row["user"],
                        "role": "partial_editor",
                        "grants": {
                            "$not": {
                                "$elemMatch": {
                                    "scope": grant.scope.value,
                                    "target": target,
                                    "roles": "editor",
                                }
                            }
                        },
                    }
                },
            },
            {"$push": {"members.$.grants": grant.to_mongo()}},
        )
        copied += result.modified_count
        skipped += 1 - result.modified_count
    log.info("Copied %d assignments, skipped %d stale or existing assignments", copied, skipped)
