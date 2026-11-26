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
from udata.api_fields import field, generate_fields, polymorphic_subclasses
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


def visualization_types() -> dict[str, type]:
    """`?type=` value of the API -> decorated Visualization subclass (`chart` -> Chart)."""
    return {cls.__name__.lower(): cls for cls in polymorphic_subclasses(Visualization)}


# The `?type=` choices: filled at the end of this module, once the subclasses are decorated.
VISUALIZATION_TYPES: list[str] = []


def filter_by_type(base_query: VisualizationQuerySet, value: str) -> VisualizationQuerySet:
    return base_query.filter(_cls__in=visualization_types()[value]._subclasses)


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


@generate_fields()
class DataSeries(EmbeddedDocument):
    type = field(StringField(choices=["line", "histogram"]))
    # if not column y, we count the number of x. Could it be non int/float values?
    column_y = field(StringField(required=False))
    aggregate_y = field(StringField(choices=["avg", "sum", "count", "min", "max"], required=False))
    resource_id = field(UUIDField(required=True, binary=False))
    # if the column x name in this resource does not match the one from XAxis
    column_x_name_override = field(StringField())

    filters = field(
        GenericEmbeddedDocumentField(choices=[AndFilters, OrFilters, Filter], allow_null=True),
        generic=True,
        generic_key="_cls",
    )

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
    unit_position = field(StringField(choices=["prefix", "suffix"], default="suffix"))


# Out of the class body: MongoEngine removes `meta` from the class, and the subclasses need these.
VISUALIZATION_INDEXES = [
    "$title",
    "created_at",
    "last_modified",
] + Owned.meta["indexes"]


@generate_fields(
    polymorphic=True,
    standalone_filters=[
        {
            "key": "type",
            "type": str,
            "choices": VISUALIZATION_TYPES,
            "query": filter_by_type,
            "help": "Filter visualizations by type",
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
        "collection": "visualization",
        "allow_inheritance": True,
        "indexes": VISUALIZATION_INDEXES,
        "ordering": ["-created_at"],
        "queryset_class": VisualizationQuerySet,
        "auto_create_index_on_save": True,
    }

    after_save = Signal()
    on_create = Signal()
    on_update = Signal()
    on_delete = Signal()

    verbose_name = _("visualization")

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        # One connection per class, for the reason given in `SlugField.connect_document_signals`.
        post_delete.connect(Visualization.clean_image_on_delete, sender=cls)
        # `cls.post_save` so that the auditable fields are the subclass's, `series` included.
        post_save.connect(cls.post_save, sender=cls)

    @classmethod
    def clean_image_on_delete(cls, sender, document, **kwargs):
        """Clean up image files when a visualization is deleted"""
        from udata.core.storages import images

        if document.image.filename is not None:
            storage = images
            storage.delete(document.image.filename)
            storage.delete(document.image.original)
            for value in document.image.thumbnails.values():
                storage.delete(value)


# A subclass merges each base's `meta` (`Owned.meta` for the root, through the MRO), adding up their
# indexes: give it the root's resolved meta with only the indexes the root declares itself.
Visualization.meta = {**Visualization._meta, "indexes": VISUALIZATION_INDEXES}


@generate_fields()
class Chart(Visualization):
    x_axis = field(EmbeddedDocumentField(XAxis, required=True))
    y_axis = field(EmbeddedDocumentField(YAxis))
    series = field(
        EmbeddedDocumentListField(DataSeries, required=True, max_length=MAX_CHART_SERIES)
    )

    verbose_name = _("chart")


COLUMN_AGGREGATES = ("sum", "avg", "min", "max")
INDICATOR_COLUMN_REQUIRED = "The sum, avg, min and max aggregates need a column."


@generate_fields()
class Indicator(Visualization):
    resource_id = field(UUIDField(required=True, binary=False))
    # `count` needs no column: the viewer counts the rows.
    column = field(StringField())
    aggregate = field(StringField(choices=["count", *COLUMN_AGGREGATES], required=True))
    filters = field(
        GenericEmbeddedDocumentField(choices=[AndFilters, OrFilters, Filter], allow_null=True),
        generic=True,
        generic_key="_cls",
    )
    unit = field(StringField())
    unit_position = field(StringField(choices=["prefix", "suffix"], default="suffix"))

    verbose_name = _("key figure")

    meta = {"indexes": ["resource_id"]}

    def clean(self):
        super().clean()
        if isinstance(self.column, str) and not self.column.strip():
            self.column = None
        if self.aggregate in COLUMN_AGGREGATES and not self.column:
            raise ValidationError(INDICATOR_COLUMN_REQUIRED)


# The subclasses connect themselves in `__init_subclass__`.
post_delete.connect(Visualization.clean_image_on_delete, sender=Visualization)
post_save.connect(Visualization.post_save, sender=Visualization)

VISUALIZATION_TYPES.extend(visualization_types())
