"""API field generation and metadata management for MongoEngine documents.

This module provides tools to automatically generate Flask-RESTX fields from MongoEngine
documents, reducing duplication between model definitions and API serialization.

Main components:
- `@generate_fields`: Decorator that adds API field generation to document classes
- `field()`: Universal function to add metadata to fields and methods

The `@generate_fields` decorator parameters:
- default_filterable_field: which field in this document should be the default filter, eg when filtering by Badge, you're actually filtering on `Badge.kind`
- searchable: boolean, if True, the document can be full-text searched using MongoEngine text search
- additional_sorts: add more sorts than the already available ones based on fields (see below). Eg, sort by metrics.
- nested_filters: filter on a field of a field (aka "join"), eg filter on `Reuse__organization__badge=PUBLIC_SERVICE`.
- standalone_filters: filter on something else than a field. Should be a list of dicts with filterable attributes, as returned by `compute_filter`.
- page_mask: explicit mask string applied to `__page_fields__` (e.g. "*,datasets{id,title}").
- read_mask_exclude: list of field names to exclude from `__read_fields__` default response.
- page_mask_exclude: list of field names to exclude from `__page_fields__` (paginated list) default response.
- polymorphic: boolean, if True, a Document with `allow_inheritance` is listed by the concrete class of each item, with a `class` key. Every concrete subclass must be decorated, stored in the root's collection, with no decorated class between it and the root, and without exposing a key of the root (see `check_polymorphic_subclass` and `check_polymorphic_keys`).

Generated attributes on decorated classes:
- ref_fields: Minimal fields for embedded/referenced documents
- read_fields: All fields returned when querying a document
- write_fields: Fields accepted when creating/updating a document

For field-specific metadata, see the `field()` function documentation.
"""

import functools
import typing
from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any, Literal, TypedDict, TypeVar, Unpack, overload

import flask_restx.fields as restx_fields
import mongoengine
import mongoengine.fields as mongo_fields
from bson import DBRef, ObjectId
from flask import Request, current_app, request
from flask_restx import marshal
from flask_restx.inputs import boolean
from flask_restx.reqparse import RequestParser
from flask_storage.mongo import ImageField as FlaskStorageImageField
from mongoengine.base import get_document

import udata.api.fields as custom_restx_fields
from udata.api import add_pagination_arguments, api, base_reference, geojson
from udata.core.dataset.constants import FULL_OBJECTS_HEADER
from udata.mongo.errors import FieldValidationError
from udata.mongo.queryset import DBPaginator, UDataQuerySet

PYTHON_TYPE_TO_RESTX_FIELD = {
    int: restx_fields.Integer,
    float: restx_fields.Float,
    bool: restx_fields.Boolean,
}


def required_if(**conditions):
    """Check helper that makes a field required when other fields have specific values.

    Usage:
        page_id = field(
            ReferenceField("Page"),
            checks=[required_if(body_type="blocs")],
        )
    """

    def check(value, data, field, obj, **_kwargs):
        if value is not None:
            return
        for condition_field, condition_value in conditions.items():
            actual_condition = data.get(condition_field, getattr(obj, condition_field, None))
            if actual_condition == condition_value:
                raise FieldValidationError(
                    f"'{field}' is required when '{condition_field}' is '{condition_value}'",
                    field=field,
                )

    check.always_run = True
    return check


def visible_only_if(attribute: str | Callable, visible_if: Callable[[Any], bool]) -> Callable:
    """Read `attribute` like flask-restx does, but only when `visible_if(obj)` holds:
    `None` otherwise, so the field stays in the schema whoever reads it."""
    return lambda obj: restx_fields.get_value(attribute, obj) if visible_if(obj) else None


lazy_reference = api.model(
    "LazyReference",
    {
        "class": restx_fields.Raw(attribute=lambda ref: ref.document_type.__name__),
        "id": restx_fields.Raw(attribute=lambda ref: ref.pk),
    },
)

DEFAULT_GENERIC_KEY = "class"

classes_by_parents = {}


class GenericField(restx_fields.Raw):
    def __init__(self, fields_by_type, generic_key=DEFAULT_GENERIC_KEY, **kwargs):
        super().__init__(**kwargs)
        self.default = None
        # Key under which the concrete class name is emitted on output. Comes from
        # the field's kwargs `generic_key`, so it matches whatever the model
        # declared — the write path reads the same key in `patch()`.
        self.generic_key = generic_key
        # `fields_by_type` may be a callable resolved lazily on first use (and then
        # memoized). This lets generic embedded lists discover their subclasses at
        # marshalling time rather than at class-decoration time, when the subclass
        # registry can still be incomplete because of import ordering / cycles
        # (e.g. `Organization.blocs`, decorated before the `Bloc` subclasses are loaded).
        self._fields_by_type = fields_by_type

    @property
    def fields_by_type(self):
        if callable(self._fields_by_type):
            self._fields_by_type = self._fields_by_type()
        return self._fields_by_type

    def format(self, value):
        # Value is one of the generic object
        data = marshal(value, self.fields_by_type[value.__class__.__name__])
        data[self.generic_key] = value.__class__.__name__
        return data


class PrefetchingList(restx_fields.List):
    """A list that batch-loads what its items reference before marshalling them.

    Without this, each item dereferences its own references (and theirs) one query at
    a time while being serialized. The whole list is available here, so a document
    class can resolve them all at once — see the `prefetch` option of `generate_fields`.
    """

    def __init__(self, cls_or_instance, prefetch=None, **kwargs):
        super().__init__(cls_or_instance, **kwargs)
        self.prefetch = prefetch

    def format(self, value):
        self.prefetch(value or [])
        return super().format(value)


class FullObject(restx_fields.List):
    """Render identifiers by default, and `full` when the client sets `FULL_OBJECTS_HEADER`.

    Identifiers keep API responses light for clients that only need to match values, while
    the header lets a client display them without one more request per value.

    It is a `List` holding `full` as its container, even for a single value, because that
    is what flask-restx walks: `Mask.apply` clones it with an `X-Fields` mask applied to the
    container (any other `Raw` subclass is rejected with a 400), and the Swagger generation
    registers the models the container nests.
    """

    def __init__(self, full, **kwargs):
        super().__init__(full, **kwargs)

    def output(self, key, obj, *args, **kwargs):
        if request.headers.get(FULL_OBJECTS_HEADER, False, bool):
            return self.container.output(key, obj, *args, **kwargs)
        return restx_fields.Raw.output(self, key, obj, *args, **kwargs)

    def format(self, value):
        if isinstance(value, list):
            return [self.format(item) for item in value]
        if isinstance(value, mongoengine.Document):
            return str(value.pk)
        return value

    def schema(self):
        return restx_fields.Raw.schema(self)


