from typing import Self

from blinker import Signal
from flask import url_for
from mongoengine.errors import DoesNotExist
from mongoengine.fields import (
    BooleanField,
    EmbeddedDocumentField,
    GenericReferenceField,
    IntField,
    ListField,
    ReferenceField,
    StringField,
)
from mongoengine.signals import post_delete, post_save

from udata.api import api
from udata.api_fields import field, generate_fields
from udata.auth.access import Access
from udata.auth.grants import Action
from udata.core.auditable import Auditable
from udata.core.linkable import Linkable
from udata.core.owned import Owned, OwnedQuerySet
from udata.core.spatial.models import SpatialCoverage
from udata.i18n import lazy_gettext as _
from udata.mongo.datetime_fields import Datetimed
from udata.mongo.document import UDataDocument as Document
from udata.mongo.errors import FieldValidationError
from udata.mongo.extras_fields import ExtrasField
from udata.mongo.slug_fields import SlugField
from udata.search import reindex
from udata.tasks import as_task_param
from udata.uris import cdata_url

__all__ = ("Topic", "TopicElement")


def check_title_or_element_required(value, obj, data, **_kwargs):
    title = data.get("title", getattr(obj, "title", None))
    element = data.get("element", getattr(obj, "element", None))
    if not title and not element:
        raise FieldValidationError(
            _("A topic element must have a title or an element."),
            field="element",
        )


check_title_or_element_required.always_run = True


class TopicQuerySet(OwnedQuerySet):
    def visible(self):
        return self(private__ne=True)

    def hidden(self):
        return self(private=True)

    def for_element(self, element):
        """Filter topics containing the given element (Dataset, Dataservice...)."""
        topic_ids = TopicElement.objects(element=element).no_dereference().distinct("topic")
        return self(id__in=topic_ids)


@generate_fields()
class TopicElement(Auditable, Document):
    title = field(StringField(required=False))
    description = field(
        StringField(required=False),
        markdown=True,
    )
    tags = field(ListField(StringField()))
    extras = field(ExtrasField())
    element = field(
        # If modifying choices list below , also look at core/topic/parsers.py's
        # parse_filters for filtering support
        GenericReferenceField(choices=["Dataset", "Reuse", "Dataservice"]),
        nested_fields=api.model_reference,
        allow_null=True,
        checks=[check_title_or_element_required],
    )
    # Not exposed in the API (not wrapped with field()), only used internally.
    topic = ReferenceField("Topic", required=True)

    meta = {
        "indexes": [
            {
                "fields": ["$title", "$description"],
            },
            # Used to reverse-lookup the topics an element belongs to.
            "element",
            # Used by Topic.elements and the per-topic element count (incl. the
            # API's HATEOAS "elements" link), so it stays indexed even on huge topics.
            "topic",
        ],
        "auto_create_index_on_save": True,
    }

    after_save = Signal()
    on_create = Signal()
    on_update = Signal()
    on_delete = Signal()

    @classmethod
    def post_save(cls, sender, document, **kwargs):
        """Trigger reindex when element is saved"""
        # Call parent post_save for Auditable functionality
        super().post_save(sender, document, **kwargs)
        if document.topic and document.element and hasattr(document.element, "id"):
            reindex.delay(*as_task_param(document.element))
        if document.topic and "topic_save" not in kwargs.get("ignores", []):
            document.topic.save()

    @classmethod
    def post_delete(cls, sender, document, **kwargs):
        """Trigger reindex when element is deleted"""
        try:
            if document.topic and document.element and hasattr(document.element, "id"):
                reindex.delay(*as_task_param(document.element))
            if document.topic and "topic_save" not in kwargs.get("ignores", []):
                document.topic.save()
        except DoesNotExist:
            # Topic might have been deleted, causing dereferencing to fail
            pass
        cls.on_delete.send(document)


