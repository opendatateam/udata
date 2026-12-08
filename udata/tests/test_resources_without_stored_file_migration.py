from datetime import UTC, datetime

import pytest
from mongoengine.connection import get_db

from udata.core.dataset.factories import (
    CommunityResourceFactory,
    DatasetFactory,
    ResourceFactory,
)
from udata.db import migrations
from udata.search import reindex
from udata.tests.api import PytestOnlyDBTestCase

MIGRATION = "2026-12-07-resources-without-stored-file-to-remote.py"
FS_FILENAME = "my-dataset/20240101-120000/data.csv"
URL = "https://www.data.gouv.fr/s/resources/old-platform/data.csv"


def migrate():
    migrations.get(MIGRATION).migrate(get_db())


class ResourcesWithoutStoredFileMigrationTest(PytestOnlyDBTestCase):
    def test_file_resource_without_fs_filename_becomes_remote(self):
        resource = ResourceFactory(filetype="file", url=URL)
        dataset = DatasetFactory(resources=[resource])

        migrate()

        dataset.reload()
        migrated = dataset.resources[0]
        assert migrated.filetype == "remote"
        assert migrated.fs_filename is None
        assert migrated.url == URL
        assert migrated.checksum.value == resource.checksum.value
        assert migrated.filesize == resource.filesize
        assert migrated.mime == resource.mime

    def test_file_resource_with_a_null_fs_filename_becomes_remote(self):
        dataset = DatasetFactory(resources=[ResourceFactory(filetype="file", url=URL)])
        get_db().dataset.update_one(
            {"_id": dataset.id}, {"$set": {"resources.0.fs_filename": None}}
        )

        migrate()

        dataset.reload()
        assert dataset.resources[0].filetype == "remote"

    def test_file_resource_with_an_empty_fs_filename_becomes_remote_without_it(self):
        dataset = DatasetFactory(
            resources=[ResourceFactory(filetype="file", fs_filename="", url=URL)]
        )

        migrate()

        raw = get_db().dataset.find_one({"_id": dataset.id})
        assert raw["resources"][0]["filetype"] == "remote"
        assert "fs_filename" not in raw["resources"][0]

    def test_remote_resource_loses_an_empty_fs_filename(self):
        dataset = DatasetFactory(
            resources=[ResourceFactory(filetype="remote", fs_filename="", url=URL)]
        )

        migrate()

        raw = get_db().dataset.find_one({"_id": dataset.id})
        assert raw["resources"][0]["filetype"] == "remote"
        assert "fs_filename" not in raw["resources"][0]

    def test_only_the_resources_without_stored_file_of_a_dataset_are_switched(self):
        dataset = DatasetFactory(
            resources=[
                ResourceFactory(filetype="file", fs_filename=FS_FILENAME),
                ResourceFactory(filetype="file", url=URL),
                ResourceFactory(filetype="remote", url="https://example.org/data.csv"),
                ResourceFactory(filetype="file", url="https://example.org/other.csv"),
            ]
        )

        migrate()

        dataset.reload()
        assert [r.filetype for r in dataset.resources] == ["file", "remote", "remote", "remote"]
        assert [r.fs_filename for r in dataset.resources] == [FS_FILENAME, None, None, None]

    def test_last_update_follows_the_analysis_of_the_url(self):
        resource = ResourceFactory(
            filetype="file",
            url=URL,
            last_modified_internal=datetime(2020, 1, 1, tzinfo=UTC),
            extras={"analysis:last-modified-at": datetime(2026, 11, 1, tzinfo=UTC)},
        )
        dataset = DatasetFactory(resources=[resource])
        assert dataset.last_update == datetime(2020, 1, 1)

        migrate()

        dataset.reload()
        assert dataset.last_update == datetime(2026, 11, 1)

    def test_an_unavailable_link_counts_in_the_dataset_quality(self):
        resource = ResourceFactory(filetype="file", url=URL, extras={"check:available": False})
        dataset = DatasetFactory(resources=[resource])
        assert dataset.quality_cached["all_resources_available"] is True

        migrate()

        dataset.reload()
        assert dataset.quality_cached["all_resources_available"] is False

    @pytest.mark.options(AUTO_INDEX=True, ELASTICSEARCH_URL="http://localhost:9200")
    def test_switched_datasets_are_reindexed(self, mocker):
        job_reindex = mocker.patch.object(reindex, "delay")
        DatasetFactory(resources=[ResourceFactory(filetype="file", url=URL)])
        DatasetFactory(resources=[ResourceFactory(filetype="file", fs_filename=FS_FILENAME)])
        DatasetFactory(resources=[ResourceFactory(filetype="remote", url=URL)])
        job_reindex.reset_mock()

        migrate()

        job_reindex.assert_called_once()

    @pytest.mark.options(AUTO_INDEX=True, ELASTICSEARCH_URL="http://localhost:9200")
    def test_a_reindexing_failure_is_not_reported_as_an_unchanged_dataset(self, mocker, caplog):
        job_reindex = mocker.patch.object(reindex, "delay")
        dataset = DatasetFactory(resources=[ResourceFactory(filetype="file", url=URL)])
        job_reindex.side_effect = ConnectionError("broker unreachable")

        with pytest.raises(ConnectionError):
            migrate()

        raw = get_db().dataset.find_one({"_id": dataset.id})
        assert raw["resources"][0]["filetype"] == "remote"
        assert "unchanged" not in caplog.text

    def test_a_dataset_failing_to_compute_is_left_untouched(self, caplog):
        unreadable = DatasetFactory(
            resources=[
                ResourceFactory(
                    filetype="file", url=URL, extras={"analysis:last-modified-at": "not a date"}
                )
            ]
        )
        readable = DatasetFactory(resources=[ResourceFactory(filetype="file", url=URL)])
        community = CommunityResourceFactory(filetype="file", url=URL)

        migrate()

        raw = get_db().dataset.find_one({"_id": unreadable.id})
        assert raw["resources"][0]["filetype"] == "file"
        readable.reload()
        community.reload()
        assert readable.resources[0].filetype == "remote"
        assert community.filetype == "remote"
        assert f"Kept dataset {unreadable.id} unchanged" in caplog.text
        assert "1 datasets kept unchanged" in caplog.text
        assert f"udata db unrecord {MIGRATION}" in caplog.text

    def test_resource_without_filetype_is_read_as_file_and_becomes_remote(self):
        dataset = DatasetFactory(resources=[ResourceFactory(filetype="file", url=URL)])
        get_db().dataset.update_one({"_id": dataset.id}, {"$unset": {"resources.0.filetype": ""}})

        migrate()

        raw = get_db().dataset.find_one({"_id": dataset.id})
        assert raw["resources"][0]["filetype"] == "remote"

    def test_community_resource_without_fs_filename_becomes_remote(self):
        community = CommunityResourceFactory(filetype="file", url=URL)

        migrate()

        community.reload()
        assert community.filetype == "remote"
        assert community.url == URL

    def test_community_resource_with_an_empty_fs_filename_becomes_remote_without_it(self):
        community = CommunityResourceFactory(filetype="file", fs_filename="", url=URL)

        migrate()

        raw = get_db().community_resource.find_one({"_id": str(community.id)})
        assert raw["filetype"] == "remote"
        assert "fs_filename" not in raw

    def test_community_resource_holding_a_stored_file_is_untouched(self):
        community = CommunityResourceFactory(filetype="file", fs_filename=FS_FILENAME)

        migrate()

        community.reload()
        assert community.filetype == "file"
        assert community.fs_filename == FS_FILENAME
