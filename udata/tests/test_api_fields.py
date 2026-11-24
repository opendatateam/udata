from datetime import UTC, datetime
from unittest.mock import ANY

import factory
import mongoengine
import pytest
from flask_restx import fields as restx_fields
from flask_restx import marshal
from flask_restx.reqparse import Argument, RequestParser
from flask_restx.swagger import Swagger
from flask_storage.mongo import ImageField
from mongoengine import PULL, EmbeddedDocument
from mongoengine.fields import (
    BooleanField,
    DateTimeField,
    DictField,
    EmbeddedDocumentField,
    FloatField,
    IntField,
    ListField,
    ReferenceField,
    StringField,
)
from werkzeug.exceptions import BadRequest

from udata.api import api
from udata.api_fields import (
    classes_by_parents,
    field,
    generate_fields,
    get_polymorphic_class,
    patch,
    patch_and_save,
    rebuild_polymorphic_page,
    required_if,
)
from udata.core.dataset.api_fields import dataset_fields
from udata.core.dataset.models import License
from udata.core.organization import constants as org_constants
from udata.core.organization.factories import OrganizationFactory
from udata.core.organization.models import Organization
from udata.core.owned import Owned
from udata.core.storages import default_image_basename, images
from udata.core.user.factories import UserFactory
from udata.factories import ModelFactory
from udata.models import Badge, BadgeMixin, BadgesList, WithMetrics
from udata.mongo.document import UDataDocument as Document
from udata.mongo.errors import FieldValidationError
from udata.mongo.queryset import DBPaginator, UDataQuerySet
from udata.mongo.slug_fields import SlugField
from udata.mongo.taglist_field import TagListField
from udata.tests.api import PytestOnlyDBTestCase
from udata.utils import faker

BIGGEST_IMAGE_SIZE: int = 500

BADGES: dict[str, str] = {
    "badge-1": "badge 1",
    "badge-2": "badge 2",
}

URL_RAISE_ERROR: str = "/raise/validation/error"
URL_EXISTS_ERROR_MESSAGE: str = "Url exists"

FORBIDDEN_VALUE: str = "forbidden"
FORBIDDEN_MESSAGE: str = "Forbidden value"


def check_url(url: str = "", **_kwargs) -> None:
    if url == URL_RAISE_ERROR:
        raise ValueError(URL_EXISTS_ERROR_MESSAGE)


def check_not_forbidden(value: str = "", field: str = "", **_kwargs) -> None:
    """Fail on a sentinel value, reporting the field key it was handed, so a test can
    assert the error is keyed on what the caller sent rather than on the attribute."""
    if value == FORBIDDEN_VALUE:
        raise FieldValidationError(FORBIDDEN_MESSAGE, field=field)


class FakeBadge(Badge):
    kind = StringField(required=True, choices=list(BADGES.keys()))


class FakeBadgeMixin(BadgeMixin):
    badges = field(BadgesList(FakeBadge), **BadgeMixin.default_badges_list_params)
    __badges__ = BADGES


@generate_fields()
class FakeEmbedded(EmbeddedDocument):
    title = field(
        StringField(required=True),
        sortable=True,
        show_as_ref=True,
    )
    description = field(
        StringField(required=True),
        markdown=True,
    )
    # Tuple-form choices `(value, label)` to exercise patch()'s choices validation,
    # which must validate against the value and never the label.
    status = field(
        StringField(choices=[("active", "Active"), ("inactive", "Inactive")]),
    )


@generate_fields()
class FakeWithRequiredIf(Document):
    """Exercises `required_if`: `comment` is mandatory as soon as `kind` is a request.
    A Document (not an EmbeddedDocument) so a test can persist one and patch it back
    as an update, where `_created` is False."""

    kind = field(StringField(choices=["request", "invitation"], default="request"))
    comment = field(StringField(), checks=[required_if(kind="request")])

    meta = {"collection": "fake_with_required_if_api_fields"}


def check_is_set(value: str = "", field: str = "", **_kwargs) -> None:
    """A plain check (not `always_run`) that rejects the field's own default, so a test
    can tell whether a creation writing that default still goes through its checks."""
    if not value:
        raise FieldValidationError("Value is required", field=field)


@generate_fields()
class FakeWithDefaultRejectingCheck(EmbeddedDocument):
    kind = field(StringField(), checks=[check_is_set])


def check_code_needs_coded_kind(value: str = "", obj=None, field: str = "", **_kwargs) -> None:
    """Reads the other field on `obj`, not in the payload."""
    if value and obj.kind != "coded":
        raise FieldValidationError("A code needs the coded kind", field=field)


@generate_fields()
class FakeWithCrossFieldCheck(EmbeddedDocument):
    kind = field(StringField())
    code = field(StringField(), checks=[check_code_needs_coded_kind])


@generate_fields(
    searchable=True,
    additional_sorts=[
        {"key": "datasets", "value": "metrics.datasets"},
        {"key": "followers", "value": "metrics.followers"},
        {"key": "views", "value": "metrics.views"},
    ],
    nested_filters={"organization_badge": "organization.badges"},
    standalone_filters=[
        {
            "key": "standalone",
            "type": str,
            "query": lambda base_query, value: base_query.filter(title__contains=value),
        },
    ],
)
class Fake(WithMetrics, FakeBadgeMixin, Owned, Document):
    filter_field = field(StringField(), filterable={"key": "filter_field_name"})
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
    url = field(
        StringField(required=True),
        description="The remote URL (website)",
        checks=[check_url],
    )
    image_url = StringField()
    image = field(
        ImageField(
            fs=images,
            basename=default_image_basename,
        ),
        readonly=True,
        show_as_ref=True,
        thumbnail_info={
            "size": BIGGEST_IMAGE_SIZE,
        },
    )
    datasets = field(
        ListField(
            field(
                ReferenceField("Dataset", reverse_delete_rule=PULL),
                nested_fields=dataset_fields,
            ),
        ),
        filterable={
            "key": "dataset",
        },
    )
    tags = field(
        TagListField(),
        filterable={
            "key": "tag",
        },
    )

    deleted = field(
        DateTimeField(),
    )

    archived = field(
        DateTimeField(),
    )

    score = field(
        FloatField(),
    )

    embedded = field(EmbeddedDocumentField(FakeEmbedded))

    def __str__(self) -> str:
        return self.title or ""

    @field(description="Link to the API endpoint for this fake", show_as_ref=True)
    def uri(self) -> str:
        return "fake/foobar/endpoint/"

    __metrics_keys__: list[str] = [
        "datasets",
        "followers",
        "views",
    ]

    meta: dict = {
        # Unique collection name to avoid index conflicts with other test
        # models also named "Fake" (which default to the "fake" collection).
        # The slug unique index would prevent other Fake models without a slug
        # field from inserting more than one document (duplicate null slug).
        "collection": "fake_api_fields",
        "indexes": [
            "$title",
        ],
        "auto_create_index_on_save": True,
    }


