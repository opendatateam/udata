from blinker import Signal
from flask.helpers import url_for
from flask_storage.mongo import ImageField
from mongoengine import EmbeddedDocument, Q, ValidationError
from mongoengine.fields import (
    BooleanField,
    DateTimeField,
    EmbeddedDocumentField,
    EmbeddedDocumentListField,
    FloatField,
    GenericEmbeddedDocumentField,
    IntField,
    ListField,
    StringField,
    UUIDField,
)
from mongoengine.signals import post_delete, post_save

from udata.api import api, fields
from udata.api_fields import api_class_name, field, generate_fields
from udata.core.auditable import Auditable
from udata.core.dataset.models import get_resource
from udata.core.dataset.permissions import OwnablePermission, OwnableReadPermission
from udata.core.linkable import Linkable
from udata.core.metrics.models import WithMetrics
from udata.core.owned import Owned, OwnedQuerySet
from udata.core.storages import default_image_basename, images
from udata.i18n import lazy_gettext as _
from udata.mongo.datetime_fields import Datetimed
from udata.mongo.document import UDataDocument
from udata.mongo.extras_fields import ExtrasField
from udata.mongo.slug_fields import SlugField
from udata.uris import cdata_url

from .constants import IMAGE_MAX_SIZE, MAX_CHART_SERIES

__all__ = ("Visualization",)

visualization_permissions_fields = api.model(
    "VisualizationPermissions",
    {
        "delete": fields.Permission(),
        "edit": fields.Permission(),
    },
)


class VisualizationQuerySet(OwnedQuerySet):
    def visible(self):
        return self(deleted_at=None, private=False)

    def hidden(self):
        return self(Q(private=True) | Q(deleted_at__ne=None))


@generate_fields()
class Filter(EmbeddedDocument):
    column = field(StringField(required=True))
    condition = field(
        StringField(
            required=True,
            choices=[
                "exact",
                "differs",
                "is_null",
                "is_not_null",
                "greater",
                "less",
                "strictly_greater",
                "strictly_less",
            ],
        )
    )
    value = field(StringField())


@generate_fields()
class OrFilters(EmbeddedDocument):
    filters = field(
        ListField(GenericEmbeddedDocumentField(choices=[Filter, "AndFilters"])),
        generic_key="_cls",
    )


@generate_fields()
class AndFilters(EmbeddedDocument):
    filters = field(
        ListField(GenericEmbeddedDocumentField(choices=[Filter, OrFilters])),
        generic_key="_cls",
    )


# The two group classes reference each other; now that both are defined, replace
# the string reference in OrFilters' choices with the concrete class so MongoEngine
# validation and (de)serialization can use it.
OrFilters._fields["filters"].field.choices = [Filter, AndFilters]


COLUMN_AGGREGATES = ("sum", "avg", "min", "max")
AGGREGATES = ("count", *COLUMN_AGGREGATES)
UNIT_POSITIONS = ("prefix", "suffix")


def filters_field():
    return field(
        GenericEmbeddedDocumentField(choices=[AndFilters, OrFilters, Filter], allow_null=True),
        generic=True,
        generic_key="_cls",
    )


def unit_fields():
    """The unit of a value and the side it is written on."""
    return (
        field(StringField()),
        field(StringField(choices=UNIT_POSITIONS, default="suffix")),
    )


@generate_fields()
class DataSeries(EmbeddedDocument):
    type = field(StringField(choices=["line", "histogram"]))
    # if not column y, we count the number of x. Could it be non int/float values?
    column_y = field(StringField(required=False))
    aggregate_y = field(StringField(choices=AGGREGATES, required=False))
    resource_id = field(UUIDField(required=True, binary=False))
    # if the column x name in this resource does not match the one from XAxis
    column_x_name_override = field(StringField())

    filters = filters_field()

    @property
    def resource(self):
        """Resolve the resource from resource_id"""
        if self.resource_id:
            return get_resource(self.resource_id)
        return None


@generate_fields()
class XAxis(EmbeddedDocument):
    column_x = field(StringField(required=True))
    sort_x_by = field(StringField(choices=["axis_x", "axis_y"], default="axis_x"))
    sort_x_direction = field(StringField(choices=["asc", "desc"], default="asc"))
    type = field(
        StringField(
            choices=["discrete", "continuous"], required=True
        )  # can be deduced based on the column type, but an int could actually be discrete (code postal)
    )
    limit = field(IntField(min_value=1, max_value=50))


@generate_fields()
class YAxis(EmbeddedDocument):
    min = field(FloatField())
    max = field(FloatField())
    label = field(StringField())
    unit, unit_position = unit_fields()


@generate_fields()
class VisualizationContent(EmbeddedDocument):
    """What a visualization shows: each subclass is a type of visualization.

    Stored in the `content` of a `Visualization`. The type is the `api_name` under `class` in
    the API (`Chart`), the class name under `_cls` in MongoDB (`ChartContent`). The inheritance
    declares `_cls`, so `content._cls` can be indexed.
    """

    meta = {"allow_inheritance": True}


@generate_fields(api_name="Chart")
class ChartContent(VisualizationContent):
    x_axis = field(EmbeddedDocumentField(XAxis, required=True))
    y_axis = field(EmbeddedDocumentField(YAxis))
    series = field(
        EmbeddedDocumentListField(DataSeries, required=True, max_length=MAX_CHART_SERIES)
    )


