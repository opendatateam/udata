"""Move the Flask-Security admin role to a platform grant."""

from udata.auth.grants import Grant, Role, Scope


def migrate(db):
    admin = db.role.find_one({"name": "admin"})
    if not admin:
        return
    role_id = admin["_id"]
    for user in db.user.find({"roles": role_id}, {"grants": 1}):
        changes = {"$pull": {"roles": role_id}}
        if not any(grant.get("role") == Role.SYSADMIN for grant in user.get("grants", [])):
            changes["$push"] = {
                "grants": Grant(scope=Scope.PLATFORM, role=Role.SYSADMIN).to_mongo()
            }
        db.user.update_one({"_id": user["_id"], "roles": role_id}, changes)
