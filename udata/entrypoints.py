from functools import cache
from importlib.metadata import EntryPoints, entry_points


@cache
def get_entry_points(group: str) -> EntryPoints:
    """The entry points of `group`, read once per process.

    Each read opens the metadata of every installed package, for packages that don't
    change while the process runs. The tests build an app each, and paid for it each time.
    """
    return entry_points(group=group)