INDICATOR_COLUMN_REQUIRED = f"The {', '.join(COLUMN_AGGREGATES)} aggregates need a column."


def indicator_column_error(aggregate: str | None, column: str | None) -> str | None:
    if aggregate in COLUMN_AGGREGATES and not column:
        return INDICATOR_COLUMN_REQUIRED
    return None


@generate_fields(api_name="Indicator")
class IndicatorContent(VisualizationContent):
    """One aggregated value over a whole resource, after filters."""

    resource_id = field(UUIDField(required=True, binary=False))
    # `count` needs no column: the viewer counts the rows.
    column = field(StringField())
    aggregate = field(StringField(choices=AGGREGATES, required=True))
    filters = filters_field()
    unit, unit_position = unit_fields()

    def clean(self):
        super().clean()
        if isinstance(self.column, str):
            self.column = self.column.strip() or None
        if error := indicator_column_error(self.aggregate, self.column):
            raise ValidationError(error)


VISUALIZATION_TYPES = {api_class_name(cls): cls for cls in (ChartContent, IndicatorContent)}

CONTENT_DESCRIPTION = "What the visualization shows, given by its `class`: " + ", ".join(
    f"`{cls.__read_fields__.name}` / `{cls.__write_fields__.name}` for `{name}`"
    for name, cls in VISUALIZATION_TYPES.items()
)


def filter_by_type(base_query: VisualizationQuerySet, name: str) -> VisualizationQuerySet:
    return base_query(__raw__={"content._cls": VISUALIZATION_TYPES[name]._class_name})


@generate_fields(
    standalone_filters=[
        {
            "key": "type",
            "type": str,
            "choices": list(VISUALIZATION_TYPES),
            "query": filter_by_type,
            "help": "Filter visualizations by type.",
        }
    ],
)
class Visualization(
    Datetimed, Auditable, WithMetrics, Linkable, Owned, UDataDocument[VisualizationQuerySet]
):
    title = field(
        StringField(required=True),
        sortable=True,
        show_as_ref=True,
    )
    slug = field(
        SlugField(max_length=255, required=True, populate_from="title", update=True, follow=True),
        readonly=True,
        auditable=False,
    )
    description = field(
        StringField(required=True),
        markdown=True,
    )

    private = field(BooleanField(default=False), filterable={})

    extras = field(ExtrasField(), auditable=False)

    deleted_at = field(
        DateTimeField(),
        readonly=True,
        auditable=False,
    )

    content = field(
        GenericEmbeddedDocumentField(choices=list(VISUALIZATION_TYPES.values()), required=True),
        generic=True,
        description=CONTENT_DESCRIPTION,
    )

    image = field(
        ImageField(
            fs=images,
            basename=default_image_basename,
            max_size=IMAGE_MAX_SIZE,
        ),
        readonly=True,
        show_as_ref=True,
    )

    @property
    @field(
        nested_fields=visualization_permissions_fields,
    )
    def permissions(self):
        return {
            "delete": OwnablePermission(self),
            "edit": OwnablePermission(self),
            "read": OwnableReadPermission(self),
        }

    def self_web_url(self, **kwargs):
        return cdata_url(f"/visualizations/{self._link_id(**kwargs)}", **kwargs)

    def self_api_url(self, **kwargs):
        return url_for(
            "api.visualization",
            visualization=self._link_id(**kwargs),
            **self._self_api_url_kwargs(**kwargs),
        )

    def __str__(self):
        return self.title or ""

    __metrics_keys__ = [
        "views",
    ]

    meta = {
        "indexes": [
            "$title",
            "created_at",
            "last_modified",
        ]
        + Owned.meta["indexes"]
        + ["content._cls"],
        # The collection of the charts, the only type before `content`
        "collection": "chart",
        "ordering": ["-created_at"],
        "queryset_class": VisualizationQuerySet,
        "auto_create_index_on_save": True,
    }

    after_save = Signal()
    on_create = Signal()
    on_update = Signal()
    on_delete = Signal()

    verbose_name = _("visualization")

    def clean(self, **kwargs):
        super().clean(**kwargs)
        previous = getattr(self, "_previous_changed_fields", {})
        if (
            self.image
            and "content" in previous
            and type(previous["content"]) is not type(self.content)
        ):
            # The image is a picture of the previous type: deleted once the save succeeds
            self._dropped_image_files = stored_image_files(self.image)
            self.image = None

    @classmethod
    def delete_dropped_image(cls, sender, document, **kwargs):
        delete_stored_files(getattr(document, "_dropped_image_files", set()))
        document._dropped_image_files = set()

    @classmethod
    def clean_image_on_delete(cls, sender, document, **kwargs):
        """Clean up image files when a visualization is deleted"""
        if document.image.filename is not None:
            delete_stored_files(stored_image_files(document.image))


def stored_image_files(image) -> set[str]:
    # A set: `original` falls back to `filename` when the image was not resized
    return {image.filename, image.original, *image.thumbnails.values()}


def delete_stored_files(filenames: set[str]) -> None:
    for filename in filenames:
        if filename in images:
            images.delete(filename)


post_save.connect(Visualization.post_save, sender=Visualization)
post_save.connect(Visualization.delete_dropped_image, sender=Visualization)
post_delete.connect(Visualization.clean_image_on_delete, sender=Visualization)
