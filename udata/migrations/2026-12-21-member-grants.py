"""Move organization roles and editor assignments into membership grants.

Stop old web and worker processes before running this migration. Their Member
model rejects the new field even on reads. See docs/scoped-permissions.md for rollback.
"""

import logging

from udata.auth.grants import Action, Grant, Role, Scope
from udata.core.organization.constants import ASSIGNABLE_OBJECT_TYPES
from udata.mongo import db as models
from udata.utils import camel_to_lodash

log = logging.getLogger(__name__)


def convert(record, organization_id):
    # Older records without a stored role defaulted to editor. An explicit
    # grants array without a role has already been migrated, even when empty.
    legacy = "role" in record or "grants" not in record
    grants = record.setdefault("grants", [])
    created = record.get("since") or record.get("created")
    if legacy:
        role = record.pop("role", None) or "editor"
        if role == "partial_editor":
            # Partial editors could also create organization pages.
            rights = [
                Grant.organization_role(organization_id, Role.CONTRIBUTOR),
                Grant(
                    scope=Scope.ORGANIZATION, target=organization_id, permission=Action.CREATE_POST
                ),
            ]
        else:
            rights = [Grant.organization_role(organization_id, Role(role))]
        for grant in rights:
            if created:
                grant.created_at = created
            if not any(grant.identity.items() <= g.items() for g in grants):
                grants.append(grant.to_mongo())
    for ref in record.pop("assignments", []):
        grants.append(
            Grant(
                scope=Scope(camel_to_lodash(ref["_cls"])),
                target=ref["_ref"].id,
                role=Role.EDITOR,
                created_at=created,
            ).to_mongo()
        )


def migrate(db):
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
        member = {"user": row["user"], "role": "partial_editor"}
        result = db.organization.update_one(
            {
                "_id": row["organization"],
                "members": {
                    "$elemMatch": {
                        **member,
                        "grants": {"$not": {"$elemMatch": grant.identity}},
                    }
                },
            },
            {"$push": {"members.$.grants": grant.to_mongo()}},
        )
        copied += result.modified_count
        if not result.modified_count:
            if db.organization.find_one(
                {"_id": row["organization"], "members": {"$elemMatch": member}}, {"_id": 1}
            ):
                existing += 1
            else:
                stale += 1
    log.info("Assignments copied %d, already present %d, stale %d", copied, existing, stale)

    for org in db.organization.find({}, {"members": 1, "requests": 1}):
        for field in ("members", "requests"):
            for record in org.get(field, []):
                convert(record, org["_id"])
        fields = {k: v for k, v in org.items() if k != "_id" and v}
        if fields:
            db.organization.update_one({"_id": org["_id"]}, {"$set": fields})
