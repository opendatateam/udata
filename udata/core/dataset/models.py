import logging
import re
from datetime import UTC, datetime
from pydoc import locate
from typing import Self
from urllib.parse import urlparse

import Levenshtein
import requests
from blinker import signal
from flask import current_app, url_for
from flask_babel import LazyString
from flask_restx.inputs import boolean
from mongoengine import CASCADE, NULLIFY, PULL, EmbeddedDocument, Q
from mongoengine import ValidationError as MongoEngineValidationError
from mongoengine.fields import (
    BooleanField,
    DateTimeField,
    DictField,
    EmbeddedDocumentField,
    EnumField,
    GenericEmbeddedDocumentField,
    IntField,
    LazyReferenceField,
    ListField,
    MapField,
    ReferenceField,
    StringField,
)
from mongoengine.signals import post_save, pre_init, pre_save
from werkzeug.utils import cached_property

from udata.api import api, fields
from udata.api_fields import field, generate_fields
from udata.app import cache
from udata.core import storages
from udata.core.access_type.constants import AccessType
from udata.core.access_type.models import WithAccessType, check_only_one_condition_per_role
from udata.core.auditable import Auditable
from udata.core.badges.models import Badge, BadgeMixin, BadgesList
from udata.core.checks import only_creation
from udata.core.constants import HVD
from udata.core.contact_point.models import ContactPoint, validate_contact_points_ownership
from udata.core.dataset.preview import TabularAPIPreview
from udata.core.harvest import HarvestMetadata
from udata.core.linkable import Linkable
from udata.core.metrics.helpers import get_stock_metrics
from udata.core.metrics.models import WithMetrics
from udata.core.organization.models import Organization
from udata.core.owned import (
    Owned,
    OwnedQuerySet,
    check_organization_is_valid_for_current_user,
    check_owner_is_current_user,
)
from udata.core.spam.models import SpamMixin
from udata.core.spatial.models import SpatialCoverage, check_granularity
from udata.core.user.models import User
from udata.frontend.markdown import mdstrip
from udata.geopf.models import GeopfDatasetMetadata, GeopfResourceMetadata
from udata.http import http_session
from udata.i18n import lazy_gettext as _
from udata.mongo.datetime_fields import DateRange
from udata.mongo.document import UDataDocument as Document
from udata.mongo.errors import FieldValidationError
from udata.mongo.extras_fields import ExtrasField
from udata.mongo.queryset import paginate_embedded_list
from udata.mongo.slug_fields import SlugField
from udata.mongo.taglist_field import TagListField
from udata.mongo.url_field import URLField
from udata.mongo.uuid_fields import AutoUUIDField
from udata.search import reindex_model_on_save
from udata.uris import ValidationError, cdata_url
from udata.uris import validate as validate_url
from udata.utils import hash_url, to_naive_datetime

from .constants import (
    CHECKSUM_TYPES,
    CLOSED_FORMATS,
    DCAT_EXTRAS_KEY,
    DEFAULT_LICENSE,
    DESCRIPTION_SHORT_SIZE_LIMIT,
    DESCRIPTION_SIZE_LIMIT,
    INSPIRE,
    MAX_DISTANCE,
    PIVOTAL_DATA,
    RESOURCE_FILETYPES,
    RESOURCE_TYPES,
    SCHEMA_CACHE_DURATION,
    SL,
    SPD,
    SR,
    TITLE_SIZE_LIMIT,
    UpdateFrequency,
)
from .exceptions import (
    SchemasCacheUnavailableException,
    SchemasCatalogNotFoundException,
)
from .filters import STANDALONE_FILTERS, filter_by_presence, filter_by_private

__all__ = (
    "Checksum",
    "CommunityResource",
    "Dataset",
    "License",
    "Resource",
    "ResourceSchema",
    "Schema",
)

BADGES: dict[str, LazyString] = {
    PIVOTAL_DATA: _("Pivotal data"),
    SPD: _("Reference data public service"),
    INSPIRE: _("Inspire"),
    HVD: _("High value datasets"),
    SL: _("Certified statistic series"),
    SR: _("Statistical series of general interest"),
}

NON_ASSIGNABLE_SCHEMA_TYPES = ["datapackage"]

log = logging.getLogger(__name__)

resource_internal_fields = api.model(
    "ResourceInternals",
    {
        "created_at_internal": fields.ISODateTime(
            description="The resource's internal creation date on the site", required=True
        ),
        "last_modified_internal": fields.ISODateTime(
            description="The resource's internal last modification date", required=True
        ),
    },
)

dataset_internal_fields = api.model(
    "DatasetInternals",
    {
        "created_at_internal": fields.ISODateTime(
            description="The dataset's internal creation date on the site", required=True
        ),
        "last_modified_internal": fields.ISODateTime(
            description="The dataset's internal last modification date", required=True
        ),
    },
)

dataset_permissions_fields = api.model(
    "DatasetPermissions",
    {
        "delete": fields.Permission(),
        "edit": fields.Permission(),
        "edit_resources": fields.Permission(),
    },
)

frequency_fields = api.model(
    "Frequency",
    {
        "id": fields.String(description="The frequency identifier"),
        "label": fields.String(description="The frequency display name"),
    },
)


def get_json_ld_extra(key, value):
    """Serialize an extras key, value pair into JSON-LD"""
    value = value.serialize() if hasattr(value, "serialize") else value
    return {
        "@type": "http://schema.org/PropertyValue",
        "name": key,
        "value": value,
    }


@generate_fields()
class HarvestDatasetMetadata(HarvestMetadata):
    uri = field(StringField(), description="The dataset harvested uri")
    dct_identifier = field(
        StringField(), description="The dct:identifier property from the harvested dataset"
    )
    # The DOI the source declares for the dataset. Unlike `Dataset.doi`, it is not ours: the
    # source owns its lifecycle and DataCite metadata.
    doi = field(
        StringField(),
        description="The DOI the source declares for the dataset (dct:identifier, "
        "adms:identifier or owl:sameAs)",
    )
    ckan_name = StringField()
    ckan_source = StringField()


@generate_fields()
class HarvestResourceMetadata(EmbeddedDocument):
    uri = field(StringField(), allow_null=True, description="The resource harvest uri")
    issued_at = field(
        DateTimeField(),
        readonly=True,
        allow_null=True,
        description="The resource harvested release date",
    )
    modified_at = field(
        DateTimeField(),
        readonly=True,
        allow_null=True,
        description="The resource harvest last modification date",
    )
    last_update = field(
        DateTimeField(),
        readonly=True,
        allow_null=True,
        description="The resource last harvest date",
    )
    dct_identifier = StringField()

    # How a backend recognizes an already harvested resource across runs, for the backends
    # whose remote gives its resources an id. Only has to be unique inside its dataset,
    # unlike `Resource.id` which is resolved platform-wide by the `/datasets/r/<id>`
    # permalink.
    remote_id = StringField()