def convert_db_to_field(key, field, info) -> tuple[Callable | None, Callable | None]:
    """Map a Mongo field to a Flask RestX field.

    Most of the types are a simple 1-to-1 mapping except lists and references that requires
    more work.
    We currently only map the params that we use from Mongo to RestX (for example min_length / max_length…).

    In the first part of the function we save the RestX constructor as a lambda because we need to call it with the
    params. Since merging the params involve a litte bit of work (merging default params with read/write params and then with
    user-supplied overrides, setting the readonly flag…), it's easier to have to do this only once at the end of the function.

    """
    from udata.mongo.engine import db

    params: dict = {}
    params["required"] = field.required

    read_params: dict = {}
    write_params: dict = {}

    constructor: Callable | None = None
    constructor_read: Callable | None = None
    constructor_write: Callable | None = None

    def generic_choices_fields(wrapper) -> dict:
        # `choices` may name classes not registered yet at decoration time (a model
        # declared early, such as `Activity`, referencing one declared later, or mutually
        # recursive embedded documents like AndFilters/OrFilters), so they are resolved
        # lazily, on first marshalling. Each choice is converted as its own plain field,
        # e.g. `ReferenceField(Organization)` instead of the generic one.
        return {
            cls.__name__: convert_db_to_field(f"{key}.{cls.__name__}", wrapper(cls), info)
            for cls in (
                db.resolve_model(choice) if isinstance(choice, str) else choice
                for choice in field.choices
            )
        }

    if info.get("convert_to"):
        # TODO: this is currently never used. We may remove it if the auto-conversion
        # is always good enough.
        return info.get("convert_to"), info.get("convert_to")
    elif isinstance(field, (mongo_fields.StringField, mongo_fields.EnumField)):
        constructor = (
            custom_restx_fields.Markdown if info.get("markdown", False) else restx_fields.String
        )
        if isinstance(field, mongo_fields.StringField):
            params["min_length"] = field.min_length
            params["max_length"] = field.max_length
        # EnumField define choices too from the enum values.
        params["enum"] = field.choices
        if field.validation:
            params["validation"] = validation_to_type(field.validation)
    elif isinstance(field, mongo_fields.UUIDField):
        # TODO add validation?
        constructor = restx_fields.String
    elif isinstance(field, mongo_fields.ObjectIdField):
        constructor = restx_fields.String
    elif isinstance(field, mongo_fields.FloatField):
        constructor = restx_fields.Float
        params["min"] = field.min_value
        params["max"] = field.max_value
    elif isinstance(field, mongo_fields.IntField):
        constructor = restx_fields.Integer
        params["min"] = field.min_value
        params["max"] = field.max_value
    elif isinstance(field, mongo_fields.BooleanField):
        constructor = restx_fields.Boolean
    elif isinstance(field, mongo_fields.DateTimeField):
        constructor = custom_restx_fields.ISODateTime
    elif isinstance(field, mongo_fields.DictField):
        constructor = restx_fields.Raw
    elif isinstance(field, (mongo_fields.ImageField, FlaskStorageImageField)):
        size: int | None = info.get("size", None)
        if size:
            params["description"] = f"URL of the cropped and squared image ({size}x{size})"
        else:
            params["description"] = "URL of the image"

        if info.get("is_thumbnail", False):
            constructor_read = custom_restx_fields.ImageField
            write_params["read_only"] = True
        else:
            constructor = custom_restx_fields.ImageField

    elif isinstance(field, mongo_fields.ListField):
        params["max_items"] = field.max_length
        # For lists, we can expose them only by showing a link to the API
        # with the results of the list to avoid listing a lot of sub-ressources
        # (for example for a dataservices with thousands of datasets).

        href = info.get("href", None)
        if href:
            href_extra = info.get("href_extra", None)
            # `href_total` lets a field provide the total from a stored counter
            # instead of `len(o[key])`, which would load (and dereference) the
            # whole list just to count it.
            href_total = info.get("href_total", None)

            def constructor_read(**kwargs):
                return restx_fields.Raw(
                    attribute=lambda o: {
                        "rel": "subsection",
                        "href": href(o),
                        "type": "GET",
                        "total": href_total(o) if href_total else len(o[key]),
                        **(href_extra(o) if href_extra else {}),
                    },
                    description="Visit this API link to see the list.",
                    **kwargs,
                )

        # If it's a standard list, we convert the inner value from Mongo to RestX then we create
        # the `List` RestX type with this converted inner value.
        # There is three level of information, from most important to least
        #     1. `inner_field_info` inside `__additional_field_info__` on the parent
        #     2. `__additional_field_info__` of the inner field
        #     3. `__additional_field_info__` of the parent
        inner_info: dict = getattr(field.field, "__additional_field_info__", {})
        # `attribute` says where to read the list on the parent document. Propagating it
        # to the inner field would make every item look that same attribute up on itself
        # (and serialize as null), so it stays on the list. So does `full_object`, which
        # picks the representation of the whole list.
        nested_info = {
            **{k: v for k, v in info.items() if k not in ("attribute", "full_object")},
            **inner_info,
            **info.get("inner_field_info", {}),
        }

        generic = info.get("generic", False)
        prefetch = None

        if generic and isinstance(field.field, mongoengine.fields.EmbeddedDocumentField):
            # Resolve the allowed subclasses lazily (at marshalling time) rather than now.
            # `classes_by_parents` is populated as each subclass module is imported, and an
            # import cycle can decorate the parent before its subclasses are registered
            # (e.g. `Organization.blocs`). Deferring the lookup to the first marshalling —
            # which happens from the API layer, after every model is loaded — guarantees the
            # registry is complete, instead of falling back to the bare `{id}` parent model.
            parent = field.field.document_type_obj

            def generic_fields():
                return {
                    cls.__name__: convert_db_to_field(
                        f"{key}.{cls.__name__}",
                        # Instead of having EmbeddedDocumentField(Bloc) we'll create fields for each
                        # of the subclasses with EmbeddedDocumentField(DatasetBloc), EmbeddedDocumentField(DataserviceBloc)…
                        mongoengine.fields.EmbeddedDocumentField(cls),
                        nested_info,
                    )
                    for cls in classes_by_parents.get(parent, set())
                }

            field_read = GenericField(lambda: {k: v[0].model for k, v in generic_fields().items()})
            field_write = GenericField(lambda: {k: v[1].model for k, v in generic_fields().items()})

            # The base class may declare a `prefetch` (see `generate_fields`) to batch-load
            # what its instances reference — e.g. `Bloc` and the datasets/reuses shown by
            # its cards. Reading it here rather than calling it from each endpoint means it
            # runs exactly when the list is serialized: a masked-out field is dropped from
            # the model before `output()` (see `flask_restx.marshalling.marshal`), so it
            # costs nothing on responses that don't include the list.
            prefetch = getattr(parent, "__prefetch__", None)
        elif field.field is None:
            # An untyped `ListField()` holds arbitrary values, so there is no inner
            # field to convert — expose them as-is, like `DictField` does.
            field_read = field_write = restx_fields.Raw()
        else:
            field_read, field_write = convert_db_to_field(
                f"{key}.inner",
                field.field,
                nested_info,
            )

        # A `ListField(ReferenceField)` may hold dangling `DBRef`s pointing to
        # deleted documents (e.g. a hard delete that bypassed `reverse_delete_rule`).
        # MongoEngine leaves them as raw `DBRef`s on access, which crashes nested
        # marshalling, so we filter them out at read time.
        inner_is_reference = isinstance(
            field.field,
            mongo_fields.ReferenceField | mongo_fields.LazyReferenceField,
        )

        if constructor_read is None:
            # We don't want to set the `constructor_read` if it's already set
            # by the `href` code above.
            def constructor_read(**kwargs):
                if inner_is_reference and "attribute" not in kwargs:
                    kwargs["attribute"] = lambda obj, _key=key: [
                        ref
                        for ref in (getattr(obj, _key, None) or [])
                        if not isinstance(ref, DBRef)
                    ]
                if prefetch is not None:
                    return PrefetchingList(field_read, prefetch=prefetch, **kwargs)
                return restx_fields.List(field_read, **kwargs)

        # But we want to keep the `constructor_write` to allow changing the list.
        def constructor_write(**kwargs):
            return restx_fields.List(field_write, **kwargs)

    elif isinstance(field, mongoengine.fields.GenericLazyReferenceField):

        def constructor(**kwargs):
            return restx_fields.Nested(lazy_reference, **kwargs)

    elif isinstance(field, mongo_fields.GenericReferenceField):
        # Write always takes a reference; so does read unless a branch below overrides it.
        def constructor(**kwargs):
            return restx_fields.Nested(lazy_reference, **kwargs)

        # When the user supplies a shared `nested_fields` model (e.g. `api.model_reference`),
        # expose read as a `Nested` so X-Fields masks can traverse the reference (e.g.
        # `element{id}`), which a `Raw`-based GenericField does not allow. It also opts out
        # of the `constructor` above, which reads `document_type` — an attribute the
        # resolved document stored here does not have, unlike a `LazyReference`.
        # `choices` restricts the referenced classes and has no say in either.
        shared_nested_fields = info.get("nested_fields")
        if shared_nested_fields is not None:

            def constructor_read(**kwargs):
                return restx_fields.Nested(shared_nested_fields, **kwargs)
        elif field.choices:

            def constructor_read(**kwargs):
                return GenericField(
                    lambda: {
                        k: v[0].model
                        for k, v in generic_choices_fields(
                            mongoengine.fields.ReferenceField
                        ).items()
                    },
                    **kwargs,
                )

    elif isinstance(field, mongo_fields.ReferenceField | mongo_fields.LazyReferenceField):
        # For reference we accept while writing a String representing the ID of the referenced model.
        # For reading, if the user supplied a `nested_fields` (RestX model), we use it to convert
        # the referenced model, if not we return a String (and RestX will call the `str()` of the model
        # when returning from an endpoint)
        nested_fields: dict | None = info.get("nested_fields")
        document_type = field.document_type_obj
        if isinstance(document_type, str):
            document_type = db.resolve_model(document_type)
        if nested_fields is None and hasattr(document_type, "__ref_fields__"):
            nested_fields = document_type.__ref_fields__

        if nested_fields is None:
            # If there is no `nested_fields` convert the object to the string representation.
            constructor_read = restx_fields.String
        else:

            def constructor_read(**kwargs):
                return restx_fields.Nested(nested_fields, **kwargs)

        write_params["description"] = "ID of the reference"
        constructor_write = restx_fields.String
    elif isinstance(field, mongo_fields.GenericEmbeddedDocumentField):

        def constructor_read(**kwargs):
            return GenericField(
                lambda: {
                    k: v[0].model
                    for k, v in generic_choices_fields(
                        mongoengine.fields.EmbeddedDocumentField
                    ).items()
                },
                **kwargs,
            )

        def constructor_write(**kwargs):
            return GenericField(
                lambda: {
                    k: v[1].model
                    for k, v in generic_choices_fields(
                        mongoengine.fields.EmbeddedDocumentField
                    ).items()
                },
                **kwargs,
            )
    elif isinstance(field, mongo_fields.EmbeddedDocumentField):
        nested_fields = info.get("nested_fields")
        if nested_fields is not None:

            def constructor(**kwargs):
                return restx_fields.Nested(nested_fields, **kwargs)

        elif hasattr(field.document_type_obj, "__read_fields__"):

            def constructor_read(**kwargs):
                return restx_fields.Nested(field.document_type_obj.__read_fields__, **kwargs)

            def constructor_write(**kwargs):
                return restx_fields.Nested(field.document_type_obj.__write_fields__, **kwargs)

        else:
            raise ValueError(
                f"EmbeddedDocumentField `{key}` requires a `nested_fields` param to serialize/deserialize or a `@generate_fields()` definition."
            )

    elif isinstance(field, mongo_fields.MultiPolygonField):

        def constructor(**kwargs):
            return restx_fields.Nested(geojson, **kwargs)
    else:
        raise ValueError(f"Unsupported MongoEngine field type {field.__class__}")

    read_params = {**params, **read_params, **info}
    write_params = {**params, **write_params, **info}

    read: Callable = (
        constructor_read(**read_params) if constructor_read else constructor(**read_params)
    )
    full_object = info.get("full_object")
    if full_object is not None:
        # References already render as nested objects, which is their full form. The
        # identifiers are read like the generated field reads them, e.g. without the
        # dangling references a list of references leaves out.
        read = FullObject(
            read if full_object is True else full_object,
            **{**read_params, "attribute": read.attribute},
        )
    if write_params.get("readonly", False) or (constructor_write is None and constructor is None):
        write: Callable | None = None
    else:
        write = (
            constructor_write(**write_params) if constructor_write else constructor(**write_params)
        )
    return read, write


