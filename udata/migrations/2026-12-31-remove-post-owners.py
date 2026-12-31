"""
Remove the owner of the posts.

A site post recorded the sysadmin who created it as its owner. Everywhere else, the owner
is the producer of an object, who holds every right on it: the author of a site post never
did, which every permission, notification or spam check on a post had to work around. A
site post belongs to the platform and has no owner, like an organization page, which has
its organization instead.
"""

import logging

log = logging.getLogger(__name__)


def migrate(db):
    result = db.post.update_many({"owner": {"$exists": True}}, {"$unset": {"owner": ""}})
    log.info(f"Removed the owner of {result.modified_count} posts")
