from datetime import UTC, datetime
from enum import Enum

import factory
import mongoengine
import pytest
from flask_restx import marshal
from flask_restx.reqparse import Argument, RequestParser
from flask_storage.mongo import ImageField
from mongoengine import PULL, EmbeddedDocument
from mongoengine.fields import (
    BooleanField,
    DateTimeField,
    DictField,
    EmbeddedDocumentField,
    EmbeddedDocumentListField,
    EnumField,
    FloatField,
    GenericEmbeddedDocumentField,
    IntField,
    ListField,
    ReferenceField,
    StringField,
)
from werkzeug.exceptions import BadRequest

from udata.api import api
from udata.api_fields import (
    convert_db_to_field,
    field,
    generate_fields,
    patch,
    patch_and_save,
    required_if,
)
from udata.core.dataset.api_fields import dataset_fields
from udata.core.dataset.factories import LicenseFactory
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


@generate_fields()
class FakeShape(EmbeddedDocument):
    meta = {"allow_inheritance": True}


@generate_fields(api_name="Circle")
class FakeCircleShape(FakeShape):
    radius = field(IntField())


@generate_fields()
class FakeSquareShape(FakeShape):
    side = field(IntField())


@generate_fields()
class FakeWithGenericShapes(Document):
    shape = field(
        GenericEmbeddedDocumentField(choices=[FakeCircleShape, FakeSquareShape]), generic=True
    )
    shapes = field(EmbeddedDocumentListField(FakeShape), generic=True)

    meta = {"collection": "fake_with_generic_shapes_api_fields"}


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

    def test_absent_field_is_checked_on_creation(self) -> None:
        """Leaving a field out of a creation writes its default all the same."""
        with pytest.raises(FieldValidationError):
            patch(FakeWithDefaultRejectingCheck(), {})

    def test_absent_field_is_not_checked_on_update(self) -> None:
        stored = FakeWithRename.objects.create(label=FORBIDDEN_VALUE)
        assert patch(FakeWithRename.objects.get(pk=stored.pk), {}).label == FORBIDDEN_VALUE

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


class FakeKind(Enum):
    FIRST = "first"
    SECOND = "second"


@generate_fields()
class FakeWithTypedFields(EmbeddedDocument):
    kind = field(EnumField(FakeKind))
    name = field(StringField())
    flag = field(BooleanField())
    license = field(ReferenceField(License))
    licenses = field(ListField(ReferenceField(License)))
    embedded = field(EmbeddedDocumentField(FakeEmbedded))


class PatchInputTypesTest(PytestOnlyDBTestCase):
    """A value of the wrong type is refused by `patch()`, before `clean()` or a pre-save
    signal reads it and fails as a 500."""

    def test_enum_value_is_cast(self) -> None:
        assert patch(FakeWithTypedFields(), {"kind": "first"}).kind is FakeKind.FIRST

    def test_invalid_or_empty_enum_value_is_refused(self) -> None:
        for value in ("unknown", ""):
            with pytest.raises(FieldValidationError) as error:
                patch(FakeWithTypedFields(), {"kind": value})
            assert "first, second" in error.value.message

    def test_non_string_value_for_a_string_field_is_refused(self) -> None:
        for value in (123, ["x"], {"a": 1}):
            with pytest.raises(FieldValidationError):
                patch(FakeWithTypedFields(), {"name": value})

    def test_falsy_non_object_value_for_an_embedded_document_is_refused(self) -> None:
        for value in ("", 0, []):
            with pytest.raises(FieldValidationError):
                patch(FakeWithTypedFields(), {"embedded": value})

    def test_empty_object_for_an_embedded_document_is_left_to_the_validation(self) -> None:
        """As before `patch()` read the types: `{}` is not an empty document of defaults."""
        obj = patch(FakeWithTypedFields(), {"embedded": {}})
        with pytest.raises(mongoengine.ValidationError, match="Invalid embedded document"):
            obj.validate()

    def test_non_list_value_for_a_list_of_references_is_refused(self) -> None:
        for value in ("an-id", "", 0, False, {}):
            with pytest.raises(FieldValidationError):
                patch(FakeWithTypedFields(), {"licenses": value})

    def test_null_list_of_references_is_empty(self) -> None:
        assert patch(FakeWithTypedFields(), {"licenses": None}).licenses == []

    def test_blank_reference_is_refused(self) -> None:
        """`null` removes a reference, `""` names none."""
        with pytest.raises(FieldValidationError):
            patch(FakeWithTypedFields(license=LicenseFactory()), {"license": ""})

    def test_zero_one_true_and_false_are_read_as_booleans(self) -> None:
        for value, expected in ((1, True), (0, False), ("true", True), ("FALSE", False)):
            assert patch(FakeWithTypedFields(), {"flag": value}).flag is expected

    def test_other_boolean_values_are_left_to_the_validation(self) -> None:
        for value in (2, "1", "", "yes"):
            assert patch(FakeWithTypedFields(), {"flag": value}).flag == value


@generate_fields()
class FakePart(EmbeddedDocument):
    first = field(StringField())
    second = field(StringField())
    status = field(StringField(choices=["valid"]))