def get_fields(cls) -> Iterable[tuple[str, Callable, dict]]:
    """Return all the document fields that are wrapped with the `field()` helper.

    Also expand image fields to add thumbnail fields.

    """
    for key, field in cls._fields.items():
        info: dict | None = getattr(field, "__additional_field_info__", None)
        if info is None:
            continue

        yield key, field, info

        if isinstance(field, (mongo_fields.ImageField, FlaskStorageImageField)):
            if not getattr(field, "thumbnail_sizes", None) and not info.get("thumbnail_info"):
                # The model generates no thumbnail files and no thumbnail is
                # configured for the API: don't expose a `<key>_thumbnail` key
                # that would only duplicate the main image URL.
                continue
            thumbnail_info = {
                **info,
                **(info.get("thumbnail_info") or {}),
                "is_thumbnail": True,
                "attribute": key,
            }
            # `rename` names the image field itself. The thumbnail derives its own API
            # name from it: inheriting it as-is would give both the same key, and the
            # thumbnail (yielded last) would silently overwrite the image field.
            if info.get("rename"):
                thumbnail_info["rename"] = f"{info['rename']}_thumbnail"
            yield f"{key}_thumbnail", field, thumbnail_info


def save_class_by_parents(cls):
    from udata.mongo.document import UDataDocument

    for parent in cls.__bases__:
        if parent == UDataDocument:
            return

        classes_by_parents.setdefault(parent, set()).add(cls)


def polymorphic_subclasses(root: type) -> list[type]:
    """The decorated subclasses of the polymorphic `root`, in decoration order, root excluded."""
    return [cls for cls in root.__polymorphic_mapping__ if cls is not root]


def rebuild_polymorphic_page(root: type) -> None:
    """Point the root's page at every class decorated so far, and list them in the `class` enum.

    The root stays in the mapping (`Polymorph` needs their common ancestor) but not in the
    enum: the API never creates it.
    """
    class_field = root.__read_fields__[DEFAULT_GENERIC_KEY]
    class_field.enum = sorted(cls.__name__ for cls in polymorphic_subclasses(root))
    # The field's `__schema__` is cached like the page's `resolved` below.
    class_field.__dict__.pop("__schema__", None)
    page_fields = root.__page_fields__
    page_fields["data"] = restx_fields.List(
        restx_fields.Polymorph(root.__polymorphic_mapping__),
        attribute="objects",
        description="The page data",
    )
    # `resolved` is cached on first marshalling: drop a copy made before this subclass.
    page_fields.__dict__.pop("resolved", None)


def check_polymorphic_subclass(cls) -> None:
    """Refuse a subclass that cannot be served with its root.

    - Stored outside the root's collection (a mixin's `meta` can replace the root's): the
      root's queryset would never see it.
    - Below another decorated subclass: that class's own page could not be polymorphic
      (`Polymorph` needs a single common ancestor among the models it maps).
    """
    root = cls.__polymorphic_root__
    if cls._get_collection_name() != root._get_collection_name():
        raise ValueError(
            f"{cls.__name__} is stored in `{cls._get_collection_name()}`, not in "
            f"`{root._get_collection_name()}`, the collection of {root.__name__}"
        )
    for ancestor in below_polymorphic_root(cls)[1:]:
        if "__read_fields__" in ancestor.__dict__:
            raise ValueError(
                f"{cls.__name__}: only one level of decorated subclasses is supported below "
                f"the polymorphic class {root.__name__}, and {ancestor.__name__} is decorated"
            )


def below_polymorphic_root(cls) -> tuple[type, ...]:
    """`cls` and the classes between it and its polymorphic root (mixins included)."""
    return cls.__mro__[: cls.__mro__.index(cls.__polymorphic_root__)]


def defined_below_polymorphic_root(cls, name: str) -> bool:
    return any(name in ancestor.__dict__ for ancestor in below_polymorphic_root(cls))


def check_polymorphic_keys(cls, exposed: list[tuple[str, str]]) -> None:
    """Refuse a subclass attribute exposed under an API key of the root: the root's would win.

    `exposed` lists the (API key, attribute name) pairs the read fields were built from, so
    a redefined field, a renamed field or getter, a thumbnail and a mixin are all covered.
    """
    root = cls.__polymorphic_root__
    for api_key, name in exposed:
        if api_key in root.__read_fields__ and defined_below_polymorphic_root(cls, name):
            raise ValueError(
                f"{cls.__name__}: `{name}` is exposed as `{api_key}`, a key of "
                f"{root.__name__}, which a polymorphic subclass cannot do"
            )


