import logging

import slugify
from mongoengine.fields import StringField
from mongoengine.signals import post_delete, pre_save

from udata.mongo.document import UDataDocument
from udata.mongo.errors import FieldValidationError
from udata.utils import is_uuid

from .queryset import UDataQuerySet

log = logging.getLogger(__name__)


class SlugField(StringField):
    """
    A field that that produces a slug from the inputs and auto-
    increments the slug if the value already exists.
    """

    # Do not remove, this is required to trigger field population
    _auto_gen = True

    def __init__(
        self,
        populate_from=None,
        update=False,
        lower_case=True,
        separator="-",
        follow=False,
        **kwargs,
    ):
        kwargs.setdefault("unique", True)
        self.populate_from = populate_from
        self.update = update
        self.lower_case = lower_case
        self.separator = separator
        self.follow = follow
        self.instance = None
        self.pre_save_connected = False
        super().__init__(**kwargs)

    def register_signals(self):
        # On first use of the field, start filling the slug of the documents that hold it.
        if not self.pre_save_connected:
            self.pre_save_connected = True
            pre_save.connect(self.populate_on_pre_save)

    def connect_document_signals(self, document_class):
        """Connect the deletion handler for one class holding this field.

        A handler connected for a class does not run for its subclasses, so each class
        connects its own. Connecting it once for all classes is not an option: MongoEngine
        would then delete documents one by one in every bulk delete, whatever the model.
        """
        if self.follow:
            post_delete.connect(self.cleanup_on_delete, sender=document_class)

    def __get__(self, instance, owner):
        # mongoengine calls this after document initialization
        self.register_signals()
        return super().__get__(instance, owner)

    def __set__(self, instance, value):
        # mongoengine calls this on document update
        self.register_signals()
        return super().__set__(instance, value)

    def __deepcopy__(self, memo):
        # Fixes no_dereference by avoiding deep copying instance attribute
        copied = self.__class__()
        copied.__dict__.update(self.__dict__)
        return copied

    # Do not remove, this is required when field population is triggered
    def generate(self):
        pass

    def slugify(self, value):
        """
        Apply slugification according to specified field rules
        """
        if value is None:
            return

        return slugify.slugify(
            value, max_length=self.max_length, separator=self.separator, to_lower=self.lower_case
        )

    def from_input(self, value):
        """
        Normalize a slug written through the API, before `patch()` compares it with the
        stored one and runs the field checks on it.
        """
        if value is not None and not isinstance(value, str):
            raise FieldValidationError("Expected a string", field=self.name)
        return self.slugify(value)

    def latest(self, value):
        """
        Get the latest object for a given old slug
        """
        namespace = self.owner_document.__name__
        follow = SlugFollow.objects(namespace=namespace, old_slug=value).first()
        if follow:
            return self.owner_document.objects(slug=follow.new_slug).first()
        return None

    def cleanup_on_delete(self, sender, document, **kwargs):
        """
        Clean up slug redirections on object deletion
        """
        slug = getattr(document, self.db_field)
        namespace = self.owner_document.__name__
        SlugFollow.objects(namespace=namespace, new_slug=slug).delete()

    def populate_on_pre_save(self, sender, document, **kwargs):
        # Every saved document reaches this handler: only act on the documents of this field.
        # They hold it, or a copy of it when loaded with `no_dereference()`.
        if isinstance(document, self.owner_document):
            populate_slug(document, document._fields[self.name])


class SlugFollow(UDataDocument):
    """
    Keeps track of slug changes for a given namespace/class.
    Fields are:
        * namespace - A namespace under which this slug falls
            (e.g. match, team, user etc)
        * old_slug - Before change slug.
        * new_slug - After change slug
    """

    namespace = StringField(required=True)
    old_slug = StringField(required=True)
    new_slug = StringField(required=True)

    meta = {
        "indexes": [
            ("namespace", "old_slug"),
        ],
        "queryset_class": UDataQuerySet,
    }


