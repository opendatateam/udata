from io import BytesIO

import pytest
from mongoengine.connection import get_db

from udata.core import storages
from udata.core.dataset.factories import CommunityResourceFactory
from udata.core.dataset.models import CommunityResource
from udata.db import migrations
from udata.tests.api import PytestOnlyDBTestCase

MIGRATION = "2026-12-08-delete-orphan-community-resources.py"


def migrate():
    migrations.get(MIGRATION).migrate(get_db())


def orphan(**kwargs):
    # The model now requires a dataset: orphans only exist in documents written before.
    resource = CommunityResourceFactory.build(dataset=None, **kwargs)
    resource.save(validate=False)
    return resource


@pytest.mark.usefixtures("instance_path")
class OrphanCommunityResourcesMigrationTest(PytestOnlyDBTestCase):
    def test_an_orphan_is_deleted_with_its_file(self):
        fs_filename = storages.resources.save(BytesIO(b"abandoned"), filename="abandoned.csv")
        hosted = orphan(filetype="file", fs_filename=fs_filename)
        remote = orphan(filetype="remote")

        migrate()

        assert not CommunityResource.objects(id__in=[hosted.id, remote.id]).count()
        assert not storages.resources.exists(fs_filename)

    def test_a_community_resource_of_a_dataset_is_untouched(self):
        fs_filename = storages.resources.save(BytesIO(b"kept"), filename="kept.csv")
        community = CommunityResourceFactory(filetype="file", fs_filename=fs_filename)

        migrate()

        assert CommunityResource.objects(id=community.id).count() == 1
        assert storages.resources.exists(fs_filename)