@generate_fields(
    nested_filters={
        "owner_first_name": "owner.first_name",
        "organization_badge": "organization.badges",
    },
)
class FakeWithTwoNestedFilters(Owned, Document):
    """Two nested filters on references to two different models."""

    meta = {"collection": "fake_with_two_nested_filters_api_fields"}


class FakeFactory(ModelFactory):
    class Meta:
        model = Fake

    title = factory.Faker("sentence")
    description = factory.Faker("text")
    url = factory.LazyAttribute(lambda o: f"{faker.url()}/{faker.unique_string()}")
    archived = None
    score = factory.Faker("pyfloat", left_digits=1, right_digits=1)


@generate_fields()
class FakeWithHref(Document):
    """Exercises the `href` / `href_total` / `href_extra` field params: the list is
    exposed as a link object whose `total` comes from a stored counter (not
    len(value)) and whose extra keys are merged in."""

    things = field(
        ListField(StringField()),
        href=lambda o: f"/fake-with-href/{o.id}/things/",
        href_total=lambda o: o.things_total,
        href_extra=lambda o: {"by_kind": o.things_by_kind},
    )
    # Plain (non-`field()`) storage, like harvest's items_total: not in __read_fields__.
    things_total = IntField(default=0)
    things_by_kind = DictField()

    meta = {"collection": "fake_with_href_api_fields"}


@generate_fields()
class FakeWithHrefFallback(Document):
    """`href` alone, without `href_total`/`href_extra`: `total` falls back to len(value)."""

    things = field(
        ListField(StringField()),
        href=lambda o: f"/fake-with-href-fallback/{o.id}/things/",
    )

    meta = {"collection": "fake_with_href_fallback_api_fields"}


@generate_fields()
class FakeWithRename(Document):
    """Exercises `rename` on every kind of field it can apply to: the API key differs
    from the Python attribute on read, on write (patch must assign the attribute, not
    the API key), on validation errors, on getters and on image thumbnails."""

    label = field(
        StringField(),
        rename="name",
        checks=[check_not_forbidden],
    )
    created_at = field(
        DateTimeField(),
        readonly=True,
        rename="since",
    )
    image = field(
        ImageField(
            fs=images,
            basename=default_image_basename,
        ),
        readonly=True,
        rename="picture",
        thumbnail_info={
            "size": BIGGEST_IMAGE_SIZE,
        },
    )

    meta = {"collection": "fake_with_rename_api_fields"}

    @field(description="Link to the API endpoint for this fake", rename="api_url")
    def uri(self) -> str:
        return "fake-with-rename/foobar/endpoint/"


@generate_fields()
class FakeWithVisibleIf(Document):
    """A predicate on the document itself stands for "may the reader see it?"."""

    shown = BooleanField(default=False)
    secret = field(StringField(), visible_if=lambda o: o.shown)
    renamed_secret = field(StringField(), rename="alias", visible_if=lambda o: o.shown)

    meta = {"collection": "fake_with_visible_if_api_fields"}

    computed_calls = 0

    @field(visible_if=lambda o: o.shown)
    def computed(self) -> str:
        type(self).computed_calls += 1
        return "computed"


@generate_fields()
class FakeWithUntypedList(Document):
    """An untyped `ListField()` has no inner field to convert (e.g. a Celery task's
    positional arguments, which may hold anything)."""

    things = field(ListField())

    meta = {"collection": "fake_with_untyped_list_api_fields"}


@generate_fields()
class FakeImageWithoutThumbnails(Document):
    """An ImageField with neither model `thumbnails` nor `thumbnail_info`:
    it must not yield a duplicate `<key>_thumbnail` API field."""

    image = field(
        ImageField(fs=images, basename=default_image_basename),
        readonly=True,
    )

    meta = {"collection": "fake_image_without_thumbnails"}


@generate_fields()
class FakeWithGenericReference(Document):
    """Exercises `nested_fields` on a `GenericReferenceField` declared without `choices`.

    A `GenericReferenceField` stores a resolved document, which the default
    `LazyReference` model cannot serialize (it reads `document_type`, an attribute only
    a `LazyReference` has). `nested_fields` is what lets the caller opt out of it, and
    it must be honoured whether or not `choices` constrains the allowed classes.
    """

    subject = field(
        mongoengine.fields.GenericReferenceField(),
        nested_fields=api.model_reference,
    )

    meta = {"collection": "fake_with_generic_reference_api_fields"}


@generate_fields()
class FakeWithFilterableGenericReferences(Document):
    """Exercises `filterable` on both kinds of generic reference, declared with `choices`."""

    reference = field(
        mongoengine.fields.GenericReferenceField(choices=["Organization", "User"]),
        nested_fields=api.model_reference,
        filterable={},
    )
    lazy_reference = field(
        mongoengine.fields.GenericLazyReferenceField(choices=["Organization", "User"]),
        filterable={},
    )

    meta = {"collection": "fake_with_filterable_generic_references_api_fields"}


@generate_fields()
class FakeWithFilteredList(Document):
    """Exercises `attribute` on a list of embedded documents: the list is read through a
    property of the document that filters it."""

    embeddeds = field(
        ListField(EmbeddedDocumentField(FakeEmbedded)),
        readonly=True,
        attribute="visible_embeddeds",
    )

    meta = {"collection": "fake_with_filtered_list_api_fields"}

    @property
    def visible_embeddeds(self) -> list[FakeEmbedded]:
        return [embedded for embedded in self.embeddeds if embedded.status == "active"]


@generate_fields(polymorphic=True)
class FakeShape(Document):
    name = field(StringField(required=True), filterable={})

    meta = {"collection": "fake_shape_api_fields", "allow_inheritance": True}


@generate_fields()
class FakeCircle(FakeShape):
    radius = field(FloatField())


@generate_fields()
class FakeSquare(FakeShape):
    side = field(FloatField())


class FakeTriangle(FakeShape):
    """Deliberately not decorated: its instances cannot be listed in a polymorphic page."""


@generate_fields()
class FakeRightTriangle(FakeTriangle):
    """Decorated, below an undecorated intermediate class."""


@generate_fields()
class FakeInheritable(Document):
    name = field(StringField())

    meta = {"collection": "fake_inheritable_api_fields", "allow_inheritance": True}


