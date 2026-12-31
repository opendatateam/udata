from flask import url_for
from mongoengine.connection import get_db

from udata.core.dataset.factories import DatasetFactory
from udata.core.organization.factories import OrganizationFactory
from udata.core.post.factories import PostFactory
from udata.core.user.factories import AdminFactory, UserFactory
from udata.db import migrations
from udata.tests.api import APITestCase


def migrate():
    migrations.get("2026-12-31-remove-post-owners.py").migrate(get_db())


class RemovePostOwnersMigrationTest(APITestCase):
    def test_site_post_loses_its_author(self):
        author = UserFactory()
        post = PostFactory()
        # `update` skips the validation that now rejects an owner.
        post.update(owner=author)
        last_modified = post.reload().last_modified

        migrate()
        post.reload()

        assert post.owner is None
        assert "owner" not in get_db().post.find_one({"_id": post.id})
        assert post.last_modified == last_modified
        # The post is still valid for the model, and a sysadmin still edits it.
        self.login(AdminFactory())
        self.assert200(self.put(url_for("api.post", post=post), {"name": "Renamed"}))

    def test_other_objects_keep_their_owner(self):
        owner = UserFactory()
        dataset = DatasetFactory(owner=owner)
        organization = OrganizationFactory()
        page = PostFactory(organization_page=True, organization=organization)

        migrate()

        assert dataset.reload().owner == owner
        assert page.reload().organization == organization
