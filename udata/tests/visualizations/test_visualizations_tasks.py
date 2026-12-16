from datetime import datetime

import pytest
from pytz import UTC

from udata.core import storages
from udata.core.user.factories import UserFactory
from udata.core.visualizations.factories import IndicatorFactory, VisualizationFactory
from udata.core.visualizations.models import Visualization
from udata.core.visualizations.tasks import purge_visualizations
from udata.tests.api import PytestOnlyDBTestCase
from udata.tests.helpers import create_test_image


class VisualizationTasksTest(PytestOnlyDBTestCase):
    def test_purge_deleted_visualizations_of_every_type(self):
        user = UserFactory()
        kept = VisualizationFactory(owner=user)
        for content in (None, IndicatorFactory()):
            extra = {"content": content} if content else {}
            VisualizationFactory(owner=user, deleted_at=datetime.now(UTC), **extra)

        purge_visualizations()

        assert list(Visualization.objects) == [kept]

    @pytest.mark.usefixtures("instance_path")
    def test_purge_deletes_the_image_files(self):
        visualization = VisualizationFactory(owner=UserFactory(), deleted_at=datetime.now(UTC))
        visualization.image.save(create_test_image(), filename="visualization.png")
        visualization.save()
        filenames = {visualization.image.filename, visualization.image.original}
        assert all(storages.images.exists(filename) for filename in filenames)

        purge_visualizations()

        assert not any(storages.images.exists(filename) for filename in filenames)
        assert Visualization.objects.count() == 0

    def test_purge_visualization_without_image(self):
        VisualizationFactory(owner=UserFactory(), image=None, deleted_at=datetime.now(UTC))

        purge_visualizations()

        assert Visualization.objects.count() == 0
