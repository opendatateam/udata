import json
import logging

import geojson
from mongoengine import EmbeddedDocument
from mongoengine.errors import ValidationError
from mongoengine.fields import (
    FloatField,
    IntField,
    ListField,
    MultiPolygonField,
    ReferenceField,
    StringField,
)
from werkzeug.local import LocalProxy
from werkzeug.utils import cached_property

from udata.api import fields
from udata.api_fields import field, generate_fields
from udata.app import cache
from udata.core.metrics.models import WithMetrics
from udata.i18n import _, get_locale, language
from udata.mongo.document import UDataDocument as Document
from udata.mongo.errors import FieldValidationError
from udata.mongo.queryset import UDataQuerySet

from . import geoids
from .api_fields import granularity_fields
from .constants import ADMIN_LEVEL_MAX, ADMIN_LEVEL_MIN, BASE_GRANULARITIES

__all__ = ("GeoLevel", "GeoZone", "SpatialCoverage", "spatial_granularities")

log = logging.getLogger(__name__)


@generate_fields()
class GeoLevel(Document):
    id = field(StringField(primary_key=True), readonly=True, description="The level identifier")
    name = field(
        StringField(required=True),
        attribute=lambda level: _(level.name),
        readonly=True,
        description="The level name",
    )
    admin_level = IntField(min_value=ADMIN_LEVEL_MIN, max_value=ADMIN_LEVEL_MAX, default=100)


class GeoZoneQuerySet(UDataQuerySet):
    def resolve(self, geoid, id_only=False):
        """
        Resolve a GeoZone given a GeoID.

        If `id_only` is True,
        the result will be the resolved GeoID
        instead of the resolved zone.
        """
        # The id first: parsing lowers the GeoID, whose code keeps its case in some ids
        # (`fr:commune:2A004`).
        qs = self.only("id") if id_only else self
        result = qs(id=geoid).first()
        if result is None:
            level, code = geoids.parse(geoid)
            result = qs(level=level, code=code).first()
        return result.id if id_only and result else result


@generate_fields()
class GeoZone(WithMetrics, Document[GeoZoneQuerySet]):
    SEPARATOR = ":"

    id = StringField(primary_key=True)
    slug = field(StringField(required=True), show_as_ref=True, description="The zone slug")
    name = field(StringField(required=True), show_as_ref=True, description="The zone name")
    code = field(
        StringField(required=True),
        show_as_ref=True,
        description="The zone unique code in the level",
    )
    level = field(StringField(required=True), show_as_ref=True, description="The zone level")
    uri = field(StringField(), show_as_ref=True, description="The zone uri")
    # Hierarchy rebuilt upstream from INSEE subdivisions (see the geozones DAG).
    # `parents`: closest containing zones (e.g. department + EPCI of a commune).
    # `ancestors`: every containing zone, transitively (up to `country:fr`).
    # Both hold geozone ids; indexed so children/descendants are a reverse lookup.
    parents = ListField(StringField())
    ancestors = ListField(StringField())
    bbox = ListField(FloatField())

    meta = {
        "indexes": [
            "name",
            ("level", "code"),
            "parents",
            "ancestors",
        ],
        "queryset_class": GeoZoneQuerySet,
    }

    def __str__(self):
        return self.id

    def __html__(self):
        """In use within the admin."""
        return f"{_(self.name)} <i>({self.code})</i>"

    @cached_property
    def level_code(self):
        """Truncated level code for the sake of readability."""
        # Either 'region', 'departement' or 'commune',
        # useful to match TERRITORY_DATASETS keys.
        return self.id.split(":")[1]

    @cached_property
    def level_name(self):
        """Truncated level name for the sake of readability."""
        if self.level.startswith("fr:"):
            return self.level[3:]
        # Keep the whole level name as a fallback (e.g. `country:fr`)
        return self.level

    @cached_property
    def level_i18n_name(self):
        """In use within templates for dynamic translations."""
        for level, name in spatial_granularities:
            if self.level == level:
                return name
        return self.level_name  # Fallback that should never happen.

    @property
    def url(self):
        return None

    @property
    def external_url(self):
        return None

    def count_datasets(self):
        from udata.models import Dataset

        self.metrics["datasets"] = Dataset.objects(spatial__zones=self.id).visible().count()
        self.save()

    def toGeoJSON(self):
        return {
            "id": self.id,
            "type": "Feature",
            "properties": {
                "slug": self.slug,
                "name": _(self.name),
                "code": self.code,
                "uri": self.uri,
                "level": self.level,
            },
        }


@cache.memoize()
def get_spatial_granularities(lang):
    with language(lang):
        return [(geolevel.id, _(geolevel.name)) for geolevel in GeoLevel.objects] + [
            (id, str(label)) for id, label in BASE_GRANULARITIES
        ]


spatial_granularities = LocalProxy(lambda: get_spatial_granularities(get_locale()))


@cache.cached(timeout=50, key_prefix="admin_levels")
def get_spatial_admin_levels():
    return {geolevel.id: geolevel.admin_level for geolevel in GeoLevel.objects}


admin_levels = LocalProxy(get_spatial_admin_levels)


GEOZONE_BBOXES_CACHE_KEY = "geozone-bboxes"


