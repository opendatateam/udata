import json
import logging
from datetime import UTC, datetime
from urllib.parse import urljoin
from uuid import UUID

from dateutil.parser import ParserError
from mongoengine import Q, ValidationError
from typing_extensions import override

from udata import uris
from udata.core.dataset.constants import UpdateFrequency
from udata.core.dataset.models import Dataset, HarvestResourceMetadata
from udata.core.dataset.rdf import frequency_from_rdf
from udata.frontend.markdown import parse_html
from udata.harvest.backends.base import BaseBackend, HarvestFilter
from udata.harvest.exceptions import HarvestException, HarvestSkipException
from udata.harvest.models import HarvestItem
from udata.i18n import lazy_gettext as _
from udata.models import GeoZone, License, Resource, SpatialCoverage
from udata.mongo.datetime_fields import DateRange
from udata.utils import daterange_end, daterange_start, get_by

from .schemas.ckan import schema as ckan_schema
from .schemas.dkan import schema as dkan_schema

log = logging.getLogger(__name__)

# dkan is a dummy value for dkan that does not provide resource_type
ALLOWED_RESOURCE_TYPES = ("dkan", "file", "file.upload", "api", "metadata")


def find_resource(dataset: Dataset, remote_id: str) -> Resource | None:
    """The resource a previous run created for this remote one, if any.

    Until this backend stopped adopting the remote id as `Resource.id`, that id *was* the
    remote one. A migration copies it into `harvest.remote_id` where the harvest metadata
    survived, but resources harvested before udata stored any have nothing to copy it into,
    and no dataset has it before the migration runs. Their id is the only link left.
    """
    # `get_by` cannot look into `harvest`: it reads a single top-level attribute.
    resource = next(
        (r for r in dataset.resources if r.harvest and r.harvest.remote_id == remote_id), None
    )
    if resource:
        return resource
    try:
        # A remote id is an opaque string, but when it is a UUID the portal may spell it in
        # any case or without dashes: comparing `UUID` compares the value, as the code that
        # adopted those ids did.
        adopted_id = UUID(remote_id)
    except ValueError:
        return None
    return get_by(dataset.resources, id=adopted_id)


def spatial_geometry(value: str | dict) -> dict | None:
    """The `MultiPolygon` a `spatial` extra describes, or None when it describes none.

    Some portals send the GeoJSON as a string, others as an object (e.g. datasud.fr). As
    the DCAT harvester does, an unusable geometry is logged and left out, not a reason to
    lose the whole dataset.
    """
    try:
        geometry = value if isinstance(value, dict) else json.loads(value)
    except ValueError as e:
        log.warning(f"Invalid JSON in spatial GeoJSON {value} {e}")
        return None
    geometry_type = geometry.get("type") if isinstance(geometry, dict) else None
    if geometry_type == "Polygon":
        return {"type": "MultiPolygon", "coordinates": [geometry.get("coordinates")]}
    if geometry_type == "MultiPolygon":
        return {"type": "MultiPolygon", "coordinates": geometry.get("coordinates")}
    log.warning(
        f"Unsupported spatial geometry {geometry_type} in {geometry} "
        "(supported types are `Polygon` and `MultiPolygon`)"
    )
    return None