class IndexParserTest(PytestOnlyDBTestCase):
    index_parser: RequestParser = Fake.__index_parser__
    index_parser_args: list[Argument] = Fake.__index_parser__.args
    index_parser_args_names: set[str] = {field.name for field in Fake.__index_parser__.args}

    def test_index_parser(self) -> None:
        assert type(self.index_parser) is RequestParser

    def test_filterable_fields_in_parser(self) -> None:
        """All filterable fields should have a parser arg.

        The parser arg uses the `key` provided instead of the field name, so
        - dataset instead of datasets
        - tag instead of tags

        """
        assert {
            "dataset",
            "tag",
        }.issubset(self.index_parser_args_names)

    def test_readonly_and_non_wrapped_fields_not_in_parser(self) -> None:
        """Readonly fields() and non wrapped fields should not have a parser arg."""
        for field_ in ["slug", "image_url"]:
            assert field_ not in self.index_parser_args_names

    def test_filterable_fields_from_mixins_in_parser(self) -> None:
        """Filterable fields from mixins should have a parser arg."""
        assert {"owner", "organization"}.issubset(self.index_parser_args_names)

    def test_nested_filters_in_parser(self) -> None:
        """Filterable fields from the `nested_filters` decorater parameter should have a parser arg."""
        assert "organization_badge" in self.index_parser_args_names

    def test_pagination_fields_in_parser(self) -> None:
        """Pagination fields should have a parser arg."""
        assert "page" in self.index_parser_args_names
        assert "page_size" in self.index_parser_args_names

    def test_searchable(self) -> None:
        """Searchable documents have a `q` parser arg."""
        assert "q" in self.index_parser_args_names

    def test_sortable_fields_in_parser(self) -> None:
        """Sortable fields are listed in the `sort` parser arg choices."""
        sort_arg: Argument = next(arg for arg in self.index_parser_args if arg.name == "sort")
        choices: list[str] = sort_arg.choices
        assert "title" in choices
        assert "-title" in choices

    def test_additional_sorts_in_parser(self) -> None:
        """Additional sorts are listed in the `sort` parser arg choices."""
        sort_arg: Argument = next(arg for arg in self.index_parser_args if arg.name == "sort")
        choices: list[str] = sort_arg.choices
        additional_sorts: list[str] = [
            "datasets",
            "-datasets",
            "followers",
            "-followers",
            "views",
            "-views",
        ]
        assert set(additional_sorts).issubset(set(choices))


class PatchTest(PytestOnlyDBTestCase):
    fake_json = {"url": URL_RAISE_ERROR, "description": None}

    def test_patch_check(self) -> None:
        fake: Fake = FakeFactory.create()
        with pytest.raises(ValueError, match=URL_EXISTS_ERROR_MESSAGE):
            patch(fake, self.fake_json)

    def test_patch_and_save(self) -> None:
        fake: Fake = FakeFactory.create()
        fake_request = self.fake_json
        fake_request["url"] = "ok url"
        with pytest.raises(mongoengine.errors.ValidationError):
            patch_and_save(fake, fake_request)


class PatchEmbeddedTest(PytestOnlyDBTestCase):
    fake_json = {
        "url": URL_RAISE_ERROR,
        "description": "desc",
        "embedded": {"title": "embedded title", "description": "d2"},
    }

    def test_patch_check(self) -> None:
        fake: Fake = FakeFactory.create()
        with pytest.raises(ValueError, match=URL_EXISTS_ERROR_MESSAGE):
            patch(fake, self.fake_json)

    def test_patch_and_save(self) -> None:
        fake: Fake = FakeFactory.create()
        fake_request = self.fake_json
        fake_request["url"] = "ok url"
        patch_and_save(fake, fake_request)


class ApplySortAndFiltersTest(PytestOnlyDBTestCase):
    def test_filterable_field(self, app) -> None:
        """A filterable field filters the results."""
        fake1: Fake = FakeFactory(filter_field="test filter")
        fake2: Fake = FakeFactory(filter_field="some other filter")
        with app.test_request_context("/foobar", query_string={"filter_field_name": "test filter"}):
            results: UDataQuerySet = Fake.apply_sort_filters(Fake.objects)
            assert fake1 in results
            assert fake2 not in results

    @pytest.mark.parametrize("param", ["filter_field_name", "tag", "standalone"])
    def test_empty_filter_is_ignored(self, app, param) -> None:
        """An empty filter value leaves the filter unset instead of matching ""."""
        fake1: Fake = FakeFactory(title="foo", filter_field="test filter", tags=["tag-a"])
        fake2: Fake = FakeFactory(title="bar", filter_field="other filter", tags=["tag-b"])
        with app.test_request_context("/foobar", query_string={param: ""}):
            results: UDataQuerySet = Fake.apply_sort_filters(Fake.objects)
            assert set(results) == {fake1, fake2}

    def test_empty_list_filter_values_are_dropped(self, app) -> None:
        """Empty values of a repeated list filter are dropped, the others still apply."""
        fake1: Fake = FakeFactory(tags=["tag-a"])
        FakeFactory(tags=["tag-b"])
        with app.test_request_context("/foobar", query_string=[("tag", "tag-a"), ("tag", "")]):
            results: UDataQuerySet = Fake.apply_sort_filters(Fake.objects)
            assert list(results) == [fake1]

    def test_nested_filters(self, app) -> None:
        """Filtering on an nested filter filters the results."""
        org_public_service: Organization = OrganizationFactory()
        org_public_service.add_badge(org_constants.PUBLIC_SERVICE)
        org_company: Organization = OrganizationFactory()
        org_company.add_badge(org_constants.COMPANY)
        fake1: Fake = FakeFactory(organization=org_public_service)
        fake2: Fake = FakeFactory(organization=org_company)
        with app.test_request_context(
            "/foobar", query_string={"organization_badge": org_constants.PUBLIC_SERVICE}
        ):
            results: UDataQuerySet = Fake.apply_sort_filters(Fake.objects)
            assert fake1 in results
            assert fake2 not in results

    def test_nested_filters_on_two_references(self, app) -> None:
        """Each nested filter queries the model of its own reference, not the last one declared."""
        alice = FakeWithTwoNestedFilters(owner=UserFactory(first_name="Alice")).save()
        bob = FakeWithTwoNestedFilters(owner=UserFactory(first_name="Bob")).save()
        org_public_service: Organization = OrganizationFactory()
        org_public_service.add_badge(org_constants.PUBLIC_SERVICE)
        public_service = FakeWithTwoNestedFilters(organization=org_public_service).save()
        company = FakeWithTwoNestedFilters(organization=OrganizationFactory()).save()

        with app.test_request_context("/foobar", query_string={"owner_first_name": "Alice"}):
            results = FakeWithTwoNestedFilters.apply_sort_filters(FakeWithTwoNestedFilters.objects)
            assert list(results) == [alice]
            assert bob not in results
        with app.test_request_context(
            "/foobar", query_string={"organization_badge": org_constants.PUBLIC_SERVICE}
        ):
            results = FakeWithTwoNestedFilters.apply_sort_filters(FakeWithTwoNestedFilters.objects)
            assert list(results) == [public_service]
            assert company not in results

    def test_searchable(self, app) -> None:
        """If `@generate_fields(searchable=True)`, then the document can be full-text searched."""
        fake1: Fake = FakeFactory(title="foobar crux")
        fake2: Fake = FakeFactory(title="barbaz crux")
        with app.test_request_context("/foobar", query_string={"q": "foobar"}):
            results: UDataQuerySet = Fake.apply_sort_filters(Fake.objects)
            assert fake1 in results
            assert fake2 not in results

    def test_sortable_field(self, app) -> None:
        """A sortable field should sort the results."""
        fake1: Fake = FakeFactory(title="abc")
        fake2: Fake = FakeFactory(title="def")
        with app.test_request_context("/foobar", query_string={"sort": "title"}):
            results: UDataQuerySet = Fake.apply_sort_filters(Fake.objects)
            assert tuple(results) == (fake1, fake2)
        with app.test_request_context("/foobar", query_string={"sort": "-title"}):
            results = Fake.apply_sort_filters(Fake.objects)
            assert tuple(results) == (fake2, fake1)

    def test_additional_sorts(self, app) -> None:
        """Sorting on additional sort sorts the results."""
        fake1: Fake = FakeFactory(metrics={"datasets": 1})
        fake2: Fake = FakeFactory(metrics={"datasets": 2})
        with app.test_request_context("/foobar", query_string={"sort": "datasets"}):
            results: UDataQuerySet = Fake.apply_sort_filters(Fake.objects)
            assert tuple(results) == (fake1, fake2)
        with app.test_request_context("/foobar", query_string={"sort": "-datasets"}):
            results = Fake.apply_sort_filters(Fake.objects)
            assert tuple(results) == (fake2, fake1)

    def test_standalone_filters(self, app) -> None:
        """Standalone filters should be applied."""
        fake1: Fake = FakeFactory(title="foo bar")
        fake2: Fake = FakeFactory(title="bar bar")
        with app.test_request_context("/foobar", query_string={"standalone": "foo"}):
            results: UDataQuerySet = Fake.apply_sort_filters(Fake.objects)
            assert fake1 in results
            assert fake2 not in results


