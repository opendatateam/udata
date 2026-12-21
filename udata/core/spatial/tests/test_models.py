from datetime import timedelta

from udata.tests.api import DBTestCase

from ..factories import GeoZoneFactory
from ..models import GeoZone, SpatialCoverage

A_YEAR = timedelta(days=365)


class SpacialCoverageTest(DBTestCase):
    def test_top_label_empty(self):
        coverage = SpatialCoverage()
        self.assertIsNone(coverage.top_label)

    def test_top_label_single(self):
        zone = GeoZoneFactory(name="name", level="level", code="code")
        coverage = SpatialCoverage(zones=[zone])
        self.assertEqual(coverage.top_label, "name")


class SpatialTemporalResolutionTest(DBTestCase):
    def test_resolve_id_only(self):
        zone = GeoZoneFactory()
        for i in range(3):
            GeoZoneFactory(code=zone.code)

        geoid = f"{zone.level}:{zone.code}"
        result = GeoZone.objects.resolve(geoid, id_only=True)

        self.assertEqual(result, zone.id)

    def test_resolve_by_id_keeps_the_case_of_the_code(self):
        """Parsing a GeoID lowers it, as legacy ones were upper case (`FR/Commune/75056`)."""
        zone = GeoZoneFactory(id="fr:commune:2A004", level="fr:commune", code="2A004")

        self.assertEqual(GeoZone.objects.resolve("fr:commune:2A004"), zone)
        self.assertEqual(GeoZone.objects.resolve("fr:commune:2A004", id_only=True), zone.id)

    def test_resolve_a_legacy_geoid_by_level_and_code(self):
        zone = GeoZoneFactory(level="fr:commune", code="75056")
        GeoZoneFactory(level="fr:departement", code="75056")

        assert GeoZone.objects.resolve("FR/Commune/75056@1942-01-01") == zone
        assert GeoZone.objects.resolve("FR/Commune/75056@1942-01-01", id_only=True) == zone.id
