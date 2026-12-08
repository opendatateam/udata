from datetime import datetime
from unittest.mock import MagicMock, patch

from pytz import UTC

from udata.core.user.factories import UserFactory
from udata.core.visualizations.factories import IndicatorContentFactory, VisualizationFactory
from udata.core.visualizations.models import Visualization
from udata.core.visualizations.tasks import purge_visualizations
from udata.tests.api import PytestOnlyDBTestCase


class VisualizationTasksTest(PytestOnlyDBTestCase):
    def test_purge_deleted_visualizations_of_every_type(self):
        user = UserFactory()
        kept = VisualizationFactory(owner=user)
        for content in (None, IndicatorContentFactory()):
            extra = {"content": content} if content else {}
            VisualizationFactory(owner=user, deleted_at=datetime.now(UTC), **extra)

        purge_visualizations()

        assert list(Visualization.objects) == [kept]

    def test_purge_visualization_without_image(self):
        """It should purge a deleted visualization without image files"""
        VisualizationFactory(owner=UserFactory(), image=None, deleted_at=datetime.now(UTC))
        mock_storage = MagicMock()

        with patch("udata.core.visualizations.models.images", mock_storage):
            purge_visualizations()

        assert mock_storage.delete.call_count == 0
        assert Visualization.objects.count() == 0