class ApplyPaginationTest(PytestOnlyDBTestCase):
    def test_default_pagination(self, app) -> None:
        """Results should be returned with default pagination."""
        [FakeFactory() for _ in range(100)]

        page_arg: Argument = next(arg for arg in Fake.__index_parser__.args if arg.name == "page")
        page_size_arg: Argument = next(
            arg for arg in Fake.__index_parser__.args if arg.name == "page_size"
        )

        with app.test_request_context("/foobar", query_string={}):
            results: DBPaginator = Fake.apply_pagination(Fake.apply_sort_filters(Fake.objects))
            assert results.page_size == page_size_arg.default
            assert results.page == page_arg.default

    def test_paginate(self, app) -> None:
        """Results should be returned paginated."""
        [FakeFactory() for _ in range(100)]

        with app.test_request_context("/foobar", query_string={"page": 3, "page_size": 5}):
            results: DBPaginator = Fake.apply_pagination(Fake.apply_sort_filters(Fake.objects))
            assert results.page_size == 5
            assert results.page == 3

    def test_invalid_pagination_returns_400(self, app) -> None:
        """A non-positive page/page_size is rejected at parse time with a 400.

        It used to slip through to ``Pagination`` and surface as a 404.
        """
        FakeFactory()

        for query in (
            {"page": 1, "page_size": -5},
            {"page": 1, "page_size": 0},
            {"page": 0, "page_size": 5},
        ):
            with (
                app.test_request_context("/foobar", query_string=query),
                pytest.raises(BadRequest),
            ):
                Fake.apply_pagination(Fake.apply_sort_filters(Fake.objects))


class PatchChoicesValidationTest(PytestOnlyDBTestCase):
    """patch() never runs MongoEngine's validate(), so it re-checks `choices`
    itself for StringFields (the most common enum-bug class). These cases are
    not reachable through models that only use plain-string choices."""

    def test_invalid_choice_raises(self) -> None:
        with pytest.raises(FieldValidationError):
            patch(FakeEmbedded(), {"status": "bogus"})

    def test_valid_choice_is_accepted(self) -> None:
        embedded = patch(FakeEmbedded(), {"status": "active"})
        assert embedded.status == "active"

    def test_choice_label_is_not_a_valid_value(self) -> None:
        """Choices are `(value, label)` tuples: only the value is valid, never the label."""
        with pytest.raises(FieldValidationError):
            patch(FakeEmbedded(), {"status": "Active"})

    def test_none_skips_choices_validation(self) -> None:
        """An explicit null on a choices field must not raise."""
        embedded = patch(FakeEmbedded(), {"status": None})
        assert embedded.status is None


class RequiredIfTest(PytestOnlyDBTestCase):
    def test_absent_field_is_rejected(self) -> None:
        with pytest.raises(FieldValidationError):
            patch(FakeWithRequiredIf(), {})

    def test_empty_value_is_rejected(self) -> None:
        """A blank string is blanked to None by patch(), which on a field already
        holding None leaves the value unmodified. The check must run all the same,
        otherwise `{"comment": ""}` is a way to bypass the constraint entirely."""
        for value in ["", "   ", None]:
            with pytest.raises(FieldValidationError):
                patch(FakeWithRequiredIf(), {"comment": value})

    def test_value_is_accepted(self) -> None:
        assert patch(FakeWithRequiredIf(), {"comment": "a reason"}).comment == "a reason"

    def test_not_required_when_the_condition_is_not_met(self) -> None:
        assert patch(FakeWithRequiredIf(), {"kind": "invitation", "comment": ""}).comment is None

    def test_unchanged_empty_value_is_rejected_on_update(self) -> None:
        """What `always_run` buys over the creation case: on a stored object that
        already breaks the constraint, echoing the offending value back must not be a
        way through — an update has no `_created` to fall back on."""
        stored = FakeWithRequiredIf.objects.create(kind="request", comment=None)
        with pytest.raises(FieldValidationError):
            patch(FakeWithRequiredIf.objects.get(pk=stored.pk), {"comment": ""})


class ChecksOnCreationTest(PytestOnlyDBTestCase):
    """An unchanged value skips its checks so that resending an object as-is stays
    idempotent. A creation has no previous value to be idempotent with — only a field
    default — so writing that default must still be validated."""

    def test_default_value_is_checked_on_creation(self) -> None:
        for value in ["", "   ", None]:
            with pytest.raises(FieldValidationError):
                patch(FakeWithDefaultRejectingCheck(), {"kind": value})

    def test_valid_value_is_accepted_on_creation(self) -> None:
        assert patch(FakeWithDefaultRejectingCheck(), {"kind": "a value"}).kind == "a value"

    def test_unchanged_value_is_not_rechecked_on_update(self) -> None:
        """A check that rejects the value already stored (uniqueness, immutability)
        must not fire on an update that merely echoes it back."""
        stored = FakeWithRename.objects.create(label=FORBIDDEN_VALUE)
        patch(FakeWithRename.objects.get(pk=stored.pk), {"name": FORBIDDEN_VALUE})

    def test_changed_value_is_still_checked_on_update(self) -> None:
        stored = FakeWithRename.objects.create(label="a fine label")
        with pytest.raises(FieldValidationError):
            patch(FakeWithRename.objects.get(pk=stored.pk), {"name": FORBIDDEN_VALUE})