class TopicElementsWriter:
    """Write elements of a topic, then save the topic once if anything was written.

    Saving a topic reindexes it, which reads all its elements: saving it for each element
    written made bulk writes quadratic. Elements are written with `"topic_save"` in their
    signal `ignores`, and the topic is saved on exit, even if the block fails midway, so
    that its index reflects the elements already written or deleted.

        with TopicElementsWriter(topic) as writer:
            writer.save(element)
    """

    def __init__(self, topic: "Topic"):
        # Set on each element: an element loaded from the database would otherwise reload
        # its own copy of the topic (and of its organization, for the activity) on delete.
        self.topic = topic
        self.written = False

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info) -> None:
        if self.written:
            self.topic.save()

    def save(self, element: TopicElement) -> None:
        element.topic = self.topic
        element.save(signal_kwargs={"ignores": ["topic_save"]})
        self.written = True

    def delete(self, element: TopicElement) -> None:
        element.topic = self.topic
        element.delete(signal_kwargs={"ignores": ["topic_save"]})
        self.written = True


@generate_fields()
class Topic(Datetimed, Auditable, Linkable, Owned, Document[TopicQuerySet]):
    verbose_name = _("collection")

    name = field(StringField(required=True), show_as_ref=True)
    slug = field(
        SlugField(max_length=255, required=True, populate_from="name", update=True, follow=True),
        auditable=False,
        readonly=True,
    )
    description = field(
        StringField(),
        markdown=True,
    )
    tags = field(ListField(StringField()))
    color = field(IntField())

    featured = field(BooleanField(default=False), readonly=True, auditable=False)
    private = field(BooleanField())
    extras = field(ExtrasField(), auditable=False)

    spatial = field(
        EmbeddedDocumentField(SpatialCoverage),
        allow_null=True,
        # A client that sends only the zones or the granularity keeps the rest.
        partial=True,
    )

    meta = {
        "indexes": [
            {
                "fields": ["$name", "$description"],
            },
            "created_at",
            "slug",
        ]
        + Owned.meta["indexes"],
        "ordering": ["-created_at"],
        "auto_create_index_on_save": True,
        "queryset_class": TopicQuerySet,
    }

    after_save = Signal()
    on_create = Signal()
    on_update = Signal()

    @classmethod
    def post_delete(cls, sender, document, **kwargs):
        """Delete associated TopicElements when a Topic is deleted"""
        TopicElement.objects(topic=document).delete()

    def __str__(self):
        return self.name

    def count_discussions(self):
        # There are no metrics on Topic to store discussions count
        pass

    @property
    def permissions(self):
        # Draft topics can be shared by link, including for discussion.
        return {
            "edit": Access(self, Action.UPDATE_TOPIC),
            "delete": Access(self, Action.DELETE_TOPIC),
        }

    @property
    def elements(self):
        """Get elements associated with this topic"""
        return TopicElement.objects(topic=self)

    def get_nested_elements_ids(self, cls: str) -> set[str]:
        """Optimized query to get objects ids from related elements, filtered by class."""
        # Return empty set if topic doesn't have an ID yet
        if not self.id:
            return set()

        return {
            str(elem["element"]["_ref"].id)
            for elem in TopicElement.objects.filter(topic=self, __raw__={"element._cls": cls})
            .fields(element=1)
            .no_dereference()
            .as_pymongo()
        }

    def self_web_url(self, **kwargs):
        return cdata_url(f"/topics/{self._link_id(**kwargs)}", **kwargs)

    def self_api_url(self, **kwargs):
        return url_for(
            "apiv2.topic",
            topic=self._link_id(**kwargs),
            **self._self_api_url_kwargs(**kwargs),
        )

    @field(description="Link to the API endpoint for this topic", show_as_ref=True)
    def uri(self):
        return self.self_api_url()

    @field(description="Link to the udata web page for this topic", show_as_ref=True)
    def page(self):
        return self.self_web_url()


post_save.connect(Topic.post_save, sender=Topic)
post_save.connect(TopicElement.post_save, sender=TopicElement)
post_delete.connect(Topic.post_delete, sender=Topic)
post_delete.connect(TopicElement.post_delete, sender=TopicElement)