class CkanBackend(BaseBackend):
    name = "ckan"
    display_name = "CKAN"
    filters = (
        HarvestFilter(_("Organization"), "organization", str, _("A CKAN Organization name")),
        HarvestFilter(_("Tag"), "tags", str, _("A CKAN tag name")),
    )
    schema = ckan_schema

    def get_headers(self):
        headers = super().get_headers()
        headers["content-type"] = "application/json"
        if self.config.get("apikey"):
            headers["Authorization"] = self.config["apikey"]
        return headers

    def action_url(self, endpoint):
        path = f"api/3/action/{endpoint}"
        return urljoin(self.source.url, path)

    def dataset_url(self, name):
        path = f"dataset/{name}"
        return urljoin(self.source.url, path)

    def get_action(self, endpoint, fix=False, **kwargs):
        url = self.action_url(endpoint)
        if fix:
            response = self.post(url, "{}", params=kwargs)
        else:
            response = self.get(url, params=kwargs)

        response.raise_for_status()
        content_type = response.headers.get("Content-Type", "")
        mime_type = content_type.split(";", 1)[0]

        if mime_type == "application/json":  # Standard API JSON response
            data = response.json()
            # CKAN API can returns 200 even on errors
            # Only the `success` property allows to detect errors
            if data.get("success", False):
                return data
            else:
                error = data.get("error")
                if isinstance(error, dict):
                    # Error object with message
                    msg = error.get("message", "Unknown error")
                    if "__type" in error:
                        # Typed error
                        msg = ": ".join((error["__type"], msg))
                else:
                    # Error only contains a message
                    msg = error
                raise HarvestException(msg)

        elif mime_type == "text/html":  # Standard html error page
            raise HarvestException(f"Unknown Error: {url} returned HTML")
        else:
            # If it's not HTML, CKAN respond with raw quoted text
            msg = response.text.strip('"')
            raise HarvestException(msg)

    def get_status(self):
        url = urljoin(self.source.url, "/api/util/status")
        response = self.get(url)
        return response.json()

    @override
    def inner_harvest(self):
        """List all datasets for a given ..."""
        fix = False  # Fix should be True for CKAN < '1.8'

        filters = self.config.get("filters", [])
        if len(filters) > 0:
            # Build a q search query based on filters
            # use package_search because package_list doesn't allow filtering
            # use q parameters because fq is broken with multiple filters
            params = []
            for f in filters:
                param = "{key}:{value}".format(**f)
                if f.get("type") == "exclude":
                    param = "-" + param
                params.append(param)
            q = " AND ".join(params)
            # max out rows count to 1000 as per
            # https://docs.ckan.org/en/latest/api/#ckan.logic.action.get.package_search
            response = self.get_action("package_search", fix=fix, q=q, rows=1000)
            names = [r["name"] for r in response["result"]["results"]]
        else:
            response = self.get_action("package_list", fix=fix)
            names = response["result"]

        for name in names:
            # We use `name` as `remote_id` for now, we'll be replace at the beginning of the process
            self.process_item(name, self.process_dataset)

    def process_dataset(self, harvest_item: HarvestItem) -> Dataset:
        response = self.get_action("package_show", id=harvest_item.remote_id)

        result = response["result"]
        # DKAN returns a list where CKAN returns an object
        # we "unlist" here instead of after schema validation in order to get the id easily
        if type(result) is list:
            result = result[0]

        # Replace the `remote_id` from `name` to `id`.
        if result.get("id"):
            harvest_item.remote_id = result["id"]

        data = self.validate(result, self.schema)

        # Skip if no resource
        if not len(data.get("resources", [])):
            raise HarvestSkipException(f"Dataset {data['name']} has no record")

        dataset = self.get_item(harvest_item.remote_id, Dataset)

        # Core attributes
        if not dataset.slug:
            dataset.slug = data["name"]
        dataset.title = data["title"]
        dataset.description = parse_html(data["notes"])

        # Detect license
        default_license = dataset.license or License.default()
        dataset.license = License.guess(
            data["license_id"], data["license_title"], default=default_license
        )

        dataset.tags = [t["name"] for t in data["tags"] if t["name"]]

        dataset.harvest.created_at = data["metadata_created"]

        dataset.harvest.ckan_name = data["name"]

        temporal_start, temporal_end = None, None
        spatial_geom, spatial_zone = None, None

        for extra in data["extras"]:
            key = extra["key"]
            value = extra["value"]
            if value is None or (isinstance(value, str) and not value.strip()):
                # Skip empty extras
                continue
            elif key == "spatial":
                # GeoJSON representation (Polygon or Point)
                spatial_geom = spatial_geometry(value)
            elif key == "spatial-text":
                # Textual representation of the extent / location
                qs = GeoZone.objects(Q(name=value) | Q(slug=value))
                if qs.count() == 1:
                    spatial_zone = qs.first()
                else:
                    dataset.extras["ckan:spatial-text"] = value
                    log.debug("spatial-text value not handled: %s", value)
            elif key == "spatial-uri":
                # Linked Data URI representing the place name
                dataset.extras["ckan:spatial-uri"] = value
                log.debug("spatial-uri value not handled: %s", value)
            elif key == "frequency":
                # Update frequency
                if freq := frequency_from_rdf(value):
                    dataset.frequency = freq
                else:
                    # FIXME(python 3.12+): prefer `if value in UpdateFrequency`
                    try:
                        dataset.frequency = UpdateFrequency(value)
                    except ValueError:
                        dataset.extras["ckan:frequency"] = value
                        log.debug("frequency value not handled: %s", value)
            # Temporal coverage start
            elif key == "temporal_start":
                try:
                    temporal_start = daterange_start(value)
                except ParserError:
                    log.warning(f"Unparseable temporal_start value: '{value}'")
            # Temporal coverage end
            elif key == "temporal_end":
                try:
                    temporal_end = daterange_end(value)
                except ParserError:
                    log.warning(f"Unparseable temporal_end value: '{value}'")
            else:
                dataset.extras[extra["key"]] = value

        if spatial_geom or spatial_zone:
            dataset.spatial = SpatialCoverage()

        if spatial_zone:
            dataset.spatial.zones = [spatial_zone]

        if spatial_geom:
            dataset.spatial.geom = spatial_geom
            try:
                dataset.spatial.clean()
            except ValidationError as e:
                # As the DCAT harvester does: the dataset is harvested without the geometry.
                log.warning(f"Cannot save the spatial geometry {spatial_geom} (error was {e})")
                dataset.spatial = SpatialCoverage(zones=[spatial_zone]) if spatial_zone else None

        if temporal_start and temporal_end:
            dataset.temporal_coverage = DateRange(
                start=temporal_start,
                end=temporal_end,
            )

        # Remote URL
        dataset.harvest.remote_url = self.dataset_url(data["name"])
        if data.get("url"):
            try:
                url = uris.validate(data["url"])
            except uris.ValidationError:
                dataset.harvest.ckan_source = data["url"]
            else:
                # use declared `url` as `remote_url` if any
                dataset.harvest.remote_url = url

        # Resources
        for res in data["resources"]:
            if res["resource_type"] not in ALLOWED_RESOURCE_TYPES:
                continue
            remote_id = res["id"]
            resource = find_resource(dataset, remote_id)
            if not resource:
                resource = Resource()
                dataset.resources.append(resource)
            if not resource.harvest:
                resource.harvest = HarvestResourceMetadata()
            resource.title = res.get("name", "") or ""
            resource.description = parse_html(res.get("description"))
            resource.url = res["url"]
            resource.filetype = "remote"
            if resource.fs_filename:
                # The source wins over a file uploaded onto the harvested resource: it
                # becomes a link again, and its file is deleted once the dataset is saved.
                resource.fs_filename = None
                resource.checksum = None
                resource.filesize = None
            resource.format = res.get("format")
            resource.mime = res.get("mimetype")
            resource.hash = res.get("hash")
            resource.harvest.remote_id = remote_id
            resource.harvest.issued_at = res["created"]
            resource.harvest.modified_at = res["last_modified"]
            resource.harvest.last_update = datetime.now(UTC)

        return dataset


class DkanBackend(CkanBackend):
    name = "dkan"
    display_name = "DKAN"
    schema = dkan_schema
    filters = []
