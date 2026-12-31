from datetime import UTC, datetime
from io import BytesIO

from flask import url_for
from flask_restx import marshal

from udata.core import storages
from udata.core.dataset.factories import DatasetFactory
from udata.core.discussions.factories import DiscussionFactory, MessageDiscussionFactory
from udata.core.organization.factories import (
    MembershipRequestNotificationFactory,
    OrganizationFactory,
)
from udata.core.user.factories import AdminFactory, UserFactory
from udata.features.notifications.constants import NotificationType
from udata.features.notifications.models import Notification
from udata.models import Discussion, Follow, Member, MembershipRequest, Organization, User
from udata.tests.helpers import capture_mails, create_test_image
from udata.utils import faker

from . import APITestCase


class UserAPITest(APITestCase):
    def test_follow_user(self):
        """It should follow an user on POST"""
        user = self.login()
        to_follow = UserFactory()

        response = self.post(url_for("api.user_followers", id=to_follow.id))
        self.assert201(response)

        to_follow.count_followers()
        self.assertEqual(to_follow.get_metrics()["followers"], 1)

        nb_followers = Follow.objects.followers(to_follow).count()

        self.assertEqual(response.json["followers"], nb_followers)
        self.assertEqual(Follow.objects.following(to_follow).count(), 0)
        self.assertEqual(nb_followers, 1)
        self.assertIsInstance(Follow.objects.followers(to_follow).first(), Follow)
        self.assertEqual(Follow.objects.following(user).count(), 1)
        self.assertEqual(Follow.objects.followers(user).count(), 0)

    def test_follow_myself(self):
        """It should not allow to follow myself"""
        user = self.login()

        response = self.post(url_for("api.user_followers", id=user.id))
        self.assertStatus(response, 403)

        self.assertEqual(Follow.objects.followers(user).count(), 0)

    def test_unfollow(self):
        """It should unfollow the user on DELETE"""
        user = self.login()
        to_follow = UserFactory()
        Follow.objects.create(follower=user, following=to_follow)

        response = self.delete(url_for("api.user_followers", id=to_follow.id))
        self.assert200(response)

        nb_followers = Follow.objects.followers(to_follow).count()

        self.assertEqual(response.json["followers"], nb_followers)

        self.assertEqual(Follow.objects.following(to_follow).count(), 0)
        self.assertEqual(nb_followers, 0)
        self.assertEqual(Follow.objects.following(user).count(), 0)
        self.assertEqual(Follow.objects.followers(user).count(), 0)

    def test_suggest_users_api_first_name(self):
        """It should suggest users based on first name"""
        for i in range(4):
            UserFactory(first_name=f"first-name-test-{i}" if i % 2 else faker.word())

        response = self.get(url_for("api.suggest_users", q="first-name-test", size=5))
        self.assert200(response)

        self.assertLessEqual(len(response.json), 5)
        self.assertGreater(len(response.json), 1)

        for suggestion in response.json:
            self.assertIn("id", suggestion)
            self.assertIn("first_name", suggestion)
            self.assertIn("last_name", suggestion)
            self.assertIn("avatar_url", suggestion)
            self.assertIn("slug", suggestion)
            self.assertIn("first-name-test", suggestion["first_name"])

    def test_suggest_users_api_last_name(self):
        """It should suggest users based on last name"""
        for i in range(4):
            UserFactory(last_name=f"last-name-test-{i}" if i % 2 else faker.word())

        response = self.get(url_for("api.suggest_users", q="last-name-test", size=5))
        self.assert200(response)

        self.assertLessEqual(len(response.json), 5)
        self.assertGreater(len(response.json), 1)

        for suggestion in response.json:
            self.assertIn("id", suggestion)
            self.assertIn("first_name", suggestion)
            self.assertIn("last_name", suggestion)
            self.assertIn("avatar_url", suggestion)
            self.assertIn("last-name-test", suggestion["last_name"])

    def test_suggest_users_api_unicode(self):
        """It should suggest users with special characters"""
        for i in range(4):
            UserFactory(last_name=f"last-name-testé-{i}" if i % 2 else faker.word())

        response = self.get(url_for("api.suggest_users", q="last-name-testé", size=5))
        self.assert200(response)

        self.assertLessEqual(len(response.json), 5)
        self.assertGreater(len(response.json), 1)

        for suggestion in response.json:
            self.assertIn("id", suggestion)
            self.assertIn("first_name", suggestion)
            self.assertIn("last_name", suggestion)
            self.assertIn("avatar_url", suggestion)
            self.assertIn("last-name-testé", suggestion["last_name"])

    def test_suggest_users_api_no_match(self):
        """It should not provide user suggestion if no match"""
        UserFactory.create_batch(3)

        response = self.get(url_for("api.suggest_users", q="xxxxxx", size=5))
        self.assert200(response)
        self.assertEqual(len(response.json), 0)

    def test_suggest_users_api_empty(self):
        """It should not provide user suggestion if no data"""
        response = self.get(url_for("api.suggest_users", q="xxxxxx", size=5))
        self.assert200(response)
        self.assertEqual(len(response.json), 0)

    def test_suggest_users_api_no_dedup(self):
        """It should suggest users without deduplicating homonyms"""
        UserFactory.create_batch(2, first_name="test", last_name="homonym")

        response = self.get(url_for("api.suggest_users", q="homonym", size=5))
        self.assert200(response)

        self.assertEqual(len(response.json), 2)

        for suggestion in response.json:
            self.assertEqual(suggestion["first_name"], "test")
            self.assertEqual(suggestion["last_name"], "homonym")

    def test_suggest_users_api_size_validation(self):
        """It should validate that the size parameter is between 1 and 20."""
        response = self.get(url_for("api.suggest_users", q="foobar", size=0))
        self.assert400(response)
        self.assertIn("between 1 and 20", response.json["errors"]["size"])

        response = self.get(url_for("api.suggest_users", q="foobar", size=21))

        self.assert400(response)
        self.assertIn("between 1 and 20", response.json["errors"]["size"])

    def test_user_api_full_text_search_first_name(self):
        """It should find users based on first name"""
        self.login(AdminFactory())

        for i in range(4):
            UserFactory(first_name=f"test-{i}" if i % 2 else faker.word())

        response = self.get(url_for("api.users", q="test"))
        self.assert200(response)

        self.assertEqual(len(response.json["data"]), 2)

    def test_user_api_full_text_search_last_name(self):
        """It should find users based on last name"""
        self.login(AdminFactory())

        for i in range(4):
            UserFactory(last_name=f"test-{i}" if i % 2 else faker.word())

        response = self.get(url_for("api.users", q="test"))
        self.assert200(response)

        self.assertEqual(len(response.json["data"]), 2)

    def test_user_api_full_text_search_email(self):
        """It should find users based on email"""
        # Names are searched too: a random one (Faker has "Jane") would match the query.
        self.login(AdminFactory(first_name="Admin", last_name="Admin"))

        UserFactory(first_name="John", last_name="Doe", email="john@example.org")
        jane = UserFactory(first_name="Ann", last_name="Doe", email="jane@example.org")

        response = self.get(url_for("api.users", q="jane"))
        self.assert200(response)

        assert [user["id"] for user in response.json["data"]] == [str(jane.id)]

    def test_user_api_full_text_search_unicode(self):
        """It should find user with special characters"""
        self.login(AdminFactory())

        for i in range(4):
            UserFactory(first_name=f"test-{i}" if i % 2 else faker.word())

        user = UserFactory(first_name="test", last_name="testé")

        response = self.get(url_for("api.users", q="test testé"))
        self.assert200(response)

        self.assertEqual(len(response.json["data"]), 3)
        self.assertEqual(response.json["data"][0]["id"], str(user.id))

    def test_find_users_api_no_match(self):
        """It should not find user if no match"""
        self.login(AdminFactory())
        UserFactory.create_batch(3)

        response = self.get(url_for("api.users", q="xxxxxx"))
        self.assert200(response)
        self.assertEqual(len(response.json["data"]), 0)

    def test_users_as_admin(self):
        """It should provide a list of users"""
        self.login(AdminFactory(email="thibaud@example.org"))

        user = UserFactory(
            about=faker.paragraph(),
            website=faker.url(),
            avatar_url=faker.url(),
            metrics={
                "datasets": 10,
                "followers": 1,
                "following": 0,
                "reuses": 2,
                "dataservices": 0,
            },
        )
        response = self.get(url_for("api.users"))
        self.assert200(response)
        users = response.json["data"]
        self.assertEqual(users[1]["email"], "thibaud@example.org")  # Admin user created for login
        self.assertEqual(users[0]["id"], str(user.id))
        self.assertEqual(users[0]["slug"], user.slug)
        self.assertEqual(users[0]["first_name"], user.first_name)
        self.assertEqual(users[0]["last_name"], user.last_name)
        self.assertEqual(users[0]["website"], user.website)
        self.assertEqual(users[0]["about"], user.about)
        self.assertEqual(users[0]["metrics"], user.metrics)

    def test_users_forbidden(self):
        UserFactory()

        response = self.get(url_for("api.users"))
        self.assert401(response)

        self.login()
        response = self.get(url_for("api.users"))
        self.assert403(response)

    def test_get_user(self):
        """It should get a user"""
        user = UserFactory()
        response = self.get(url_for("api.user", user=user))
        self.assert200(response)

    def test_embedded_user_exposes_deletion(self):
        """A deleted user is only ever served embedded, so the reference carries the state.

        The anonymised `first_name`, `last_name` and `slug` are not a reliable signal:
        a live user named "Deleted Dupont" gets the slug `deleted-dupont`.
        """
        owner = UserFactory()
        dataset = DatasetFactory(owner=owner)

        response = self.get(url_for("api.dataset", dataset=dataset))
        self.assert200(response)
        assert response.json["owner"]["deleted"] is None

        owner.mark_as_deleted(notify=False)

        response = self.get(url_for("api.dataset", dataset=dataset))
        self.assert200(response)
        owner.reload()
        assert response.json["owner"]["deleted"] == owner.deleted.replace(tzinfo=UTC).isoformat()

    def test_get_inactive_user(self):
        """It should raise a 410"""
        user = UserFactory(active=False)
        response = self.get(url_for("api.user", user=user))
        self.assert410(response)

    def test_get_inactive_user_with_a_non_admin(self):
        """It should raise a 410"""
        user = UserFactory(active=False)
        self.login()
        response = self.get(url_for("api.user", user=user))
        self.assert410(response)

    def test_change_avatar_user_with_a_non_admin(self):
        """It should raise a 403"""
        user = UserFactory(active=True)
        self.login()
        response = self.post(url_for("api.user_avatar", user=user))
        self.assert403(response)

    def test_change_avatar_user_as_admin(self):
        """An admin should upload an avatar for a given user"""
        user = UserFactory(active=True)
        self.login(AdminFactory())
        response = self.post(
            url_for("api.user_avatar", user=user),
            {"file": (create_test_image(), "test.png")},
            json=False,
        )
        self.assert200(response)
        self.assertTrue(response.json["success"])

        user.reload()
        self.assertTrue(user.avatar)
        self.assertIn(user.avatar.filename, storages.avatars)
        self.assertIn(user.avatar.original, storages.avatars)
        self.assertEqual(
            response.json["image"], storages.avatars.url(user.avatar.filename, external=True)
        )

    def test_change_avatar_user_removes_previous_files(self):
        user = UserFactory(active=True)
        self.login(AdminFactory())
        for _ in range(2):
            response = self.post(
                url_for("api.user_avatar", user=user),
                {"file": (create_test_image(), "test.png")},
                json=False,
            )
            self.assert200(response)

        current = storages.stored_image_files(user.reload().avatar)
        self.assertEqual(set(storages.avatars.list_files()), current)

    def test_change_avatar_user_rejects_non_image(self):
        """It should reject a non-image file"""
        user = UserFactory(active=True)
        self.login(AdminFactory())
        response = self.post(
            url_for("api.user_avatar", user=user),
            {"file": (BytesIO(b"not an image"), "payload.txt")},
            json=False,
        )
        self.assert400(response)

    def test_get_inactive_user_with_an_admin(self):
        """It should get a user"""
        user = UserFactory(active=False)
        self.login(AdminFactory())
        response = self.get(url_for("api.user", user=user))
        self.assert200(response)

    def test_get_user_hides_email_from_a_third_party(self):
        """A third party gets no email at all, not even an obfuscated one"""
        user = UserFactory(email="john@example.org")
        response = self.get(url_for("api.user", user=user))
        self.assert200(response)
        self.assertIsNone(response.json["email"])

        self.login(UserFactory())
        response = self.get(url_for("api.user", user=user))
        self.assert200(response)
        self.assertIsNone(response.json["email"])

    def test_get_user_exposes_email_to_an_admin(self):
        """A sysadmin still gets the full email"""
        user = UserFactory(email="john@example.org")
        self.login(AdminFactory())
        response = self.get(url_for("api.user", user=user))
        self.assert200(response)
        self.assertEqual(response.json["email"], "john@example.org")

    def test_user_api_create_as_admin(self):
        """It should create a user"""
        self.login(AdminFactory())
        data = {
            "first_name": faker.first_name(),
            "last_name": faker.last_name(),
            "email": faker.email(),
        }
        response = self.post(url_for("api.users"), data=data)
        self.assert201(response)

    def test_user_api_create_as_no_admin(self):
        """It should not create a user"""
        self.login(UserFactory())
        data = {
            "first_name": faker.first_name(),
            "last_name": faker.last_name(),
            "email": faker.email(),
        }
        response = self.post(url_for("api.users"), data=data)
        self.assert403(response)

    def test_user_api_create_with_roles_and_active(self):
        """An admin should be able to set roles and active when creating a user"""
        self.login(AdminFactory())
        data = {
            "first_name": faker.first_name(),
            "last_name": faker.last_name(),
            "email": faker.email(),
            "roles": ["admin"],
            "active": False,
        }
        response = self.post(url_for("api.users"), data=data)
        self.assert201(response)
        self.assertEqual(response.json["roles"], ["admin"])
        self.assertFalse(response.json["active"])

    def test_user_api_create_with_a_non_boolean_active(self):
        """A string must not be coerced into a boolean: "false" would enable the account"""
        self.login(AdminFactory())
        data = {
            "first_name": faker.first_name(),
            "last_name": faker.last_name(),
            "email": faker.email(),
            "active": "false",
        }
        response = self.post(url_for("api.users"), data=data)
        self.assert400(response)
        self.assertEqual(User.objects(email=data["email"]).count(), 0)

    def test_user_api_create_with_an_invalid_email(self):
        """It should raise a 400 when the email is malformed"""
        self.login(AdminFactory())
        data = {
            "first_name": faker.first_name(),
            "last_name": faker.last_name(),
            "email": "not-an-email",
        }
        response = self.post(url_for("api.users"), data=data)
        self.assert400(response)
        assert "email" in response.json["errors"]

    def test_user_api_create_without_a_required_field(self):
        """It should raise a 400 when a required field is missing"""
        self.login(AdminFactory())
        data = {
            "last_name": faker.last_name(),
            "email": faker.email(),
        }
        response = self.post(url_for("api.users"), data=data)
        self.assert400(response)
        self.assertEqual(User.objects(email=data["email"]).count(), 0)

    def test_user_api_create_with_a_non_existing_role(self):
        """It should raise a 400 when creating a user with an unknown role"""
        self.login(AdminFactory())
        data = {
            "first_name": faker.first_name(),
            "last_name": faker.last_name(),
            "email": faker.email(),
            "roles": ["non_existing_role"],
        }
        response = self.post(url_for("api.users"), data=data)
        self.assert400(response)

    def test_user_api_create_and_update_with_non_object_body(self):
        self.login(AdminFactory())
        user = UserFactory()

        for url, method in (
            (url_for("api.users"), self.post),
            (url_for("api.user", user=user), self.put),
        ):
            for body in ([1, 2, 3], 1, "email"):
                response = method(url, body)
                self.assert400(response)
                self.assertEqual(response.json["errors"], {"request": "expecting a JSON object"})

        self.assertEqual(User.objects.count(), 2)

    def test_user_api_update(self):
        """It should update a user"""
        self.login(AdminFactory())
        user = UserFactory()
        data = user.to_dict()
        data["active"] = False
        response = self.put(url_for("api.user", user=user), data)
        self.assert200(response)
        self.assertFalse(response.json["active"])

    def test_user_api_update_email_as_admin(self):
        """A sysadmin still moves an address by hand, for the support cases the
        `/change-email` flow cannot serve (a mailbox the user lost access to)"""
        self.login(AdminFactory())
        user = UserFactory()
        data = user.to_dict()
        data["email"] = "new.address@example.org"
        response = self.put(url_for("api.user", user=user), data)
        self.assert200(response)
        user.reload()
        self.assertEqual(user.email, "new.address@example.org")

    def test_user_api_update_email_as_admin_links_pending_email_invitations(self):
        self.login(AdminFactory())
        user = UserFactory()
        organization = OrganizationFactory(
            requests=[MembershipRequest(kind="invitation", email="new.address@example.org")]
        )
        data = user.to_dict()
        data["email"] = "New.Address@example.org"

        response = self.put(url_for("api.user", user=user), data)
        self.assert200(response)

        organization.reload()
        assert organization.requests[0].user == user
        assert organization.requests[0].email is None

    def test_user_api_update_with_website(self):
        """It should raise a 400"""
        self.login(AdminFactory())
        user = UserFactory()
        data = user.to_dict()
        data["website"] = "foo"
        response = self.put(url_for("api.user", user=user), data)
        self.assert400(response)
        data["website"] = faker.url()
        response = self.put(url_for("api.user", user=user), data)
        self.assert200(response)

    def test_user_api_update_with_a_non_admin_connected_user(self):
        """It should raise a 403"""
        user = UserFactory()
        self.login(user)
        data = user.to_dict()
        response = self.put(url_for("api.user", user=user), data)
        self.assert403(response)

    def test_user_api_update_with_an_existing_role(self):
        """It should update a user"""
        self.login(AdminFactory())
        user = UserFactory()
        data = user.to_dict()
        data["roles"] = ["admin"]
        response = self.put(url_for("api.user", user=user), data)
        self.assert200(response)
        self.assertEqual(response.json["roles"], ["admin"])
        # Assert on the stored user, not only on the marshalled response: the role name
        # has to be resolved into a `Role` reference for the grant to survive the save.
        user.reload()
        self.assertTrue(user.sysadmin)

    def test_user_api_update_removing_roles(self):
        """An admin should be able to demote a user with an empty roles list"""
        self.login(AdminFactory())
        user = AdminFactory()
        self.assertTrue(user.sysadmin)
        data = user.to_dict()
        data["roles"] = []
        response = self.put(url_for("api.user", user=user), data)
        self.assert200(response)
        user.reload()
        self.assertEqual(user.roles, [])
        self.assertFalse(user.sysadmin)

    def test_user_api_update_with_a_non_existing_role(self):
        """It should raise a 400"""
        self.login(AdminFactory())
        user = UserFactory()
        data = user.to_dict()
        data["roles"] = ["non_existing_role"]
        response = self.put(url_for("api.user", user=user), data)
        self.assert400(response)

    def test_user_roles(self):
        """It should list the roles"""
        self.login(AdminFactory())
        response = self.get(url_for("api.user_roles"))
        self.assert200(response)
        self.assertEqual(response.json, [{"name": "admin"}])

    def test_delete_user(self):
        user = AdminFactory()
        self.login(user)
        user_to_delete = UserFactory()
        file = create_test_image()
        discussion = DiscussionFactory(
            user=user_to_delete,
            discussion=[
                MessageDiscussionFactory(posted_by=user_to_delete),
                MessageDiscussionFactory(posted_by=user_to_delete),
            ],
        )

        response = self.post(
            url_for("api.user_avatar", user=user_to_delete),
            {"file": (file, "test.png")},
            json=False,
        )
        with capture_mails() as mails:
            response = self.delete(url_for("api.user", user=user_to_delete))
            self.assertEqual(list(storages.avatars.list_files()), [])
            self.assert204(response)
            self.assertEqual(len(mails), 1)

        user_to_delete.reload()
        response = self.delete(url_for("api.user", user=user_to_delete))
        self.assert410(response)
        response = self.delete(url_for("api.user", user=user))
        self.assert403(response)

        # discussions are kept by default
        discussion.reload()
        assert len(discussion.discussion) == 2
        assert discussion.discussion[1].content != "DELETED"

    def test_delete_user_removes_pending_membership_requests(self):
        user = AdminFactory()
        self.login(user)
        applicant = UserFactory()
        pending_request = MembershipRequest(user=applicant, comment="please")
        refused_request = MembershipRequest(
            user=applicant, comment="old", status="refused", refusal_comment="no"
        )
        other_request = MembershipRequest(user=UserFactory(), comment="mine")
        organization = OrganizationFactory(
            members=[Member(user=user, role="admin")],
            requests=[pending_request, refused_request, other_request],
        )
        # An account can only have one pending entry per organization, so the
        # invitation lives in another one.
        inviting_organization = OrganizationFactory(
            requests=[MembershipRequest(kind="invitation", user=applicant)]
        )

        response = self.delete(url_for("api.user", user=applicant))
        self.assert204(response)

        organization.reload()
        assert [r.id for r in organization.requests] == [refused_request.id, other_request.id]
        inviting_organization.reload()
        assert inviting_organization.requests == []

    def test_delete_user_removes_pending_membership_requests_in_deleted_organization(self):
        """Ensure account deletion removes pending requests/invitations even when the org is deleted."""
        user = AdminFactory()
        self.login(user)
        applicant = UserFactory()
        pending_request = MembershipRequest(user=applicant, comment="please")
        organization = OrganizationFactory(
            members=[Member(user=user, role="admin")],
            requests=[pending_request],
        )
        inviting_organization = OrganizationFactory(
            requests=[MembershipRequest(kind="invitation", user=applicant)],
            deleted=datetime.now(UTC),
        )

        response = self.delete(url_for("api.user", user=applicant))
        self.assert204(response)

        organization.reload()
        assert organization.requests == []
        inviting_organization.reload()
        assert inviting_organization.requests == []

    def test_delete_user_without_notify(self):
        user = AdminFactory()
        self.login(user)
        user_to_delete = UserFactory()

        with capture_mails() as mails:
            response = self.delete(url_for("api.user", user=user_to_delete, no_mail=True))
            self.assert204(response)
            self.assertEqual(len(mails), 0)

    def test_delete_user_with_comments_deletion(self):
        user = AdminFactory()
        self.login(user)
        user_to_delete = UserFactory()
        dataset = DatasetFactory(owner=user_to_delete)
        discussion_only_user = DiscussionFactory(
            user=user_to_delete,
            subject=dataset,
            discussion=[
                MessageDiscussionFactory(posted_by=user_to_delete),
                MessageDiscussionFactory(posted_by=user_to_delete),
            ],
        )
        discussion_with_other = DiscussionFactory(
            user=user,
            subject=dataset,
            discussion=[
                MessageDiscussionFactory(posted_by=user),
                MessageDiscussionFactory(posted_by=user_to_delete),
            ],
        )

        response = self.delete(url_for("api.user", user=user_to_delete, delete_comments=True))
        self.assert204(response)

        assert Discussion.objects(id=discussion_only_user.id).first() is None
        discussion_with_other.reload()
        assert discussion_with_other.discussion[1].content == "DELETED"

    def test_delete_user_with_false_options(self):
        """`false` in the query string means false, not a non-empty string."""
        user = AdminFactory()
        self.login(user)
        user_to_delete = UserFactory()
        discussion = DiscussionFactory(
            user=user_to_delete,
            subject=DatasetFactory(),
            discussion=[MessageDiscussionFactory(posted_by=user_to_delete)],
        )

        with capture_mails() as mails:
            response = self.delete(
                url_for("api.user", user=user_to_delete, no_mail="false", delete_comments="false")
            )
        self.assert204(response)

        assert len(mails) == 1
        assert Discussion.objects(id=discussion.id).first() is not None

    def test_rotate_password_as_admin(self):
        """A sysadmin can request a password rotation for any user."""
        self.login(AdminFactory())
        user = UserFactory()
        previous_uniquifier = user.fs_uniquifier

        response = self.post(url_for("api.rotate_user_password", user=user))
        self.assert204(response)

        user.reload()
        assert user.password_rotation_demanded is not None
        # The uniquifier must change to invalidate any active session
        assert user.fs_uniquifier != previous_uniquifier

    def test_rotate_password_as_non_admin(self):
        """A non-admin user cannot rotate another user's password."""
        self.login()
        target = UserFactory()

        response = self.post(url_for("api.rotate_user_password", user=target))
        self.assert403(response)

        target.reload()
        assert target.password_rotation_demanded is None

    def test_rotate_password_unauthenticated(self):
        """An unauthenticated request cannot rotate a password."""
        target = UserFactory()

        response = self.post(url_for("api.rotate_user_password", user=target))
        self.assert401(response)

        target.reload()
        assert target.password_rotation_demanded is None

    def test_password_rotation_fields_visible_to_admin(self):
        """The password rotation fields are exposed to sysadmins."""
        self.login(AdminFactory())
        rotation_demanded = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        rotation_performed = datetime(2025, 1, 16, 11, 0, 0, tzinfo=UTC)
        user = UserFactory(
            password_rotation_demanded=rotation_demanded,
            password_rotation_performed=rotation_performed,
        )

        response = self.get(url_for("api.user", user=user))
        self.assert200(response)

        assert response.json["password_rotation_demanded"] is not None
        assert response.json["password_rotation_performed"] is not None

    def test_password_rotation_fields_hidden_from_non_admin(self):
        """The password rotation fields are not exposed to non-admins."""
        self.login()
        user = UserFactory(
            password_rotation_demanded=datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC),
        )

        response = self.get(url_for("api.user", user=user))
        self.assert200(response)

        assert response.json["password_rotation_demanded"] is None
        assert response.json["password_rotation_performed"] is None

    def test_password_rotation_fields_visible_on_me(self):
        """The password rotation fields are exposed on the /me endpoint for the user themselves."""
        rotation_demanded = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        user = UserFactory(password_rotation_demanded=rotation_demanded)
        self.login(user)

        response = self.get(url_for("api.me"))
        self.assert200(response)

        assert response.json["password_rotation_demanded"] is not None

    def test_last_login_at_visible_to_admin(self):
        """The last_login_at field is exposed to sysadmins."""
        self.login(AdminFactory())
        last_login = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        user = UserFactory(current_login_at=last_login)

        response = self.get(url_for("api.user", user=user))
        self.assert200(response)

        assert response.json["last_login_at"] is not None

    def test_last_login_at_hidden_from_non_admin(self):
        """The last_login_at field is not exposed to non-admins, even on their own user page."""
        last_login = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        user = UserFactory(current_login_at=last_login)
        self.login(user)

        response = self.get(url_for("api.user", user=user))
        self.assert200(response)

        assert response.json["last_login_at"] is None

    def test_last_login_at_visible_on_me(self):
        """The last_login_at field is exposed on the /me endpoint for the user themselves."""
        last_login = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        user = UserFactory(current_login_at=last_login)
        self.login(user)

        response = self.get(url_for("api.me"))
        self.assert200(response)

        assert response.json["last_login_at"] is not None

    def test_contact_points(self):
        user = AdminFactory()
        self.login(user)
        user = UserFactory()
        data = {
            "email": "mooneywayne@cobb-cochran.com",
            "name": "Martin Schultz",
            "owner": str(user.id),
            "role": "contact",
        }

        response = self.post(url_for("api.contact_points"), data)
        self.assert201(response)

        response = self.get(url_for("api.user_contact_points", user=user))
        self.assert200(response)

        assert response.json["data"][0]["name"] == data["name"]
        assert response.json["data"][0]["email"] == data["email"]