class CrossFieldCheckTest(PytestOnlyDBTestCase):
    """A check sees the object with every field of the payload written, whatever the
    order of the keys in the payload."""

    def test_other_field_is_written_before_the_check(self) -> None:
        for payload in [{"code": "x", "kind": "coded"}, {"kind": "coded", "code": "x"}]:
            assert patch(FakeWithCrossFieldCheck(), payload).code == "x"

    def test_other_field_value_is_checked(self) -> None:
        for payload in [{"code": "x", "kind": "plain"}, {"kind": "plain", "code": "x"}]:
            with pytest.raises(FieldValidationError):
                patch(FakeWithCrossFieldCheck(), payload)


class PatchBlankStringTest(PytestOnlyDBTestCase):
    def test_blank_string_is_stored_as_none(self) -> None:
        """A string field only made of whitespace holds no value, so `required=True`
        rejects it at save() instead of storing spaces."""
        for value in ["", "   ", "\n\t "]:
            assert patch(Fake(), {"title": value}).title is None

    def test_surrounding_whitespace_is_kept(self) -> None:
        """Only fully blank strings are emptied: the value itself is never trimmed."""
        assert patch(Fake(), {"title": "  a title  "}).title == "  a title  "


class HrefFieldTest(PytestOnlyDBTestCase):
    def test_href_total_and_extra(self, app) -> None:
        """`href_total` provides the link total (instead of len(value)) and
        `href_extra` merges extra keys into the link object."""
        obj = FakeWithHref(things=["a", "b"], things_total=42, things_by_kind={"x": 2})
        with app.test_request_context("/"):
            link = marshal(obj, FakeWithHref.__read_fields__)["things"]
        assert link["rel"] == "subsection"
        assert link["type"] == "GET"
        # total comes from things_total (42), NOT len(things) (2).
        assert link["total"] == 42
        assert link["by_kind"] == {"x": 2}

    def test_href_total_defaults_to_len(self, app) -> None:
        """Without `href_total`, the link total falls back to len(value)."""
        obj = FakeWithHrefFallback(things=["a", "b", "c"])
        with app.test_request_context("/"):
            link = marshal(obj, FakeWithHrefFallback.__read_fields__)["things"]
        assert link["total"] == 3


class GenericReferenceFieldTest(PytestOnlyDBTestCase):
    def test_nested_fields_is_honoured_without_choices(self, app) -> None:
        """`choices` restricts the referenced classes, `nested_fields` describes how the
        reference is serialized: the two are independent. Reading a reference through the
        default `LazyReference` model raises on the resolved document a
        `GenericReferenceField` stores, so ignoring `nested_fields` here is a 500."""
        organization = OrganizationFactory()
        obj = FakeWithGenericReference(subject=organization)

        with app.test_request_context("/"):
            subject = marshal(obj, FakeWithGenericReference.__read_fields__)["subject"]

        assert subject == {"class": "Organization", "id": str(organization.id)}

    def test_write_field_takes_a_class_and_id_reference(self) -> None:
        """Writing stays keyed on `{class, id}` whatever the read model is."""
        organization = OrganizationFactory()
        obj = patch(
            FakeWithGenericReference(),
            {"subject": {"class": "Organization", "id": str(organization.id)}},
        )
        assert obj.subject == organization

    @pytest.mark.parametrize("operators", [{"$where": "return true"}, {"$ne": "nope"}, {"$gt": ""}])
    def test_write_field_rejects_mongo_operators_as_id(self, operators: dict) -> None:
        """An id made of Mongo operators would select an arbitrary document instead of
        the requested one. MongoEngine catches it on an `ObjectId` primary key, but
        `License.id` is a `StringField`, so the operators would reach the database."""
        License(id="fr-lo", title="Licence Ouverte").save()

        with pytest.raises(FieldValidationError):
            patch(FakeWithGenericReference(), {"subject": {"class": "License", "id": operators}})

    @pytest.mark.parametrize("param", ["reference", "lazy_reference"])
    def test_filters_on_the_referenced_id(self, app, param: str) -> None:
        """A generic reference is stored as `{_cls, _ref}`: the filter matches the id of
        `_ref`, and the `choices` (classes) are not taken as the parameter's values."""
        organization = OrganizationFactory()
        matching = FakeWithFilterableGenericReferences(**{param: organization}).save()
        FakeWithFilterableGenericReferences(**{param: UserFactory()}).save()

        with app.test_request_context("/foobar", query_string={param: str(organization.id)}):
            results = FakeWithFilterableGenericReferences.apply_sort_filters(
                FakeWithFilterableGenericReferences.objects
            )
            assert list(results) == [matching]

    @pytest.mark.parametrize("param", ["reference", "lazy_reference"])
    def test_filter_rejects_a_malformed_id(self, app, param: str) -> None:
        with (
            app.test_request_context("/foobar", query_string={param: "organization:42"}),
            pytest.raises(BadRequest),
        ):
            FakeWithFilterableGenericReferences.apply_sort_filters(
                FakeWithFilterableGenericReferences.objects
            )


class RenameFieldTest(PytestOnlyDBTestCase):
    def test_read_fields_use_the_api_key(self) -> None:
        """Renamed fields are exposed under their API key, and their Python attribute
        name disappears from the read model."""
        read_fields = FakeWithRename.__read_fields__
        assert {"name", "since", "picture", "api_url"}.issubset(read_fields.keys())
        for attribute in ["label", "created_at", "image", "uri"]:
            assert attribute not in read_fields

    def test_read_field_resolves_the_python_attribute(self, app) -> None:
        """Without an explicit `attribute`, flask-restx would look the value up under the
        renamed key on the document and marshal null."""
        obj = FakeWithRename(label="a label")
        with app.test_request_context("/"):
            assert marshal(obj, FakeWithRename.__read_fields__)["name"] == "a label"

    def test_thumbnail_does_not_overwrite_its_image_field(self) -> None:
        """An image field yields a thumbnail alongside it: the thumbnail must derive its
        own API key from the rename instead of inheriting it and taking its place."""
        read_fields = FakeWithRename.__read_fields__
        assert "picture" in read_fields
        assert "picture_thumbnail" in read_fields
        assert "image_thumbnail" not in read_fields

    def test_image_field_without_thumbnails_has_no_thumbnail_api_field(self) -> None:
        """No model thumbnails and no thumbnail_info: no `<key>_thumbnail` key,
        which would only duplicate the main image URL."""
        read_fields = FakeImageWithoutThumbnails.__read_fields__
        assert "image" in read_fields
        assert "image_thumbnail" not in read_fields

    def test_image_field_with_thumbnail_info_keeps_thumbnail_api_field(self) -> None:
        """thumbnail_info alone (no model thumbnails) still yields the key —
        this is the Fake/FakeWithRename configuration."""
        read_fields = Fake.__read_fields__
        assert "image_thumbnail" in read_fields

    def test_write_fields_use_the_api_key(self) -> None:
        """A writable renamed field is accepted under its API key. A readonly one is not
        writable at all, whatever the key."""
        write_fields = FakeWithRename.__write_fields__
        assert "name" in write_fields
        assert "label" not in write_fields
        assert "since" not in write_fields
        assert "created_at" not in write_fields

    def test_patch_assigns_the_python_attribute(self) -> None:
        """The payload is keyed on the API name, the assignment targets the attribute."""
        obj = patch(FakeWithRename(), {"name": "a label"})
        assert obj.label == "a label"

    def test_patch_ignores_a_renamed_readonly_field(self) -> None:
        created_at = datetime(2026, 1, 1, tzinfo=UTC)
        obj = patch(FakeWithRename(created_at=created_at), {"since": datetime(2026, 6, 1)})
        assert obj.created_at == created_at

    def test_check_error_is_keyed_on_the_api_key(self) -> None:
        """The error must name the key the caller sent, otherwise the client cannot map
        it back to the field of its payload."""
        with pytest.raises(FieldValidationError) as excinfo:
            patch(FakeWithRename(), {"name": FORBIDDEN_VALUE})
        assert excinfo.value.field == "name"
        assert "name" in excinfo.value.errors

    def test_reverse_mapping_only_holds_writable_fields(self) -> None:
        """`patch()` reads the mapping after finding the key in `__write_fields__`, so
        an entry for anything else could never be reached."""
        assert FakeWithRename.__api_key_to_attribute__ == {"name": "label"}