@generate_fields()
class Schema(EmbeddedDocument):
    """
    Schema can only be two things right now:
    - Known schema: url is not set, name is set, version is maybe set
    - Unknown schema: url is set, name and version are maybe set
    """

    url = field(URLField())
    name = field(StringField())
    version = field(StringField())

    def __bool__(self):
        """
        In the database, since the schemas were only simple dicts, there is
        empty `{}` stored. To prevent problems with converting to bool
        (bool({}) and default bool(Schema) do not yield the same value), we transform
        empty Schema() to False.
        It's maybe not necessary but being paranoid here.
        """
        return bool(self.name) or bool(self.url)

    def to_dict(self):
        return {
            "url": self.url,
            "name": self.name,
            "version": self.version,
        }

    def clean(self, **kwargs):
        super().clean()

        check_schema_in_catalog = kwargs.get("check_schema_in_catalog", False)

        if not self.url and not self.name:
            # There is no schema.
            if self.version:
                raise FieldValidationError(
                    _("A schema must contains a name or an URL when a version is provided."),
                    field="version",
                )

            return

        # First check if the URL is a known schema
        if self.url:
            info = ResourceSchema.get_existing_schema_info_by_url(self.url)
            if info:
                self.url = None
                self.name = info[0]
                self.version = info[1]

            # Nothing more to do since an URL can point to anywhere and have a random name/version
            return

        # All the following checks are only run if there is
        # some schemas in the catalog. If there is no catalog
        # or no schema in the catalog we do not check the validity
        # of the name and version
        catalog_schemas = ResourceSchema.assignable_schemas()
        if not catalog_schemas:
            return

        # We know this schema so we can do some checks
        existing_schema = next(
            (schema for schema in catalog_schemas if schema["name"] == self.name), None
        )

        if not existing_schema:
            message = _(
                'Schema name "{schema}" is not an allowed value. Allowed values: {values}'
            ).format(
                schema=self.name,
                values=", ".join(schema["name"] for schema in catalog_schemas),
            )
            if check_schema_in_catalog:
                raise FieldValidationError(message, field="name")
            else:
                log.warning(message)
                return

        if self.version:
            allowed_versions = [version["version_name"] for version in existing_schema["versions"]]
            allowed_versions.append("latest")

            if self.version not in allowed_versions:
                message = _(
                    'Version "{version}" is not an allowed value for the schema "{name}". Allowed versions: {values}'
                ).format(version=self.version, name=self.name, values=", ".join(allowed_versions))
                if check_schema_in_catalog:
                    raise FieldValidationError(message, field="version")
                else:
                    log.warning(message)
                    return


@generate_fields()
class License(Document):
    # We need to declare id explicitly since we do not use the default
    # value set by Mongo.
    id = field(StringField(primary_key=True), readonly=True, description="The license identifier")
    created_at = DateTimeField(default=lambda: datetime.now(UTC), required=True)
    title = field(StringField(required=True), description="The license title")
    alternate_titles = field(
        ListField(StringField()),
        description="Some alternative known titles (improve rematch)",
    )
    slug = SlugField(required=True, populate_from="title")
    url = field(URLField(), description="The license official URL")
    alternate_urls = field(
        ListField(URLField()),
        description="Some alternative known URLs (improve rematch)",
    )
    maintainer = field(StringField(), description="The license official maintainer")
    flags = field(ListField(StringField()), description="Some arbitrary flags")

    # Mapping to EU Vocabularies Licence NAL concepts
    skos_exact_match = field(
        URLField(),
        description="EU Vocabularies Licence NAL concept considered equally permissive",
    )
    skos_narrow_match = field(
        URLField(),
        description="EU Vocabularies Licence NAL concept this license is less permissive than",
    )

    active = BooleanField()

    def __str__(self):
        return self.title

    @classmethod
    def extract_first_url(cls, text: str) -> tuple[str, ...]:
        """
        Extracts the first URL from a given text string and returns the URL and the remaining text.
        """
        if text is None:
            return ()
        url_pattern = r"(https?://\S+)"
        match = re.search(url_pattern, text.rstrip("."))
        if match:
            url = match.group(1)
            remaining_text = text.replace(url, "").strip()
            return url, remaining_text
        else:
            return (text,)

    @classmethod
    def guess(cls, *strings, **kwargs):
        """
        Try to guess a license from a list of strings.

        Accept a `default` keyword argument which will be
        the default fallback license.
        """
        license = None
        for string in strings:
            for prepared_string in cls.extract_first_url(string):
                license = cls.guess_one(prepared_string)
                if license:
                    return license
        return kwargs.get("default")

    @classmethod
    def guess_one(cls, text):
        """
        Try to guess license from a string.

        Try to exact match on identifier then slugified title
        and fallback on edit distance ranking (after slugification)
        """
        if not text:
            return
        qs = cls.objects
        text = text.strip().lower()  # Stored identifiers are lower case
        slug = cls.slug.slugify(text)  # Use slug as it normalize string
        license = qs(
            Q(id__iexact=text) | Q(slug=slug) | Q(url__iexact=text) | Q(alternate_urls__iexact=text)
        ).first()

        if license is None:
            # If we're dealing with an URL, let's try some specific stuff
            # like getting rid of trailing slash and scheme mismatch
            try:
                url = validate_url(text)
            except ValidationError:
                pass
            else:
                parsed = urlparse(url)
                path = parsed.path.rstrip("/")
                query = f"{parsed.netloc}{path}"
                license = qs(Q(url__icontains=query) | Q(alternate_urls__contains=query)).first()

        if license is None:
            # Try to single match `slug` with a low Damerau-Levenshtein distance
            computed = (
                (license_, Levenshtein.distance(license_.slug, slug)) for license_ in cls.objects
            )
            candidates = [license_ for license_, d in computed if d <= MAX_DISTANCE]
            # If there is more that one match, we cannot determinate
            # which one is closer to safely choose between candidates
            if len(candidates) == 1:
                license = candidates[0]

        if license is None:
            # Try to match `title` with a low Damerau-Levenshtein distance
            computed = (
                (license_, Levenshtein.distance(license_.title.lower(), text))
                for license_ in cls.objects
            )
            candidates = [license_ for license_, d in computed if d <= MAX_DISTANCE]
            # If there is more that one match, we cannot determinate
            # which one is closer to safely choose between candidates
            if len(candidates) == 1:
                license = candidates[0]

        if license is None:
            # Try to single match `alternate_titles` with a low Damerau-Levenshtein distance
            computed = (
                (license_, Levenshtein.distance(cls.slug.slugify(title_), slug))
                for license_ in cls.objects
                for title_ in license_.alternate_titles
            )
            candidates = [license_ for license_, distance_ in computed if distance_ <= MAX_DISTANCE]
            # If there is more that one license matching, we cannot determinate
            # which one is closer to safely choose between candidates
            if len(set(candidates)) == 1:
                license = candidates[0]
        return license

    @classmethod
    def default(cls):
        return cls.objects(id=DEFAULT_LICENSE["id"]).first()


class DatasetQuerySet(OwnedQuerySet):
    def visible(self):
        return self(private=False, deleted=None, archived=None)

    def hidden(self):
        return self(Q(private=True) | Q(deleted__ne=None) | Q(archived__ne=None))

    def with_badge(self, kind):
        return self(badges__kind=kind)


@generate_fields()
class Checksum(EmbeddedDocument):
    type = field(
        StringField(choices=CHECKSUM_TYPES, required=True),
        description="The hashing algorithm used to compute the checksum",
    )
    value = field(StringField(required=True), description="The resulting checksum/hash")

    def to_mongo(self, *args, **kwargs):
        if bool(self.value):
            return super().to_mongo()


# Resource fields the platform maintains on its own: they say nothing about what the
# author edited, so they are kept out of the recorded activity. `fs_filename` is the
# storage key of a hosted file, already reflected by `url` when a new file is uploaded.
# The equivalent for documents is the `auditable` flag of `field()`, which a plain
# `EmbeddedDocument` such as `Resource` does not carry.
RESOURCE_NON_AUDITABLE_FIELDS = ("last_modified_internal", "urlhash", "fs_filename")

# Fields computed by the server at upload time for resources hosted on our
# file storage (see `handle_upload`). They must not be overridden by API
# clients: a client sending stale metadata (e.g. fetched before a new file
# upload) would otherwise overwrite the values describing the currently hosted
# file. None of these fields are editable from the admin front for a hosted
# file: they are only sent for `remote` resources.
# Same reasoning as the `url` protection from
# https://github.com/opendatateam/udata/issues/2544
HOSTED_RESOURCE_PROTECTED_FIELDS = (
    "url",
    "checksum",
    "filesize",
    "mime",
    "format",
)


