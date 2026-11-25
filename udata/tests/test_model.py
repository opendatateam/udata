from copy import copy
from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from mongoengine import EmbeddedDocument
from mongoengine.errors import ValidationError
from mongoengine.fields import (
    BaseField,
    BooleanField,
    DateTimeField,
    EmbeddedDocumentField,
    FloatField,
    IntField,
    StringField,
)
from mongoengine.signals import post_delete, pre_save

from udata.core.activity.models import Activity
from udata.errors import ConfigError
from udata.i18n import _
from udata.models import Dataset
from udata.mongo import build_test_config, db, validate_config
from udata.mongo.datetime_fields import DateField, DateRange, Datetimed
from udata.mongo.document import UDataDocument as Document
from udata.mongo.extras_fields import ExtrasField
from udata.mongo.slug_fields import SlugField, SlugFollow, populate_slug
from udata.mongo.url_field import URLField
from udata.mongo.uuid_fields import AutoUUIDField
from udata.settings import Defaults
from udata.tests.api import PytestOnlyDBTestCase
from udata.tests.helpers import assert_equal_dates, assert_json_equal


class UUIDTester(Document):
    uuid = AutoUUIDField()


class UUIDAsIdTester(Document):
    id = AutoUUIDField(primary_key=True)


class SlugTester(Document):
    title = StringField()
    slug = SlugField(populate_from="title", max_length=1000)
    meta = {
        "allow_inheritance": True,
    }


class SlugUpdateTester(Document):
    title = StringField()
    slug = SlugField(populate_from="title", update=True)


class DateTester(Document):
    a_date = DateField()


class DateRangeTester(Document):
    temporal = EmbeddedDocumentField(DateRange)


class RequiredDateRangeTester(Document):
    temporal = EmbeddedDocumentField(DateRange, required=True)


class DateTesterWithDefault(Document):
    a_date = DateField(default=date.today)


class InheritedSlugTester(SlugTester):
    other = StringField()


class SlugInheritedBase(Document):
    title = StringField()
    slug = SlugField(populate_from="title", update=True, follow=True)
    meta = {"allow_inheritance": True, "collection": "slug_inherited_tester"}


class SlugInheritedChild(SlugInheritedBase):
    pass


class DatetimedTester(Datetimed, Document):
    name = StringField()


class URLTester(Document):
    url = URLField()


class PrivateURLTester(Document):
    url = URLField(private=True)


class AutoUUIDFieldTest(PytestOnlyDBTestCase):
    def test_auto_populate(self):
        """AutoUUIDField should populate itself if not set"""
        obj = UUIDTester()
        assert obj.uuid is not None
        assert isinstance(obj.uuid, UUID)

    def test_do_not_overwrite(self):
        """AutoUUIDField shouldn't populate itself if a value is already set"""
        uuid = uuid4()
        obj = UUIDTester(uuid=uuid)
        assert obj.uuid == uuid

    def test_as_primary_key(self):
        obj = UUIDAsIdTester()
        assert obj.id is not None
        assert isinstance(obj.id, UUID)
        assert obj.pk == obj.id

    def test_query_as_uuid(self):
        obj = UUIDAsIdTester.objects.create()
        assert isinstance(obj.id, UUID)
        assert UUIDAsIdTester.objects.get(id=obj.id) == obj

    def test_query_as_text(self):
        obj = UUIDAsIdTester.objects.create()
        assert UUIDAsIdTester.objects.get(id=str(obj.id)) == obj

    def test_always_an_uuid(self):
        obj = UUIDTester(uuid=str(uuid4()))
        assert isinstance(obj.uuid, UUID)