def conflicting_slug_fields(instance, error):
    """
    The slug fields whose unique index rejected a save with the given NotUniqueError.

    MongoEngine replaces pymongo's DuplicateKeyError by its own exception, but Python
    keeps the original as the exception context, and it names the offending index keys.
    """
    duplicate_key_error = error.__cause__ or error.__context__
    key_pattern = (getattr(duplicate_key_error, "details", None) or {}).get("keyPattern") or {}
    return [
        field
        for field in instance._fields.values()
        if isinstance(field, SlugField) and field.populate_from and field.db_field in key_pattern
    ]


def reset_slug(instance, field):
    """
    Reset a slug to the plain slugified source value, dropping any uniqueness suffix,
    so that the next `populate_slug` looks for a free suffix again.
    """
    setattr(instance, field.db_field, field.slugify(getattr(instance, field.populate_from)))


def populate_slug(instance, field):
    """
    Populate a slug field if needed.
    """
    value = getattr(instance, field.db_field)

    try:
        previous = instance.__class__.objects.get(id=instance.id)
    except Exception:  # noqa: BLE001 (no stored version to compare the slug with)
        previous = None

    # Field value has changed
    changed = field.db_field in instance._get_changed_fields()
    # Field initial value has been manually set
    manual = not previous and value or changed

    if not manual and field.populate_from:
        # value to slugify is extracted from populate_from parameter
        value = getattr(instance, field.populate_from)
        if previous and value == getattr(previous, field.populate_from):
            return value

    if previous and getattr(previous, field.db_field) == value:
        # value is unchanged from DB
        return value

    if previous and not changed and not field.update:
        # Field is not manually set and slug should not update on change
        return value

    slug = field.slugify(value)

    # This can happen when serializing an object which does not contain
    # the properties used to generate the slug. Typically, when such
    # an object is passed to one of the Celery workers (see issue #20).
    if slug is None:
        return

    old_slug = getattr(previous, field.db_field, None)

    if slug == old_slug:
        return slug

    # Ensure uniqueness
    if field.unique:
        base_slug = slug
        qs = instance.__class__.objects.no_cache()
        if previous:
            qs = qs(id__ne=previous.id)

        def exists(slug):
            return qs(**{field.db_field: slug}).clear_cls_query().limit(1).count(True) > 0

        def get_existing_slug_suffixes(slug):
            qs_suffix = qs(slug__regex=rf"^{slug}-\d*$").clear_cls_query().only(field.db_field)
            return [getattr(obj, field.db_field) for obj in qs_suffix]

        def trim_base_slug(base_slug, index):
            slug_overflow = len(f"{base_slug}-{index}") - field.max_length
            if slug_overflow >= 1:
                base_slug = base_slug[:-slug_overflow]
            return base_slug

        if exists(base_slug):
            # We'll iterate to get the first free slug suffix
            index = 1
            existing_slugs = None
            while True:
                # Keep space for index suffix, trim slug if needed
                trimmed_slug = trim_base_slug(base_slug, index)
                # Find all existing slugs with suffixes
                if existing_slugs is None or trimmed_slug != base_slug:
                    base_slug = trimmed_slug
                    existing_slugs = set(get_existing_slug_suffixes(base_slug))
                slug = f"{base_slug}-{index}"
                if slug not in existing_slugs:
                    break
                index += 1

        if is_uuid(slug):
            slug = f"{slug}-uuid"

    # Track old slugs under the class declaring the field, the namespace `latest()` reads
    if field.follow and old_slug != slug:
        ns = field.owner_document.__name__
        # Destroy redirections from this new slug
        SlugFollow.objects(namespace=ns, old_slug=slug).delete()

        if old_slug:
            # Create a redirect for previous slug
            SlugFollow.objects.get_or_create(
                namespace=ns,
                old_slug=old_slug,
                updates={
                    "new_slug": slug,
                },
            )

            # Maintain previous redirects
            SlugFollow.objects(namespace=ns, new_slug=old_slug).update(new_slug=slug)

    setattr(instance, field.db_field, slug)
    return slug
