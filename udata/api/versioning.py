from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypedDict

from flask import g, request
from flask_restx import Model
from packaging.version import InvalidVersion, Version

VERSION_HEADER = "X-API-Version"
LATEST_API_VERSION = Version("16.3.0")
OLDEST_API_VERSION = Version("1.0.0")


class VersionChangeInfo(TypedDict):
    version: str
    model: str
    field: str | None
    description: str


VERSION_CHANGES: list[VersionChangeInfo] = []


def get_request_version() -> Version:
    """Return the API version requested via header. Cached on flask.g."""
    if hasattr(g, "_api_version"):
        return g._api_version

    header = request.headers.get(VERSION_HEADER)
    if not header:
        version = OLDEST_API_VERSION
    else:
        try:
            version = Version(header)
        except InvalidVersion:
            from udata.api import api

            api.abort(400, f"Invalid {VERSION_HEADER} header. Expected a version like '16.3.0'.")

    g._api_version = version
    return version


@dataclass
class TransformEntry:
    model: Model
    func: Callable[[dict, Any, str], None]
    version: Version
    description: str


TRANSFORMS: list[TransformEntry] = []


def version_transform(model: Model, before: str, description: str = ""):
    """Register a version transform function for an API model.

    The transform is bound to the model object, not to its name: API v1 and v2
    can each declare a model with the same name and a different shape.

    The decorated function receives (data, obj, context) where:
    - data: the already-marshalled dict (mutable)
    - obj: the original MongoEngine object
    - context: "read" for single objects, "page" for paginated items
    """
    ver = Version(before)

    def decorator(func):
        TRANSFORMS.append(
            TransformEntry(model=model, func=func, version=ver, description=description)
        )
        VERSION_CHANGES.append(
            {
                "version": before,
                "model": model.name.split(" (")[0],
                "field": None,
                "description": description,
            }
        )
        return func

    return decorator


def transforms_for(model: Model) -> list[TransformEntry]:
    return [entry for entry in TRANSFORMS if entry.model is model]


def apply_transforms(
    transforms: list[TransformEntry], data: dict, obj: Any, context: str, version: Version
):
    """Apply the given transforms that target a version newer than the requested one."""
    for entry in transforms:
        if version < entry.version:
            entry.func(data, obj, context)
