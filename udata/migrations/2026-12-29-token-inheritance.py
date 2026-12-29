"""Preserve personal keys issued before explicit permissions were introduced."""

from udata.auth.grants import Grant, Role, Scope


def migrate(db):
    for token in db.api_token.find({"scopes": "sysadmin"}, {"created_at": 1}):
        grant = Grant(scope=Scope.PLATFORM, role=Role.SYSADMIN)
        if token.get("created_at"):
            grant.created_at = token["created_at"]
        db.api_token.update_one(
            {"_id": token["_id"], "scopes": "sysadmin"},
            {
                "$set": {"grants": [grant.to_mongo()], "inherit_permissions": False},
                "$unset": {"scopes": ""},
            },
        )
    db.api_token.update_many(
        {},
        [
            {
                "$set": {
                    "inherit_permissions": {
                        "$ifNull": [
                            "$inherit_permissions",
                            {"$and": ["$user", {"$not": ["$restricted"]}]},
                        ]
                    }
                }
            },
            {"$unset": ["scopes", "restricted", "issued_as_sysadmin"]},
        ],
    )