def normalize_format(value: str | None) -> str | None:
    if value:
        return value.strip().lower()
    return None


class FormatField(StringField):
    def from_input(self, value):
        if value is not None and not isinstance(value, str):
            raise FieldValidationError("Expected a string", field=self.name)
        return normalize_format(value)


def check_schema_in_catalog(value, field, **_kwargs):
    # The catalog is only enforced on what a client writes: harvested resources keep
    # whatever schema their source declares.
    if value:
        try:
            value.clean(check_schema_in_catalog=True)
        except FieldValidationError as err:
            raise FieldValidationError(err.raw_message, field=field)


def check_filetype_unchanged(_value, is_update, field, **_kwargs):
    # Only an upload turns a link into a hosted file: it sets the filetype itself, before
    # `patch` writes the metadata sent with the file. Checks only run on a value that differs
    # from the stored one, so a client echoing back the filetype it read is accepted.
    # Creations are checked by the API, as an absent filetype must be rejected too.
    if is_update:
        raise FieldValidationError(
            _("Cannot modify %(field)s after creation", field=field), field=field
        )


def check_given(value, field, **_kwargs):
    # For a required field with a default, which the forms refused empty: MongoEngine turns
    # the `None` into the default before `required` is checked, so a client sending `null`
    # (or a blank string, read as `null`) would write the default, e.g. the `main` type of a
    # resource or the empty description of a dataset. An empty default, like the one of a
    # description left out of a creation, is no value either.
    if not value:
        raise FieldValidationError(_("This field is required"), field=field)


class ResourceMixin:
    id = field(AutoUUIDField(primary_key=True), readonly=True, description="The resource unique ID")
    title = field(
        StringField(verbose_name="Title", required=True, max_length=TITLE_SIZE_LIMIT),
        description="The resource title",
    )
    description = field(
        StringField(max_length=DESCRIPTION_SIZE_LIMIT),
        markdown=True,
        description="The resource markdown description",
    )
    filetype = field(
        StringField(choices=list(RESOURCE_FILETYPES), default="file", required=True),
        checks=[check_filetype_unchanged],
        description="Whether the resource is an uploaded file, a remote file or an API",
    )
    type = field(
        StringField(choices=list(RESOURCE_TYPES), default="main", required=True),
        checks=[check_given],
        description="Resource type (documentation, API...)",
    )
    url = field(URLField(required=True), description="The resource URL")
    urlhash = StringField()
    checksum = field(
        EmbeddedDocumentField(Checksum),
        allow_null=True,
        description="A checksum to validate file validity",
    )
    format = field(FormatField(), description="The resource format")
    mime = field(StringField(), description="The resource mime type")
    # `size` is a reserved keyword for mongoengine.
    filesize = field(IntField(), description="The resource file size in bytes")
    fs_filename = StringField()
    extras = field(
        ExtrasField(
            {
                "check:available": BooleanField,
                "check:status": IntField,
                "check:date": DateTimeField,
                # These extras hold URLs the frontend renders as download links or
                # embeds them (analysis:parsing:*_url as native anchors, apidocUrl /
                # datafairOrigin as previews). Typing them rejects the dangerous
                # schemes (javascript:, data:) at the model level, on every write
                # path, guarding against stored XSS.
                "analysis:parsing:parquet_url": URLField,
                "analysis:parsing:geojson_url": URLField,
                "analysis:parsing:pmtiles_url": URLField,
                "apidocUrl": URLField,
                "datafairOrigin": URLField,
            },
            # Written by the platform services on resources (hydra analysis and
            # availability checks, validata, DCAT harvesting, CSV exports), and trusted
            # as-is by the frontend: letting users write them enables stored XSS (e.g. a
            # `javascript:` value in `analysis:parsing:*_url`, rendered as a download
            # link) and forged "platform-generated" metadata. `csv-export:model` is not
            # rendered but resolves which resource the export job overwrites, so a forged
            # one redirects that write. `apidocUrl` and `datafairOrigin` stay user
            # writable, hence their URL type above.
            reserved=(
                "analysis:*",
                "check:*",
                "csv-export:*",
                "validation-report:*",
                DCAT_EXTRAS_KEY,
            ),
        ),
        description="Extra attributes as key-value pairs",
    )
    harvest = field(
        EmbeddedDocumentField(HarvestResourceMetadata),
        readonly=True,
        allow_null=True,
        skip_none=True,
        description="Harvest attributes metadata information",
    )
    geopf = field(
        EmbeddedDocumentField(GeopfResourceMetadata),
        readonly=True,
        allow_null=True,
        skip_none=True,
        description="Géoplateforme sync status metadata",
    )
    schema = field(
        EmbeddedDocumentField(Schema),
        allow_null=True,
        checks=[check_schema_in_catalog],
        description="Reference to the associated schema",
    )

    created_at_internal = DateTimeField(default=lambda: datetime.now(UTC), required=True)
    last_modified_internal = DateTimeField(default=lambda: datetime.now(UTC), required=True)
    deleted = DateTimeField()

    @property
    @field(
        nested_fields=resource_internal_fields,
        description="Site internal and specific object's data",
    )
    def internal(self):
        return {
            "created_at_internal": self.created_at_internal,
            "last_modified_internal": self.last_modified_internal,
        }

    @property
    @field(description="The resource creation date")
    def created_at(self) -> datetime:
        if self.harvest:
            return self.harvest.issued_at or self.created_at_internal
        return self.created_at_internal

    @property
    @field(description="The resource last modification date")
    def last_modified(self) -> datetime:
        if (
            self.harvest
            and self.harvest.modified_at
            and to_naive_datetime(self.harvest.modified_at) < datetime.now(UTC).replace(tzinfo=None)
        ):
            return to_naive_datetime(self.harvest.modified_at)
        if self.filetype == "remote" and self.extras.get("analysis:last-modified-at"):
            return to_naive_datetime(self.extras.get("analysis:last-modified-at"))
        return to_naive_datetime(self.last_modified_internal)

    @property
    def has_hosted_file(self) -> bool:
        """Whether the file is hosted on our storage, see `HOSTED_RESOURCE_PROTECTED_FIELDS`.

        A brand new resource has no url yet: there is no hosted file to protect.
        """
        return self.filetype == "file" and bool(self.url)

    def clean(self):
        super().clean()
        if not self.urlhash or "url" in self._get_changed_fields():
            self.urlhash = hash_url(self.url)

    @property
    @field(
        description="An optional preview URL to be loaded as a standalone page (ie. iframe or new page)"
    )
    def preview_url(self) -> str | None:
        return TabularAPIPreview().preview_url(self)

    @property
    def closed_or_no_format(self):
        """
        Return True if the specified format is in CLOSED_FORMATS or
        no format has been specified.
        """
        return not self.format or self.format.lower() in CLOSED_FORMATS

    def check_availability(self):
        """
        Return the check status from extras if any.

        NB: `unknown` will evaluate to True in the aggregate checks using
        `all([])` (dataset, organization, user).
        """
        return self.extras.get("check:available", "unknown")

    @property
    @field(
        description="The permanent URL redirecting to the latest version of the resource. "
        "When the resource data is updated, the URL will change, the latest URL won't."
    )
    def latest(self) -> str:
        """
        Permanent link to the latest version of this resource.

        If this resource is updated and `url` changes, this property won't.
        """
        return url_for("api.resource_redirect", id=self.id, _external=True)

    @cached_property
    def json_ld(self):
        result = {
            "@type": "DataDownload",
            "@id": str(self.id),
            "url": self.latest,
            "name": self.title or _("Nameless resource"),
            "contentUrl": self.url,
            "dateCreated": self.created_at.isoformat(),
            "dateModified": self.last_modified.isoformat(),
            "extras": [get_json_ld_extra(*item) for item in self.extras.items()],
        }

        if "views" in self.metrics:
            result["interactionStatistic"] = {
                "@type": "InteractionCounter",
                "interactionType": {
                    "@type": "DownloadAction",
                },
                "userInteractionCount": self.metrics["views"],
            }

        if self.format:
            result["encodingFormat"] = self.format

        if self.filesize:
            result["contentSize"] = self.filesize

        if self.mime:
            result["fileFormat"] = self.mime

        if self.description:
            result["description"] = mdstrip(self.description)

        return result