class SlugFieldTest(PytestOnlyDBTestCase):
    def test_populate_on_pre_save_signal_is_registered(self):
        """populate_on_pre_save signal should be registered"""
        # Read the field without the descriptor, which would register the handler
        field = SlugUpdateTester._fields["slug"]

        def is_registered():
            # Handlers have no sender, so look for this very field's one
            return any(
                getattr(receiver, "__self__", None) is field
                for receiver in pre_save.receivers_for(SlugUpdateTester)
            )

        # It isn't registered on startup
        startup_receivers = copy(pre_save.receivers)
        assert not is_registered()

        tester = SlugUpdateTester.objects.create(title="A Title")

        # It is registered when initializing a new SlugUpdateTester with a SlugField
        assert is_registered()
        assert SlugUpdateTester.slug.pre_save_connected
        assert tester.slug == "a-title"

        # Clear pre_save receivers
        pre_save.receivers = startup_receivers
        field.pre_save_connected = False

        tester = SlugUpdateTester.objects(title="A Title").first()
        tester.title = "Other title"
        tester.save()

        # It is also registered when updating an existing SlugUpdateTester with a SlugField
        assert is_registered()
        assert tester.slug == "other-title"

    def test_validate(self):
        """SlugField should validate if not set"""
        obj = SlugTester(title="A Title")
        assert obj.slug is None
        obj.validate()

    def test_populate(self):
        """SlugField should populate itself on save if not set"""
        obj = SlugTester(title="A Title")
        assert obj.slug is None
        obj.save()
        assert obj.slug == "a-title"

    def test_populate_uuid(self):
        """SlugField should detect valid uuid"""
        uuid = uuid4()
        obj = SlugTester(title=str(uuid))
        obj.save()
        assert obj.slug == "{}{}".format(str(uuid), "-uuid")

    def test_populate_next(self):
        """SlugField should not keep other fields value"""
        obj = SlugTester.objects.create(title="A Title")
        obj.slug = "fake"
        obj = SlugTester.objects.create(title="Another title")
        assert obj.slug == "another-title"

    def test_populate_parallel(self):
        """SlugField should not take other instance values"""
        obj1 = SlugTester.objects.create(title="A Title")
        obj = SlugTester.objects.create(title="Another title")
        obj1.slug = "fake"
        assert obj.slug == "another-title"

    def test_no_populate(self):
        """SlugField should not populate itself if a value is set"""
        obj = SlugTester(title="A Title", slug="a-slug")
        obj.save()
        assert obj.slug == "a-slug"

    def test_populate_update(self):
        """SlugField should populate itself on save and update"""
        obj = SlugUpdateTester(title="A Title")
        obj.save()
        assert obj.slug == "a-title"
        obj.title = "Title"
        obj.save()
        assert obj.slug == "title"

    def test_no_populate_update(self):
        """SlugField should not populate itself if a value is set"""
        obj = SlugUpdateTester(title="A Title")
        obj.save()
        assert obj.slug == "a-title"
        obj.title = "Title"
        obj.slug = "other"
        obj.save()
        assert obj.slug == "other"

    def test_unchanged(self):
        """SlugField should not change on save if not needed"""
        obj = SlugTester(title="A Title")
        assert obj.slug is None
        obj.save()
        assert obj.slug == "a-title"
        obj.save()
        assert obj.slug == "a-title"

    def test_changed_no_update(self):
        """SlugField should not update slug if update=False"""
        obj = SlugTester(title="A Title")
        obj.save()
        assert obj.slug == "a-title"
        obj.title = "Title"
        obj.save()
        assert obj.slug == "a-title"

    def test_manually_set(self):
        """SlugField can be manually set"""
        obj = SlugTester(title="A title", slug="a-slug")
        assert obj.slug == "a-slug"
        obj.save()
        assert obj.slug == "a-slug"

    def test_populate_when_slug_is_taken_between_populate_and_insert(self):
        """SlugField should pick another suffix when a concurrent writer took the computed one"""
        SlugTester.objects.create(title="A Title")

        computed_slugs = []

        def take_computed_slug(instance, field):
            slug = populate_slug(instance, field)
            # Only steal the slug of the first save, not of the steal itself nor of the retry.
            if not computed_slugs:
                computed_slugs.append(slug)
                SlugTester.objects.create(title="A Title")
            return slug

        with patch("udata.mongo.slug_fields.populate_slug", take_computed_slug):
            obj = SlugTester.objects.create(title="A Title")

        assert computed_slugs == ["a-title-1"]
        assert obj.slug == "a-title-2"
        assert SlugTester.objects.count() == 3

    def test_work_accross_inheritance(self):
        """SlugField should ensure uniqueness accross inheritance"""
        obj = SlugTester.objects.create(title="title")
        inherited = InheritedSlugTester.objects.create(title="title")
        assert obj.slug != inherited.slug

    def test_slug_is_populated_on_a_subclass_whatever_the_first_access(self):
        _ = SlugInheritedBase.slug  # the base touches the field first, as a URL converter does
        child = SlugInheritedChild.objects.create(title="A Title")
        assert child.slug == "a-title"

    def test_slug_redirection_of_a_subclass_resolves_through_the_base(self):
        child = SlugInheritedChild.objects.create(title="A Title")
        child.title = "Other"
        child.save()
        assert SlugInheritedBase.slug.latest("a-title") == child
        assert SlugFollow.objects.get(old_slug="a-title").namespace == "SlugInheritedBase"

    def test_slug_redirections_of_a_deleted_subclass_document_are_cleaned(self):
        child = SlugInheritedChild.objects.create(title="A Title")
        child.title = "Other"
        child.save()
        assert SlugFollow.objects.count() == 1
        child.delete()
        assert SlugFollow.objects.count() == 0

    def test_slug_redirection_cleanup_does_not_slow_down_bulk_deletes(self):
        SlugInheritedChild.objects.create(title="A Title")
        assert post_delete.has_receivers_for(SlugInheritedBase)
        assert post_delete.has_receivers_for(SlugInheritedChild)
        # MongoEngine deletes one document at a time any model with a `post_delete` receiver
        assert not post_delete.has_receivers_for(Activity)

    def test_slug_is_updated_on_a_document_loaded_without_dereference(self):
        tester = SlugUpdateTester.objects.create(title="A Title")
        tester = SlugUpdateTester.objects.no_dereference().get(id=tester.id)
        tester.title = "Other title"
        tester.save()
        assert tester.slug == "other-title"

    def test_slug_handlers_ignore_unrelated_documents(self):
        _ = SlugInheritedBase.slug  # its handlers are connected before the unrelated save
        with patch("udata.mongo.slug_fields.populate_slug") as populate:
            tester = SlugTester.objects.create(title="A Title")
        populate.assert_called_once_with(tester, SlugTester.slug)

    def test_crop(self):
        """SlugField should truncate itself on save if not set"""
        obj = SlugTester(title="x" * (SlugTester.slug.max_length + 1))
        obj.save()
        assert len(obj.title) == SlugTester.slug.max_length + 1
        assert len(obj.slug) == SlugTester.slug.max_length

    def test_crop_with_index(self):
        """SlugField should truncate itself to keep room for index suffix if not unique"""
        first_obj = SlugTester(title="x" * (SlugTester.slug.max_length + 1))
        first_obj.save()
        assert len(first_obj.slug) == SlugTester.slug.max_length
        assert first_obj.slug.endswith("x")
        # Try adding a second obj with same title with a slug already at max_length
        second_obj = SlugTester(title="x" * (SlugTester.slug.max_length + 1))
        second_obj.save()
        assert len(second_obj.slug) == SlugTester.slug.max_length
        assert second_obj.slug.endswith("-1")
        # We could even have 10+ obj with the same title that needs index suffix
        [SlugTester(title="x" * (SlugTester.slug.max_length + 1)).save() for i in range(8)]
        last_obj = SlugTester(title="x" * (SlugTester.slug.max_length + 1))
        last_obj.save()
        assert len(last_obj.slug) == SlugTester.slug.max_length
        assert last_obj.slug.endswith("-10")

    def test_multiple_spaces(self):
        field = SlugField()
        assert field.slugify("a  b") == "a-b"

    def test_lower_case_default(self):
        field = SlugField()
        assert field.slugify("ABC") == "abc"

    def test_lower_case_false(self):
        field = SlugField(lower_case=False)
        assert field.slugify("AbC") == "AbC"

    def test_custom_separator(self):
        field = SlugField(separator="+")
        assert field.slugify("a b") == "a+b"

    def test_is_stripped(self):
        field = SlugField()
        assert field.slugify("  ab  ") == "ab"

    def test_special_chars_are_normalized(self):
        field = SlugField()
        assert field.slugify("à-€-ü") == "a-eur-u"


