from collections import Counter
from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from udata.core import storages
from udata.core.user.factories import UserFactory
from udata.core.visualizations.activities import UserUpdatedVisualization
from udata.core.visualizations.factories import ChartFactory, IndicatorFactory
from udata.core.visualizations.models import Visualization
from udata.core.visualizations.tasks import purge_visualizations
from udata.tests.api import PytestOnlyDBTestCase
from udata.tests.helpers import create_test_image


class VisualizationTasksTest(PytestOnlyDBTestCase):
    @pytest.mark.usefixtures("instance_path")
    def test_purge_visualization_with_image(self):
        """It should purge a deleted visualization and delete each of its image files once"""
        chart = ChartFactory(deleted_at=datetime.now(UTC))
        chart.image.save(create_test_image(), filename="chart.png")
        chart.save()
        filenames = [chart.image.filename, chart.image.original]

        with patch.object(storages.images, "delete", wraps=storages.images.delete) as delete:
            purge_visualizations()

        assert Visualization.objects(id=chart.id).count() == 0
        assert not any(storages.images.exists(filename) for filename in filenames)
        deleted = Counter(call.args[0] for call in delete.call_args_list)
        assert set(filenames) <= set(deleted)
        assert set(deleted.values()) == {1}

    def test_purge_keeps_visualizations_not_deleted(self):
        """It should only purge the deleted visualizations"""
        kept = ChartFactory()
        purged = ChartFactory(deleted_at=datetime.now(UTC))

        purge_visualizations()

        assert Visualization.objects(id=kept.id).count() == 1
        assert Visualization.objects(id=purged.id).count() == 0

    def test_purge_removes_a_deleted_indicator(self):
        indicator = IndicatorFactory(deleted_at=datetime.now(UTC))
        purge_visualizations()
        assert Visualization.objects(id=indicator.id).count() == 0

    def test_purge_removes_the_activities_of_the_purged_visualization(self):
        kept = ChartFactory()
        purged = ChartFactory(deleted_at=datetime.now(UTC))
        for chart in kept, purged:
            UserUpdatedVisualization.objects.create(actor=UserFactory(), related_to=chart)

        purge_visualizations()

        assert not UserUpdatedVisualization.objects(related_to=purged.id)
        assert UserUpdatedVisualization.objects(related_to=kept.id).count() == 1