def undecorated_subclasses(root: type) -> list[type]:
    """The concrete subclasses of the polymorphic `root` that cannot be served: not decorated."""
    subclasses = (get_document(name) for name in root._subclasses)
    return [
        cls
        for cls in subclasses
        if cls not in root.__polymorphic_mapping__ and not cls._meta.get("abstract")
    ]


def marshal_polymorphic(documented_fields, code: int = 200, description: str | None = None):
    """`api.marshal_with` for a polymorphic document: serialize the returned document with
    the fields of its own class, which a model fixed at declaration cannot do.

    `documented_fields` is the model the Swagger shows, `code` and `description` those of the
    documented response. The response may be a document or a `(document, code)` tuple.
    """

    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            result = func(*args, **kwargs)
            document, *rest = result if isinstance(result, tuple) else (result,)
            mask = request.headers.get(current_app.config.get("RESTX_MASK_HEADER", "X-Fields"))
            data = marshal(document, type(document).__read_fields__, mask=mask)
            return (data, *rest) if rest else data

        return api.doc(responses={str(code): (description, documented_fields)}, __mask__=True)(
            wrapper
        )

    return decorator


def generate_fields(**kwargs) -> Callable:
    """Mongoengine document decorator.

    This decorator will create two auto-generated attributes on the class `__read_fields__` and `__write_fields__`
    that can be used in API endpoint inside `expect()` and `marshall_with()`.

    It will also
    - generate an API parameter parser
    - sort and filter a list of documents with the provided params using the `apply_sort_filters` helper
    - apply a pagination with page and page size args with the `apply_pagination` helper

    """

    def wrapper(cls) -> Callable:
        # A polymorphic Document is serialized by the concrete class of each instance. Its
        # subclasses inherit the behavior without the flag, through `__polymorphic_root__`.
        polymorphic_flag: bool = kwargs.pop("polymorphic", False)
        polymorphic_root: type | None = (
            cls if polymorphic_flag else getattr(cls, "__polymorphic_root__", None)
        )
        # Masks are computed from this class's fields: they would drop the fields of its
        # subclasses from the response.
        mask_kwargs = ("read_mask_exclude", "page_mask_exclude", "page_mask")
        if polymorphic_root and any(kwargs.get(name) is not None for name in mask_kwargs):
            raise ValueError(
                f"{cls.__name__}: read_mask_exclude, page_mask_exclude and page_mask "
                "are not supported on polymorphic classes"
            )

        if polymorphic_root and not polymorphic_flag:
            check_polymorphic_subclass(cls)

        read_fields: dict = {}
        write_fields: dict = {}
        ref_fields: dict = {}
        api_key_to_attribute: dict[str, str] = {}
        sortables: list = kwargs.get("additional_sorts", [])
        default_sort: list = kwargs.get("default_sort", None)

        filterables: list[dict] = kwargs.get("standalone_filters", [])
        nested_filters: dict[str, dict] = get_fields_with_nested_filters(
            kwargs.get("nested_filters", {})
        )
        # (API key, attribute name) of each read field, for `check_polymorphic_keys`.
        exposed: list[tuple[str, str]] = []
        if issubclass(cls, mongoengine.Document) or issubclass(cls, mongoengine.DynamicDocument):
            read_fields["id"] = restx_fields.String(required=True, readonly=True)

        for key, field, info in get_fields(cls):
            sortable_key: bool = info.get("sortable", False)
            if sortable_key:
                sortables.append(
                    {
                        "key": sortable_key if isinstance(sortable_key, str) else key,
                        "value": key,
                    }
                )

            filterable: dict[str, Any] | None = info.get("filterable", None)
            if filterable is not None:
                filterables.append(compute_filter(key, field, info, filterable))

            nested_filter: dict | None = nested_filters.get(key, None)
            if nested_filter:
                if not isinstance(
                    field, mongo_fields.ReferenceField | mongo_fields.LazyReferenceField
                ):
                    raise TypeError("Cannot use nested_filters on a field that is not a ref.")

                ref_model: mongoengine.Document = field.document_type

                for child in nested_filter.get("children", []):
                    inner_field: str = getattr(ref_model, child["key"])

                    column: str = f"{key}__{child['key']}"
                    child["key"] = f"{key}_{child['key']}"
                    filterable = compute_filter(column, inner_field, info, child)

                    # Since MongoDB is not capable of doing joins with a column like `organization__slug` we need to
                    # do a custom filter by splitting the query in two.

                    def query(filterable, ref_model, query, value) -> UDataQuerySet:
                        # We use the computed `filterable["column"]` here because the `compute_filter` function
                        # could have added a default filter at the end (for example `organization__badges` converted
                        # in `organization__badges__kind`)
                        parts = filterable["column"].split("__", 1)
                        models: UDataQuerySet = ref_model.objects.filter(**{parts[1]: value}).only(
                            "id"
                        )
                        return query.filter(**{f"{parts[0]}__in": models})

                    # do a query-based filter instead of a column based one
                    filterable["query"] = functools.partial(query, filterable, ref_model)
                    filterables.append(filterable)

            read, write = convert_db_to_field(key, field, info)

            # `rename` lets a field appear in the API under a different name than its
            # Python attribute (e.g. `created_at` exposed as `since`).
            api_key = info.get("rename") or key
            if api_key != key:
                # The read field is stored under the renamed API key, so without an
                # explicit `attribute` flask-restx would resolve the value from a
                # non-existent `api_key` attribute and always serialize null.
                if read is not None and read.attribute is None:
                    read.attribute = key
                # The reverse mapping only serves `patch()`, which reads it after
                # finding the key in `__write_fields__` — where a field lands exactly
                # when `write` is set. Mapping a readonly field would be unreachable.
                if write is not None:
                    api_key_to_attribute[api_key] = key

            if read is not None and info.get("visible_if"):
                # The full object reads its container, which this rewrite does not reach.
                if info.get("full_object") is not None:
                    raise ValueError(f"`{key}`: `visible_if` is not supported with `full_object`")
                read.attribute = visible_only_if(read.attribute or key, info["visible_if"])

            if read:
                read_fields[api_key] = read
                # A thumbnail reads its image field: the image is what a subclass declares.
                exposed.append((api_key, info["attribute"] if info.get("is_thumbnail") else key))
            if write:
                write_fields[api_key] = write

            if read and info.get("show_as_ref", False):
                ref_fields[api_key] = read

        # The goal of this loop is to fetch all functions (getters) of the class
        # If a function has an `__additional_field_info__` attribute it means
        # it has been decorated with `@field()` and should be included
        # in the API response.
        for method_name in dir(cls):
            if method_name == "objects":
                continue
            if method_name.startswith("_"):
                continue
            if method_name in read_fields:
                continue  # Do not override if the attribute is also callable like for Extras

            method = getattr(cls, method_name)
            if isinstance(method, property):
                method = method.fget

            if not callable(method):
                continue

            additional_field_info = getattr(method, "__additional_field_info__", None)
            if additional_field_info is None:
                continue

            nested_fields: dict | None = additional_field_info.get("nested_fields")
            if nested_fields is None:
                return_type = typing.get_type_hints(method).get("return")
                field_constructor = PYTHON_TYPE_TO_RESTX_FIELD.get(return_type, restx_fields.String)
            else:
                field_constructor = functools.partial(restx_fields.Nested, nested_fields)

            # Getters are readonly, so they never reach `__write_fields__` and need no
            # entry in `api_key_to_attribute`: the rename only applies on the read side.
            api_method_key = additional_field_info.get("rename") or method_name

            visible_if = additional_field_info.get("visible_if")
            # flask-restx calls a callable `attribute` with the object being serialized.
            attribute = visible_only_if(method, visible_if) if visible_if else method
            read_fields[api_method_key] = field_constructor(
                attribute=attribute, **{"readonly": True, **additional_field_info}
            )
            exposed.append((api_method_key, method_name))
            if additional_field_info.get("show_as_ref", False):
                ref_fields[api_method_key] = read_fields[api_method_key]

        # Registered only once the class is accepted: a refused class must leave no trace.
        if polymorphic_root and not polymorphic_flag:
            check_polymorphic_keys(cls, exposed)
        save_class_by_parents(cls)

        # Masks allow excluding heavy fields from responses (e.g. blocs on list endpoints)
        # without removing them from the model entirely — clients can still request them
        # via the X-Fields header. This is not ideal: masks are a runtime concern and are
        # not reflected in the Swagger documentation, so excluded fields appear in the docs
        # even though they're not returned by default. A better approach would be to generate
        # distinct API models per context (list vs detail, lightweight vs full) so that the
        # schema accurately describes each endpoint's response. This would also replace the
        # manual mask= usage on models like Reuse and Dataset.
        read_mask_exclude: list | None = kwargs.pop("read_mask_exclude", None)
        page_mask_exclude: list | None = kwargs.pop("page_mask_exclude", None)
        page_mask: str | None = kwargs.pop("page_mask", None)

        # A class whose instances reference other documents can declare how to batch-load
        # them, so a list of such instances doesn't dereference one document at a time
        # while being marshalled. Set on the base class, it applies to every generic
        # embedded list built on it (see the `ListField` branch of `convert_db_to_field`).
        prefetch: Callable | None = kwargs.pop("prefetch", None)
        if prefetch is not None:
            cls.__prefetch__ = staticmethod(prefetch)

        read_mask = None
        if read_mask_exclude:
            read_mask = ",".join(k for k in read_fields if k not in read_mask_exclude)

        if polymorphic_root is cls:
            if DEFAULT_GENERIC_KEY in read_fields:
                raise ValueError(
                    f"{cls.__name__}: `{DEFAULT_GENERIC_KEY}` is the key of the concrete class "
                    "on a polymorphic class, no field can use it"
                )
            cls.__read_fields__ = api.model(
                f"{cls.__name__} (read)",
                {
                    **read_fields,
                    DEFAULT_GENERIC_KEY: restx_fields.String(
                        attribute=lambda obj: type(obj).__name__,
                        readonly=True,
                        discriminator=True,
                        description="The concrete class of the object",
                    ),
                },
                **kwargs,
            )
            cls.__polymorphic_root__ = cls
            cls.__polymorphic_mapping__ = {cls: cls.__read_fields__}
        elif polymorphic_root:
            root_model = polymorphic_root.__read_fields__
            # Swagger composes the subclass model with the root's (`allOf`): only the fields
            # the root does not already have belong to the subclass model.
            own_fields = {
                name: value for name, value in read_fields.items() if name not in root_model
            }
            cls.__read_fields__ = api.inherit(f"{cls.__name__} (read)", root_model, own_fields)
            cls.__read_fields__.__apidoc__.update(kwargs)
            polymorphic_root.__polymorphic_mapping__[cls] = cls.__read_fields__
        else:
            cls.__read_fields__ = api.model(
                f"{cls.__name__} (read)", read_fields, mask=read_mask, **kwargs
            )
        cls.__write_fields__ = api.model(f"{cls.__name__} (write)", write_fields, **kwargs)
        cls.__ref_fields__ = api.inherit(f"{cls.__name__}Reference", base_reference, ref_fields)

        if page_mask_exclude:
            page_mask = "data{{{}}},*".format(
                ",".join(k for k in read_fields if k not in page_mask_exclude)
            )
        elif page_mask is not None:
            page_mask = f"data{{{page_mask}}},*"
        cls.__page_fields__ = api.model(
            f"{cls.__name__}Page",
            custom_restx_fields.pager(cls.__read_fields__),
            mask=page_mask,
            **kwargs,
        )
        if polymorphic_root:
            rebuild_polymorphic_page(polymorphic_root)

        # Parser for index sort/filters
        paginable: bool = kwargs.get("paginable", True)
        parser: RequestParser = api.parser()

        if paginable:
            add_pagination_arguments(parser)

        if sortables:
            choices: list[str] = [sortable["key"] for sortable in sortables] + [
                "-" + sortable["key"] for sortable in sortables
            ]
            parser.add_argument(
                "sort",
                type=str,
                location="args",
                choices=choices,
                default=default_sort,
                help="The field (and direction) on which sorting apply",
            )

        searchable: bool = kwargs.pop("searchable", False)
        if searchable:
            parser.add_argument("q", type=str, location="args", help="The search query")

        for filterable in filterables:
            parser.add_argument(
                # Use the custom label from `nested_filters` if there's one.
                filterable.get("label", filterable["key"]),
                type=filterable["type"],
                location="args",
                choices=filterable.get("choices", None),
                help=filterable.get("help", None),
                # A list field accepts the parameter several times, and
                # `apply_sort_filters` then requires all the values (`__all`).
                action="append" if filterable.get("is_list") else "store",
            )

        cls.__index_parser__ = parser

        def apply_sort_filters(base_query) -> UDataQuerySet:
            args = cls.__index_parser__.parse_args()

            if sortables and args["sort"]:
                negate: bool = args["sort"].startswith("-")
                sort_key: str = args["sort"][1:] if negate else args["sort"]

                sort_by: str | None = next(
                    (sortable["value"] for sortable in sortables if sortable["key"] == sort_key),
                    None,
                )
                if sort_by:
                    if negate:
                        sort_by = "-" + sort_by

                    base_query = base_query.order_by(sort_by)

            if searchable and args.get("q"):
                phrase_query: str = " ".join([f'"{elem}"' for elem in args["q"].split(" ")])
                base_query = base_query.search_text(phrase_query)

                if "sort" not in request.args:
                    base_query = base_query.order_by("$text_score")

            for filterable in filterables:
                # If it's from an `nested_filter`, use the custom label instead of the key,
                # eg use `organization_badge` instead of `organization.badges` which is
                # computed to `organization_badges`.
                filter = args.get(filterable.get("label", filterable["key"]))
                # An empty value leaves the filter unset, like for `q`, instead of
                # matching documents whose field is "".
                if filterable.get("is_list") and filter is not None:
                    filter = [value for value in filter if value != ""] or None
                if filter is not None and filter != "":
                    for constraint in filterable.get("constraints", []):
                        if constraint == "objectid":
                            values = filter if filterable.get("is_list") else [filter]
                            if not all(ObjectId.is_valid(value) for value in values):
                                api.abort(400, f"`{filterable['key']}` must be an identifier")

                    query = filterable.get("query", None)
                    if query:
                        base_query = filterable["query"](base_query, filter)
                    else:
                        column = filterable["column"]
                        if filterable.get("is_list"):
                            column = f"{column}__all"
                        base_query = base_query.filter(
                            **{
                                column: filter,
                            }
                        )

            return base_query

        def apply_pagination(base_query) -> DBPaginator:
            args = cls.__index_parser__.parse_args()

            if paginable:
                base_query = base_query.paginate(args["page"], args["page_size"])
            return base_query

        cls.apply_sort_filters = apply_sort_filters
        cls.apply_pagination = apply_pagination
        cls.__additional_class_info__ = kwargs
        cls.__api_key_to_attribute__ = api_key_to_attribute
        return cls

    return wrapper