class DateFieldTest(PytestOnlyDBTestCase):
    def test_none_if_empty_and_not_required(self):
        obj = DateTester()
        assert obj.a_date is None
        obj.save()
        obj.reload()
        assert obj.a_date is None

    def test_default(self):
        today = date.today()
        obj = DateTesterWithDefault()
        assert obj.a_date == today
        obj.save()
        obj.reload()
        assert obj.a_date == today

    def test_date(self):
        the_date = date(1984, 6, 6)
        obj = DateTester(a_date=the_date)
        assert obj.a_date == the_date
        obj.save()
        obj.reload()
        assert obj.a_date == the_date

    # Each value makes the date parsing raise a different exception: `ValueError`,
    # `TypeError` and `OverflowError`, all left for the validation to report.
    @pytest.mark.parametrize("value", ["invalid", 42, "99999999999999999999"])
    def test_not_valid(self, value):
        obj = DateTester(a_date=value)
        with pytest.raises(ValidationError):
            obj.save()


class DateRangeFieldTest(PytestOnlyDBTestCase):
    def test_none_if_empty_and_not_required(self):
        obj = DateRangeTester()
        assert obj.temporal is None
        obj.save()
        obj.reload()
        assert obj.temporal is None

    def test_both_valid(self):
        start = date(1984, 6, 6)
        end = date(1984, 6, 7)
        obj = DateRangeTester(temporal={"start": start, "end": end})
        assert obj.temporal.start == start
        assert obj.temporal.end == end
        obj.save()
        obj.reload()
        assert obj.temporal.start == start
        assert obj.temporal.end == end

    def test_both_valid_but_reversed(self):
        start = date(1984, 6, 6)
        end = date(1984, 6, 7)
        obj = DateRangeTester(temporal={"start": end, "end": start})
        assert obj.temporal.start == end
        assert obj.temporal.end == start
        obj.save()
        obj.reload()
        assert obj.temporal.start == start
        assert obj.temporal.end == end

    def test_only_start(self):
        start = date(1984, 6, 6)
        obj = DateRangeTester(temporal={"start": start})
        assert obj.temporal.start == start
        assert obj.temporal.end is None
        obj.save()
        obj.reload()
        assert obj.temporal.start == start
        assert obj.temporal.end is None

    def test_only_end(self):
        end = date(1984, 6, 7)
        obj = DateRangeTester(temporal={"end": end})
        assert obj.temporal.start is None
        assert obj.temporal.end == end
        obj.save()
        obj.reload()
        assert obj.temporal.start is None
        assert obj.temporal.end == end

    def test_not_valid(self):
        obj = DateRangeTester(temporal={"start": "wrong"})
        with pytest.raises(ValidationError):
            obj.save()

    def test_empty_but_required(self):
        obj = RequiredDateRangeTester()
        assert obj.temporal is None
        with pytest.raises(ValidationError):
            obj.save()

    def test_only_start_when_required(self):
        start = date(1984, 6, 6)
        obj = RequiredDateRangeTester(temporal={"start": start})
        assert obj.temporal.start == start
        assert obj.temporal.end is None
        obj.save()
        obj.reload()
        assert obj.temporal.start == start
        assert obj.temporal.end is None

    def test_only_end_when_required(self):
        end = date(1984, 6, 7)
        obj = RequiredDateRangeTester(temporal={"end": end})
        assert obj.temporal.start is None
        assert obj.temporal.end == end
        obj.save()
        obj.reload()
        assert obj.temporal.start is None
        assert obj.temporal.end == end