class VisibleIfFieldTest(PytestOnlyDBTestCase):
    def test_fields_are_read_when_visible(self, app) -> None:
        obj = FakeWithVisibleIf(shown=True, secret="a secret", renamed_secret="another")
        with app.test_request_context("/"):
            data = marshal(obj, FakeWithVisibleIf.__read_fields__)
        assert (data["secret"], data["alias"], data["computed"]) == (
            "a secret",
            "another",
            "computed",
        )

    def test_fields_read_none_when_hidden(self, app) -> None:
        """The keys stay, so the shape of the payload does not depend on the reader."""
        obj = FakeWithVisibleIf(shown=False, secret="a secret", renamed_secret="another")
        with app.test_request_context("/"):
            data = marshal(obj, FakeWithVisibleIf.__read_fields__)
        assert (data["secret"], data["alias"], data["computed"]) == (None, None, None)

    def test_it_is_refused_with_full_object(self) -> None:
        """The full object would be read past the predicate."""
        with pytest.raises(ValueError, match="visible_if"):

            @generate_fields()
            class FakeWithHiddenFullObject(Document):
                license = field(
                    ReferenceField(License), full_object=True, visible_if=lambda o: False
                )

    def test_a_hidden_getter_is_not_called(self, app) -> None:
        FakeWithVisibleIf.computed_calls = 0
        with app.test_request_context("/"):
            marshal(FakeWithVisibleIf(shown=False), FakeWithVisibleIf.__read_fields__)
        assert FakeWithVisibleIf.computed_calls == 0


class ListAttributeFieldTest(PytestOnlyDBTestCase):
    def test_list_attribute_is_resolved_on_the_document(self, app) -> None:
        """`attribute` on a list points to a property of the document, and the items are
        still serialized in full: it must not be propagated to the inner field, or each
        item would look that attribute up on itself and marshal to null."""
        obj = FakeWithFilteredList(
            embeddeds=[
                FakeEmbedded(title="shown", description="a description", status="active"),
                FakeEmbedded(title="filtered out", description="a description", status="inactive"),
            ]
        )
        with app.test_request_context("/"):
            embeddeds = marshal(obj, FakeWithFilteredList.__read_fields__)["embeddeds"]
        assert len(embeddeds) == 1
        assert embeddeds[0]["title"] == "shown"
        assert embeddeds[0]["description"] == "a description"

    def test_untyped_list_keeps_heterogeneous_values(self, app) -> None:
        """An untyped `ListField()` has no inner field: its values go through as-is."""
        obj = FakeWithUntypedList(things=["a string", 42, {"a-key": "a-value"}])
        with app.test_request_context("/"):
            things = marshal(obj, FakeWithUntypedList.__read_fields__)["things"]
        assert things == ["a string", 42, {"a-key": "a-value"}]


