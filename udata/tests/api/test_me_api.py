import struct
import zlib
from datetime import UTC, datetime, timedelta
from io import BytesIO

import pytest
from flask import url_for

from udata.core import storages
from udata.core.api_token.models import ApiToken
from udata.core.dataset.activities import UserCreatedDataset
from udata.core.dataset.factories import CommunityResourceFactory, DatasetFactory
from udata.core.discussions.factories import DiscussionFactory
from udata.core.discussions.models import Message as DiscMsg
from udata.core.organization.factories import OrganizationFactory
from udata.core.reuse.factories import ReuseFactory
from udata.core.user.factories import AdminFactory, UserFactory
from udata.i18n import _
from udata.models import Discussion, Follow, Member, User
from udata.tests.helpers import capture_mails, create_test_image
from udata.utils import faker

from . import APITestCase, PytestOnlyAPITestCase, SessionCookieMixin


class MeAPITest(APITestCase):
    def test_get_profile(self):
        """It should fetch my user data on GET"""
        self.login()
        response = self.get(url_for("api.me"))
        self.assert200(response)
        self.assertEqual(response.json["email"], self.user.email)
        self.assertEqual(response.json["first_name"], self.user.first_name)
        assert "roles" not in response.json

    def test_get_profile_with_deleted_org(self):
        """It should not display my membership to deleted organizations"""
        user = self.login()
        org = OrganizationFactory(editors=[user])
        deleted_org = OrganizationFactory(editors=[user], deleted=datetime.now(UTC))
        response = self.get(url_for("api.me"))
        self.assert200(response)
        orgs = [o["id"] for o in response.json["organizations"]]
        self.assertIn(str(org.id), orgs)
        self.assertNotIn(str(deleted_org.id), orgs)

    def test_get_profile_401(self):
        """It should raise a 401 on GET /me if no user is authenticated"""
        response = self.get(url_for("api.me"))
        self.assert401(response)

    def test_my_avatar_upload(self):
        """It should upload an avatar directly into the avatars storage"""
        user = self.login()
        response = self.post(
            url_for("api.my_avatar"),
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

    def test_my_avatar_replacement_removes_previous_files(self):
        user = self.login()
        for _attempt in range(2):
            response = self.post(
                url_for("api.my_avatar"),
                {"file": (create_test_image(), "test.png")},
                json=False,
            )
            self.assert200(response)

        current = storages.stored_image_files(user.reload().avatar)
        self.assertEqual(set(storages.avatars.list_files()), current)

    def test_my_avatar_upload_with_crop(self):
        """It should upload a cropped avatar using the bbox parameter"""
        user = self.login()
        response = self.post(
            url_for("api.my_avatar"),
            {"file": (create_test_image(), "test.png"), "bbox": "10,10,40,40"},
            json=False,
        )
        self.assert200(response)
        self.assertTrue(response.json["success"])

        user.reload()
        self.assertEqual(user.avatar.bbox, [10, 10, 40, 40])

    def test_my_avatar_upload_rejects_invalid_bbox(self):
        """It should reject a bbox that is not four pixel coordinates"""
        self.login()
        for bbox in ("1e400,0,1,1", "nan,0,1,1", "a,b,c,d", "10,10,40", "10,10,40,40,40"):
            with self.subTest(bbox=bbox):
                response = self.post(
                    url_for("api.my_avatar"),
                    {"file": (create_test_image(), "test.png"), "bbox": bbox},
                    json=False,
                )
                self.assert400(response)

    def test_my_avatar_upload_rejects_bbox_outside_of_the_image(self):
        """It should reject a bbox that does not fit in the uploaded image"""
        # Pillow pads a crop reaching outside of the image instead of failing: cropping
        # a 50x50 avatar to 20000x20000 allocates the whole padded surface.
        self.login()
        # `create_test_image` is 50x50: an empty and a reversed box are degenerate too.
        for bbox in ("0,0,20000,20000", "-10,10,40,40", "10,10,10,40", "40,10,10,40"):
            with self.subTest(bbox=bbox):
                response = self.post(
                    url_for("api.my_avatar"),
                    {"file": (create_test_image(), "test.png"), "bbox": bbox},
                    json=False,
                )
                self.assert400(response)

    def test_my_avatar_upload_stores_the_whole_file(self):
        """It should store the complete file, not just what the format check left"""
        # Without optimization and without a max size, flask_storage saves the stream
        # from wherever its cursor is: any byte consumed by the format check would be
        # missing from the stored avatar.
        self.app.config["FS_IMAGES_OPTIMIZE"] = False
        user = self.login()
        image = create_test_image()
        expected_size = len(image.getvalue())

        response = self.post(
            url_for("api.my_avatar"),
            {"file": (image, "test.png")},
            json=False,
        )
        self.assert200(response)

        user.reload()
        self.assertEqual(len(storages.avatars.read(user.avatar.filename)), expected_size)

    def test_my_avatar_upload_rejects_non_image(self):
        """It should reject a non-image file"""
        self.login()
        response = self.post(
            url_for("api.my_avatar"),
            {"file": (BytesIO(b"not an image"), "payload.txt")},
            json=False,
        )
        self.assert400(response)

    def test_my_avatar_upload_rejects_lying_mimetype(self):
        """It should reject a file whose content does not match its declared mimetype"""
        self.login()
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"><rect width="10" height="10"/></svg>'
        response = self.post(
            url_for("api.my_avatar"),
            {"file": (BytesIO(svg), "logo.svg", "image/png")},
            json=False,
        )
        self.assert400(response)

    def test_my_avatar_upload_rejects_decompression_bomb(self):
        """It should reject a valid image announcing more pixels than Pillow decodes"""
        self.login()

        def chunk(chunk_type, data):
            return (
                struct.pack(">I", len(data))
                + chunk_type
                + data
                + struct.pack(">I", zlib.crc32(chunk_type + data))
            )

        # A 69 bytes PNG announcing 20000x20000 pixels: `Image.open` refuses it right
        # after reading the header, before any decoding.
        bomb = (
            b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", 20000, 20000, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\x00" * 100))
            + chunk(b"IEND", b"")
        )
        response = self.post(
            url_for("api.my_avatar"),
            {"file": (BytesIO(bomb), "bomb.png")},
            json=False,
        )
        self.assert400(response)

    def test_my_avatar_upload_without_file(self):
        """It should reject an upload without any file"""
        self.login()
        response = self.post(url_for("api.my_avatar"), {}, json=False)
        self.assert400(response)

    def test_update_profile(self):
        """It should update my profile from the API"""
        self.login()
        data = self.user.to_dict()
        self.assertTrue(self.user.active)
        data["about"] = "new about"
        data["active"] = False
        response = self.put(url_for("api.me"), data)
        self.assert200(response)
        self.assertEqual(User.objects.count(), 1)
        self.user.reload()
        self.assertEqual(self.user.about, "new about")
        self.assertTrue(self.user.active)

    def test_update_profile_cannot_mark_as_deleted(self):
        """An account is deleted through `DELETE /me`, which anonymises it and purges
        what it owns. A patch would only raise the flag, leaving the data behind."""
        self.login()
        data = self.user.to_dict()
        data["deleted"] = "2026-01-01T00:00:00+00:00"
        response = self.put(url_for("api.me"), data)
        self.assert200(response)
        self.user.reload()
        self.assertIsNone(self.user.deleted)

    def test_update_profile_rejects_urls_in_name(self):
        """It should reject URLs embedded in first_name/last_name"""
        self.login()
        data = self.user.to_dict()
        data["first_name"] = "John http://dumdum.fr"
        response = self.put(url_for("api.me"), data)
        self.assert400(response)
        assert "first_name" in response.json["errors"]

        data = self.user.to_dict()
        data["last_name"] = "Doe https://etalab.studio"
        response = self.put(url_for("api.me"), data)
        self.assert400(response)
        assert "last_name" in response.json["errors"]

    @pytest.mark.options(SPAM_ALLOWED_LANGS=["fr"])
    def test_update_profile_with_a_long_website(self):
        """The spam check runs on `website`, but a URL has no language to detect."""
        self.login()
        data = self.user.to_dict()
        data["website"] = "https://example.com/organizations/centre-de-la-propriete"
        response = self.put(url_for("api.me"), data)
        self.assert200(response)
        self.user.reload()
        self.assertEqual(self.user.website, data["website"])

    def test_get_profile_exposes_creation_date_as_since(self):
        """`since` should expose the registration date (created_at), not null"""
        self.login()
        response = self.get(url_for("api.me"))
        self.assert200(response)
        self.assertIsNotNone(response.json["since"])
        self.assertEqual(response.json["since"], self.user.created_at.isoformat())

    def test_update_profile_rejects_invalid_email(self):
        """It should reject a malformed email"""
        self.login()
        data = self.user.to_dict()
        data["email"] = "not-an-email"
        response = self.put(url_for("api.me"), data)
        self.assert400(response)
        assert "email" in response.json["errors"]

    @pytest.mark.options(DEFAULT_LANGUAGE="en")
    def test_update_profile_cannot_change_email(self):
        """A new address is only granted by the `/change-email` confirmation flow"""
        self.login()
        previous_email = self.user.email
        data = self.user.to_dict()
        data["email"] = "someone.else@example.org"
        response = self.put(url_for("api.me"), data)
        self.assert400(response)
        assert response.json["errors"]["email"] == "Cannot modify email after creation"
        self.user.reload()
        self.assertEqual(self.user.email, previous_email)

    def test_sysadmin_profile_cannot_bypass_email_confirmation(self):
        admin = self.login(AdminFactory())
        previous_email = admin.email
        self.assert400(self.put(url_for("api.me"), {"email": "new@example.org"}))
        assert admin.reload().email == previous_email

    def test_update_profile_ignores_roles_and_active(self):
        """A non-admin must not grant themselves roles or toggle active via /me"""
        self.login()
        self.assertEqual(self.user.roles, [])
        self.assertTrue(self.user.active)
        data = self.user.to_dict()
        data["roles"] = ["admin"]
        data["active"] = False
        response = self.put(url_for("api.me"), data)
        self.assert200(response)
        self.user.reload()
        self.assertEqual(self.user.roles, [])
        self.assertTrue(self.user.active)
        self.assertFalse(self.user.sysadmin)

    def test_my_metrics(self):
        self.login()
        response = self.get(url_for("api.my_metrics"))
        self.assert200(response)
        self.assertEqual(response.json["resources_availability"], 100.0)
        self.assertEqual(response.json["datasets_org_count"], 0)
        self.assertEqual(response.json["followers_org_count"], 0)
        self.assertEqual(response.json["datasets_count"], 0)
        self.assertEqual(response.json["followers_count"], 0)

    def test_my_reuses(self):
        user = self.login()
        reuses = [ReuseFactory(owner=user) for _ in range(2)]

        response = self.get(url_for("api.my_reuses"))
        self.assert200(response)

        self.assertEqual(len(response.json), len(reuses))

    def test_my_org_datasets(self):
        user = self.login()
        organization = OrganizationFactory(editors=[user])
        community_resources = [DatasetFactory(owner=user) for _ in range(2)]
        org_datasets = [DatasetFactory(organization=organization) for _ in range(2)]

        response = self.get(url_for("api.my_org_datasets"))
        self.assert200(response)
        self.assertEqual(len(response.json), len(community_resources) + len(org_datasets))

    def test_my_org_datasets_with_search(self):
        user = self.login()
        organization = OrganizationFactory(editors=[user])
        datasets = [
            DatasetFactory(owner=user, title="foô"),
        ]
        org_datasets = [
            DatasetFactory(organization=organization, title="foô"),
        ]

        # Should not be listed.
        DatasetFactory(owner=user)
        DatasetFactory(organization=organization)

        response = self.get(url_for("api.my_org_datasets", q="foô"))
        self.assert200(response)
        self.assertEqual(len(response.json), len(datasets) + len(org_datasets))

    def test_my_org_community_resources(self):
        user = self.login()
        organization = OrganizationFactory(editors=[user])
        community_resources = [CommunityResourceFactory(owner=user) for _ in range(2)]
        org_community_resources = [
            CommunityResourceFactory(organization=organization) for _ in range(2)
        ]

        response = self.get(url_for("api.my_org_community_resources"))
        self.assert200(response)
        self.assertEqual(
            len(response.json), len(community_resources) + len(org_community_resources)
        )

    def test_my_org_community_resources_with_search(self):
        user = self.login()
        organization = OrganizationFactory(editors=[user])
        community_resources = [
            CommunityResourceFactory(owner=user, title="foô"),
        ]
        org_community_resources = [
            CommunityResourceFactory(organization=organization, title="foô"),
        ]

        # Should not be listed.
        CommunityResourceFactory(owner=user)
        CommunityResourceFactory(organization=organization)

        response = self.get(url_for("api.my_org_community_resources", q="foô"))
        self.assert200(response)
        self.assertEqual(
            len(response.json), len(community_resources) + len(org_community_resources)
        )

    def test_my_org_reuses(self):
        user = self.login()
        organization = OrganizationFactory(editors=[user])
        reuses = [ReuseFactory(owner=user) for _ in range(2)]
        org_reuses = [ReuseFactory(organization=organization) for _ in range(2)]

        response = self.get(url_for("api.my_org_reuses"))
        self.assert200(response)
        self.assertEqual(len(response.json), len(reuses) + len(org_reuses))

    def test_my_org_reuses_with_search(self):
        user = self.login()
        organization = OrganizationFactory(editors=[user])
        reuses = [
            ReuseFactory(owner=user, title="foô"),
        ]
        org_reuses = [
            ReuseFactory(organization=organization, title="foô"),
        ]

        # Should not be listed.
        ReuseFactory(owner=user)
        ReuseFactory(organization=organization)

        response = self.get(url_for("api.my_org_reuses", q="foô"))
        self.assert200(response)
        self.assertEqual(len(response.json), len(reuses) + len(org_reuses))

    def test_my_org_discussions(self):
        user = self.login()
        organization = OrganizationFactory(editors=[user])
        reuse = ReuseFactory(owner=user)
        org_reuse = ReuseFactory(organization=organization)
        dataset = DatasetFactory(owner=user)
        org_dataset = DatasetFactory(organization=organization)

        discussions = [
            Discussion.objects.create(subject=dataset, title="", user=user),
            Discussion.objects.create(subject=org_dataset, title="", user=user),
            Discussion.objects.create(subject=reuse, title="", user=user),
            Discussion.objects.create(subject=org_reuse, title="", user=user),
        ]

        # Should not be listed
        Discussion.objects.create(subject=DatasetFactory(), title="", user=user)
        Discussion.objects.create(subject=ReuseFactory(), title="", user=user)

        response = self.get(url_for("api.my_org_discussions"))
        self.assert200(response)
        self.assertEqual(len(response.json), len(discussions))

    def test_my_org_discussions_with_search(self):
        user = self.login()
        organization = OrganizationFactory(editors=[user])
        reuse = ReuseFactory(owner=user)
        org_reuse = ReuseFactory(organization=organization)
        dataset = DatasetFactory(owner=user)
        org_dataset = DatasetFactory(organization=organization)

        discussions = [
            Discussion.objects.create(subject=dataset, title="foô", user=user),
            Discussion.objects.create(subject=org_reuse, title="foô", user=user),
        ]

        # Should not be listed.
        (Discussion.objects.create(subject=reuse, title="", user=user),)
        (Discussion.objects.create(subject=org_dataset, title="", user=user),)

        # Should really not be listed.
        Discussion.objects.create(subject=DatasetFactory(), title="foô", user=user)
        Discussion.objects.create(subject=ReuseFactory(), title="foô", user=user)

        response = self.get(url_for("api.my_org_discussions", q="foô"))
        self.assert200(response)
        self.assertEqual(len(response.json), len(discussions))

    def test_my_reuses_401(self):
        response = self.get(url_for("api.my_reuses"))
        self.assert401(response)

    def test_get_me_no_apikey_field(self):
        """GET /me should no longer contain the apikey field"""
        self.login()
        response = self.get(url_for("api.me"))
        self.assert200(response)
        self.assertNotIn("apikey", response.json)

    def test_delete(self):
        """It should delete the connected user"""
        user = self.login()
        user_email = user.email
        self.assertIsNone(user.deleted)
        other_user = UserFactory()
        members = [Member(user=user), Member(user=other_user)]
        organization = OrganizationFactory(members=members)
        disc_msg_content = faker.sentence()
        disc_msg = DiscMsg(content=disc_msg_content, posted_by=user)
        other_disc_msg_content = faker.sentence()
        other_disc_msg = DiscMsg(content=other_disc_msg_content, posted_by=other_user)
        discussion = DiscussionFactory(user=user, discussion=[disc_msg, other_disc_msg])
        dataset = DatasetFactory(owner=user)
        reuse = ReuseFactory(owner=user)
        resource = CommunityResourceFactory(owner=user)
        activity = UserCreatedDataset.objects().create(actor=user, related_to=dataset)

        following = Follow.objects().create(follower=user, following=other_user)
        followed = Follow.objects().create(follower=other_user, following=user)

        with capture_mails() as mails:
            response = self.delete(url_for("api.me"))
        self.assertEqual(len(mails), 1)
        self.assertEqual(mails[0].send_to, {user_email})
        self.assertEqual(mails[0].subject, _("Account deletion"))
        self.assert204(response)

        user.reload()
        organization.reload()
        discussion.reload()
        dataset.reload()
        reuse.reload()
        resource.reload()
        activity.reload()

        # The following are deleted
        with self.assertRaises(Follow.DoesNotExist):
            following.reload()
        # The followers are deleted
        with self.assertRaises(Follow.DoesNotExist):
            followed.reload()

        # The personal data of the user are anonymized
        self.assertEqual(user.email, f"{user.id}@deleted")
        self.assertEqual(user.password, None)
        self.assertEqual(user.active, False)
        self.assertEqual(user.first_name, "DELETED")
        self.assertEqual(user.last_name, "DELETED")
        self.assertFalse(bool(user.avatar))
        self.assertEqual(user.avatar_url, None)
        self.assertEqual(user.website, None)
        self.assertEqual(user.about, None)

        # The user is marked as deleted
        self.assertIsNotNone(user.deleted)

        # The user is removed from his organizations
        self.assertEqual(len(organization.members), 1)
        self.assertEqual(organization.members[0].user.id, other_user.id)

        # The discussions are kept but the messages are anonymized
        self.assertEqual(len(discussion.discussion), 2)
        self.assertEqual(discussion.discussion[0].posted_by.fullname, "DELETED DELETED")
        self.assertEqual(discussion.discussion[1].content, other_disc_msg_content)

        # The datasets are unchanged
        self.assertEqual(dataset.owner, user)

        # The reuses are unchanged
        self.assertEqual(reuse.owner, user)

        # The community resources are unchanged
        self.assertEqual(resource.owner, user)

        # The activities are unchanged
        self.assertEqual(activity.actor, user)

    def test_expired_token_auth_returns_401(self):
        """Should return 401 with 'Expired API token' for an expired token"""
        user = UserFactory()
        expired = datetime.now(UTC) - timedelta(hours=1)
        _token, plaintext = ApiToken.generate(user, expires_at=expired)

        response = self.get(url_for("api.me"), headers={"X-API-KEY": plaintext})
        self.assert401(response)
        self.assertIn("Expired", response.json["message"])

    def test_expired_token_with_naive_datetime(self):
        """authenticate() should not crash comparing naive vs aware datetimes"""
        user = UserFactory()
        future_naive = datetime.now(UTC).replace(tzinfo=None) + timedelta(days=30)
        _token, plaintext = ApiToken.generate(user, expires_at=future_naive)

        result, error = ApiToken.authenticate(plaintext)
        self.assertIsNotNone(result)
        self.assertIsNone(error)

        # Also verify the expired naive case
        past_naive = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1)
        _token2, plaintext2 = ApiToken.generate(user, expires_at=past_naive)

        result2, error2 = ApiToken.authenticate(plaintext2)
        self.assertIsNone(result2)
        self.assertEqual(error2, "expired")

    def test_revoked_token_auth_returns_401(self):
        """Should return 401 with 'Revoked API token' for a revoked token"""
        user = UserFactory()
        token, plaintext = ApiToken.generate(user)
        token.revoke()

        response = self.get(url_for("api.me"), headers={"X-API-KEY": plaintext})
        self.assert401(response)
        self.assertIn("Revoked", response.json["message"])


