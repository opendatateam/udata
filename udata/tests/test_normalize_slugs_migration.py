from mongoengine.connection import get_db

from udata.core.dataset.factories import DatasetFactory
from udata.core.user.factories import UserFactory
from udata.db import migrations
from udata.tests.api import APITestCase
from udata.tests.helpers import assert_redirects


def migrate():
    migrations.get("2026-12-28-normalize-slugs.py").migrate(get_db())


def set_raw_slug(obj, slug):
    # `update` skips the normalization done on save.
    obj.__class__.objects(id=obj.id).update(slug=slug)


class NormalizeSlugsMigrationTest(APITestCase):
    def test_slug_is_normalized(self):
        dataset = DatasetFactory()
        set_raw_slug(dataset, "budget--ods")
        last_modified = dataset.reload().last_modified

        migrate()
        dataset.reload()

        assert dataset.slug == "budget-ods"
        assert dataset.last_modified == last_modified
        self.assert200(self.get(dataset.self_api_url()))
        assert_redirects(self.get("/api/1/datasets/budget--ods/"), "/api/1/datasets/budget-ods/")

    def test_older_slugs_still_redirect(self):
        dataset = DatasetFactory(title="First title")
        dataset.title = "Second title"
        dataset.save()
        get_db().slug_follow.update_many({}, {"$set": {"new_slug": "budget--ods"}})
        set_raw_slug(dataset, "budget--ods")

        migrate()

        assert_redirects(self.get("/api/1/datasets/first-title/"), "/api/1/datasets/budget-ods/")

    def test_normalized_slug_already_taken(self):
        other = DatasetFactory(title="Budget ods")
        dataset = DatasetFactory()
        set_raw_slug(dataset, "budget--ods")

        migrate()

        assert other.reload().slug == "budget-ods"
        assert dataset.reload().slug == "budget-ods-1"
        assert_redirects(self.get("/api/1/datasets/budget--ods/"), "/api/1/datasets/budget-ods-1/")

    def test_slug_with_only_an_index(self):
        user = UserFactory()
        set_raw_slug(user, "-1")

        migrate()

        assert user.reload().slug == "1"

    def test_normalized_slug_is_untouched(self):
        dataset = DatasetFactory(title="Budget 2026")

        migrate()

        assert dataset.reload().slug == "budget-2026"
