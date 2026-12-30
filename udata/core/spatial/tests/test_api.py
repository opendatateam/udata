import pytest
from flask import url_for

from udata.core.dataset.constants import FULL_OBJECTS_HEADER
from udata.core.dataset.factories import DatasetFactory
from udata.core.dataset.models import Dataset
from udata.core.organization.factories import OrganizationFactory
from udata.core.spatial.factories import (
    SAMPLE_GEOM,
    GeoLevelFactory,
    GeoZoneFactory,
    SpatialCoverageFactory,
)
from udata.core.spatial.models import GeoZone, spatial_granularities
from udata.core.spatial.tasks import compute_geozones_metrics
from udata.core.topic.factories import TopicFactory
from udata.tests.api import APITestCase, PytestOnlyAPITestCase
from udata.tests.helpers import assert200, create_geozones_fixtures
from udata.utils import faker


class SpatialApiTest(APITestCase):
    def test_zones_api_one(self):
        zone = GeoZoneFactory()

        url = url_for("api.zones", ids=[zone.id])
        response = self.get(url)
        self.assert200(response)

        self.assertEqual(len(response.json["features"]), 1)

        feature = response.json["features"][0]
        self.assertEqual(feature["type"], "Feature")
        self.assertEqual(feature["id"], zone.id)

        properties = feature["properties"]
        self.assertEqual(properties["name"], zone.name)
        self.assertEqual(properties["code"], zone.code)
        self.assertEqual(properties["level"], zone.level)
        self.assertEqual(properties["uri"], zone.uri)

    def test_zones_api_many(self):
        zones = [GeoZoneFactory() for _ in range(3)]

        url = url_for("api.zones", ids=zones)
        response = self.get(url)
        self.assert200(response)

        self.assertEqual(len(response.json["features"]), len(zones))

        for zone, feature in zip(zones, response.json["features"]):
            self.assertEqual(feature["type"], "Feature")
            self.assertEqual(feature["id"], zone.id)

            properties = feature["properties"]
            self.assertEqual(properties["name"], zone.name)
            self.assertEqual(properties["code"], zone.code)
            self.assertEqual(properties["level"], zone.level)
            self.assertEqual(properties["uri"], zone.uri)

    def test_zones_api_unknown_id(self):
        zone = GeoZoneFactory()

        response = self.get(url_for("api.zones", ids=[zone.id, "unknown"]))
        self.assert404(response)

    def test_suggest_zones_on_name(self):
        """It should suggest zones based on its name"""
        for i in range(4):
            GeoZoneFactory(name=f"name-test-{i}" if i % 2 else faker.word())

        response = self.get(url_for("api.suggest_zones", q="name-test", size=5))
        self.assert200(response)

        self.assertEqual(len(response.json), 2)

        for suggestion in response.json:
            self.assertIn("id", suggestion)
            self.assertIn("name", suggestion)
            self.assertIn("code", suggestion)
            self.assertIn("uri", suggestion)
            self.assertIn("level", suggestion)
            self.assertIn("name-test", suggestion["name"])

    def test_suggest_zones_on_id(self):
        """It should suggest zones based on its id"""
        zone = GeoZoneFactory()
        for _ in range(2):
            GeoZoneFactory()

        response = self.get(url_for("api.suggest_zones", q=zone.id))
        self.assert200(response)

        self.assertEqual(response.json[0]["id"], zone["id"])

    def test_suggest_zones_sorted(self):
        """It should suggest zones based on its name"""
        country_level = GeoLevelFactory(id="country", name="country", admin_level=10)
        region_level = GeoLevelFactory(id="region", name="region", admin_level=20)
        country_zone = GeoZoneFactory(name="name-test-country", level=country_level.id)
        region_zone = GeoZoneFactory(name="name-test-region", level=region_level.id)

        response = self.get(url_for("api.suggest_zones", q="name-test", size=5))
        self.assert200(response)

        self.assertEqual(len(response.json), 2)
        self.assertEqual((response.json[0]["id"]), country_zone.id)
        self.assertEqual((response.json[1]["id"]), region_zone.id)

    def test_suggest_zones_filtered_by_level(self):
        """It should only suggest zones of the requested levels"""
        country_level = GeoLevelFactory(id="country", name="country", admin_level=10)
        region_level = GeoLevelFactory(id="region", name="region", admin_level=20)
        commune_level = GeoLevelFactory(id="commune", name="commune", admin_level=80)
        country_zone = GeoZoneFactory(name="name-test-country", level=country_level.id)
        region_zone = GeoZoneFactory(name="name-test-region", level=region_level.id)
        GeoZoneFactory(name="name-test-commune", level=commune_level.id)

        response = self.get(url_for("api.suggest_zones", q="name-test", level="region"))
        self.assert200(response)
        self.assertEqual([zone["id"] for zone in response.json], [region_zone.id])

        # Filtering after the size cut would keep only the country and return nothing.
        response = self.get(url_for("api.suggest_zones", q="name-test", level="region", size=1))
        self.assert200(response)
        self.assertEqual([zone["id"] for zone in response.json], [region_zone.id])

        response = self.get(
            url_for("api.suggest_zones", q="name-test", level=["country", "region"])
        )
        self.assert200(response)
        self.assertEqual([zone["id"] for zone in response.json], [country_zone.id, region_zone.id])

        response = self.get(url_for("api.suggest_zones", q="name-test", level=""))
        self.assert200(response)
        self.assertEqual(len(response.json), 3)

    def test_suggest_zones_unknown_level(self):
        """It should reject an unknown level"""
        GeoLevelFactory(id="fr:region", name="region", admin_level=20)

        response = self.get(url_for("api.suggest_zones", q="name-test", level="region"))
        self.assert400(response)
        self.assertIn("region", response.json["message"])

    def test_suggest_zones_filtered_by_zone(self):
        """It should suggest listed zones whatever their level, OR-ed with levels"""
        country_level = GeoLevelFactory(id="country", name="country", admin_level=10)
        region_level = GeoLevelFactory(id="region", name="region", admin_level=20)
        france = GeoZoneFactory(id="country:fr", name="name-test-france", level=country_level.id)
        GeoZoneFactory(id="country:de", name="name-test-germany", level=country_level.id)
        region_zone = GeoZoneFactory(name="name-test-region", level=region_level.id)

        response = self.get(url_for("api.suggest_zones", q="name-test", zone="country:fr"))
        self.assert200(response)
        self.assertEqual([zone["id"] for zone in response.json], [france.id])

        response = self.get(
            url_for("api.suggest_zones", q="name-test", level="region", zone="country:fr")
        )
        self.assert200(response)
        self.assertEqual([zone["id"] for zone in response.json], [france.id, region_zone.id])

        # A listed zone still has to match q.
        response = self.get(
            url_for("api.suggest_zones", q="name-test-region", level="region", zone="country:fr")
        )
        self.assert200(response)
        self.assertEqual([zone["id"] for zone in response.json], [region_zone.id])

        response = self.get(url_for("api.suggest_zones", q="name-test", zone=""))
        self.assert200(response)
        self.assertEqual(len(response.json), 3)

    def test_suggest_zones_unknown_zone(self):
        """It should reject an unknown zone"""
        GeoZoneFactory(id="country:fr", name="name-test-france")

        response = self.get(
            url_for("api.suggest_zones", q="name-test", zone=["country:fr", "country:FR"])
        )
        self.assert400(response)
        self.assertIn("country:FR", response.json["message"])

    def test_suggest_zones_on_code(self):
        """It should suggest zones based on its code"""
        for i in range(4):
            GeoZoneFactory(code=f"code-test-{i}" if i % 2 else faker.word())

        response = self.get(url_for("api.suggest_zones", q="code-test", size=5))
        self.assert200(response)

        self.assertEqual(len(response.json), 2)

        for suggestion in response.json:
            self.assertIn("id", suggestion)
            self.assertIn("name", suggestion)
            self.assertIn("code", suggestion)
            self.assertIn("level", suggestion)
            self.assertIn("uri", suggestion)
            self.assertIn("code-test", suggestion["code"])

    def test_suggest_zones_no_match(self):
        """It should not provide zones suggestions if no match"""
        for i in range(3):
            GeoZoneFactory(name=5 * f"{i}", code=3 * f"{i}")

        response = self.get(url_for("api.suggest_zones", q="xxxxxx", size=5))
        self.assert200(response)
        self.assertEqual(len(response.json), 0)

    def test_suggest_zones_unicode(self):
        """It should suggest zones based on its name"""
        for i in range(4):
            GeoZoneFactory(name=f"name-testé-{i}" if i % 2 else faker.word())

        response = self.get(url_for("api.suggest_zones", q="name-testé", size=5))
        self.assert200(response)

        self.assertEqual(len(response.json), 2)

        for suggestion in response.json:
            self.assertIn("id", suggestion)
            self.assertIn("name", suggestion)
            self.assertIn("code", suggestion)
            self.assertIn("level", suggestion)
            self.assertIn("uri", suggestion)
            self.assertIn("name-testé", suggestion["name"])

    def test_suggest_zones_empty(self):
        """It should not provide zones suggestion if no data is present"""
        response = self.get(url_for("api.suggest_zones", q="xxxxxx", size=5))
        self.assert200(response)
        self.assertEqual(len(response.json), 0)

    def test_spatial_levels(self):
        GeoLevelFactory(id="fr:region", name="French region", admin_level=40)
        GeoLevelFactory(id="custom", name="Not translated")

        response = self.get(url_for("api.spatial_levels", lang="fr"))
        self.assert200(response)
        assert sorted(response.json, key=lambda level: level["id"]) == [
            {"id": "custom", "name": "Not translated"},
            {"id": "fr:region", "name": "Région française"},
        ]

    def test_spatial_granularities(self):
        levels = [GeoLevelFactory() for _ in range(3)]

        response = self.get(url_for("api.spatial_granularities"))
        self.assert200(response)
        self.assertEqual(len(response.json), len(levels) + 2)

    def test_zone_datasets_empty(self):
        paca, _bdr, _arles = create_geozones_fixtures()
        response = self.get(url_for("api.zone_datasets", id=paca.id))
        self.assert200(response)
        self.assertEqual(response.json, [])

    def test_zone_datasets(self):
        paca, _bdr, _arles = create_geozones_fixtures()
        organization = OrganizationFactory()
        for _ in range(3):
            DatasetFactory(
                organization=organization, spatial=SpatialCoverageFactory(zones=[paca.id])
            )

        response = self.get(url_for("api.zone_datasets", id=paca.id))
        self.assert200(response)
        self.assertEqual(len(response.json), 3)

    def test_zone_datasets_with_size(self):
        paca, _bdr, _arles = create_geozones_fixtures()
        organization = OrganizationFactory()
        for _ in range(3):
            DatasetFactory(
                organization=organization, spatial=SpatialCoverageFactory(zones=[paca.id])
            )

        response = self.get(url_for("api.zone_datasets", id=paca.id, size=2))
        self.assert200(response)
        self.assertEqual(len(response.json), 2)

    def test_zone_datasets_with_dynamic(self):
        paca, _bdr, _arles = create_geozones_fixtures()
        organization = OrganizationFactory()
        for _ in range(3):
            DatasetFactory(
                organization=organization, spatial=SpatialCoverageFactory(zones=[paca.id])
            )

        response = self.get(url_for("api.zone_datasets", id=paca.id, dynamic=1))
        self.assert200(response)
        # No dynamic datasets given that the setting is deactivated by default.
        self.assertEqual(len(response.json), 3)

    def test_zone_datasets_with_dynamic_and_size(self):
        paca, _bdr, _arles = create_geozones_fixtures()
        organization = OrganizationFactory()
        for _ in range(3):
            DatasetFactory(
                organization=organization, spatial=SpatialCoverageFactory(zones=[paca.id])
            )

        response = self.get(url_for("api.zone_datasets", id=paca.id, dynamic=1, size=2))
        self.assert200(response)
        # No dynamic datasets given that the setting is deactivated by default.
        self.assertEqual(len(response.json), 2)

    def test_coverage_empty(self):
        GeoLevelFactory(id="top")
        response = self.get(url_for("api.spatial_coverage", level="top"))
        self.assert200(response)
        self.assertEqual(
            response.json,
            {
                "type": "FeatureCollection",
                "features": [],
            },
        )

    def test_coverage_datasets_count(self):
        GeoLevelFactory(id="fr:commune")
        paris = GeoZoneFactory(
            id="fr:commune:75056", level="fr:commune", name="Paris", code="75056"
        )
        arles = GeoZoneFactory(
            id="fr:commune:13004", level="fr:commune", name="Arles", code="13004"
        )

        for _ in range(3):
            DatasetFactory(spatial=SpatialCoverageFactory(zones=[paris.id]))
        for _ in range(2):
            DatasetFactory(spatial=SpatialCoverageFactory(zones=[arles.id]))

        compute_geozones_metrics()

        response = self.get(url_for("api.spatial_coverage", level="fr:commune"))
        self.assert200(response)
        self.assertEqual(response.json["features"][0]["id"], "fr:commune:13004")
        self.assertEqual(response.json["features"][0]["properties"]["datasets"], 2)
        self.assertEqual(response.json["features"][1]["id"], "fr:commune:75056")
        self.assertEqual(response.json["features"][1]["properties"]["datasets"], 3)


