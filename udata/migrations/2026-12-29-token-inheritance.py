"""Preserve personal keys issued before explicit permissions were introduced."""


def migrate(db):
    db.api_token.update_many(
        {"inherit_permissions": {"$exists": False}},
        [
            {
                "$set": {
                    "inherit_permissions": {
                        "$and": ["$user", {"$not": ["$restricted"]}],
                    }
                }
            },
            {"$unset": "restricted"},
        ],
    )