class _FieldKwargs(TypedDict, total=False):
    sortable: bool | str | None
    filterable: dict[str, Any] | None
    readonly: bool | None
    show_as_ref: bool | None
    markdown: bool | None
    description: str | None
    auditable: bool | None
    checks: list[Callable] | None
    attribute: str | None
    rename: str | None
    thumbnail_info: dict[str, Any] | None
    example: str | None
    nested_fields: dict[str, Any] | None
    inner_field_info: dict[str, Any] | None
    size: int | None
    is_thumbnail: bool | None
    href: Callable | None
    href_extra: Callable | None
    href_total: Callable | None
    generic: bool | None
    generic_key: str | None
    convert_to: Callable | None
    allow_null: bool | None
    full_object: Literal[True] | restx_fields.Raw | None
    visible_if: Callable[[Any], bool] | None


@overload
def field(inner: mongo_fields.StringField, **kwargs: Unpack[_FieldKwargs]) -> str: ...


@overload
def field(inner: mongo_fields.IntField, **kwargs: Unpack[_FieldKwargs]) -> int: ...


@overload
def field(inner: mongo_fields.BooleanField, **kwargs: Unpack[_FieldKwargs]) -> bool: ...


@overload
def field(inner: mongo_fields.FloatField, **kwargs: Unpack[_FieldKwargs]) -> float: ...