class PolymorphicDocumentTest(PytestOnlyDBTestCase):
    def marshal_page(self, app, mask=None, **query_string) -> dict:
        with app.test_request_context("/", query_string=query_string):
            page = FakeShape.apply_pagination(FakeShape.apply_sort_filters(FakeShape.objects))
            return marshal(page, FakeShape.__page_fields__, mask=mask)

    def test_page_items_use_their_concrete_fields(self, app) -> None:
        FakeCircle(name="c", radius=2).save()
        FakeSquare(name="s", side=3).save()
        FakeRightTriangle(name="r").save()
        page = self.marshal_page(app)
        by_name = {item["name"]: item for item in page["data"]}
        assert by_name == {
            "c": {"id": ANY, "name": "c", "radius": 2.0, "class": "FakeCircle"},
            "s": {"id": ANY, "name": "s", "side": 3.0, "class": "FakeSquare"},
            "r": {"id": ANY, "name": "r", "class": "FakeRightTriangle"},
        }

    def test_base_instance_has_the_class_key(self, app) -> None:
        FakeShape(name="b").save()
        page = self.marshal_page(app)
        assert page["data"] == [{"id": ANY, "name": "b", "class": "FakeShape"}]

    def test_undecorated_subclass_is_refused(self, app) -> None:
        FakeTriangle(name="t").save()
        with pytest.raises(ValueError, match="Unknown class: FakeTriangle"):
            self.marshal_page(app)

    def test_marshalling_twice_keeps_dispatching(self, app) -> None:
        """The page model is deep-copied when resolved: the copy must keep dispatching."""
        FakeCircle(name="c", radius=2).save()
        self.marshal_page(app)
        page = self.marshal_page(app)
        assert page["data"][0]["radius"] == 2.0
        item_field = FakeShape.__page_fields__.resolved["data"].container
        assert set(item_field.mapping) == {FakeShape, FakeCircle, FakeSquare, FakeRightTriangle}

    def test_mapping_holds_the_root_and_every_decorated_subclass(self) -> None:
        assert FakeShape.__polymorphic_mapping__ == {
            FakeShape: FakeShape.__read_fields__,
            FakeCircle: FakeCircle.__read_fields__,
            FakeSquare: FakeSquare.__read_fields__,
            FakeRightTriangle: FakeRightTriangle.__read_fields__,
        }
        assert FakeTriangle not in FakeShape.__polymorphic_mapping__
        assert "FakeShape (read)" in FakeRightTriangle.__read_fields__.ancestors

    def test_decorated_subclass_of_a_decorated_subclass_is_refused(self) -> None:
        deeper = type("FakeColoredCircle", (FakeCircle,), {"color": field(StringField())})
        with pytest.raises(ValueError, match="only one level of decorated subclasses"):
            generate_fields()(deeper)
        assert deeper not in FakeShape.__polymorphic_mapping__

    def test_subclass_model_holds_only_its_own_fields(self) -> None:
        assert set(FakeCircle.__read_fields__) == {"radius"}
        assert set(FakeCircle.__read_fields__.resolved) == {"id", "name", "class", "radius"}
        assert set(FakeRightTriangle.__read_fields__) == set()

    def test_subclass_registered_after_the_page_was_resolved(self, app) -> None:
        """A page resolved before a subclass is decorated must not keep the stale mapping."""
        FakeShape.__page_fields__.resolved  # noqa: B018 - populate the caches
        FakeShape.__read_fields__["class"].__schema__  # noqa: B018
        late = type("FakeHexagon", (FakeShape,), {"sides": field(FloatField())})
        try:
            generate_fields()(late)
            late(name="h", sides=6).save()
            page = self.marshal_page(app)
            assert page["data"] == [{"id": ANY, "name": "h", "sides": 6.0, "class": "FakeHexagon"}]
            class_schema = FakeShape.__read_fields__.__schema__["properties"]["class"]
            assert "FakeHexagon" in class_schema["enum"]
        finally:
            del FakeShape.__polymorphic_mapping__[late]
            rebuild_polymorphic_page(FakeShape)
            classes_by_parents[FakeShape].discard(late)
            for name in ("read", "write"):
                api.models.pop(f"FakeHexagon ({name})", None)
            for name in ("FakeHexagonReference", "FakeHexagonPage"):
                api.models.pop(name, None)

    def test_mask_with_a_subclass_only_key_on_a_mixed_page(self, app) -> None:
        FakeCircle(name="c", radius=2).save()
        FakeSquare(name="s", side=3).save()
        page = self.marshal_page(app, mask="data{name,radius}")
        by_name = {item["name"]: item for item in page["data"]}
        assert by_name == {"c": {"name": "c", "radius": 2.0}, "s": {"name": "s"}}

    def test_swagger_registers_a_model_per_concrete_class(self, app) -> None:
        swagger = Swagger(api)
        swagger.register_model(FakeShape.__page_fields__)
        assert {
            "FakeShape (read)",
            "FakeCircle (read)",
            "FakeSquare (read)",
            "FakeRightTriangle (read)",
        } <= set(swagger._registered_models)
        assert FakeCircle.__read_fields__.__schema__["allOf"][0] == {
            "$ref": "#/definitions/FakeShape (read)"
        }

    def test_swagger_lists_the_class_values(self) -> None:
        class_schema = FakeShape.__read_fields__.__schema__["properties"]["class"]
        assert class_schema["enum"] == [
            "FakeCircle",
            "FakeRightTriangle",
            "FakeSquare",
        ]

    def test_page_items_reference_the_root_model(self) -> None:
        item_field = FakeShape.__page_fields__["data"].container
        assert item_field.__schema__["$ref"] == "#/definitions/FakeShape (read)"

    def test_parent_filters_apply_to_every_subclass(self, app) -> None:
        FakeCircle(name="c", radius=2).save()
        FakeSquare(name="s", side=3).save()
        FakeRightTriangle(name="r").save()
        filtered = self.marshal_page(app, name="c")
        assert [item["class"] for item in filtered["data"]] == ["FakeCircle"]
        unfiltered = self.marshal_page(app)
        assert sorted(item["class"] for item in unfiltered["data"]) == [
            "FakeCircle",
            "FakeRightTriangle",
            "FakeSquare",
        ]

    def test_inheritance_without_the_flag_is_not_polymorphic(self) -> None:
        assert "class" not in FakeInheritable.__read_fields__
        assert not hasattr(FakeInheritable, "__polymorphic_root__")

    @pytest.mark.parametrize(
        "mask_kwarg",
        [
            {"read_mask_exclude": ["name"]},
            {"page_mask_exclude": ["name"]},
            {"page_mask": "name"},
        ],
    )
    def test_masks_are_refused_on_polymorphic_classes(self, mask_kwarg) -> None:
        flagged_root = type(
            "MaskedRoot",
            (Document,),
            {"meta": {"collection": "masked_root_api_fields", "allow_inheritance": True}},
        )
        with pytest.raises(ValueError, match="not supported on polymorphic classes"):
            generate_fields(polymorphic=True, **mask_kwarg)(flagged_root)

        inheriting = type("MaskedCircle", (FakeShape,), {})
        with pytest.raises(ValueError, match="not supported on polymorphic classes"):
            generate_fields(**mask_kwarg)(inheriting)
        assert inheriting not in FakeShape.__polymorphic_mapping__

    def test_redefined_field_is_refused(self) -> None:
        """flask-restx resolves the parent's field over the subclass's: refuse the redefinition."""
        redefining = type(
            "RedefiningShape",
            (FakeShape,),
            {"name": field(IntField())},
        )
        with pytest.raises(ValueError, match="`name` redefines a field of FakeShape"):
            generate_fields()(redefining)
        assert redefining not in FakeShape.__polymorphic_mapping__

    def test_undecorated_field_override_is_refused(self) -> None:
        redefining = type("PlainRedefiningShape", (FakeShape,), {"name": IntField()})
        with pytest.raises(ValueError, match="`name` redefines a field of FakeShape"):
            generate_fields()(redefining)
        assert redefining not in FakeShape.__polymorphic_mapping__

    @pytest.mark.parametrize("api_key", ["name", "class"])
    @pytest.mark.parametrize("info", [{}, {"attribute": "name"}], ids=["own", "root-attribute"])
    def test_field_renamed_to_a_root_key_is_refused(self, api_key, info) -> None:
        renaming = type(
            f"Renaming{api_key.title()}{len(info)}Shape",
            (FakeShape,),
            {"nickname": field(StringField(), rename=api_key, **info)},
        )
        with pytest.raises(ValueError, match=f"`nickname` is exposed as `{api_key}`"):
            generate_fields()(renaming)
        assert renaming not in FakeShape.__polymorphic_mapping__

    def test_subclass_may_override_the_attribute_a_root_field_reads(self) -> None:
        root = generate_fields(polymorphic=True)(
            type(
                "AttributeRoot",
                (Document,),
                {
                    "label": field(StringField(), readonly=True, attribute="display_label"),
                    "display_label": property(lambda self: "root"),
                    "meta": {"collection": "attribute_root_api_fields", "allow_inheritance": True},
                },
            )
        )
        child = generate_fields()(
            type("AttributeChild", (root,), {"display_label": property(lambda self: "child")})
        )
        assert marshal(child(), child.__read_fields__)["label"] == "child"

    def test_thumbnail_exposed_as_a_root_key_is_refused(self) -> None:
        root = generate_fields(polymorphic=True)(
            type(
                "ThumbnailRoot",
                (Document,),
                {
                    "logo_thumbnail": field(StringField()),
                    "meta": {"collection": "thumbnail_root_api_fields", "allow_inheritance": True},
                },
            )
        )
        child = type(
            "ThumbnailChild",
            (root,),
            {
                "logo": field(
                    ImageField(fs=images, basename=default_image_basename),
                    readonly=True,
                    thumbnail_info={"size": BIGGEST_IMAGE_SIZE},
                )
            },
        )
        with pytest.raises(ValueError, match="`logo` is exposed as `logo_thumbnail`"):
            generate_fields()(child)

    def test_subclass_outside_the_root_collection_is_refused(self) -> None:
        # `Owned.meta` replaces the root's for its subclasses: they get their own collection.
        root = generate_fields(polymorphic=True)(
            type(
                "OwnedRoot",
                (Owned, Document),
                {
                    "name": field(StringField()),
                    "meta": {"collection": "owned_root_api_fields", "allow_inheritance": True},
                },
            )
        )
        child = type("OwnedChild", (root,), {})
        with pytest.raises(ValueError, match="not in `owned_root_api_fields`"):
            generate_fields()(child)
        assert child not in root.__polymorphic_mapping__

    def test_a_reused_decorator_copies_its_lists(self) -> None:
        sorts = [{"key": "extra", "value": "extra"}]
        decorator = generate_fields(additional_sorts=sorts)
        decorated = [
            decorator(
                type(
                    f"SortedDoc{name.title()}",
                    (Document,),
                    {
                        name: field(StringField(), sortable=True),
                        "meta": {"collection": f"sorted_doc_{name}_api_fields"},
                    },
                )
            )
            for name in ("a", "b")
        ]
        assert sorts == [{"key": "extra", "value": "extra"}]
        sort_choices = next(
            arg.choices for arg in decorated[1].__index_parser__.args if arg.name == "sort"
        )
        assert "a" not in sort_choices and "-a" not in sort_choices

    def test_a_reused_decorator_makes_each_class_polymorphic(self) -> None:
        decorator = generate_fields(polymorphic=True)
        roots = [
            decorator(
                type(
                    f"ReusedRoot{index}",
                    (Document,),
                    {
                        "name": field(StringField()),
                        "meta": {
                            "collection": f"reused_root_{index}_api_fields",
                            "allow_inheritance": True,
                        },
                    },
                )
            )
            for index in range(2)
        ]
        assert all(root.__polymorphic_root__ is root for root in roots)

    def test_root_field_renamed_to_class_is_refused(self) -> None:
        root = type(
            "ClassKeyRoot",
            (Document,),
            {
                "kind": field(StringField(), rename="class"),
                "meta": {"collection": "class_key_root_api_fields", "allow_inheritance": True},
            },
        )
        with pytest.raises(ValueError, match="`class` is the key of the concrete class"):
            generate_fields(polymorphic=True)(root)

    def test_field_added_to_the_root_model_after_a_subclass_is_served(self) -> None:
        """Decorating a subclass must not freeze a copy of the root's model."""
        root = type(
            "GrowingRoot",
            (Document,),
            {
                "name": field(StringField()),
                "meta": {"collection": "growing_root_api_fields", "allow_inheritance": True},
            },
        )
        root = generate_fields(polymorphic=True)(root)
        child = generate_fields()(type("GrowingChild", (root,), {}))
        root.__read_fields__["extra"] = restx_fields.String(attribute=lambda obj: "added")
        assert marshal(child(name="c"), child.__read_fields__)["extra"] == "added"

    def test_overridden_getter_is_refused(self) -> None:
        class GetterRoot(Document):
            meta = {"collection": "getter_root_api_fields", "allow_inheritance": True}

            @field()
            def label(self) -> str:
                return "root"

        GetterRoot = generate_fields(polymorphic=True)(GetterRoot)

        class GetterChild(GetterRoot):
            @field()
            def label(self) -> str:
                return "child"

        with pytest.raises(ValueError, match="`label` redefines a field of GetterRoot"):
            generate_fields()(GetterChild)
        assert GetterChild not in GetterRoot.__polymorphic_mapping__

    def test_undecorated_getter_override_is_refused(self) -> None:
        class PlainRoot(Document):
            meta = {"collection": "plain_root_api_fields", "allow_inheritance": True}

            @field()
            def kind_label(self) -> str:
                return "root"

        PlainRoot = generate_fields(polymorphic=True)(PlainRoot)

        class PlainChild(PlainRoot):
            def kind_label(self) -> str:
                return "child"

        with pytest.raises(ValueError, match="`kind_label` redefines a field of PlainRoot"):
            generate_fields()(PlainChild)
        assert PlainChild not in PlainRoot.__polymorphic_mapping__

    def test_nested_polymorphic_root_is_refused(self) -> None:
        nested = type("NestedRoot", (FakeShape,), {})
        with pytest.raises(ValueError, match="polymorphic=True on a subclass of"):
            generate_fields(polymorphic=True)(nested)
        assert nested not in FakeShape.__polymorphic_mapping__

    def test_flag_needs_a_document_with_inheritance(self) -> None:
        no_inheritance = type(
            "NoInheritance", (Document,), {"meta": {"collection": "no_inheritance_api_fields"}}
        )
        with pytest.raises(ValueError, match="polymorphic=True needs a Document"):
            generate_fields(polymorphic=True)(no_inheritance)

    def test_patch_ignores_the_same_class(self) -> None:
        circle = patch(FakeCircle(), {"class": "FakeCircle", "name": "c", "radius": 1})
        assert circle.radius == 1

    @pytest.mark.parametrize("value", ["FakeSquare", None])
    def test_patch_refuses_another_class(self, value) -> None:
        circle = FakeCircle(name="c")
        with pytest.raises(FieldValidationError) as error:
            patch(circle, {"class": value, "name": "x"})
        assert error.value.field == "class"
        assert str(error.value) == "`class` cannot be changed"
        assert circle.name == "c"

    def test_patch_ignores_class_on_non_polymorphic_documents(self) -> None:
        patch(Fake(), {"class": "Other", "title": "t"})

    @pytest.mark.parametrize("expected", [FakeCircle, FakeSquare, FakeRightTriangle])
    def test_get_polymorphic_class(self, expected) -> None:
        assert get_polymorphic_class(FakeShape, expected.__name__) is expected

    @pytest.mark.parametrize("name", [None, "FakeTriangle", "FakeShape", "Dataset", 3, {}])
    def test_get_polymorphic_class_refuses_a_name_outside_the_enum(self, name) -> None:
        with pytest.raises(FieldValidationError) as error:
            get_polymorphic_class(FakeShape, name)
        assert error.value.field == "class"
        assert str(error.value) == (
            "`class` must be one of ['FakeCircle', 'FakeRightTriangle', 'FakeSquare']"
        )

    @pytest.mark.parametrize("root", [FakeCircle, Fake])
    def test_get_polymorphic_class_refuses_a_class_that_is_not_a_root(self, root) -> None:
        with pytest.raises(ValueError, match=f"{root.__name__} is not a polymorphic root"):
            get_polymorphic_class(root, "FakeShape")