class OrgInvitationsAPITest(APITestCase):
    def test_list_org_invitations(self):
        """Test listing pending organization invitations."""
        user = self.login()
        admin = UserFactory()
        invitation = MembershipRequest(
            kind="invitation", user=user, created_by=admin, role="editor", comment="Welcome!"
        )
        organization = OrganizationFactory(
            members=[Member(user=admin, role="admin")], requests=[invitation]
        )

        response = self.get(url_for("api.my_org_invitations"))
        self.assert200(response)

        organization.reload()
        assert response.json == [
            {
                "id": str(invitation.id),
                "organization": marshal(organization, Organization.__ref_fields__),
                "role": "editor",
                "comment": "Welcome!",
                "created": f"{organization.requests[0].created.isoformat()}+00:00",
                "assignments": [],
            }
        ]

    def test_list_org_invitations_empty(self):
        """Test listing invitations when there are none."""
        self.login()

        response = self.get(url_for("api.my_org_invitations"))
        self.assert200(response)

        assert len(response.json) == 0

    def test_list_org_invitations_excludes_requests(self):
        """Test that membership requests are not listed as invitations."""
        user = self.login()
        request = MembershipRequest(kind="request", user=user, comment="Please add me")
        OrganizationFactory(requests=[request])

        response = self.get(url_for("api.my_org_invitations"))
        self.assert200(response)

        assert len(response.json) == 0

    def test_accept_org_invitation(self):
        """Test accepting an organization invitation."""
        user = self.login()
        admin = UserFactory()
        invitation = MembershipRequest(
            kind="invitation", user=user, created_by=admin, role="editor"
        )
        organization = OrganizationFactory(
            members=[Member(user=admin, role="admin")], requests=[invitation]
        )

        response = self.post(url_for("api.accept_org_invitation", id=invitation.id))
        self.assert200(response)

        organization.reload()
        assert organization.is_member(user)
        member = organization.member(user)
        assert member.role == "editor"
        assert organization.requests[0].status == "accepted"
        assert organization.requests[0].handled_by == user
        assert organization.requests[0].handled_on is not None

    def test_accept_org_invitation_not_found(self):
        """Test accepting a non-existent invitation."""
        self.login()

        response = self.post(
            url_for("api.accept_org_invitation", id="00000000-0000-0000-0000-000000000000")
        )
        self.assert404(response)

    def test_accept_org_invitation_already_accepted(self):
        """Test accepting an already accepted invitation."""
        user = self.login()
        admin = UserFactory()
        invitation = MembershipRequest(
            kind="invitation", user=user, created_by=admin, role="editor", status="accepted"
        )
        OrganizationFactory(
            members=[Member(user=admin, role="admin"), Member(user=user, role="editor")],
            requests=[invitation],
        )

        response = self.post(url_for("api.accept_org_invitation", id=invitation.id))
        self.assert400(response)

    def test_refuse_org_invitation(self):
        """Test refusing an organization invitation."""
        user = self.login()
        admin = UserFactory()
        invitation = MembershipRequest(
            kind="invitation", user=user, created_by=admin, role="editor"
        )
        organization = OrganizationFactory(
            members=[Member(user=admin, role="admin")], requests=[invitation]
        )

        response = self.post(url_for("api.refuse_org_invitation", id=invitation.id))
        self.assert200(response)

        organization.reload()
        assert not organization.is_member(user)
        assert organization.requests[0].status == "refused"
        assert organization.requests[0].handled_by == user
        assert organization.requests[0].handled_on is not None

    def test_accept_org_invitation_marks_notification_as_handled(self):
        """Test that accepting an invitation marks the related notification as handled."""
        user = self.login()
        admin = UserFactory()
        invitation = MembershipRequest(
            kind="invitation", user=user, created_by=admin, role="editor"
        )
        organization = OrganizationFactory(
            members=[Member(user=admin, role="admin")], requests=[invitation]
        )
        notification = MembershipRequestNotificationFactory(
            user=user,
            request_organization=organization,
            request_user=user,
            invitation=True,
        )

        self.post(url_for("api.accept_org_invitation", id=invitation.id))

        notification.reload()
        assert notification.handled_at is not None

    def test_refuse_org_invitation_marks_notification_as_handled(self):
        """Test that refusing an invitation marks the related notification as handled."""
        user = self.login()
        admin = UserFactory()
        invitation = MembershipRequest(
            kind="invitation", user=user, created_by=admin, role="editor"
        )
        organization = OrganizationFactory(
            members=[Member(user=admin, role="admin")], requests=[invitation]
        )
        notification = MembershipRequestNotificationFactory(
            user=user,
            request_organization=organization,
            request_user=user,
            invitation=True,
        )

        self.post(url_for("api.refuse_org_invitation", id=invitation.id))

        notification.reload()
        assert notification.handled_at is not None

    def test_cannot_accept_other_user_invitation(self):
        """Test that a user cannot accept another user's invitation."""
        self.login()
        other_user = UserFactory()
        admin = UserFactory()
        invitation = MembershipRequest(
            kind="invitation", user=other_user, created_by=admin, role="editor"
        )
        OrganizationFactory(members=[Member(user=admin, role="admin")], requests=[invitation])

        response = self.post(url_for("api.accept_org_invitation", id=invitation.id))
        self.assert404(response)

    def test_email_invitation_matched_on_registration(self):
        """Test that email invitations are linked to user when they register."""
        admin = UserFactory()
        invitation = MembershipRequest(
            kind="invitation", email="newuser@example.com", created_by=admin, role="editor"
        )
        organization = OrganizationFactory(
            members=[Member(user=admin, role="admin")], requests=[invitation]
        )

        # Create user with the same email - should trigger match_email_invitations
        with capture_mails() as mails:
            new_user = UserFactory(email="newuser@example.com")

        # The invitation mail went out when the invitation was created: registering only
        # makes it reachable in-app, it is not a second thing to announce.
        assert mails == []

        organization.reload()
        assert organization.requests[0].user == new_user
        assert organization.requests[0].email is None

        # A notification should have been created for the new user
        notifications = Notification.objects(user=new_user)
        assert notifications.count() == 1
        assert notifications.first().details.request_organization == organization
        assert notifications.first().type == NotificationType.ORGANIZATION_MEMBERSHIP_INVITED

        # Now the user should see the invitation
        self.login(new_user)
        response = self.get(url_for("api.my_org_invitations"))
        self.assert200(response)

        assert len(response.json) == 1
        assert response.json[0]["organization"]["id"] == str(organization.id)
