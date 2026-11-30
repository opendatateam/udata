from mongoengine.base import BaseField, ComplexBaseField, get_document
from mongoengine.fields import (
    EmbeddedDocumentField,
    GenericEmbeddedDocumentField,
    GenericLazyReferenceField,
    GenericReferenceField,
    LazyReferenceField,
    ReferenceField,
)

from udata.api_fields import polymorphic_subclasses
from udata.core.visualizations.models import Visualization
from udata.mongo.document import get_all_models

REFERENCE_FIELDS = (
    ReferenceField,
    GenericReferenceField,
    LazyReferenceField,
    GenericLazyReferenceField,
)


def holds_a_reference(field: BaseField, seen: set[type]) -> bool:
    """Whether `field` is a reference, or holds one in its items or embedded documents."""
    if isinstance(field, REFERENCE_FIELDS):
        return True
    if isinstance(field, ComplexBaseField):
        return field.field is not None and holds_a_reference(field.field, seen)
    if isinstance(field, EmbeddedDocumentField):
        embedded = [field.document_type]
    elif isinstance(field, GenericEmbeddedDocumentField):
        embedded = field.choices or []
    else:
        return False
    # The filter groups embed each other: walk each embedded class once.
    unseen = [doc for doc in embedded if doc not in seen]
    seen.update(unseen)
    return any(holds_a_reference(f, seen) for doc in unseen for f in doc._fields.values())


def polymorphic_roots():
    return [m for m in get_all_models() if getattr(m, "__polymorphic_root__", None) is m]


def test_a_polymorphic_collection_is_listed_once_by_its_root():
    models = get_all_models()
    assert Visualization in models
    for subclass in polymorphic_subclasses(Visualization):
        assert subclass not in models


def test_the_subclasses_left_out_hold_no_reference_their_root_lacks():
    # check-references reads the root's fields only: a reference of a subclass would be skipped.
    roots = polymorphic_roots()
    assert roots, "no polymorphic root listed: this guard checks nothing"
    for root in roots:
        for name in root._subclasses:
            subclass = get_document(name)
            own_fields = [f for key, f in subclass._fields.items() if key not in root._fields]
            assert not any(holds_a_reference(f, set()) for f in own_fields), subclass