@generate_fields()
class Resource(ResourceMixin, WithMetrics, EmbeddedDocument):
    """
    Local file, remote file or API provided by the original provider of the
    dataset
    """

    on_added = signal("Resource.on_added")
    on_deleted = signal("Resource.on_deleted")

    __metrics_keys__ = [
        "views",
    ]

    def url_for(self, **kwargs):
        return self.self_web_url(**kwargs) or self.latest

    def self_web_url(self, **kwargs):
        return self.dataset.self_web_url(resource_id=self.id, **kwargs)

    @property
    def dataset(self):
        try:
            self._instance.id  # noqa: B018 (try to access attr from parent instance)
            return self._instance
        except ReferenceError:  # weakly-referenced object no longer exists
            log.warning(
                "Weakly referenced object for resource.dataset no longer exists, "
                "using a poor performance query instead."
            )
            return get_dataset_by_resource_id(self.id)

    def save(self, *args, **kwargs):
        if not self.dataset:
            raise RuntimeError("Impossible to save an orphan resource")
        self.dataset.save(*args, **kwargs)


# Uses __badges__ (not available_badges) so that existing badges in DB
# remain valid even if they are hidden via settings.
# Uses a standalone function (not a model method) because DatasetBadge is
# defined before Dataset in the file — Dataset is resolved lazily at call time.
def validate_badge(value):
    if value not in Dataset.__badges__:
        raise MongoEngineValidationError("Unknown badge type")


class DatasetBadge(Badge):
    kind = StringField(required=True, validation=validate_badge)


def only_creation_or_first_organization(value, obj, field, is_update, **kwargs):
    """`only_creation`, except for giving an organization to an object that has none.

    An object owned by a user can be published by one of their organizations at any time,
    as the dataset and resource forms allowed: once it has an organization, it keeps it.

    The two-request creation of a hosted community resource relies on it: an upload
    without metadata creates the resource owned by the uploading user, and the client sets
    the metadata, including the publishing organization, with a PUT right after.
    """
    moves_to_organization = obj.organization and (field != "owner" or value is None)
    if is_update and moves_to_organization:
        stored = type(obj).objects.only("organization").get(pk=obj.pk)
        if stored.organization is None:
            return
    only_creation(value, is_update=is_update, field=field, **kwargs)


class OwnedUntilFirstOrganization(Owned):
    """`Owned`, except for `only_creation_or_first_organization`."""

    owner = field(
        ReferenceField(User, reverse_delete_rule=NULLIFY),
        description="Only present if organization is not set. Can only be set to the current authenticated user.",
        checks=[check_owner_is_current_user, only_creation_or_first_organization],
        allow_null=True,
        filterable={},
    )
    organization = field(
        ReferenceField(Organization, reverse_delete_rule=NULLIFY),
        description="Only present if owner is not set. Can only be set to an organization of the current authenticated user.",
        checks=[check_organization_is_valid_for_current_user, only_creation_or_first_organization],
        allow_null=True,
        filterable={},
    )


def check_temporal_coverage_start(value, field, **_kwargs):
    # Compatibility with the dataset form, which read a coverage without start as invalid.
    # Harvesters may still store one, the model does not require it.
    if value is not None and value.start is None:
        raise FieldValidationError(_("A temporal coverage needs a start date"), field=field)


class DatasetBadgeMixin(BadgeMixin):
    badges = field(BadgesList(DatasetBadge), **BadgeMixin.default_badges_list_params)
    __badges__ = BADGES