class URLFieldTest(PytestOnlyDBTestCase):
    def test_none_if_empty_and_not_required(self):
        obj = URLTester()
        assert obj.url is None
        obj.save()
        obj.reload()
        assert obj.url is None

    def test_not_valid(self):
        obj = URLTester(url="invalid")
        with pytest.raises(ValidationError, match=_('Invalid URL "{url}"').format(url="invalid")):
            obj.save()

    def test_strip_spaces(self):
        url = "  https://www.somewhere.com/with/spaces/   "
        obj = URLTester(url=url)
        obj.save().reload()
        assert obj.url == url.strip()

    def test_handle_unicode(self):
        url = "https://www.somewhère.com/with/accënts/"
        obj = URLTester(url=url)
        obj.save().reload()
        assert obj.url == url

    def test_public_private(self):
        url = "http://10.10.0.2/path/"
        PrivateURLTester(url=url).save()
        with pytest.raises(ValidationError, match=_("is a private URL")):
            URLTester(url=url).save()


class DatetimedTest(PytestOnlyDBTestCase):
    def test_class(self):
        assert isinstance(DatetimedTester.created_at, DateTimeField)
        assert isinstance(DatetimedTester.last_modified, DateTimeField)

    def test_new_instance(self):
        now = datetime.now(UTC)
        datetimed = DatetimedTester()

        assert now <= datetimed.created_at <= datetime.now(UTC)
        assert now <= datetimed.last_modified <= datetime.now(UTC)

    def test_save_new_instance(self):
        now = datetime.now(UTC)
        datetimed = DatetimedTester.objects.create()

        assert now <= datetimed.created_at <= datetime.now(UTC)
        assert now <= datetimed.last_modified <= datetime.now(UTC)

    def test_save_last_modified_instance(self):
        now = datetime.now(UTC)
        earlier = now - timedelta(days=1)
        datetimed = DatetimedTester.objects.create(created_at=earlier, last_modified=earlier)

        datetimed.save()
        datetimed.reload()

        assert_equal_dates(datetimed.created_at, earlier)
        assert_equal_dates(datetimed.last_modified, now)

    def test_save_last_modified_instance_manually_set(self):
        now = datetime.now(UTC)
        manual = now - timedelta(days=1)
        earlier = now - timedelta(days=2)
        datetimed = DatetimedTester.objects.create(created_at=earlier, last_modified=earlier)

        datetimed.last_modified = manual
        datetimed.save()
        datetimed.reload()

        assert_equal_dates(datetimed.created_at, earlier)
        assert_equal_dates(datetimed.last_modified, manual)

    def test_save_last_modified_instance_manually_set_same_value(self):
        now = datetime.now(UTC)
        manual = now - timedelta(days=1)
        earlier = now - timedelta(days=2)
        datetimed = DatetimedTester.objects.create(created_at=earlier, last_modified=earlier)

        datetimed.last_modified = manual
        datetimed.save()
        datetimed.reload()

        datetimed.last_modified = manual
        datetimed.save()
        datetimed.reload()

        assert_equal_dates(datetimed.created_at, earlier)
        assert_equal_dates(datetimed.last_modified, manual)