@generate_fields()
class FakeWithPartialEmbedded(EmbeddedDocument):
    partial = field(EmbeddedDocumentField(FakePart), partial=True)
    whole = field(EmbeddedDocumentField(FakePart))


class PatchPartialEmbeddedTest(PytestOnlyDBTestCase):
    def stored(self) -> FakeWithPartialEmbedded:
        return FakeWithPartialEmbedded(
            partial=FakePart(first="a", second="b"), whole=FakePart(first="a", second="b")
        )

    def test_partial_embedded_keeps_the_keys_left_out(self) -> None:
        obj = patch(self.stored(), {"partial": {"first": "c"}, "whole": {"first": "c"}})
        assert (obj.partial.first, obj.partial.second) == ("c", "b")
        assert (obj.whole.first, obj.whole.second) == ("c", None)

    def test_empty_object_leaves_a_partial_embedded_as_it_is(self) -> None:
        obj = patch(self.stored(), {"partial": {}})
        assert (obj.partial.first, obj.partial.second) == ("a", "b")

    def test_null_removes_a_partial_embedded(self) -> None:
        assert patch(self.stored(), {"partial": None}).partial is None

    def test_empty_object_leaves_a_missing_partial_embedded_missing(self) -> None:
        assert patch(FakeWithPartialEmbedded(), {"partial": {}}).partial is None

    def test_partial_embedded_without_stored_value_is_created(self) -> None:
        obj = patch(FakeWithPartialEmbedded(), {"partial": {"first": "c"}})
        assert (obj.partial.first, obj.partial.second) == ("c", None)

    def test_stored_embedded_is_not_changed_when_the_patch_fails(self) -> None:
        stored = self.stored()
        part = stored.partial
        with pytest.raises(FieldValidationError):
            patch(stored, {"partial": {"first": "c", "status": "invalid"}})
        assert (part.first, part.second) == ("a", "b")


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


class ListMaxItemsTest:
    def test_a_capped_list_documents_its_cap_as_max_items(self) -> None:
        read, write = convert_db_to_field("tags", ListField(StringField(), max_length=3), {})
        assert read.__schema__["maxItems"] == write.__schema__["maxItems"] == 3

    def test_an_uncapped_list_documents_no_max_items(self) -> None:
        read, write = convert_db_to_field("tags", ListField(StringField()), {})
        assert "maxItems" not in read.__schema__
        assert "maxItems" not in write.__schema__


