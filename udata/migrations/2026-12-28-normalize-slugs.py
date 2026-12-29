"""
Some stored slugs are changed by `slugify`: old ones (`en-mEUR`), and those that got an index
after a crop on a separator (`budget--1`) or after an empty slug (`-1`). The URLs of the API
are built with `slugify(slug)`, so the `uri` of these objects is a 404, or another object.

The old URLs keep working: the routes redirect a value to its normalized slug, or follow the
`SlugFollow` when that slug was taken. Users have no `SlugFollow`: when the normalized slug is
taken, the old URL of a user leads to the other user.
"""

import logging

from udata.core.dataservices.models import Dataservice
from udata.core.visualizations.models import Visualization
from udata.harvest.models import HarvestSource
from udata.models import Dataset, Organization, Post, Reuse, Topic, User
from udata.mongo.slug_fields import populate_slug

log = logging.getLogger(__name__)

MODELS = [
    Dataservice,
    Dataset,
    HarvestSource,
    Organization,
    Post,
    Reuse,
    Topic,
    User,
    Visualization,
]


def migrate(db):
    for model in MODELS:
        count = 0
        # Raw documents, because building all the datasets to read their slug is slow.
        for document in model._get_collection().find({}, {"slug": 1}):
            slug = document.get("slug")
            normalized = model.slug.slugify(slug)
            if normalized == slug:
                continue
            # Deleted or renamed since the start of the loop: nothing left to normalize.
            obj = model.objects(id=document["_id"], slug=slug).only("slug").first()
            if not obj:
                continue
            obj.slug = normalized
            # Finds a free suffix if the slug is taken, and updates the redirects of the
            # previous slugs. `save()` would also change `last_modified` and send signals.
            populate_slug(obj, model.slug)
            model.objects(id=obj.id).update(slug=obj.slug)
            log.info(f"{model.__name__} {obj.id}: slug {slug} renamed to {obj.slug}")
            count += 1
        log.info(f"Normalized the slugs of {count} {model.__name__} objects")