@overload
def field(inner: mongo_fields.DateTimeField, **kwargs: Unpack[_FieldKwargs]) -> datetime: ...


@overload
def field(inner: None = None, **kwargs: Unpack[_FieldKwargs]) -> Callable: ...


@overload
def field(inner: mongoengine.fields.BaseField, **kwargs: Unpack[_FieldKwargs]) -> Any: ...  # type: ignore[reportOverlappingOverload]


def field(
    inner=None,
    sortable: bool | str | None = None,
    filterable: dict[str, Any] | None = None,
    readonly: bool | None = None,
    show_as_ref: bool | None = None,
    markdown: bool | None = None,
    description: str | None = None,
    auditable: bool | None = None,
    checks: list[Callable] | None = None,
    attribute: str | None = None,
    rename: str | None = None,
    thumbnail_info: dict[str, Any] | None = None,
    example: str | None = None,
    nested_fields: dict[str, Any] | None = None,
    inner_field_info: dict[str, Any] | None = None,
    size: int | None = None,
    is_thumbnail: bool | None = None,
    href: Callable | None = None,
    href_extra: Callable | None = None,
    href_total: Callable | None = None,
    generic: bool | None = None,
    generic_key: str | None = None,
    convert_to: Callable | None = None,
    allow_null: bool | None = None,
    full_object: Literal[True] | restx_fields.Raw | None = None,
    visible_if: Callable[[Any], bool] | None = None,
    **kwargs: Any,  # Accept any additional parameters, forward to flask rest x constructor.
):
    """Universal field decorator/wrapper for API field metadata.

    Can be used in two ways:

    1. As a wrapper for MongoEngine fields:
        title = field(StringField(required=True),
                     sortable=True,
                     description="The title of the item")

    2. As a decorator for computed fields:
        @field(description="Link to the API endpoint", show_as_ref=True)
        def uri(self):
            return f"/api/items/{self.id}"

    Args:
        inner: The MongoEngine field to wrap (or None when used as decorator)
        sortable: If True, field can be sorted. If str, use as custom sort key
        filterable: Filter configuration dict
        readonly: If True, exclude from write_fields
        show_as_ref: If True, include in ref_fields
        markdown: If True, use Markdown formatter
        description: Field description for Swagger
        auditable: If False, exclude from audit trail
        checks: List of validation functions
        attribute: Custom attribute name for serialization
        rename: Expose this field under a different name in the API while keeping
            the original Python attribute name on the model (e.g. expose
            `created_at` as `since`). Useful to preserve historic API contracts.
        thumbnail_info: Thumbnail configuration dict
        example: Example value for documentation
        nested_fields: RestX model for nested objects
        inner_field_info: Additional info for list inner fields
        size: Image size for thumbnails
        is_thumbnail: If True, this is a thumbnail field
        href: Function to generate API link
        href_extra: Function returning extra keys to merge into the href object
            (e.g. counters by status). Only applies when used together with `href`.
        href_total: Function returning the list total, used instead of `len(value)`
            so the (potentially huge / dereferencing) list isn't loaded just to be
            counted. Only applies when used together with `href`.
        generic: If True, handle generic embedded documents
        generic_key: Key for generic type discrimination
        convert_to: Custom converter for RestX
        allow_null: If True, field can be null
        full_object: Render the identifier(s) by default, and the full object(s) when
            the client sets `X-Get-Datasets-Full-Objects`. Two forms only: `True` on a
            `ReferenceField` or a `ListField(ReferenceField)`, whose nested reference
            model is the full object, or the RestX field rendering the full object of a
            scalar field (e.g. an `{id, label}` object for a value with a label). Not
            supported with `rename`, `visible_if`, lazy or generic references.
        visible_if: Predicate on the serialized object, e.g. "the reader is a sysadmin or
            the owner": the field reads `None` when it does not hold. A getter is not even
            called then. Not supported with `full_object`.
        **kwargs: Any additional parameters not explicitly defined

    Returns:
        When used as wrapper: The field with __additional_field_info__ attached.
        When used as decorator: A decorator function.
    """
    # Build field_info from non-None parameters, excluding 'inner' and 'kwargs'
    field_info = {
        k: v for k, v in locals().items() if v is not None and k not in ("inner", "kwargs")
    }

    # Add any extra kwargs passed
    field_info.update(kwargs)

    if inner is None:
        # Used as a decorator for methods
        def decorator(func):
            func.__additional_field_info__ = field_info
            return func

        return decorator
    else:
        # Used as a field wrapper
        inner.__additional_field_info__ = field_info
        return inner


def run_check(check, value, key, obj, data):
    check(
        value,
        is_creation=obj._created,
        is_update=not obj._created,
        field=key,
        obj=obj,
        data=data,
    )


_T = TypeVar("_T")


def _patch_embedded(
    value,
    field: str,
    document_class=None,
    generic_key: str | None = None,
    allowed_classes: Iterable = (),
):
    """Patch a new embedded document from a field value, `field` naming the value in errors.

    A generic embedded document gets its class from `value[generic_key]`, which must be
    one of `allowed_classes`, instead of `document_class`.
    """
    if not isinstance(value, dict):
        raise FieldValidationError(message="Expected an object", field=field)
    if generic_key is not None:
        document_class = resolve_generic_class(value, generic_key, allowed_classes, field)
    return patch(document_class(), value)


def _expect_list(value, field: str) -> list:
    if not isinstance(value, list):
        raise FieldValidationError(message="Expected a list", field=field)
    return value