# The community resources are only rendered on demand (`X-Fields`): they are added to the
# read model after `CommunityResource`, and this mask, computed from the fields known at
# decoration time, leaves them out.
@generate_fields(
    searchable=True,
    nested_filters={"organization_badge": "organization.badges"},
    standalone_filters=[
        *STANDALONE_FILTERS,
        # Uses BADGES (not available_badges) so that users can still filter by any existing
        # badge, even hidden ones.
        {"key": "badge", "column": "badges__kind", "type": str, "choices": list(BADGES)},
    ],
    additional_sorts=[
        {"key": "created", "value": "created_at_internal"},
        {"key": "reuses", "value": "metrics.reuses"},
        {"key": "followers", "value": "metrics.followers"},
        {"key": "views", "value": "metrics.views"},
    ],
    read_mask_exclude=["community_resources"],
    page_mask_exclude=["community_resources"],
)
class Dataset(
    Auditable,
    SpamMixin,
    WithMetrics,
    WithAccessType,
    DatasetBadgeMixin,
    OwnedUntilFirstOrganization,
    Linkable,
    Document[DatasetQuerySet],
):
    title = field(
        StringField(required=True, max_length=TITLE_SIZE_LIMIT),
        sortable=True,
        description="The dataset title",
        show_as_ref=True,
    )
    acronym = field(
        StringField(max_length=128), description="An optional dataset acronym", show_as_ref=True
    )
    # /!\ do not set directly the slug when creating or updating a dataset
    # this will break the search indexation
    slug = field(
        SlugField(max_length=255, required=True, populate_from="title", update=True, follow=True),
        readonly=True,
        auditable=False,
        description="The dataset permalink string",
    )
    description = field(
        StringField(required=True, default="", max_length=DESCRIPTION_SIZE_LIMIT),
        markdown=True,
        checks=[check_given],
        description="The dataset description in markdown",
    )
    description_short = field(
        StringField(max_length=DESCRIPTION_SHORT_SIZE_LIMIT),
        description="The dataset short description",
    )
    license = field(
        ReferenceField("License"),
        default=DEFAULT_LICENSE["id"],
        full_object=fields.Nested(
            License.__read_fields__, attribute=lambda d: d.license or DEFAULT_LICENSE
        ),
        description="The dataset license (full License object if `X-Get-Datasets-Full-Objects` is set, ID of the license otherwise)",
    )

    tags = field(TagListField(), filterable={"key": "tag"})
    resources = field(
        ListField(EmbeddedDocumentField(Resource)),
        auditable=False,
        description="The dataset resources",
    )

    private = field(
        BooleanField(default=False),
        filterable={
            "query": filter_by_private,
            "help": "If set to true, it will filter on private datasets only. If set to false, it will exclude private datasets. User must be authenticated and results are limited to user visibility",
        },
        description="Is the dataset private to the owner or the organization",
    )

    frequency = field(
        EnumField(UpdateFrequency),
        # Rendered only: harvested datasets keep no frequency, the API sets it on creation.
        default=UpdateFrequency.UNKNOWN,
        full_object=fields.Nested(
            frequency_fields,
            attribute=lambda d: {
                "id": (d.frequency or UpdateFrequency.UNKNOWN).id,
                "label": (d.frequency or UpdateFrequency.UNKNOWN).label,
            },
        ),
        description="The update frequency (full Frequency object if `X-Get-Datasets-Full-Objects` is set, ID of the frequency otherwise)",
    )
    frequency_date = field(
        DateTimeField(verbose_name=_("Future date of update")),
        description="Next expected update date, you will be notified once that date is reached.",
    )
    temporal_coverage = field(
        EmbeddedDocumentField(DateRange),
        allow_null=True,
        checks=[check_temporal_coverage_start],
        description="The temporal coverage, whose start date is required",
    )
    spatial = field(
        EmbeddedDocumentField(SpatialCoverage),
        allow_null=True,
        # Clients send the zones and the granularity, never the geometry harvesting writes.
        partial=True,
        # On the dataset only, as the dataset form did: topics never checked it.
        checks=[check_granularity],
        description="The spatial coverage",
    )
    schema = field(
        EmbeddedDocumentField(Schema),
        allow_null=True,
        # Written by harvesting only, as the dataset form had no schema field.
        readonly=True,
        description="Reference to the associated schema",
    )

    ext = MapField(GenericEmbeddedDocumentField())
    # datafairOrigin can live on the dataset too (the frontend reads it from the
    # resource or its dataset) and feeds an <iframe> src, so validate it as a URL
    # here as well. transport:url is reserved below, but it is rendered as a plain
    # anchor by the frontend just like the analysis URLs, so it gets the same
    # model-level scheme check rather than relying on its producer.
    # See Resource.extras for the rationale.
    # The reserved patterns differ from the resource ones: transport, ecologie, the
    # recommendations job, the zone detection (`analysis:spatial:*`) and the DCAT
    # harvester write on the dataset, while hydra and validata write on its resources.
    extras = field(
        ExtrasField(
            {"datafairOrigin": URLField, "transport:url": URLField},
            reserved=(
                "analysis:spatial:*",
                "transport:*",
                "ecologie:*",
                "recommendations*",
                DCAT_EXTRAS_KEY,
            ),
        ),
        auditable=False,
        description="Extras attributes as key-value pairs",
    )
    harvest = field(
        EmbeddedDocumentField(HarvestDatasetMetadata),
        readonly=True,
        auditable=False,
        allow_null=True,
        skip_none=True,
        description="Dataset harvest metadata attributes",
    )
    geopf = field(
        EmbeddedDocumentField(GeopfDatasetMetadata),
        readonly=True,
        auditable=False,
        allow_null=True,
        skip_none=True,
        description="Géoplateforme sync status metadata",
    )

    quality_cached = DictField()

    featured = field(
        BooleanField(required=True, default=False),
        filterable={
            "help": "If set to true, it will filter on featured datasets only. If set to false, it will exclude featured datasets.",
        },
        readonly=True,
        auditable=False,
        description="Is the dataset featured",
    )

    contact_points = field(
        ListField(
            field(
                ReferenceField("ContactPoint", reverse_delete_rule=PULL),
                nested_fields=ContactPoint.__read_fields__,
            )
        ),
        description="The dataset contact points",
    )

    created_at_internal = DateTimeField(
        verbose_name=_("Creation date"), default=lambda: datetime.now(UTC), required=True
    )
    last_modified_internal = DateTimeField(
        verbose_name=_("Last modification date"),
        default=lambda: datetime.now(UTC),
        required=True,
    )
    last_update = field(
        DateTimeField(
            verbose_name=_("Last update of the dataset resources"),
            default=lambda: datetime.now(UTC),
            required=True,
        ),
        sortable=True,
        readonly=True,
        auditable=False,
        description="The resources last modification date",
    )
    deleted = field(
        DateTimeField(),
        filterable={
            "type": boolean,
            "query": filter_by_presence("deleted"),
            "help": "If set to true, it will filter on deleted datasets only. If set to false, it will exclude deleted datasets. User must be authenticated and results are limited to user visibility",
        },
        auditable=False,
        description="The deletion date if deleted",
    )
    archived = field(
        DateTimeField(),
        filterable={
            "type": boolean,
            "query": filter_by_presence("archived"),
            "help": "If set to true, it will filter on archived datasets only. If set to false, it will exclude archived datasets. User must be authenticated and results are limited to user visibility",
        },
        description="The archival date if archived",
    )
    doi = field(
        StringField(),
        readonly=True,
        allow_null=True,
        description="The DOI minted for this dataset, set by the DOI endpoint. A dataset that "
        "has one can no longer be deleted, only archived.",
    )

    # Only API v2 renders the parent, fetching its reference without its resources.
    parent = LazyReferenceField("Dataset", reverse_delete_rule=NULLIFY)

    def __str__(self):
        return self.title or ""

    __metrics_keys__ = [
        "discussions",
        "discussions_open",
        "reuses",
        "reuses_by_months",
        "dataservices",
        "followers",
        "followers_by_months",
        "views",
        "resources_downloads",
    ]

    meta = {
        "indexes": [
            "$title",
            "created_at_internal",
            "last_modified_internal",
            "metrics.reuses",
            "metrics.dataservices",
            "metrics.followers",
            "metrics.views",
            "slug",
            "resources.id",
            "resources.urlhash",
            # Serves the children count of each dataset in API v2, listing filtered by parent
            # + parent field's reverse_delete_rule
            {"fields": ["parent"], "sparse": True},
            # Serves the public listing sorted by title, and its count, without scanning
            # the collection. Only works with `private=False`: `private__ne=True` is a
            # range, and a range before the sort key prevents using the index to sort.
            ("deleted", "archived", "private", "title"),
        ]
        + Owned.meta["indexes"],
        "ordering": ["-created_at_internal"],
        "queryset_class": DatasetQuerySet,
        "auto_create_index_on_save": True,
    }

    before_save = signal("Dataset.before_save")
    after_save = signal("Dataset.after_save")
    on_create = signal("Dataset.on_create")
    on_update = signal("Dataset.on_update")
    before_delete = signal("Dataset.before_delete")
    after_delete = signal("Dataset.after_delete")
    on_delete = signal("Dataset.on_delete")
    on_archive = signal("Dataset.on_archive")
    on_resource_added = signal("Dataset.on_resource_added")
    on_resource_updated = signal("Dataset.on_resource_updated")
    on_resource_removed = signal("Dataset.on_resource_removed")

    verbose_name = _("dataset")

    missing_resources = False

    @property
    def archived_at(self):
        return self.archived

    @archived_at.setter
    def archived_at(self, value: datetime | None):
        self.archived = value  # type: ignore[assignment]

    def fields_to_check_for_spam(self):
        return {"title": self.title, "description": self.description}

    def spam_is_whitelisted(self) -> bool:
        return self.organization and self.organization.certified

    @cached_property
    def resources_len(self):
        # :ResourcesLengthProperty
        # If we've excluded the resources from the Mongo request we need
        # to do a new Mongo request to fetch the resources length manually.
        # If the resources are already present, just return the `len()` of the array.
        if not self.missing_resources:
            return len(self.resources)

        pipeline = [
            {"$project": {"_id": 1, "resources_len": {"$size": {"$ifNull": ["$resources", []]}}}}
        ]
        data = Dataset.objects(id=self.id).aggregate(pipeline)

        return next(data)["resources_len"]

    @classmethod
    def pre_init(cls, sender, document: Self, values, **kwargs):
        # MongoEngine loses the information about raw values during the __init__ function
        # Here we catch the raw values from the database (or from the creation of the object)
        # and we check if resources were returned (sometimes we exclude `resources` from the
        # Mongo request to improve perfs)
        # This is used in :ResourcesLengthProperty
        document.missing_resources = "resources" not in values

    @classmethod
    def pre_save(cls, sender, document, **kwargs):
        cls.before_save.send(document)

    def validate(self, clean=True):
        super().validate(clean=clean)
        validate_contact_points_ownership(self)

    def clean(self):
        super().clean()

        if len({res.id for res in self.resources}) != len(self.resources):
            raise MongoEngineValidationError(f"Duplicate resource ID in dataset #{self.id}.")

        if self.doi:
            # A DOI is permanent and has to keep resolving to a public page. Archiving is the
            # way out, not deletion nor unpublishing. Enforced here, and not only in the delete
            # endpoint, because `deleted` is also written by the dataset update and by the
            # harvester.
            if self.deleted:
                raise FieldValidationError(
                    _("A dataset with a DOI cannot be deleted, it can only be archived"),
                    field="deleted",
                )
            if self.private:
                raise FieldValidationError(
                    _("A dataset with a DOI cannot be made private"), field="private"
                )

        self.last_update = self.compute_last_update()

        self.quality_cached = self.compute_quality()

        check_only_one_condition_per_role(self.access_audiences)
        if self.access_type and self.access_type != AccessType.OPEN:
            self.license = None

        for key, value in self.extras.items():
            if not key.startswith("custom:"):
                continue
            if not self.organization:
                raise MongoEngineValidationError(
                    "Custom metadatas are only accessible to dataset owned by on organization."
                )
            custom_meta = key.split(":")[1]
            org_custom = self.organization.extras.get("custom", [])
            custom_present = False
            for custom in org_custom:
                if custom["title"] != custom_meta:
                    continue
                custom_present = True
                if custom["type"] == "choice":
                    if value not in custom["choices"]:
                        raise MongoEngineValidationError(
                            "Custom metadata choice is not defined by organization."
                        )
                else:
                    if not isinstance(value, locate(custom["type"])):
                        raise MongoEngineValidationError(
                            "Custom metadata is not of the right type."
                        )
            if not custom_present:
                raise MongoEngineValidationError(
                    "Dataset's organization did not define the requested custom metadata."
                )

    @property
    @field(nested_fields=dataset_permissions_fields)
    def permissions(self):
        from .permissions import (
            DatasetEditPermission,
            OwnableReadPermission,
            ResourceEditPermission,
        )

        return {
            "delete": DatasetEditPermission(self),
            "edit": DatasetEditPermission(self),
            "edit_resources": ResourceEditPermission(self),
            "read": OwnableReadPermission(self),
        }

    def self_web_url(self, **kwargs):
        return cdata_url(f"/datasets/{self._link_id(**kwargs)}", **kwargs)

    def self_api_url(self, **kwargs):
        return url_for(
            "api.dataset", dataset=self._link_id(**kwargs), **self._self_api_url_kwargs(**kwargs)
        )

    @field(description="The API URI for this dataset", show_as_ref=True)
    def uri(self):
        return self.self_api_url()

    @field(description="The dataset web page URL", show_as_ref=True)
    def page(self):
        return self.self_web_url()

    @property
    def is_visible(self):
        return not self.is_hidden

    @property
    def is_hidden(self):
        return self.private or self.deleted or self.archived

    @property
    def full_title(self):
        if not self.acronym:
            return self.title
        return "{title} ({acronym})".format(**self._data)

    @property
    def image_url(self):
        if self.organization:
            return self.organization.logo.url
        elif self.owner:
            return self.owner.avatar.url

    @property
    def has_frequency(self):
        return self.frequency not in [None, UpdateFrequency.UNKNOWN]

    def check_availability(self):
        """Check if resources from that dataset are available.

        Return a list of (boolean or 'unknown')
        """
        # Only check remote resources.
        remote_resources = [
            resource for resource in self.resources if resource.filetype == "remote"
        ]
        if not remote_resources:
            return []
        return [resource.check_availability() for resource in remote_resources]

    @property
    @field(
        description="This date is computed between harvested creation date if any and site's internal creation date",
        required=True,
    )
    def created_at(self) -> datetime:
        if self.harvest:
            return self.harvest.issued_at or self.harvest.created_at or self.created_at_internal
        return self.created_at_internal

    @property
    @field(description="The dataset last modification date", required=True)
    def last_modified(self) -> datetime:
        if self.harvest and self.harvest.modified_at:
            return to_naive_datetime(self.harvest.modified_at)
        return to_naive_datetime(self.last_modified_internal)

    def compute_last_update(self):
        """
        If dataset is harvested and its metadata contains a modified_at date, use it.
        Else, use the more recent date we would have at the resource level (harvest, modified).
        Default to dataset last_modified if no resource.
        Resources should be fetched when calling this method.
        """
        if self.harvest and self.harvest.modified_at:
            return to_naive_datetime(self.harvest.modified_at)
        if self.resources:
            return max([res.last_modified for res in self.resources])
        else:
            return self.last_modified

    @property
    def next_update(self):
        """Compute the next expected update date,
        given the frequency and last_update.
        Return None if the frequency is not handled.

        We consider frequencies that have a number of
        occurences on a timespan to be irregularry divided
        in the timespan and expect a next update before the end
        of the timespan.

        Ex: the next update for a threeTimesAday freq is not
        every 8 hours, but is maximum 24 hours later.
        """
        return self.frequency.next_update(self.last_update) if self.has_frequency else None

    @property
    @field(description="The dataset quality")
    def quality(self) -> dict:
        # `quality_cached` should always be set, except during the migration
        # creating this property. We could remove `or self.compute_quality()`
        # after the migration but since we need to keep the computed property for
        # `update_fulfilled_in_time`, maybe we leave it here? Just in case?
        quality = self.quality_cached or self.compute_quality()

        # :UpdateFulfilledInTime
        # `next_update_for_update_fulfilled_in_time` is only useful to compute the
        # real `update_fulfilled_in_time` check, so we pop it to not polute the `quality`
        # object for users.
        next_update = quality.pop("next_update_for_update_fulfilled_in_time", None)
        if next_update:
            # Allow for being one day late on update.
            # We may have up to one day delay due to harvesting for example
            # Normalize to naive for comparison (MongoEngine returns naive datetimes)
            now_naive = datetime.now(UTC).replace(tzinfo=None)
            next_update_naive = (
                next_update.replace(tzinfo=None) if next_update.tzinfo else next_update
            )
            quality["update_fulfilled_in_time"] = (next_update_naive - now_naive).days >= -1
        elif self.has_frequency and self.frequency.delta is None:
            # For these frequencies, we don't expect regular updates or can't quantify them.
            # Thus we consider the update_fulfilled_in_time quality criterion to be true.
            quality["update_fulfilled_in_time"] = True

        # Since `update_fulfilled_in_time` cannot be precomputed, `score` cannot either.
        quality["score"] = self.compute_quality_score(quality)

        return quality

    def compute_quality(self):
        """Return a dict filled with metrics related to the inner

        quality of the dataset:

            * number of tags
            * description length
            * and so on
        """
        result = {}

        result["license"] = bool(self.license)
        result["temporal_coverage"] = bool(self.temporal_coverage)
        result["spatial"] = bool(self.spatial)

        result["update_frequency"] = self.has_frequency

        # We only save the next_update here because it is based on resources
        # We cannot save the `update_fulfilled_in_time` because it is time
        # sensitive (so setting it on save is not really useful…)
        # See :UpdateFulfilledInTime
        result["next_update_for_update_fulfilled_in_time"] = self.next_update

        result["dataset_description_quality"] = len(self.description) > current_app.config.get(
            "QUALITY_DESCRIPTION_LENGTH"
        )

        if self.resources:
            result["has_resources"] = True
            result["has_open_format"] = not all(
                resource.closed_or_no_format for resource in self.resources
            )
            result["all_resources_available"] = all(self.check_availability())
            resource_doc = False
            resource_desc = False
            for resource in self.resources:
                if resource.type == "documentation":
                    resource_doc = True
                if resource.description:
                    resource_desc = True
            result["resources_documentation"] = resource_doc or resource_desc

        return result

    @staticmethod
    def normalize_score(score):
        """
        Normalize score by dividing it by the quality max score.
        Make sure to update QUALITY_MAX_SCORE accordingly if the max score changes.
        """
        QUALITY_MAX_SCORE = 9
        return score / QUALITY_MAX_SCORE

    def compute_quality_score(self, quality):
        """
        Compute the score related to the quality of that dataset.
        The score is normalized between 0 and 1.

        Make sure to update normalize_score if the max score changes.
        """
        score = 0
        UNIT = 1
        if quality["license"]:
            score += UNIT
        if quality["temporal_coverage"]:
            score += UNIT
        if quality["spatial"]:
            score += UNIT
        if quality["update_frequency"]:
            score += UNIT
        if quality.get("update_fulfilled_in_time"):
            score += UNIT
        if quality["dataset_description_quality"]:
            score += UNIT
        if "has_resources" in quality:
            if quality["has_open_format"]:
                score += UNIT
            if quality["all_resources_available"]:
                score += UNIT
            if quality["resources_documentation"]:
                score += UNIT
        return self.normalize_score(score)

    @classmethod
    def get(cls, id_or_slug):
        obj = cls.objects(slug=id_or_slug).first()
        return obj or cls.objects.get_or_404(id=id_or_slug)

    def _atomic_resources_update(self, match_resource=None, **kwargs):
        """Apply an atomic update to a dataset whose in-memory resources just changed.

        Refreshes what Dataset.clean() would recompute on a full save, in memory
        and in database: last_update first, because compute_quality() reads
        next_update, which derives from it. `match_resource` scopes the query to a
        single resource, so that callers can target it with the positional `$`
        operator.

        The search reindexing is asked for explicitly: an atomic update emits no
        post_save, which is what used to reindex the dataset through save(). Only
        that receiver is called back — re-emitting post_save would also run spam
        detection and ownership handling, which a resource change does not concern.
        """
        query = Dataset.objects(id=self.id)
        if match_resource is not None:
            query = query.filter(resources__id=match_resource.id)

        self.last_update = self.compute_last_update()
        self.quality_cached = self.compute_quality()
        query.update_one(
            set__last_update=self.last_update,
            set__quality_cached=self.quality_cached,
            **kwargs,
        )
        reindex_model_on_save(Dataset, self)

    def add_resource(self, resource: Resource):
        """Perform an atomic prepend for a new resource"""
        resource.validate()

        existing_resource = next((r for r in self.resources if r.id == resource.id), None)
        if existing_resource:
            raise MongoEngineValidationError(
                f"Cannot add resource '{resource.title}'. A resource '{existing_resource.title}' already exists with ID '{existing_resource.id}'"
            )

        # Update the in-memory document to match what we persist, avoiding a costly
        # self.reload() (see update_resource).
        self.resources.insert(0, resource)
        self.last_modified_internal = datetime.now(UTC)

        self._atomic_resources_update(
            push__resources={"$each": [resource.to_mongo()], "$position": 0},
            set__last_modified_internal=self.last_modified_internal,
        )

        self.on_resource_added.send(
            self.__class__, document=self, resource_id=resource.id, resource_title=resource.title
        )

    def update_resource(self, resource):
        """Perform an atomic update for an existing resource"""

        # Read before the write: this is the only point where the fields the caller
        # actually touched are known, and the recorded activity reports them.
        # mongoengine only marks a field as changed when its value really differs, so a
        # form repopulating every field does not inflate this list.
        changed_fields = [
            field
            for field in resource._get_changed_fields()
            if field not in RESOURCE_NON_AUDITABLE_FIELDS
        ]

        # Keep the in-memory document consistent with what we persist below, so we
        # don't need a self.reload() afterwards. reload() would re-read and
        # re-deserialize every embedded resource (O(N), ~1.3s on a 15k-resource
        # dataset) for nothing: nothing downstream consumes a fully-reloaded object
        # (the endpoint returns `resource`, and the on_resource_updated handlers only
        # read document.resources / document.organization, all up to date here).
        index = next(i for i, r in enumerate(self.resources) if r.id == resource.id)
        self.resources[index] = resource
        self.last_modified_internal = datetime.now(UTC)

        self._atomic_resources_update(
            match_resource=resource,
            set__resources__S=resource,
            set__last_modified_internal=self.last_modified_internal,
        )

        self.on_resource_updated.send(
            self.__class__,
            document=self,
            resource_id=resource.id,
            resource_title=resource.title,
            changed_fields=changed_fields,
        )

    def update_resource_extras(self, resource):
        """Persist a single resource's extras with a targeted positional update.

        `resource` must be the in-memory instance held in `self.resources` (its
        extras are already mutated by the caller). This is on Hydra's hot callback
        path (run for every resource, on datasets with 15k+ resources): a full
        resource.save() -> dataset.save() re-serializes and rewrites the whole
        document, O(N) in embedded resources, whereas this re-ships only the
        changed extras subdocument.

        Unlike update_resource, it does not emit on_resource_updated: the caller of
        this path is Hydra itself, so the signal would publish its own check back to
        the resources analyser and record a user activity for a change no user made.
        """
        # An atomic update runs no document validation, so the types registered on
        # the extras field (check:available, check:status, check:date) would accept
        # anything. Only the extras are validated: validating the whole resource
        # would reject unrelated invalid legacy fields and lock Hydra out of the
        # very resources it has to keep checking.
        Resource.extras.validate(resource.extras)
        self._atomic_resources_update(
            match_resource=resource,
            set__resources__S__extras=resource.extras,
        )

    def remove_resource(self, resource):
        # Update the in-memory document to match what we persist, avoiding a costly
        # self.reload() (see update_resource).
        self.resources = [r for r in self.resources if r.id != resource.id]
        self.last_modified_internal = datetime.now(UTC)

        self._atomic_resources_update(
            pull__resources__id=resource.id,
            set__last_modified_internal=self.last_modified_internal,
        )

        # Deletes resource's file from file storage
        if resource.fs_filename is not None:
            try:
                storages.resources.delete(resource.fs_filename)
            except FileNotFoundError as e:
                log.error(
                    f"File not found while deleting resource #{resource.id} in dataset {self.id}: {e}"
                )

        self.on_resource_removed.send(
            self.__class__, document=self, resource_id=resource.id, resource_title=resource.title
        )

    @property
    def community_resources(self):
        return self.id and CommunityResource.objects.filter(dataset=self) or []

    @cached_property
    def json_ld(self):
        result = {
            "@context": "http://schema.org",
            "@type": "Dataset",
            "@id": str(self.id),
            "alternateName": self.slug,
            "dateCreated": self.created_at.isoformat(),
            "dateModified": self.last_modified.isoformat(),
            "url": self.url_for(),
            "name": self.title,
            "keywords": ",".join(self.tags),
            "distribution": [
                resource.json_ld
                for resource in self.resources[: current_app.config["MAX_RESOURCES_IN_JSON_LD"]]
            ],
            # Theses values are not standard
            "contributedDistribution": [
                resource.json_ld
                for resource in self.community_resources[
                    : current_app.config["MAX_RESOURCES_IN_JSON_LD"]
                ]
            ],
            "extras": [get_json_ld_extra(*item) for item in self.extras.items()],
        }

        if self.description:
            result["description"] = mdstrip(self.description)

        if self.license and self.license.url:
            result["license"] = self.license.url

        if self.organization:
            author = self.organization.json_ld
        elif self.owner:
            author = self.owner.json_ld
        else:
            author = None

        if author:
            result["author"] = author

        return result

    @property
    @field(
        nested_fields=dataset_internal_fields,
        description="Site internal and specific object's data",
    )
    def internal(self):
        return {
            "created_at_internal": self.created_at_internal,
            "last_modified_internal": self.last_modified_internal,
        }

    @property
    def views_count(self):
        return self.metrics.get("views", 0)

    def count_discussions(self):
        from udata.models import Discussion

        self.metrics["discussions"] = Discussion.objects(subject=self).count()
        self.metrics["discussions_open"] = Discussion.objects(subject=self, closed=None).count()
        self.save(signal_kwargs={"ignores": ["post_save"]})

    def count_reuses(self):
        from udata.models import Reuse

        self.metrics["reuses"] = Reuse.objects(datasets=self).visible().count()
        self.metrics["reuses_by_months"] = get_stock_metrics(Reuse.objects(datasets=self).visible())
        self.save(signal_kwargs={"ignores": ["post_save"]})

    def count_dataservices(self):
        from udata.core.dataservices.models import Dataservice

        self.metrics["dataservices"] = Dataservice.objects(datasets=self).visible().count()
        self.save(signal_kwargs={"ignores": ["post_save"]})

    def count_followers(self):
        from udata.models import Follow

        self.metrics["followers"] = Follow.objects(until=None).followers(self).count()
        self.metrics["followers_by_months"] = get_stock_metrics(
            Follow.objects(following=self), date_label="since"
        )
        self.save(signal_kwargs={"ignores": ["post_save"]})

    def set_harvested(self):
        if not self.harvest:
            self.harvest = HarvestDatasetMetadata()

    @property
    def children(self) -> DatasetQuerySet:
        """The child datasets, i.e. the list of datasets having this dataset as their parent."""
        return Dataset.objects(parent=self.id)