class DatasetsSpatialAPITest(APITestCase):
    def test_create_spatial_zones(self):
        paca, _, _ = create_geozones_fixtures()
        granularity = spatial_granularities[0][0]
        data = DatasetFactory.as_dict()
        data["spatial"] = {
            "zones": [paca.id],
            "granularity": granularity,
        }
        self.login()
        response = self.post(url_for("api.datasets"), data)
        self.assert201(response)
        self.assertEqual(Dataset.objects.count(), 1)
        dataset = Dataset.objects.first()
        self.assertEqual([str(z) for z in dataset.spatial.zones], [paca.id])
        self.assertEqual(dataset.spatial.geom, None)
        self.assertEqual(dataset.spatial.granularity, granularity)

    def test_create_spatial_geom(self):
        granularity = spatial_granularities[0][0]
        data = DatasetFactory.as_dict()
        data["spatial"] = {
            "geom": SAMPLE_GEOM,
            "granularity": granularity,
        }
        self.login()
        response = self.post(url_for("api.datasets"), data)
        self.assert201(response)
        self.assertEqual(Dataset.objects.count(), 1)
        dataset = Dataset.objects.first()
        self.assertEqual(dataset.spatial.zones, [])
        self.assertEqual(dataset.spatial.geom, SAMPLE_GEOM)
        self.assertEqual(dataset.spatial.granularity, granularity)

    def test_cannot_create_both_geom_and_zones(self):
        paca, _, _ = create_geozones_fixtures()

        granularity = spatial_granularities[0][0]
        data = DatasetFactory.as_dict()
        data["spatial"] = {
            "zones": [paca.id],
            "geom": SAMPLE_GEOM,
            "granularity": granularity,
        }
        self.login()

        response = self.post(url_for("api.datasets"), data)
        self.assert400(response)
        self.assertEqual(Dataset.objects.count(), 0)

    def test_cannot_create_an_invalid_geom(self):
        """A ring of three positions is no polygon."""
        data = DatasetFactory.as_dict()
        data["spatial"] = {
            "geom": {"type": "MultiPolygon", "coordinates": [[[[0, 0], [1, 1], [0, 0]]]]}
        }
        self.login()

        response = self.post(url_for("api.datasets"), data)
        self.assert400(response)
        self.assertIn("spatial", response.json["errors"])
        self.assertEqual(Dataset.objects.count(), 0)


