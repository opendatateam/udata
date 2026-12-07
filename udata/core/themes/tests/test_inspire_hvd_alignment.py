from importlib.resources import files

from udata.core.themes.helpers import hvd_aligned_category_uri
from udata.tests import PytestOnlyTestCase

GEOLOGY_URI = "http://inspire.ec.europa.eu/theme/ge"
TRANSPORT_URI = "http://inspire.ec.europa.eu/theme/tn"
STATISTICS_URI = "http://inspire.ec.europa.eu/theme/su"
UNKNOWN_URI = "http://inspire.ec.europa.eu/theme/zz"

EARTH_ENV_HVD = "http://data.europa.eu/bna/c_dd313021"
MOBILITY_HVD = "http://data.europa.eu/bna/c_b79e35eb"
STATISTICS_HVD = "http://data.europa.eu/bna/c_e1da4e07"


class InspireHvdAlignmentTest(PytestOnlyTestCase):
    def test_geology_aligned_to_earth_observation_and_environment(self):
        assert hvd_aligned_category_uri(GEOLOGY_URI) == EARTH_ENV_HVD

    def test_transport_aligned_to_mobility(self):
        assert hvd_aligned_category_uri(TRANSPORT_URI) == MOBILITY_HVD

    def test_statistical_units_aligned_to_statistics(self):
        assert hvd_aligned_category_uri(STATISTICS_URI) == STATISTICS_HVD

    def test_unmapped_theme_returns_none(self):
        assert hvd_aligned_category_uri(UNKNOWN_URI) is None

    def test_all_alignments_point_to_known_hvd_categories(self):
        path = files("udata.core.themes") / "data" / "alignments" / "inspire-hvd.json"
        import json

        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
        known = set(data["hvd_categories"])
        for entry in data["alignments"]:
            assert entry["hvd"] in known, entry
        assert len(data["alignments"]) > 0