pre_init.connect(Dataset.pre_init, sender=Dataset)
pre_save.connect(Dataset.pre_save, sender=Dataset)
post_save.connect(Dataset.post_save, sender=Dataset)
post_save.connect(SpamMixin.post_save, sender=Dataset)


community_resource_permissions_fields = api.model(
    "CommunityResourcePermissions",
    {
        "delete": fields.Permission(),
        "edit": fields.Permission(),
    },
)


@generate_fields()
class CommunityResource(
    ResourceMixin, WithMetrics, OwnedUntilFirstOrganization, Document[OwnedQuerySet]
):
    """
    Local file, remote file or API added by the community of the users to the
    original dataset
    """

    dataset = field(
        # `purge_datasets` deletes the community resources of a dataset first, with their
        # files: the cascade only covers a dataset deleted by another path.
        ReferenceField(Dataset, reverse_delete_rule=CASCADE, required=True),
        filterable={},
        description="The associated dataset",
    )

    __metrics_keys__ = [
        "views",
    ]

    meta = {
        "ordering": ["-created_at_internal"],
        "queryset_class": OwnedQuerySet,
    }

    @property
    def from_community(self):
        return True

    @property
    @field(nested_fields=community_resource_permissions_fields)
    def permissions(self):
        from .permissions import ResourceEditPermission

        return {
            "delete": ResourceEditPermission(self),
            "edit": ResourceEditPermission(self),
        }