SPATIAL_ENDPOINTS = [
    ("api.dataset", "dataset", DatasetFactory),
    ("apiv2.dataset", "dataset", DatasetFactory),
    ("apiv2.topic", "topic", TopicFactory),
]


class SpatialCoverageOutputTest(PytestOnlyAPITestCase):
    @pytest.mark.parametrize("endpoint,arg,factory", SPATIAL_ENDPOINTS)
    def test_zones_as_ids_by_default(self, endpoint, arg, factory):
        level = GeoLevelFactory(id="country", name="Pays")
        zone = GeoZoneFactory(level=level.id)
        obj = factory(spatial=SpatialCoverageFactory(zones=[zone.id], granularity=level.id))

        response = self.get(url_for(endpoint, **{arg: obj}))

        assert200(response)
        assert response.json["spatial"] == {
            "geom": None,
            "zones": [zone.id],
            "granularity": "country",
        }

    @pytest.mark.parametrize("endpoint,arg,factory", SPATIAL_ENDPOINTS)
    def test_zones_as_objects_with_full_objects_header(self, endpoint, arg, factory):
        level = GeoLevelFactory(id="country", name="Pays")
        zone = GeoZoneFactory(level=level.id)
        obj = factory(spatial=SpatialCoverageFactory(zones=[zone.id], granularity=level.id))

        response = self.get(url_for(endpoint, **{arg: obj}), headers={FULL_OBJECTS_HEADER: "True"})

        assert200(response)
        assert response.json["spatial"] == {
            "geom": None,
            "zones": [
                {
                    "id": zone.id,
                    "class": "GeoZone",
                    "name": zone.name,
                    "slug": zone.slug,
                    "code": zone.code,
                    "level": "country",
                    "uri": zone.uri,
                }
            ],
            "granularity": {"id": "country", "name": "Pays"},
        }

    @pytest.mark.parametrize("endpoint,arg,factory", SPATIAL_ENDPOINTS)
    @pytest.mark.parametrize(
        "headers,granularity",
        [({}, "other"), ({FULL_OBJECTS_HEADER: "True"}, {"id": "other", "name": "Autre"})],
    )
    def test_geom_without_granularity(self, endpoint, arg, factory, headers, granularity):
        obj = factory(spatial=SpatialCoverageFactory(geom=SAMPLE_GEOM, zones=[], granularity=None))

        response = self.get(url_for(endpoint, **{arg: obj}), headers=headers)

        assert200(response)
        assert response.json["spatial"] == {
            "geom": SAMPLE_GEOM,
            "zones": [],
            "granularity": granularity,
        }

    @pytest.mark.parametrize("endpoint,arg,factory", SPATIAL_ENDPOINTS)
    def test_fields_mask_on_full_objects(self, endpoint, arg, factory):
        level = GeoLevelFactory(id="country", name="Pays")
        zone = GeoZoneFactory(level=level.id)
        obj = factory(spatial=SpatialCoverageFactory(zones=[zone.id], granularity=level.id))

        response = self.get(
            url_for(endpoint, **{arg: obj}),
            headers={
                FULL_OBJECTS_HEADER: "True",
                "X-Fields": "spatial{zones{id,name},granularity{name}}",
            },
        )

        assert200(response)
        assert response.json == {
            "spatial": {
                "zones": [{"id": zone.id, "name": zone.name}],
                "granularity": {"name": "Pays"},
            }
        }

    @pytest.mark.parametrize("endpoint,arg,factory", SPATIAL_ENDPOINTS)
    @pytest.mark.parametrize("headers", [{}, {FULL_OBJECTS_HEADER: "True"}])
    def test_deleted_zones_are_left_out(self, endpoint, arg, factory, headers):
        # `udata spatial load --drop` replaces the GeoZone collection, leaving references
        # to zones that no longer exist, and nothing cleans them up on topics.
        kept = GeoZoneFactory()
        gone = GeoZoneFactory()
        obj = factory(spatial=SpatialCoverageFactory(zones=[kept.id, gone.id]))
        GeoZone.objects(id=gone.id).delete()

        response = self.get(url_for(endpoint, **{arg: obj}), headers=headers)

        assert200(response)
        zones = response.json["spatial"]["zones"]
        assert [zone if isinstance(zone, str) else zone["id"] for zone in zones] == [kept.id]