class ExtrasFieldTest(PytestOnlyDBTestCase):
    def test_default_validate_primitive_type(self):
        class Tester(Document):
            extras = ExtrasField()

        now = datetime.now(UTC)
        today = date.today()

        tester = Tester(
            extras={
                "string": "string",
                "integer": 5,
                "float": 5.5,
                "datetime": now,
                "date": today,
                "bool": True,
            }
        )
        tester.validate()

    def test_can_only_register_db_type(self):
        class Tester(Document):
            extras = ExtrasField()

        with pytest.raises(TypeError):
            Tester.extras.register("test", datetime)

    @pytest.mark.parametrize(
        "dbtype,value",
        [
            (IntField, 42),
            (FloatField, 0.42),
            (BooleanField, True),
            (DateTimeField, datetime.now(UTC)),
            (DateField, date.today()),
        ],
    )
    def test_validate_registered_db_type(self, dbtype, value):
        class Tester(Document):
            extras = ExtrasField()

        Tester.extras.register("test", dbtype)

        Tester(extras={"test": value}).validate()

    @pytest.mark.parametrize(
        "dbtype,value",
        [
            (IntField, datetime.now(UTC)),
            (FloatField, datetime.now(UTC)),
            (BooleanField, 42),
            (DateTimeField, 42),
            (DateField, 42),
        ],
    )
    def test_fail_to_validate_wrong_type(self, dbtype, value):
        class Tester(Document):
            extras = ExtrasField()

        Tester.extras.register("test", dbtype)

        with pytest.raises(ValidationError):
            Tester(extras={"test": value}).validate()

    def test_validate_custom_type(self):
        class Tester(Document):
            extras = ExtrasField()

        @Tester.extras("test")
        class Custom(BaseField):
            def validate(self, value):
                if not isinstance(value, dict):
                    raise ValidationError("Should be a dict instance")

        tester = Tester(extras={"test": {}})
        tester.validate()

    def test_validate_registered_type_embedded_document(self):
        class Tester(Document):
            extras = ExtrasField()

        @Tester.extras("test")
        class EmbeddedExtra(EmbeddedDocument):
            name = StringField(required=True)

        tester = Tester(extras={"test": {}})
        with pytest.raises(ValidationError):
            tester.validate()

        tester.extras["test"] = {"name": "test"}
        tester.validate()

        tester.extras["test"] = EmbeddedExtra(name="test")
        tester.validate()

    def test_is_json_serializable(self):
        class Tester(Document):
            extras = ExtrasField()

        @Tester.extras("embedded")
        class EmbeddedExtra(EmbeddedDocument):
            name = StringField(required=True)

        tester = Tester(
            extras={
                "test": {"key": "value"},
                "embedded": EmbeddedExtra(name="An embedded field"),
                "string": "a value",
                "integer": 5,
                "float": 5.5,
            }
        )

        assert_json_equal(
            tester.extras,
            {
                "test": {"key": "value"},
                "embedded": {"name": "An embedded field"},
                "string": "a value",
                "integer": 5,
                "float": 5.5,
            },
        )