def patch(obj: _T, request) -> _T:
    """Patch the object with the data from the request.

    Only fields decorated with the `field()` decorator will be read (and not readonly).

    """
    from udata.mongo.engine import db

    data = api.json_payload() if isinstance(request, Request) else request
    api_key_to_attribute = getattr(obj.__class__, "__api_key_to_attribute__", {})
    pending_checks = []

    # The concrete class of a polymorphic document is fixed at creation: it may be repeated,
    # not changed.
    if (
        getattr(type(obj), "__polymorphic_root__", None)
        and DEFAULT_GENERIC_KEY in data
        and data[DEFAULT_GENERIC_KEY] != type(obj).__name__
    ):
        raise FieldValidationError(
            message=f"`{DEFAULT_GENERIC_KEY}` cannot be changed", field=DEFAULT_GENERIC_KEY
        )

    for api_key, value in data.items():
        field = obj.__write_fields__.get(api_key)
        if field is not None and not field.readonly:
            key = api_key_to_attribute.get(api_key, api_key)
            model_attribute = getattr(obj.__class__, key)
            info = getattr(model_attribute, "__additional_field_info__", {})

            # A blank string is an absent value, otherwise `required=True` happily
            # stores a title or a comment made of spaces.
            if (
                isinstance(model_attribute, mongo_fields.StringField)
                and isinstance(value, str)
                and not value.strip()
            ):
                value = None

            if hasattr(model_attribute, "from_input"):
                value = model_attribute.from_input(value)
            elif isinstance(model_attribute, mongoengine.fields.ListField) and isinstance(
                model_attribute.field,
                mongo_fields.ReferenceField | mongo_fields.LazyReferenceField,
            ):
                # TODO `wrap_primary_key` do Mongo request, do a first pass to fetch all documents before calling it (to avoid multiple queries).
                value = [wrap_primary_key(key, model_attribute.field, id) for id in value]
            elif isinstance(
                model_attribute, mongo_fields.ReferenceField | mongo_fields.LazyReferenceField
            ):
                value = wrap_primary_key(key, model_attribute, value)
            elif value and isinstance(
                model_attribute,
                (
                    mongoengine.fields.GenericReferenceField,
                    mongoengine.fields.GenericLazyReferenceField,
                ),
            ):
                if not isinstance(value, dict) or "class" not in value or "id" not in value:
                    raise FieldValidationError(
                        message="Expected an object with `class` and `id` keys",
                        field=key,
                    )
                try:
                    document_type = db.resolve_model(value["class"])
                except ValueError as e:
                    raise FieldValidationError(message=str(e), field=key)
                # `resolve_model` resolves against the whole document registry, so
                # without this the client picks which collection the lookup below
                # queries — MongoEngine only enforces `choices` at save() time, long
                # after that query ran. A field without `choices` accepts them all,
                # by design (e.g. `Transfer.subject`).
                if (
                    model_attribute.choices
                    and document_type._class_name not in model_attribute.choices
                ):
                    raise FieldValidationError(
                        message=f"Value must be one of {model_attribute.choices}",
                        field=key,
                    )
                value = wrap_primary_key(
                    key,
                    model_attribute,
                    value["id"],
                    document_type=document_type,
                )
            elif value and isinstance(
                model_attribute,
                mongoengine.fields.GenericEmbeddedDocumentField,
            ):
                value = _patch_embedded(
                    value,
                    key,
                    generic_key=info.get("generic_key", DEFAULT_GENERIC_KEY),
                    allowed_classes=model_attribute.choices or [],
                )
            elif value and isinstance(
                model_attribute,
                mongoengine.fields.EmbeddedDocumentField,
            ):
                value = _patch_embedded(value, key, model_attribute.document_type().__class__)
            elif value and isinstance(
                model_attribute,
                mongoengine.fields.EmbeddedDocumentListField,
            ):
                document_class = model_attribute.field.document_type().__class__
                generic_key = (
                    info.get("generic_key", DEFAULT_GENERIC_KEY)
                    if info.get("generic", False)
                    else None
                )
                value = [
                    _patch_embedded(
                        embedded_value,
                        key,
                        document_class,
                        generic_key,
                        # Same subclasses as the ones the read side marshals.
                        allowed_classes=classes_by_parents.get(document_class, set()),
                    )
                    for embedded_value in _expect_list(value, key)
                ]
            elif (
                value
                and isinstance(
                    model_attribute,
                    mongoengine.fields.ListField,
                )
                and isinstance(
                    model_attribute.field, mongoengine.fields.GenericEmbeddedDocumentField
                )
            ):
                # A list of generic embedded documents (e.g. nested filter groups):
                # discriminate each item on the generic key and patch it into an
                # embedded document instance.
                generic_key = info.get("generic_key", DEFAULT_GENERIC_KEY)
                value = [
                    _patch_embedded(
                        embedded_value,
                        key,
                        generic_key=generic_key,
                        allowed_classes=model_attribute.field.choices or [],
                    )
                    for embedded_value in _expect_list(value, key)
                ]

            # Validate `choices` here because patch() never goes through
            # MongoEngine's validate(): without this, an invalid choice would only
            # be caught at save() time — and not at all on embedded documents that
            # we patch but never save (e.g. ValidateSourceAPI builds a
            # HarvestSourceValidation just to read its `state` and branch). The
            # ideal would be to call obj.clean()/validate() after patching, but
            # in udata clean() currently bundles pure validation with stateful
            # side effects (activity tracking, spam detection, …) that must not
            # run without an actual save. Same story for regex / max_length /
            # min_value / max_value / custom `validation` callables: those are
            # also silently skipped by patch() today and should be reinstated
            # once clean() is split into a pure-validation half and a stateful
            # half. Until then, this duplication of MongoEngine's `choices`
            # logic is the minimal fix for the most common bug class (invalid
            # enum values silently accepted).
            # Restricted to StringField on purpose: GenericReferenceField &
            # ReferenceField also accept `choices` but those constrain the
            # allowed *document classes*, not the value itself, and are
            # validated separately at save() time.
            choices = getattr(model_attribute, "choices", None)
            if (
                value is not None
                and choices
                and isinstance(model_attribute, mongo_fields.StringField)
            ):
                valid_choices = [
                    choice[0] if isinstance(choice, (list, tuple)) else choice for choice in choices
                ]
                if value not in valid_choices:
                    raise FieldValidationError(
                        field=key,
                        message=f"'{value}' is not a valid choice. Valid choices: {valid_choices}",
                    )

            # An unchanged value normally skips its checks, so that resending an object
            # as-is stays idempotent: `only_creation` must not reject a PUT that echoes
            # back the owner it was given, nor `check_url_does_not_exists` a reuse that
            # keeps its own URL. Two cases have no such old value to be idempotent with:
            #  - a creation, where the "old" value is just the field default. Writing the
            #    default is still a caller-supplied value and must be validated.
            #  - an `always_run` check, which validates the resulting state rather than
            #    the write itself, and so cannot be escaped by leaving a field out or by
            #    resending it unchanged.
            modified = is_value_modified(getattr(obj, key), value)
            for check in info.get("checks", []):
                if obj._created or modified or getattr(check, "always_run", False):
                    # Pass the API key so error messages match the payload the caller sent.
                    pending_checks.append((check, value, api_key))

            setattr(obj, key, value)

    # Run `always_run` checks on fields absent from the request too. Some checks (like
    # `required_if`) validate a cross-field constraint on the resulting object rather
    # than on the value being written (e.g. "page_id is required if body_type is
    # blocs"), so leaving the field out of the payload must not be a way to escape them.
    for key, _, info in get_fields(obj.__class__):
        api_key = info.get("rename") or key
        if api_key in data:
            continue
        for check in info.get("checks", []):
            if getattr(check, "always_run", False):
                pending_checks.append((check, getattr(obj, key, None), api_key))

    # Checks run once every field of the payload is written, so that a check reading
    # another field on `obj` sees its new value whatever the order of the payload keys.
    for check, value, api_key in pending_checks:
        run_check(check, value, api_key, obj, data)

    return obj


def resolve_generic_class(value, generic_key: str, allowed_classes: Iterable, field: str) -> type:
    """Return the class a generic embedded payload names under `generic_key`.

    The name comes from the client: it must be one of the classes the field accepts,
    not any class registered with `generate_fields`.
    """
    from udata.mongo.engine import db

    name = value.get(generic_key)
    if not isinstance(name, str):
        raise FieldValidationError(
            message=f"Expected an object with a `{generic_key}` key", field=field
        )
    return resolve_class_name(
        name,
        (db.resolve_model(c) if isinstance(c, str) else c for c in allowed_classes),
        generic_key,
        field,
    )


def resolve_class_name(name: object, allowed_classes: Iterable[type], key: str, field: str) -> type:
    """Return the class among `allowed_classes` whose name a client sent under `key`."""
    allowed = {cls.__name__: cls for cls in allowed_classes}
    if not isinstance(name, str) or name not in allowed:
        raise FieldValidationError(message=f"`{key}` must be one of {sorted(allowed)}", field=field)
    return allowed[name]


def get_polymorphic_class(root: type, name: object) -> type:
    """Return the decorated subclass of the polymorphic `root` named by a client.

    The names are those of the Swagger enum of `class`: the root is not one of them, and
    neither is `None` (an endpoint with a default class passes its name when `class` is absent).
    """
    if getattr(root, "__polymorphic_root__", None) is not root:
        raise ValueError(f"{root.__name__} is not a polymorphic root")
    return resolve_class_name(
        name, polymorphic_subclasses(root), DEFAULT_GENERIC_KEY, DEFAULT_GENERIC_KEY
    )