# `CommunityResource` renders its dataset with `Dataset.__ref_fields__`, so it can only be
# declared after `Dataset`, whose read model gets its community resources here.
Dataset.__read_fields__["community_resources"] = fields.List(
    fields.Nested(CommunityResource.__read_fields__),
    description="The dataset community submitted resources",
    readonly=True,
)


class ResourceSchema:
    @staticmethod
    @cache.memoize(timeout=SCHEMA_CACHE_DURATION)
    def all():
        """
        Get a list of schemas from a schema catalog endpoint.

        This has a double layer of cache:
        - @cache.cached decorator w/ short lived cache for normal operations
        - a long terme cache w/o timeout to be able to always render some content
        """
        endpoint = current_app.config.get("SCHEMA_CATALOG_URL")
        if endpoint is None:
            return []

        cache_key = "schema-catalog-objects"
        try:
            response = http_session().get(endpoint, timeout=5)
            # do not cache 404 and forward status code
            if response.status_code == 404:
                raise SchemasCatalogNotFoundException(
                    f"Schemas catalog does not exist at {endpoint}"
                )
            response.raise_for_status()
            data = response.json()
        except requests.exceptions.RequestException as err:
            log.exception(f"Error while getting schema catalog from {endpoint}: {err}")
            schemas = cache.get(cache_key)
        else:
            schemas = data.get("schemas", [])
            cache.set(cache_key, schemas)

        # no cached version or no content
        if not schemas:
            log.error("No content found inc. from cache for schema catalog")
            raise SchemasCacheUnavailableException("No content in cache for schema catalog")

        return schemas

    def assignable_schemas():
        return [
            s
            for s in ResourceSchema.all()
            if s.get("schema_type") not in NON_ASSIGNABLE_SCHEMA_TYPES
        ]

    def get_existing_schema_info_by_url(url: str) -> tuple[str, str | None] | None:
        """
        Returns the name and the version if exists
        """
        for schema in ResourceSchema.all():
            for version in schema["versions"]:
                if version["schema_url"] == url:
                    return schema["name"], version["version_name"]

            if schema["schema_url"] == url:
                # The main schema URL is often the 'latest' version but
                # not sure if it's mandatory everywhere so set the version to
                # None here.
                return schema["name"], None

        return None