class PersonalTokenTest(PytestOnlyAPITestCase):
    def create_token(self, **fields):
        response = self.post(url_for("api.api_tokens"), {"owner": f"user:{self.user.id}", **fields})
        self.assert201(response)
        return response.json

    @pytest.mark.parametrize("factory", [UserFactory, AdminFactory])
    def test_default_token_inherits_permissions_without_platform_grants(self, factory):
        self.login(factory())
        token = self.create_token()
        assert token["token"].startswith("udata_")
        assert "token_prefix" in token
        assert token["inherit_permissions"] is True
        assert token["grants"] == []

    @pytest.mark.parametrize("body", [[1, 2, 3], 1, "name"])
    def test_create_token_with_non_object_body(self, body):
        self.login()
        response = self.post(url_for("api.api_tokens"), body)
        self.assert400(response)
        assert response.json["errors"] == {"request": "expecting a JSON object"}
        assert self.get(url_for("api.api_tokens", owner=f"user:{self.user.id}")).json == []

    def test_create_token_with_sysadmin_role(self):
        self.login(AdminFactory())
        grants = [{"scope": "platform", "role": "sysadmin"}]
        token = self.create_token(grants=grants)
        assert token["inherit_permissions"] is False
        assert token["grants"] == grants
        assert "scopes" not in token

    def test_duplicate_key_grants(self):
        org = OrganizationFactory(admins=[self.login()])
        grant = {"scope": f"organization:{org.id}", "permission": "dataset:update"}
        payload = {"owner": f"user:{self.user.id}", "grants": [grant, grant]}
        self.assert400(self.post(url_for("api.api_tokens"), payload))
        assert ApiToken.objects.count() == 0

    @pytest.mark.parametrize(
        "factory,fields,status",
        [
            (UserFactory, {"grants": [{"scope": "platform", "role": "sysadmin"}]}, 403),
            (AdminFactory, {"scopes": ["sysadmin"]}, 400),
            (UserFactory, {"expires_at": "not-a-date"}, 400),
            (UserFactory, {"expires_at": "2020-01-01T00:00:00"}, 400),
            (UserFactory, {"permissions": []}, 400),
        ],
        ids=["missing-role", "obsolete-scopes", "invalid-date", "past-date", "misspelled-grants"],
    )
    def test_rejected_token_is_not_saved(self, factory, fields, status):
        self.login(factory())
        response = self.post(url_for("api.api_tokens"), {"owner": f"user:{self.user.id}", **fields})
        self.assertStatus(response, status)
        assert ApiToken.objects.count() == 0

    def test_create_token_with_expiration(self):
        self.login()
        expires_at = (datetime.now(UTC) + timedelta(days=1)).replace(microsecond=0)
        token = self.create_token(expires_at=expires_at.replace(tzinfo=None).isoformat())
        assert datetime.fromisoformat(token["expires_at"]) == expires_at

    def test_list_tokens_omits_plaintext(self):
        self.login()
        first = self.create_token(name="My CI token")
        assert first["name"] == "My CI token"
        second = self.create_token(name="Token 2")

        response = self.get(url_for("api.api_tokens", owner=f"user:{self.user.id}"))
        self.assert200(response)
        assert {token["id"] for token in response.json} == {first["id"], second["id"]}
        assert len(response.json) == 2
        for token in response.json:
            assert "token" not in token
            assert "token_prefix" in token

    def test_revocation_only_disables_the_selected_token(self):
        self.login()
        first = self.create_token(name="Token 1")
        second = self.create_token(name="Token 2")
        assert ApiToken.authenticate(first["token"])[0] is not None
        assert ApiToken.authenticate(second["token"])[0] is not None

        url = url_for("api.api_token", api_token=first["id"])
        self.assert204(self.delete(url))
        assert ApiToken.authenticate(first["token"]) == (None, "revoked")
        assert ApiToken.authenticate(second["token"])[0] is not None

        response = self.get(url_for("api.api_tokens", owner=f"user:{self.user.id}"))
        self.assert200(response)
        assert [token["id"] for token in response.json] == [second["id"]]
        self.assert410(self.delete(url))

    def test_revoke_nonexistent_token(self):
        self.login()
        self.assert404(self.delete(url_for("api.api_token", api_token="000000000000000000000000")))