# cache is invalidated explicitly by `spatial load` cmd, this never expires
@cache.cached(timeout=0, key_prefix=GEOZONE_BBOXES_CACHE_KEY)
def get_zone_bboxes():
    # `bbox` defaults to `[]` when never set, hence the `bbox__size=4` filter
    return {
        zone.id: zone.bbox
        for zone in GeoZone.objects(bbox__exists=True, bbox__size=4).only("id", "bbox")
    }


class GeoZonesField(ListField):
    """Zones written by their GeoID: current (`fr:commune:75056`) or legacy
    (`FR/Commune/75056@1942-01-01`) ones, in a list, a comma-separated string, or as
    `{"id": …}` objects."""

    def __init__(self, **kwargs):
        super().__init__(ReferenceField(GeoZone), **kwargs)

    def from_input(self, value):
        if value is None:
            return []
        if isinstance(value, str):
            value = value.split(",")
        elif isinstance(value, dict):
            value = [value]
        if not isinstance(value, list):
            raise FieldValidationError(_("Expected a list"), field=self.name)
        zones = []
        unknown = []
        for item in value:
            geoid = item.get("id") if isinstance(item, dict) else item
            if geoid == "":
                continue
            if not isinstance(geoid, str):
                raise FieldValidationError(
                    f"Unsupported identifier: {json.dumps(item)}", field=self.name
                )
            try:
                zone = GeoZone.objects.resolve(geoid)
            except geoids.GeoIDError as e:
                raise FieldValidationError(str(e), field=self.name)
            if zone is None:
                unknown.append(geoid)
            else:
                zones.append(zone)
        if unknown:
            raise FieldValidationError(
                _("Unknown geoid(s): {identifiers}").format(identifiers=", ".join(unknown)),
                field=self.name,
            )
        return zones


def check_granularity(coverage, field, **_kwargs):
    if coverage and coverage.granularity not in dict(spatial_granularities):
        raise FieldValidationError(
            _("Unknown granularity: %(value)s", value=coverage.granularity), field=field
        )


def validate_geom(value):
    try:
        geometry = geojson.loads(geojson.dumps(value))
    except (ValueError, TypeError) as err:
        raise ValidationError(f"Invalid GeoJSON data: {err}.")
    # `geojson` returns the raw object for an unknown or missing `type`.
    if not isinstance(geometry, geojson.geometry.Geometry):
        raise ValidationError("Invalid geometry: no GeoJSON geometry type.")
    # The GeoJSON rules (RFC 7946), e.g. a closed ring of at least four positions.
    if not geometry.is_valid:
        raise ValidationError(f"Invalid geometry: {', '.join(geometry.errors())}.")


@generate_fields()
class SpatialCoverage(EmbeddedDocument):
    """Represent a spatial coverage as a list of territories and/or a geometry."""

    geom = field(
        # Validated on the field rather than in `clean()`, so that its errors are reported
        # under `geom` instead of `__all__`.
        MultiPolygonField(validation=validate_geom),
        allow_null=True,
        description="A multipolygon for the whole coverage",
    )
    zones = field(
        GeoZonesField(),
        full_object=True,
        description="The covered zones identifiers (full GeoZone objects if `X-Get-Datasets-Full-Objects` is set, IDs of the zones otherwise)",
    )
    granularity = field(
        StringField(default="other"),
        default="other",
        full_object=fields.Nested(
            granularity_fields,
            attribute=lambda s: {"id": s.granularity or "other", "name": s.granularity_label},
        ),
        description="The spatial/territorial granularity (full Granularity object if `X-Get-Datasets-Full-Objects` is set, ID of the granularity otherwise)",
    )

    @property
    def granularity_label(self):
        return dict(spatial_granularities).get(self.granularity or "other", "other")

    @property
    def top_label(self):
        if not self.zones:
            return None
        top = None
        for zone in self.zones:
            if not top:
                top = zone
                continue
        return _(top.name)

    def clean(self):
        if self.zones and self.geom:
            raise ValidationError("The spatial coverage cannot contains a Geozone and a Geometry")

    @classmethod
    def from_geojsons(cls, geojsons: list) -> "SpatialCoverage | None":
        """The coverage of the polygons in `geojsons`, merged into one `MultiPolygon`.

        Used by the harvesters: an unusable geometry is logged and left out, the dataset
        is harvested without it.
        """
        # Only `Polygon` and `MultiPolygon` can be merged into the single `MultiPolygon` we
        # store, and the merge loses the GeoJSON properties. Several `Polygon` is not the
        # DCAT way (it requires a `MultiPolygon`), but some portals do it, and some send the
        # same polygon several times in different formats, hence the deduplication.
        # See https://github.com/datagouv/data.gouv.fr/issues/1362#issuecomment-2112774115
        polygons = []
        for geometry in geojsons:
            geometry_type = geometry.get("type") if isinstance(geometry, dict) else None
            if geometry_type == "Polygon":
                candidates = [geometry.get("coordinates")]
            elif geometry_type == "MultiPolygon":
                candidates = geometry.get("coordinates") or []
            else:
                log.warning(
                    f"Unsupported spatial geometry type {geometry_type} "
                    "(supported types are `Polygon` and `MultiPolygon`)"
                )
                continue
            for coordinates in candidates:
                if coordinates not in polygons:
                    polygons.append(coordinates)

        if not polygons:
            return None

        coverage = cls(geom={"type": "MultiPolygon", "coordinates": polygons})
        try:
            coverage.validate()
        except ValidationError as e:
            log.warning(f"Unusable spatial geometry: {e}")
            return None
        return coverage
