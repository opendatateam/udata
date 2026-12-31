from datetime import datetime

import pytest
from mongoengine.errors import ValidationError

from udata.core.dataset.factories import DatasetFactory
from udata.core.discussions.factories import DiscussionFactory
from udata.core.topic.activities import (
    UserCreatedTopic,
    UserCreatedTopicElement,
    UserDeletedTopicElement,
    UserUpdatedTopic,
    UserUpdatedTopicElement,
)
from udata.core.topic.factories import (
    TopicElementDatasetFactory,
    TopicElementFactory,
    TopicFactory,
    TopicWithElementsFactory,
)
from udata.core.topic.models import Topic, TopicElement
from udata.core.user.factories import UserFactory
from udata.search import reindex
from udata.tests.api import PytestOnlyAPITestCase, PytestOnlyDBTestCase
from udata.tests.helpers import assert_emit


@pytest.fixture
def job_reindex(mocker):
    return mocker.patch.object(reindex, "delay")


# Indexing the datasets of a topic builds their URLs, which needs the API routes.
class TopicReindexTest(PytestOnlyAPITestCase):
    @pytest.mark.options(AUTO_INDEX=True, ELASTICSEARCH_URL="http://localhost:9200")
    def test_save_indexes_topic_with_its_elements(self, mocker):
        """The document sent to Elasticsearch holds the titles of the elements"""
        client = mocker.patch("udata.search.get_elastic_client").return_value

        topic = TopicWithElementsFactory()

        # reindex only logs the errors of the consumer and of the client
        client.index_topic.assert_called()
        indexed = client.index_topic.call_args.args[0]
        assert indexed.id == str(topic.id)
        assert indexed.elements_titles == [element.title for element in topic.elements]


