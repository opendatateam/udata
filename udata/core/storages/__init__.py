import logging
from uuid import uuid4

import flask_storage as fs
from flask import current_app

log = logging.getLogger(__name__)

AUTHORIZED_TYPES = fs.AllExcept(fs.SCRIPTS + fs.EXECUTABLES)


class ConfigurableAuthorizedTypes:
    def __contains__(self, value):
        return value in current_app.config["ALLOWED_RESOURCES_EXTENSIONS"]


CONFIGURABLE_AUTHORIZED_TYPES = ConfigurableAuthorizedTypes()


resources = fs.Storage("resources", CONFIGURABLE_AUTHORIZED_TYPES)
avatars = fs.Storage("avatars", fs.IMAGES)
logos = fs.Storage("logos", fs.IMAGES)
images = fs.Storage("images", fs.IMAGES)
chunks = fs.Storage("chunks", AUTHORIZED_TYPES)
references = fs.Storage("references", AUTHORIZED_TYPES)


def default_image_basename(*args, **kwargs):
    uuid = str(uuid4()).replace("-", "")
    return "/".join((uuid[:2], uuid[2:]))


def stored_image_files(image) -> set[str]:
    if not image:
        return set()
    # The original falls back to the main file when the image was not resized.
    return {image.filename, image.original, *image.thumbnails.values()}


def delete_image_files(image) -> None:
    """Delete the files of an image that no document references anymore.

    Errors are logged, not raised: the change is already in the database, and failing would tell
    the client the opposite.
    """
    for filename in stored_image_files(image):
        try:
            # Not checked first: the S3 backend takes any error of the check for a missing file.
            image.fs.delete(filename)
        except FileNotFoundError:
            pass
        except Exception:
            log.exception(
                f"Could not delete the unreferenced image {filename} from the "
                f"{image.fs.name} storage"
            )


def init_app(app):
    if "BUCKETS_PREFIX" not in app.config:
        app.config["BUCKETS_PREFIX"] = "/s"
    fs.init_app(app, resources, avatars, logos, images, chunks, references)
