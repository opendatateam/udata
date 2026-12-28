from flask import abort

from udata.auth.access import changed_fields, check_content_changes, same_timestamp
from udata.auth.grants import Action
from udata.core.dataset.constants import DEFAULT_LICENSE, UpdateFrequency

CAPABILITIES = {
    "edit": Action.UPDATE_DATASET,
    "delete": Action.DELETE_DATASET,
    "archive": Action.ARCHIVE_DATASET,
    "restore": Action.RESTORE_DATASET,
    "transfer": Action.TRANSFER,
    "change_visibility": Action.DATASET_VISIBILITY,
    "reorder_resources": Action.REORDER_RESOURCES,
    "edit_resources": (
        Action.UPDATE_RESOURCE,
        Action.CREATE_RESOURCE,
        Action.REPLACE_RESOURCE,
        Action.DELETE_RESOURCE,
        Action.REORDER_RESOURCES,
    ),
    "update_resource_metadata": Action.UPDATE_RESOURCE,
    "create_resource": Action.CREATE_RESOURCE,
    "replace_resource": Action.REPLACE_RESOURCE,
    "delete_resource": Action.DELETE_RESOURCE,
}


def check_resource_change(dataset, before, after):
    changed = changed_fields(before, after)
    # Optional text fields can round-trip through the form as either null or "".
    changed = {
        k for k in changed if not (before.get(k) in (None, "") and after.get(k) in (None, ""))
    }
    if "url" in changed:
        dataset.permissions["replace_resource"].test()
    # Computed from the URL when the resource is validated.
    if changed - {"url", "urlhash"}:
        dataset.permissions["update_resource_metadata"].test()


def check_dataset_change(dataset, before):
    after = dataset.to_mongo()
    changed = changed_fields(before, after)
    for name in ("archived", "frequency_date"):
        if name in changed and same_timestamp(before.get(name), after.get(name)):
            changed.remove(name)
    # Read as these defaults when unset, so clients send them back.
    for name, default in (
        ("license", DEFAULT_LICENSE["id"]),
        ("frequency", UpdateFrequency.UNKNOWN),
    ):
        if name in changed and not before.get(name) and after.get(name) == default:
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
