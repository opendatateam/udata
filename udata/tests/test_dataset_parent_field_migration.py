import pytest
from bson import ObjectId
from mongoengine.connection import get_db

from udata.core.dataset.factories import DatasetFactory
from udata.core.dataset.models import Dataset
from udata.db import migrations
from udata.tests.api import PytestOnlyDBTestCase

MIGRATION = "2026-12-08-dataset-parent-field.py"


def migrate():
    migrations.get(MIGRATION).migrate(get_db())


def raw(dataset):
    return Dataset._get_collection().find_one({"_id": dataset.id})


class DatasetParentMigrationTest(PytestOnlyDBTestCase):
    def test_parent_is_moved_and_extras_are_cleaned(self):
        parent = DatasetFactory()
        child1 = DatasetFactory(extras={"dcat": {"parent": str(parent.id)}, "other": "kept"})
        child2 = DatasetFactory(extras={"dcat": {"license": "odc-odbl", "parent": str(parent.id)}})

        migrate()

        data = raw(child1)
        assert data["parent"] == parent.id
        assert "dcat" not in data["extras"]
        assert data["extras"]["other"] == "kept"
        assert Dataset.objects.get(id=child1.id).parent == parent

        data = raw(child2)
        assert data["parent"] == parent.id
        assert data["extras"]["dcat"] == {"license": "odc-odbl"}
        assert Dataset.objects.get(id=child2.id).parent == parent

    @pytest.mark.parametrize(
        "parent",
        [None, str(ObjectId()), "not-an-id", "self"],
        ids=["none", "missing-parent", "not-an-id", "self-id"],
    )
    def test_invalid_parent_is_dropped(self, parent):
        """A parent which doesn't exist, is not an id, or is the dataset itself is dropped.

        Its raw value is logged, since the migration erases it.
        """
        child = DatasetFactory()
        if parent == "self":
            parent = str(child.id)
        Dataset._get_collection().update_one(
            {"_id": child.id}, {"$set": {"extras.dcat.parent": parent}}
        )

        output = migrations.get(MIGRATION).execute()

        assert ["info", f"dropping parent={parent!r} for doc={child.id}"] in output

        data = raw(child)
        assert "parent" not in data
        assert "dcat" not in data["extras"]

    def test_datasets_without_parent_are_untouched(self):
        dataset = DatasetFactory(extras={"dcat": {"license": "odc-odbl"}})
        before = raw(dataset)

        migrate()

        assert raw(dataset) == before

    def test_migration_is_idempotent(self):
        parent = DatasetFactory()
        child = DatasetFactory(extras={"dcat": {"parent": str(parent.id)}})

        migrate()
        migrate()

        assert raw(child)["parent"] == parent.id
