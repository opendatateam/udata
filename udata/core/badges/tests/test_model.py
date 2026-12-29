from unittest.mock import patch

from mongoengine.errors import ValidationError
from mongoengine.fields import StringField

from udata.api_fields import field
from udata.auth import login_user
from udata.core.user.factories import UserFactory
from udata.mongo.document import UDataDocument as Document
from udata.tests.api import DBTestCase

from ..models import Badge, BadgeMixin, BadgesList

TEST = "test"
OTHER = "other"

BADGES = {
    TEST: "Test",
    OTHER: "Other",
}


def validate_badge(value):
    if value not in Fake.__badges__:
        raise ValidationError("Unknown badge type")


class FakeBadge(Badge):
    kind = StringField(required=True, validation=validate_badge)


class FakeBadgeMixin(BadgeMixin):
    badges = field(BadgesList(FakeBadge), **BadgeMixin.default_badges_list_params)
    __badges__ = BADGES


class Fake(Document, FakeBadgeMixin):
    pass


class BadgeMixinTest(DBTestCase):
    def test_attributes(self):
        """It should have a badge list"""
        fake = Fake.objects.create()
        self.assertIsInstance(fake.badges, (list, tuple))

    def test_get_badge_found(self):
        """It allow to get a badge by kind if present"""
        fake = Fake.objects.create()
        fake.add_badge(TEST)
        fake.add_badge(OTHER)
        badge = fake.get_badge(TEST)
        self.assertEqual(badge.kind, TEST)

    def test_get_badge_not_found(self):
        """It should return None if badge is absent"""
        fake = Fake.objects.create()
        fake.add_badge(OTHER)
        badge = fake.get_badge(TEST)
        self.assertIsNone(badge)

    def test_add_badge(self):
        """It should add a badge of a given kind"""
        fake = Fake.objects.create()

        result = fake.add_badge(TEST)

        self.assertEqual(len(fake.badges), 1)
        badge = fake.badges[0]
        self.assertEqual(result, badge)
        self.assertEqual(badge.kind, TEST)
        self.assertIsNotNone(badge.created)
        self.assertIsNone(badge.created_by)

    def test_add_2nd_badge(self):
        """It should add badges to the top of the list"""
        fake = Fake.objects.create()
        fake.add_badge(OTHER)

        result = fake.add_badge(TEST)

        self.assertEqual(len(fake.badges), 2)
        badge = fake.badges[0]
        self.assertEqual(result, badge)
        self.assertEqual(badge.kind, TEST)

        self.assertEqual(fake.badges[-1].kind, OTHER)

    def test_add_badge_with_logged_user(self):
        """It should track the user that add a badge"""
        user = UserFactory()
        fake = Fake.objects.create()

        login_user(user)
        result = fake.add_badge(TEST)

        self.assertEqual(len(fake.badges), 1)
        badge = fake.badges[0]
        self.assertEqual(result, badge)
        self.assertEqual(badge.kind, TEST)
        self.assertIsNotNone(badge.created)
        self.assertEqual(badge.created_by, user)

    def test_add_unknown_badge(self):
        """It should not allow to add an unknown badge kind"""
        fake = Fake.objects.create()

        with self.assertRaises(ValidationError):
            fake.add_badge("unknown")

        self.assertEqual(len(fake.badges), 0)

    def test_remove_badge(self):
        """It should remove a badge given its kind"""
        fake = Fake.objects.create()
        fake.add_badge(TEST)

        fake.remove_badge(TEST)

        self.assertEqual(len(fake.badges), 0)

    def test_add_badge_twice(self):
        """It should not duplicate badges"""
        fake = Fake.objects.create()

        result1 = fake.add_badge(TEST)
        result2 = fake.add_badge(TEST)

        self.assertEqual(len(fake.badges), 1)
        self.assertEqual(result1, result2)
        badge = fake.badges[0]
        self.assertEqual(badge.kind, TEST)
        self.assertIsNotNone(badge.created)
        self.assertIsNone(badge.created_by)

    def test_toggle_add_badge(self):
        """Toggle should add a badge of a given kind if absent"""
        fake = Fake.objects.create()

        result = fake.toggle_badge(TEST)

        self.assertEqual(len(fake.badges), 1)
        badge = fake.badges[0]
        self.assertEqual(result, badge)
        self.assertEqual(badge.kind, TEST)
        self.assertIsNotNone(badge.created)

    def test_toggle_remove_badge(self):
        """Toggle should remove a badge given its kind if present"""
        fake = Fake.objects.create()
        fake.add_badge(TEST)

        fake.toggle_badge(TEST)

        self.assertEqual(len(fake.badges), 0)

    def test_create_disallow_unknown_badges(self):
        """It should not allow object creation with unknown badges"""
        with self.assertRaises(ValidationError):
            fake = Fake.objects.create()
            fake.add_badge("unknown")

    def test_validation(self):
        """It should validate default badges as well as extended ones"""
        # Model badges can be extended in plugins, for example in our previous plugin udata-front
        # for french only badges.
        with patch.dict(Fake.__badges__, {"new": "new"}):
            fake = FakeBadge(kind="test")
            fake.validate()

            fake = FakeBadge(kind="new")
            fake.validate()

            with self.assertRaises(ValidationError):
                fake = FakeBadge(kind="doesnotexist")
                fake.validate()

    def test_badge_label(self):
        """Should return the label for a given badge."""
        fake = Fake.objects.create()
        fake.add_badge(TEST)
        assert fake.badge_label(TEST) == "Test"
        badge = fake.badges[0]
        assert fake.badge_label(badge) == "Test"

    def test_available_badges_returns_all_by_default(self):
        """available_badges() returns all badges when no setting hides any"""
        assert Fake.available_badges() == BADGES

    def test_available_badges_excludes_hidden(self):
        """available_badges() filters out badges listed in the hidden setting"""
        self.app.config["FAKE_HIDDEN_BADGES"] = [OTHER]
        assert Fake.available_badges() == {TEST: "Test"}

    def test_available_badges_with_empty_hidden_list(self):
        """available_badges() returns all badges when hidden list is empty"""
        self.app.config["FAKE_HIDDEN_BADGES"] = []
        assert Fake.available_badges() == BADGES

    def test_add_hidden_badge_is_rejected(self):
        """add_badge() should reject a badge that is hidden via settings"""
        self.app.config["FAKE_HIDDEN_BADGES"] = [TEST]
        fake = Fake.objects.create()

        with self.assertRaises(ValidationError):
            fake.add_badge(TEST)

        self.assertEqual(len(fake.badges), 0)
