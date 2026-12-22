from flask import abort

from udata.auth.access import check_content_changes, same_timestamp
from udata.auth.grants import Action

CAPABILITIES = {
    "edit": Action.UPDATE,
    "delete": Action.DELETE,
    "archive": Action.ARCHIVE,
    "restore": Action.RESTORE,
    "change_visibility": Action.VISIBILITY,
    "reorder_resources": Action.REORDER,
    "edit_resources": (
        Action.UPDATE_RESOURCE,
        Action.CREATE_RESOURCE,
        Action.REPLACE,
        Action.DELETE_RESOURCE,
        Action.REORDER,
    ),
    "update_resource_metadata": Action.UPDATE_RESOURCE,
    "create_resource": Action.CREATE_RESOURCE,
    "replace_resource": Action.REPLACE,
    "delete_resource": Action.DELETE_RESOURCE,
}


def changed_fields(before, after):
    return {k for k in before.keys() | after.keys() if before.get(k) != after.get(k)}


def check_resource_change(dataset, before, after):
    changed = changed_fields(before, after)
    # The form normalizes an empty stored description to an absent value.
    if not before.get("description") and not after.get("description"):
        changed.discard("description")
    if "url" in changed:
        dataset.permissions["replace_resource"].test()
    if changed - {"url"}:
        dataset.permissions["update_resource_metadata"].test()


def check_dataset_change(dataset, before):
    after = dataset.to_mongo()
    changed = changed_fields(before, after)
    for name in ("archived", "frequency_date"):
        if name in changed and same_timestamp(before.get(name), after.get(name)):
            changed.remove(name)
    target = check_content_changes(dataset, changed - {"resources"})
    if "resources" not in changed:
        return
    old = {item["_id"]: item for item in before.get("resources", [])}
    new = {item["_id"]: item for item in after.get("resources", [])}
    if len(new) != len(dataset.resources):
        abort(400, "Duplicate resource ids")
    if old.keys() - new.keys():
        target.permissions["delete_resource"].test()
    if new.keys() - old.keys():
        target.permissions["create_resource"].test()
    if [i for i in old if i in new] != [i for i in new if i in old]:
        target.permissions["reorder_resources"].test()
    for rid in old.keys() & new.keys():
        check_resource_change(target, old[rid], new[rid])
