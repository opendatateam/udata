import pytest

from udata.core.dataservices.factories import DataserviceFactory
from udata.core.dataset.factories import DatasetFactory
from udata.core.themes.constants import THEME_SOURCE_MANUAL
from udata.core.themes.fields import ThemeListField
from udata.core.themes.models import Theme
from udata.tests.api import PytestOnlyDBTestCase

GEOLOGY_URI = "http://inspire.ec.europa.eu/theme/ge"
TRANSPORT_URI = "http://inspire.ec.europa.eu/theme/tn"
UNKNOWN_URI = "https://example.org/unknown-concept"


class ThemeListFieldTest(PytestOnlyDBTestCase):
    def test_from_input_normalizes_known_uri(self):
        themes = ThemeListField.from_input([{"uri": GEOLOGY_URI}])
        assert len(themes) == 1
        assert themes[0].uri == GEOLOGY_URI
        assert themes[0].source == THEME_SOURCE_MANUAL

    def test_from_input_empty(self):
        assert ThemeListField.from_input(None) == []
        assert ThemeListField.from_input([]) == []

    def test_from_input_deduplicates(self):
        themes = ThemeListField.from_input(
            [{"uri": UNKNOWN_URI, "label": "First"}, {"uri": UNKNOWN_URI, "label": "Second"}]
        )
        assert len(themes) == 1
        assert themes[0].uri == UNKNOWN_URI
        assert themes[0].label == "First"

    def test_from_input_rejects_literal(self):
        with pytest.raises(ValueError):
            ThemeListField.from_input([{"uri": "Géologie"}])

    def test_from_input_rejects_unknown_without_label(self):
        with pytest.raises(ValueError):
            ThemeListField.from_input([{"uri": UNKNOWN_URI}])

    def test_from_input_rejects_string(self):
        with pytest.raises(TypeError):
            ThemeListField.from_input(["Géologie"])

    def test_from_input_accepts_unknown_with_label(self):
        themes = ThemeListField.from_input([{"uri": UNKNOWN_URI, "label": "Custom"}])
        assert len(themes) == 1
        assert themes[0].label == "Custom"


class ThemeModelRoundtripTest(PytestOnlyDBTestCase):
    def test_dataset_save_roundtrip(self):
        dataset = DatasetFactory(themes=[Theme(uri=GEOLOGY_URI, source=THEME_SOURCE_MANUAL)])
        dataset.reload()
        assert len(dataset.themes) == 1
        assert dataset.themes[0].uri == GEOLOGY_URI
        assert dataset.themes[0].source == THEME_SOURCE_MANUAL

    def test_dataservice_save_roundtrip(self):
        dataservice = DataserviceFactory(themes=[Theme(uri=TRANSPORT_URI)])
        dataservice.reload()
        assert len(dataservice.themes) == 1
        assert dataservice.themes[0].uri == TRANSPORT_URI
