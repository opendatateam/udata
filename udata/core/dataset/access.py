from flask import abort

from udata.auth.access import Access, changed_fields, check_content_changes
from udata.auth.grants import Action
from udata.core.dataset.constants import DEFAULT_LICENSE, UpdateFrequency


def check_resource_change(dataset, before, after):
    changed = changed_fields(before, after)
    if "url" in changed:
        Access(dataset, Action.REPLACE_RESOURCE).test()
    # Computed from the URL when the resource is validated.
    if changed - {"url", "urlhash"}:
        Access(dataset, Action.UPDATE_RESOURCE).test()


def check_dataset_change(dataset, before):
    after = dataset.to_mongo()
    changed = changed_fields(before, after)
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
        Access(target, Action.DELETE_RESOURCE).test()
    if new.keys() - old.keys():
        Access(target, Action.CREATE_RESOURCE).test()
    if [i for i in old if i in new] != [i for i in new if i in old]:
        Access(target, Action.REORDER_RESOURCES).test()
    for rid in old.keys() & new.keys():
        check_resource_change(target, old[rid], new[rid])