class TopicModelTest(PytestOnlyDBTestCase):
    @pytest.mark.options(AUTO_INDEX=True, ELASTICSEARCH_URL="http://localhost:9200")
    def test_topic_save_reindexes_topic(self, job_reindex):
        topic = TopicFactory()

        job_reindex.reset_mock()
        topic.name = "new_name"
        topic.save()
        job_reindex.assert_called_once_with("Topic", str(topic.id))

    def test_topic_element_change_reindexes_its_dataset(self, job_reindex):
        """The dataset index holds its topics: adding or removing one must reindex it"""
        topic = TopicFactory()
        dataset = DatasetFactory()

        element = TopicElementDatasetFactory(topic=topic, element=dataset)
        job_reindex.assert_called_once_with("Dataset", str(dataset.id))

        job_reindex.reset_mock()
        element.delete()
        job_reindex.assert_called_once_with("Dataset", str(dataset.id))

    def test_topic_activities(self, app, mocker):
        # A user must be authenticated for activities to be emitted
        from flask_login import login_user

        user = UserFactory()

        mock_created = mocker.patch.object(UserCreatedTopic, "emit")
        mock_updated = mocker.patch.object(UserUpdatedTopic, "emit")

        with app.test_request_context():
            login_user(user)

            with assert_emit(Topic.on_create):
                topic = TopicFactory(owner=user)
                mock_created.assert_called()

            with assert_emit(Topic.on_update):
                topic.name = "new name"
                topic.save()
                mock_updated.assert_called()

    def test_topic_element_activities(self, app, mocker):
        # A user must be authenticated for activities to be emitted
        from flask_login import login_user

        user = UserFactory()

        mock_topic_created = mocker.patch.object(UserCreatedTopic, "emit")
        mock_topic_updated = mocker.patch.object(UserUpdatedTopic, "emit")
        mock_element_created = mocker.patch.object(UserCreatedTopicElement, "emit")
        mock_element_updated = mocker.patch.object(UserUpdatedTopicElement, "emit")
        mock_element_deleted = mocker.patch.object(UserDeletedTopicElement, "emit")

        with app.test_request_context():
            login_user(user)

            topic = TopicFactory(owner=user)

            # Reset mocks after topic creation since it emits activities
            mock_topic_created.reset_mock()
            mock_topic_updated.reset_mock()

            # Test TopicElement creation
            element = TopicElementDatasetFactory(topic=topic)
            mock_element_created.assert_called_once()
            mock_topic_created.assert_not_called()
            mock_topic_updated.assert_not_called()
            mock_element_updated.assert_not_called()
            mock_element_deleted.assert_not_called()

            call_args = mock_element_created.call_args
            assert call_args[0][0] == topic  # related_to
            assert call_args[0][1] == topic.organization  # organization
            assert call_args[1]["extras"]["element_id"] == str(element.id)

            mock_element_created.reset_mock()

            # Test TopicElement update
            element.title = "Updated title"
            element.extras = {"key": "value"}
            element.save()
            mock_element_updated.assert_called_once()
            mock_topic_created.assert_not_called()
            mock_topic_updated.assert_not_called()
            mock_element_created.assert_not_called()
            mock_element_deleted.assert_not_called()

            call_args = mock_element_updated.call_args
            assert call_args[0][0] == topic  # related_to
            assert call_args[0][1] == topic.organization  # organization
            assert call_args[0][2] == ["title", "extras"]  # changed_fields
            assert call_args[1]["extras"]["element_id"] == str(element.id)

            mock_element_updated.reset_mock()

            # Test TopicElement deletion
            element_id = element.id
            element.delete()

            # Deletion should only trigger delete activity
            mock_element_deleted.assert_called_once()
            mock_element_updated.assert_not_called()
            mock_topic_created.assert_not_called()
            mock_topic_updated.assert_not_called()
            mock_element_created.assert_not_called()

            # Verify delete activity arguments
            delete_call_args = mock_element_deleted.call_args
            assert delete_call_args[0][0] == topic  # related_to
            assert delete_call_args[0][1] == topic.organization  # organization
            assert delete_call_args[1]["extras"]["element_id"] == str(element_id)

    def test_topic_element_wrong_class(self):
        # use a model instance that is not supported
        discussion = DiscussionFactory()
        topic = TopicFactory()
        with pytest.raises(ValidationError):
            TopicElementFactory(topic=topic, element=discussion)

    def test_topic_element_change_updates_topic_last_modified(self, job_reindex):
        """Creating, updating or deleting a TopicElement should bump the topic's last_modified"""
        # mongoengine returns naive datetimes on reload, so compare against a naive value
        old = datetime(2000, 1, 1)
        topic = TopicFactory()

        # Use .update() (bypasses pre_save) to plant an old timestamp before each op
        Topic.objects(id=topic.id).update(last_modified=old)
        element = TopicElementDatasetFactory(topic=topic)
        topic.reload()
        assert topic.last_modified > old

        Topic.objects(id=topic.id).update(last_modified=old)
        element.title = "Updated title"
        element.save()
        topic.reload()
        assert topic.last_modified > old

        Topic.objects(id=topic.id).update(last_modified=old)
        element.delete()
        topic.reload()
        assert topic.last_modified > old

    @pytest.mark.options(AUTO_INDEX=True, ELASTICSEARCH_URL="http://localhost:9200")
    def test_topic_element_change_reindexes_topic_once(self, job_reindex):
        """Creating, updating or deleting a TopicElement should reindex the topic exactly once"""
        topic = TopicFactory()

        def topic_reindex_calls():
            return [c for c in job_reindex.call_args_list if c.args == ("Topic", str(topic.id))]

        job_reindex.reset_mock()
        element = TopicElementDatasetFactory(topic=topic)
        assert len(topic_reindex_calls()) == 1

        job_reindex.reset_mock()
        element.title = "Updated title"
        element.save()
        assert len(topic_reindex_calls()) == 1

        job_reindex.reset_mock()
        element.delete()
        assert len(topic_reindex_calls()) == 1

    def test_topic_deletion_deletes_associated_elements(self):
        """Test that deleting a topic also deletes its associated TopicElements"""
        topic = TopicWithElementsFactory()

        element_ids = [elem.id for elem in topic.elements]
        assert len(element_ids) > 0

        topic.delete()

        for element_id in element_ids:
            assert TopicElement.objects(id=element_id).first() is None