@pytest.mark.options(
    CAPTCHETAT_BASE_URL=None,
    SESSION_COOKIE_SECURE=False,
    SESSION_COOKIE_DOMAIN=None,
    CDATA_BASE_URL="http://cdata.test",
    SECURITY_FRESHNESS=timedelta(hours=24),
)
class ApiTokenCreationTest(SessionCookieMixin, PytestOnlyAPITestCase):
    def test_a_fresh_session_passes_the_freshness_check(self):
        self.sign_in_with_password()

        self.assertStatus(self.get(url_for("api.my_session_freshness")), 204)

    def test_a_stale_session_fails_the_freshness_check(self):
        self.sign_in_with_password(signed_in_ago=timedelta(days=2))

        # As cdata asks: without it, flask-security redirects to its verify view.
        response = self.get(
            url_for("api.my_session_freshness"), headers={"Accept": "application/json"}
        )

        self.assert401(response)
        assert response.json["response"]["reauth_required"]

    @pytest.mark.parametrize("fields", [{"name": "My CI token"}, {}], ids=["named", "unnamed"])
    def test_creation_mail_identifies_token_by_name_or_prefix(self, fields):
        user = self.sign_in_with_password()

        with capture_mails() as mails:
            response = self.post(url_for("api.api_tokens"), {"owner": f"user:{user.id}", **fields})

        self.assert201(response)
        assert [mail.recipients for mail in mails] == [["jane@example.org"]]
        assert fields.get("name", response.json["token_prefix"]) in mails[0].body
        # The mail leads to the revocation, should the key not be the account holder's.
        assert "http://cdata.test/admin/me/profile" in mails[0].body
        assert ApiToken.objects(user=user).count() == 1

    def test_creating_a_token_requires_a_fresh_session(self):
        user = self.sign_in_with_password(signed_in_ago=timedelta(days=2))

        with capture_mails() as mails:
            response = self.post(
                url_for("api.api_tokens"), {"owner": f"user:{user.id}", "name": "My CI token"}
            )

        self.assert401(response)
        assert response.json["response"]["reauth_required"]
        assert mails == []
        assert ApiToken.objects(user=user).count() == 0

    def test_creating_a_token_after_reauthentication(self):
        user = self.sign_in_with_password(signed_in_ago=timedelta(days=2))
        self.assert200(self.post(url_for("security.verify"), {"password": "password"}))

        self.assert201(
            self.post(
                url_for("api.api_tokens"), {"owner": f"user:{user.id}", "name": "My CI token"}
            )
        )

        assert ApiToken.objects(user=user).count() == 1

    def test_an_api_key_cannot_create_another_one(self):
        user = UserFactory()
        plaintext = ApiToken.generate(user)[1]

        with capture_mails() as mails:
            # The second request also carries any cookies set by the first.
            for _attempt in range(2):
                response = self.post(
                    url_for("api.api_tokens"),
                    {"owner": f"user:{user.id}", "name": "Another key"},
                    headers={"X-API-KEY": plaintext},
                )
                self.assert401(response)
                assert response.json["response"]["reauth_required"]

        assert mails == []
        assert ApiToken.objects(user=user).count() == 1