class GenericApiNameTest(PytestOnlyDBTestCase):
    def test_a_choice_reads_under_its_api_name(self, app) -> None:
        obj = FakeWithGenericShapes(shape=FakeCircleShape(radius=2))
        with app.test_request_context("/"):
            data = marshal(obj, FakeWithGenericShapes.__read_fields__)
        assert data["shape"] == {"class": "Circle", "radius": 2}
        assert obj.to_mongo()["shape"]["_cls"] == "FakeCircleShape"

    def test_a_choice_without_api_name_reads_under_its_class_name(self, app) -> None:
        obj = FakeWithGenericShapes(shape=FakeSquareShape(side=3))
        with app.test_request_context("/"):
            data = marshal(obj, FakeWithGenericShapes.__read_fields__)
        assert data["shape"] == {"class": "FakeSquareShape", "side": 3}

    def test_a_choice_is_written_by_its_api_name(self) -> None:
        obj = patch(FakeWithGenericShapes(), {"shape": {"class": "Circle", "radius": 4}})
        assert isinstance(obj.shape, FakeCircleShape)
        assert obj.shape.radius == 4

    def test_a_named_choice_documents_its_name_under_the_generic_key(self) -> None:
        for model in FakeCircleShape.__read_fields__, FakeCircleShape.__write_fields__:
            schema = model.__schema__
            assert schema["properties"]["class"]["enum"] == ["Circle"]
            assert "class" in schema["required"]

    def test_a_named_choice_reads_its_name_marshalled_on_its_own(self, app) -> None:
        with app.test_request_context("/"):
            data = marshal(FakeCircleShape(radius=2), FakeCircleShape.__read_fields__)
        assert data == {"class": "Circle", "radius": 2}

    def test_the_mongo_class_name_of_a_named_choice_is_refused(self) -> None:
        with pytest.raises(FieldValidationError, match="Circle"):
            patch(FakeWithGenericShapes(), {"shape": {"class": "FakeCircleShape", "radius": 4}})

    def test_an_unknown_name_is_refused(self) -> None:
        with pytest.raises(FieldValidationError, match="must be one of"):
            patch(FakeWithGenericShapes(), {"shape": {"class": "Triangle"}})

    def test_a_generic_list_reads_and_writes_by_api_name(self, app) -> None:
        obj = patch(
            FakeWithGenericShapes(),
            {"shapes": [{"class": "Circle", "radius": 1}, {"class": "FakeSquareShape", "side": 2}]},
        )
        assert [type(shape) for shape in obj.shapes] == [FakeCircleShape, FakeSquareShape]
        with app.test_request_context("/"):
            data = marshal(obj, FakeWithGenericShapes.__read_fields__)
        assert [shape["class"] for shape in data["shapes"]] == ["Circle", "FakeSquareShape"]

    def test_a_generic_list_refuses_the_mongo_class_name_of_a_named_choice(self) -> None:
        with pytest.raises(FieldValidationError, match="must be one of"):
            patch(FakeWithGenericShapes(), {"shapes": [{"class": "FakeCircleShape"}]})

    def test_two_choices_with_the_same_api_name_raise_at_decoration(self) -> None:
        @generate_fields(api_name="Dot")
        class FakeDot(EmbeddedDocument):
            pass

        @generate_fields(api_name="Dot")
        class FakePoint(EmbeddedDocument):
            pass

        with pytest.raises(ValueError, match="Dot"):

            @generate_fields()
            class FakeWithDuplicateChoices(Document):
                shape = field(
                    GenericEmbeddedDocumentField(choices=[FakeDot, FakePoint]),
                    generic=True,
                )

    def test_an_api_name_taken_by_a_choice_class_name_raises_at_decoration(self) -> None:
        @generate_fields(api_name="FakeSquareShape")
        class FakeLookalike(EmbeddedDocument):
            pass

        with pytest.raises(ValueError, match="FakeSquareShape"):

            @generate_fields()
            class FakeWithLookalikeChoices(Document):
                shape = field(
                    GenericEmbeddedDocumentField(choices=[FakeSquareShape, FakeLookalike]),
                    generic=True,
                )

    def test_a_subclass_taking_a_sibling_api_name_raises_at_its_decoration(self) -> None:
        """The subclasses of a generic list may be declared after the field that lists them."""

        @generate_fields()
        class FakeTile(EmbeddedDocument):
            meta = {"allow_inheritance": True}

        @generate_fields()
        class FakeWithTiles(Document):
            tiles = field(EmbeddedDocumentListField(FakeTile), generic=True)

        @generate_fields(api_name="Tile")
        class FakeRedTile(FakeTile):
            pass

        with pytest.raises(ValueError, match="Tile"):

            @generate_fields(api_name="Tile")
            class FakeBlueTile(FakeTile):
                pass

    def test_a_refused_subclass_does_not_block_a_valid_sibling(self) -> None:
        @generate_fields()
        class FakeBrick(EmbeddedDocument):
            meta = {"allow_inheritance": True}

        @generate_fields()
        class FakeWithBricks(Document):
            bricks = field(EmbeddedDocumentListField(FakeBrick), generic=True)

        @generate_fields(api_name="Brick")
        class FakeRedBrick(FakeBrick):
            pass

        with pytest.raises(ValueError, match="Brick"):

            @generate_fields(api_name="Brick")
            class FakeBlueBrick(FakeBrick):
                pass

        @generate_fields(api_name="GreenBrick")
        class FakeGreenBrick(FakeBrick):
            pass

    def test_a_choice_named_by_string_raises_when_decorated_after_its_field(self) -> None:
        @generate_fields()
        class FakeWithLateChoice(Document):
            shape = field(
                GenericEmbeddedDocumentField(choices=[FakeSquareShape, "FakeLateShape"]),
                generic=True,
            )

        with pytest.raises(ValueError, match="FakeSquareShape"):

            @generate_fields(api_name="FakeSquareShape")
            class FakeLateShape(EmbeddedDocument):
                pass

    @pytest.mark.parametrize(
        "reference_field",
        [mongoengine.fields.GenericReferenceField, mongoengine.fields.GenericLazyReferenceField],
    )
    def test_an_api_name_on_a_reference_choice_raises_at_decoration(self, reference_field) -> None:
        """References are read and written by class name (`LazyReference`, `db.resolve_model`)."""

        @generate_fields(api_name="Named")
        class FakeNamedDocument(Document):
            meta = {"collection": f"fake_named_document_{reference_field.__name__}"}

        with pytest.raises(ValueError, match="reference"):

            @generate_fields()
            class FakeWithNamedReference(Document):
                subject = field(reference_field(choices=[FakeNamedDocument]))

    def test_an_api_name_under_the_cls_key_raises_at_decoration(self) -> None:
        """`_cls` is also what MongoDB stores: an API name there would contradict it."""
        with pytest.raises(ValueError, match="_cls"):

            @generate_fields()
            class FakeWithClsKey(Document):
                shape = field(
                    GenericEmbeddedDocumentField(choices=[FakeCircleShape]),
                    generic=True,
                    generic_key="_cls",
                )

    def test_a_subclass_with_an_api_name_under_the_cls_key_raises_at_its_decoration(
        self,
    ) -> None:
        @generate_fields()
        class FakeChip(EmbeddedDocument):
            meta = {"allow_inheritance": True}

        @generate_fields()
        class FakeWithChips(Document):
            chips = field(EmbeddedDocumentListField(FakeChip), generic=True, generic_key="_cls")

        with pytest.raises(ValueError, match="_cls"):

            @generate_fields(api_name="Chip")
            class FakeGreenChip(FakeChip):
                pass
