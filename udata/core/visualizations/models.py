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
from mongoengine.signals import post_delete

from udata.api import api, fields
from udata.api_fields import field, generate_fields
from udata.core.dataset.models import get_resource
from udata.core.dataset.permissions import OwnablePermission, OwnableReadPermission
from udata.core.linkable import Linkable
from udata.core.metrics.models import WithMetrics
from udata.core.owned import Owned, OwnedQuerySet
from udata.core.storages import (
    default_image_basename,
    delete_image_files,
    images,
    stored_image_files,
)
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


@generate_fields()
class DataSeries(EmbeddedDocument):
    type = field(StringField(required=True, choices=["line", "histogram", "area", "pie", "donut"]))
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
    unit = field(StringField())
    unit_position = field(StringField(choices=UNIT_POSITIONS, default="suffix"))


@generate_fields()
class VisualizationContent(EmbeddedDocument):
    """Each subclass is a type of visualization; inheriting stores `_cls`, so it can be indexed."""

    meta = {"allow_inheritance": True}


CIRCULAR_SERIES_TYPES = ("pie", "donut")
# A share of a total only exists for values that add up.
CIRCULAR_AGGREGATES = ("sum", "count")
CIRCULAR_SINGLE_SERIES = "A pie or donut chart has exactly one series."
CIRCULAR_AGGREGATE = (
    "A pie or donut chart shows shares of a total: its values are raw"
    f" or aggregated by {' or '.join(CIRCULAR_AGGREGATES)}."
)
CIRCULAR_DISCRETE_X = "A pie or donut chart needs a discrete X axis."


def circular_chart_error(
    chart_type: str | None,
    series_count: int | None,
    x_axis_type: str | None,
    aggregate: str | None,
) -> str | None:
    """Refusal of a pie or donut that cannot be drawn; a None count or axis type is not refused."""
    if chart_type not in CIRCULAR_SERIES_TYPES:
        return None
    if series_count is not None and series_count > 1:
        return CIRCULAR_SINGLE_SERIES
    if aggregate is not None and aggregate not in CIRCULAR_AGGREGATES:
        return CIRCULAR_AGGREGATE
    if x_axis_type == "continuous":
        return CIRCULAR_DISCRETE_X
    return None


@generate_fields()
class Chart(VisualizationContent):
    x_axis = field(EmbeddedDocumentField(XAxis, required=True))
    y_axis = field(EmbeddedDocumentField(YAxis))
    series = field(
        EmbeddedDocumentListField(DataSeries, required=True, max_length=MAX_CHART_SERIES)
    )

    def clean(self):
        super().clean()
        if not isinstance(self.series, list):
            return  # reported by the field validation
        circular = next((s for s in self.series if s.type in CIRCULAR_SERIES_TYPES), None)
        # mongoengine runs clean() before the field validation, which reports a missing x_axis.
        x_axis_type = getattr(self.x_axis, "type", None)
        if circular and (
            error := circular_chart_error(
                circular.type, len(self.series), x_axis_type, circular.aggregate_y
            )
        ):
            raise ValidationError(error)


INDICATOR_COLUMN_REQUIRED = f"The {', '.join(COLUMN_AGGREGATES)} aggregates need a column."


def indicator_column(aggregate: str | None, column: str | None) -> str | None:
    """The column an indicator reads: none for count, which counts the rows like a chart count."""
    return column if aggregate in COLUMN_AGGREGATES else None


def indicator_column_error(aggregate: str | None, column: str | None) -> str | None:
    if aggregate in COLUMN_AGGREGATES and not column:
        return INDICATOR_COLUMN_REQUIRED
    return None


@generate_fields()
class Indicator(VisualizationContent):
    """One aggregated value over a whole resource, after filters."""

    resource_id = field(UUIDField(required=True, binary=False))
    # Ignored by `count`, which counts the rows.
    column = field(StringField())
    aggregate = field(StringField(choices=AGGREGATES, required=True))
    filters = filters_field()
    unit = field(StringField())
    unit_position = field(StringField(choices=UNIT_POSITIONS, default="suffix"))

    def clean(self):
        super().clean()
        if isinstance(self.column, str) and not self.column.strip():
            self.column = None
        self.column = indicator_column(self.aggregate, self.column)
        if error := indicator_column_error(self.aggregate, self.column):
            raise ValidationError(error)


VISUALIZATION_TYPES = {cls.__name__: cls for cls in (Chart, Indicator)}

CONTENT_DESCRIPTION = "What the visualization shows, given by its `class`: " + ", ".join(
    f"`{cls.__read_fields__.name}` / `{cls.__write_fields__.name}` for `{name}`"
    for name, cls in VISUALIZATION_TYPES.items()
)


def filter_by_type(base_query: VisualizationQuerySet, name: str) -> VisualizationQuerySet:
    return base_query(__raw__={"content._cls": name})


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
class Visualization(Datetimed, WithMetrics, Linkable, Owned, UDataDocument[VisualizationQuerySet]):
    title = field(
        StringField(required=True),
        sortable=True,
        show_as_ref=True,
    )
    slug = field(
        SlugField(max_length=255, required=True, populate_from="title", update=True, follow=True),
        readonly=True,
    )
    description = field(
        StringField(required=True),
        markdown=True,
    )

    private = field(BooleanField(default=False), filterable={})

    extras = field(ExtrasField())

    deleted_at = field(
        DateTimeField(),
        readonly=True,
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

    verbose_name = _("visualization")

    @classmethod
    def clean_image_on_delete(cls, sender, document, **kwargs):
        """Clean up image files when a visualization is deleted"""
        delete_image_files(stored_image_files(document.image))


post_delete.connect(Visualization.clean_image_on_delete, sender=Visualization)