def get_dataset_by_resource_id(id, exclude_resources=False):
    """Fetch the dataset holding a resource, given the resource UUID

    Resource ids are resolved globally (see the `/datasets/r/<id>` permalink), but nothing
    enforces their uniqueness across datasets. An ambiguous id resolves to nothing rather
    than letting an arbitrary dataset answer for another one's resource.

    With ``exclude_resources``, the dataset comes back without its resources list
    (`dataset.resources` is empty), so a heavy dataset isn't fetched whole to serve
    a single resource.
    """
    datasets = Dataset.objects(resources__id=id)
    if exclude_resources:
        datasets = datasets.exclude("resources")
    datasets = list(datasets.limit(2))
    if len(datasets) > 1:
        # Corrupted data that no API path should be able to produce: report it instead of
        # silently answering 404 (`log.error` is what reaches Sentry, HTTP errors are ignored)
        log.error(f"Resource #{id} is duplicated across several datasets")
        return None
    return datasets[0] if datasets else None


def get_dataset_and_resource_by_id(id):
    """Fetch the dataset holding a resource, together with the resource, given the resource UUID

    The dataset is loaded without its resources list (`dataset.resources` is empty), so a
    heavy dataset isn't fetched whole to serve a single resource. The resource isn't
    attached to the dataset either: `resource.dataset` can't resolve it (raises
    AttributeError rather than the old weakref fallback).
    """
    dataset = get_dataset_by_resource_id(id, exclude_resources=True)
    if not dataset:
        return None, None
    page = paginate_embedded_list(
        Dataset,
        dataset.id,
        "resources",
        Resource,
        page=1,
        page_size=1,
        condition={"$eq": ["$$item._id", str(id)]},
    )
    return dataset, page.objects[0] if page.objects else None


def get_resource(id):
    """Fetch a resource by UUID.

    Resources returned here are detached from their parent dataset (the internal
    `_instance` is None), so dataset-dependent methods are unavailable: `resource.dataset`,
    `url_for()`, `self_web_url()` and `save()` all raise AttributeError.
    """
    _, resource = get_dataset_and_resource_by_id(id)
    if resource:
        return resource
    else:
        return CommunityResource.objects(id=id).first()