def is_value_modified(old_value, new_value) -> bool:
    # If we want to modify a reference, the new_value may be a DBRef.
    # `wrap_primary_key` can also return the `foreign_document` (see :WrapToForeignDocument)
    # and it is not currently taken into account here…
    # Maybe we can do another type of check to check if the reference changes in the future…
    if isinstance(new_value, DBRef):
        return not old_value or new_value.id != old_value.id

    return new_value != old_value


def patch_and_save(obj: _T, request) -> _T:
    obj = patch(obj, request)
    obj.save()

    return obj


def wrap_primary_key(
    field_name: str,
    foreign_field: mongoengine.fields.ReferenceField | mongoengine.fields.GenericReferenceField,
    value: str | None,
    document_type=None,
):
    """Wrap the `String` inside an `ObjectId`.

    If the foreign ID is a `String`, get a `DBRef` from the database.

    TODO: we only check the document reference if the ID is a `String` field (not in the case of a classic `ObjectId`).

    """
    if value is None:
        return value

    if isinstance(value, dict) and "id" in value:
        return wrap_primary_key(field_name, foreign_field, value["id"], document_type)

    # `value` comes straight from the request body and goes straight into the query
    # below, so anything but a scalar is a set of Mongo operators (`{"$ne": …}`) that
    # selects an arbitrary document instead of the requested one. MongoEngine catches
    # them only when the primary key is an `ObjectId`, whose `prepare_query_value`
    # refuses the dict; on a `StringField` primary key (`License`, `GeoZone`…) the
    # operators reach the database untouched.
    if isinstance(value, (dict, list)):
        raise FieldValidationError(field=field_name, message="Expected a reference id")

    document_type = document_type or foreign_field.document_type().__class__
    id_field_name = document_type._meta["id_field"]

    id_field = getattr(document_type, id_field_name)

    # Get the foreign document from MongoDB because the othewise it fails during read
    # Also useful to get a DBRef for non ObjectId references (see below)
    foreign_document = document_type.objects(**{id_field_name: value}).first()
    if foreign_document is None:
        raise FieldValidationError(field=field_name, message=f"Unknown reference '{value}'")

    # GenericReferenceField only accepts document (not dbref / objectid)
    # :WrapToForeignDocument
    if isinstance(
        foreign_field,
        (
            mongoengine.fields.GenericReferenceField,
            mongoengine.fields.GenericLazyReferenceField,
        ),
    ):
        return foreign_document

    if isinstance(id_field, mongoengine.fields.ObjectIdField):
        return foreign_document.to_dbref()
    elif isinstance(id_field, mongoengine.fields.StringField):
        # Right now I didn't find a simpler way to make mongoengine happy.
        # For references, it expects `ObjectId`, `DBRef`, `LazyReference` or `document` but since
        # the primary key a StringField (not an `ObjectId`) we cannot create an `ObjectId`, I didn't find
        # a way to create a `DBRef` nor a `LazyReference` so I create a simple document with only the ID field.
        # We could use a simple dict as follow instead:
        # { 'id': value }
        # … but it may be important to check before-hand that the reference point to a correct document.
        return foreign_document.to_dbref()
    else:
        raise TypeError(
            f"Unknown ID field type {id_field.__class__} for {document_type} (ID field name is {id_field_name}, value was {value})"
        )


def get_fields_with_nested_filters(nested_filters: dict[str, str]) -> dict[str, Any]:
    """Filter on additional related fields.

    be able to compute them when we loop over all the fields (`title`, `organization`…)


    The `nested_filters` property is a dict: {"label": "key"}, for example {"organization_badge": "organization.badges"}.
    The `label` will be the name of the parser arg, like `?organization_badge=public-service`, which makes more
    sense than `?organization_badges=public-service`.
    """
    results: dict = {}
    for label, key in nested_filters.items():
        parts = key.split(".")
        if len(parts) == 2:
            parent = parts[0]
            child = parts[1]

            if parent not in results:
                results[parent] = {"children": []}

            results[parent]["children"].append(
                {
                    # The name for the parser argument, so `organization_badge` instead of `organization_badges`.
                    "label": label,
                    "key": child,
                    "type": str,
                }
            )
        else:
            raise ValueError(f"Do not support `nested_filters` without two parts: {key}.")

    return results


def compute_filter(column: str, field, info, filterable) -> dict:
    # "key" is the param key in the URL
    if "key" not in filterable:
        filterable["key"] = column

    # For simple list fields (e.g. tags), allow multiple filter values via
    # action="append" and use __all to match documents containing all values.
    # Excluded: EmbeddedDocumentListField (filtered on a sub-field like
    # badges__kind, where __all semantics don't apply).
    # Excluded: ListField(ReferenceField) (e.g. Reuse.datasets,
    # Dataservice.contact_points) — these are filtered by a single ObjectId
    # and nobody needs multi-ID filtering (?dataset=id1&dataset=id2) today.
    if (
        isinstance(field, mongo_fields.ListField)
        and not isinstance(field, mongo_fields.EmbeddedDocumentListField)
        and not isinstance(
            field.field, mongo_fields.ReferenceField | mongo_fields.LazyReferenceField
        )
    ):
        filterable["is_list"] = True

    # If we do a filter on a embed document, get the class info
    # of this document to see if there is a default filter value
    embed_info = None
    if isinstance(field, mongo_fields.EmbeddedDocumentField):
        embed_info = field.get("__additional_class_info__", None)
    elif isinstance(field, mongo_fields.EmbeddedDocumentListField):
        embed_info = getattr(field.field.document_type, "__additional_class_info__", None)

    if embed_info and embed_info.get("default_filterable_field", None):
        # There is a default filterable field so append it to the column and replace the
        # field to use the inner one (for example using the `kind` `StringField` instead of
        # the embed `Badge` field.)
        filterable["column"] = f"{column}__{embed_info['default_filterable_field']}"
        field = getattr(field.field.document_type, embed_info["default_filterable_field"])
    else:
        filterable["column"] = column

    if "constraints" not in filterable:
        filterable["constraints"] = []

    is_generic_reference = isinstance(
        field, mongo_fields.GenericReferenceField | mongo_fields.GenericLazyReferenceField
    )
    if (
        isinstance(field, mongo_fields.ReferenceField | mongo_fields.LazyReferenceField)
        or is_generic_reference
        or (
            isinstance(field, mongo_fields.ListField)
            and isinstance(
                field.field, mongo_fields.ReferenceField | mongo_fields.LazyReferenceField
            )
        )
    ):
        filterable["constraints"].append("objectid")

    if "type" not in filterable:
        if isinstance(field, mongo_fields.BooleanField):
            filterable["type"] = boolean
        else:
            filterable["type"] = str
    if field.validation:
        filterable["type"] = validation_to_type(field.validation)

    if is_generic_reference:
        # Its `choices` are the referenceable document classes, not values of the parameter.
        filterable["choices"] = None
        # Stored as `{_cls, _ref}`, which MongoEngine cannot match on an id alone.
        if "query" not in filterable:
            filterable["query"] = lambda query, value: query.generic_in(**{column: value})
    else:
        filterable["choices"] = info.get("choices", None)
        if hasattr(field, "choices") and field.choices:
            filterable["choices"] = field.choices

    return filterable


def validation_to_type(validation: Callable) -> Callable:
    """Convert a mongo field's validation function to a ReqParser's type.

    In flask_restx.ReqParser, validation is done by setting the param's type to
    a callable that will either raise, or return the parsed value.

    In mongo, a field's validation function cannot return anything, so this
    helper wraps the mongo field's validation to return the value if it validated.
    """

    def wrapper(value: str) -> str:
        validation(value)
        return value

    wrapper.__schema__ = {"type": "string", "format": "my-custom-format"}

    return wrapper