class ModelResolutionTest(PytestOnlyDBTestCase):
    def test_resolve_exact_match(self):
        assert db.resolve_model("Dataset") == Dataset

    def test_resolve_from_dict(self):
        assert db.resolve_model({"class": "Dataset"}) == Dataset

    def test_raise_if_not_found(self):
        with pytest.raises(ValueError):
            db.resolve_model("NotFound")

    def test_raise_if_not_a_document(self):
        with pytest.raises(ValueError):
            db.resolve_model("UDataMongoEngine")

    def test_raise_if_none(self):
        with pytest.raises(ValueError):
            db.resolve_model(None)

    def test_raise_if_missing_class_entry(self):
        with pytest.raises(ValueError):
            db.resolve_model({"field": "value"})


class MongoConfigTest(PytestOnlyDBTestCase):
    def test_validate_default_value(self):
        validate_config({"MONGODB_HOST": Defaults.MONGODB_HOST})

    def test_validate_with_auth(self):
        validate_config({"MONGODB_HOST": "mongodb://userid:password@somewhere.com:1234/mydb"})

    def test_raise_exception_on_host_only(self):
        with pytest.raises(ConfigError):
            validate_config({"MONGODB_HOST": "somehost"})

    def test_raise_exception_on_missing_db(self):
        with pytest.raises(ConfigError):
            validate_config({"MONGODB_HOST": "mongodb://somewhere.com:1234"})
        with pytest.raises(ConfigError):
            validate_config({"MONGODB_HOST": "mongodb://somewhere.com:1234/"})

    def test_warn_on_deprecated_db_port(self):
        with pytest.deprecated_call():
            validate_config({"MONGODB_HOST": Defaults.MONGODB_HOST, "MONGODB_PORT": 1234})
        with pytest.deprecated_call():
            validate_config({"MONGODB_HOST": Defaults.MONGODB_HOST, "MONGODB_DB": "udata"})

    def test_build_test_config_with_MONGODB_HOST_TEST(self):
        test_url = "mongodb://somewhere.com:1234/test"
        config = {"MONGODB_HOST_TEST": test_url}
        build_test_config(config)
        assert "MONGODB_HOST" in config
        assert config["MONGODB_HOST"] == test_url

    def test_build_test_config_without_MONGODB_HOST_TEST(self):
        config = {"MONGODB_HOST": Defaults.MONGODB_HOST}
        expected = f"{Defaults.MONGODB_HOST}-test"
        build_test_config(config)
        assert config["MONGODB_HOST"] == expected

    def test_build_test_config_should_validate(self):
        with pytest.raises(ConfigError):
            test_url = "mongodb://somewhere.com:1234"
            config = {"MONGODB_HOST_TEST": test_url}
            build_test_config(config)
