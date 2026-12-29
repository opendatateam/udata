"""Copy editor assignments into the owning organization's membership records.

Stop old web and worker processes before running this migration. Their Member
model rejects the new field even on reads. See docs/scoped-permissions.md for rollback.
"""

import logging

from udata.auth.grants import Grant, Role, Scope
from udata.core.organization.constants import ASSIGNABLE_OBJECT_TYPES
from udata.core.organization.models import Organization
from udata.mongo import db as models
from udata.utils import camel_to_lodash

log = logging.getLogger(__name__)


def migrate(db):
    # Older membership requests also stored an empty assignments array.
    for org in db.organization.find({"requests.assignments": {"$exists": True}}, {"requests": 1}):
        for request in org["requests"]:
            assignments = request.pop("assignments", [])
            if assignments:
                request["grants"] = [
                    Grant(
                        scope=Scope(camel_to_lodash(ref["_cls"])),
                        target=ref["_ref"].id,
                        role=Role.EDITOR,
                        created_at=request.get("created"),
                    ).to_mongo()
                    for ref in assignments
                ]
        db.organization.update_one({"_id": org["_id"]}, {"$set": {"requests": org["requests"]}})

    copied = stale = existing = 0
    for row in db.assignment.find():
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
            stale += 1
            continue
        grant = Grant(
            id=row["_id"],
            created_at=row.get("created_at"),
            scope=Scope(camel_to_lodash(kind)),
            target=target,
            role=Role.EDITOR,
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
                                    "role": "editor",
                                }
                            }
                        },
                    }
                },
            },
            {"$push": {"members.$.grants": grant.to_mongo()}},
        )
        copied += result.modified_count
        if not result.modified_count:
            if Organization.objects(
                id=row["organization"],
                members__match={"user": row["user"], "role": "partial_editor"},
            ).first():
                existing += 1
            else:
                stale += 1
    log.info("Assignments copied %d, already present %d, stale %d", copied, existing, stale)
