from datetime import UTC, datetime
from io import BytesIO, StringIO

import pytest
from flask import url_for
from mongoengine.context_managers import query_counter
from PIL import Image

import udata.core.organization.constants as org_constants
from udata.core import csv, storages
from udata.core.badges.factories import badge_factory
from udata.core.badges.signals import on_badge_added, on_badge_removed
from udata.core.dataservices.factories import DataserviceFactory
from udata.core.dataset.factories import DatasetFactory, ResourceFactory
from udata.core.discussions.factories import DiscussionFactory
from udata.core.edito_blocs.models import (
    AccordionItemBloc,
    AccordionListBloc,
    DatasetBloc,
    MarkdownBloc,
    SectionBloc,
    TitleBloc,
)
from udata.core.organization.factories import (
    MembershipRequestNotificationFactory,
    OrganizationFactory,
)
from udata.core.reuse.factories import ReuseFactory
from udata.core.user.factories import AdminFactory, UserFactory
from udata.features.notifications.constants import NotificationType
from udata.features.notifications.models import Notification
from udata.i18n import _
from udata.models import Discussion, Follow, Member, MembershipRequest, Organization
from udata.tests.api import PytestOnlyAPITestCase
from udata.tests.helpers import (
    assert200,
    assert201,
    assert204,
    assert400,
    assert403,
    assert404,
    assert410,
    assert_emit,
    assert_not_emit,
    assert_starts_with,
    assert_status,
    capture_mails,
    create_test_image,
)
from udata.utils import faker


class OrganizationAPITest(PytestOnlyAPITestCase):
    def test_organization_api_list(self):
        """It should fetch an organization list from the API"""
        organizations = OrganizationFactory.create_batch(3)

        response = self.get(url_for("api.organizations"))
        assert200(response)
        assert len(response.json["data"]) == len(organizations)

    @pytest.mark.parametrize(
        "sort", ["name", "reuses", "datasets", "followers", "views", "created", "last_modified"]
    )
    def test_organization_api_list_sorts(self, sort):
        # Values are chosen so that neither order of any sort matches the default one
        # (`-created_at`: second, first, third), except `-created` which is the default.
        # `last_modified` follows the creation order since every save overwrites it.
        first = OrganizationFactory(
            name="A",
            created_at=datetime(2020, 1, 2, tzinfo=UTC),
            metrics={"reuses": 1, "datasets": 1, "followers": 1, "views": 1},
        )
        second = OrganizationFactory(
            name="B",
            created_at=datetime(2020, 1, 3, tzinfo=UTC),
            metrics={"reuses": 2, "datasets": 2, "followers": 2, "views": 2},
        )
        third = OrganizationFactory(
            name="C",
            created_at=datetime(2020, 1, 1, tzinfo=UTC),
            metrics={"reuses": 3, "datasets": 3, "followers": 3, "views": 3},
        )
        ascending = [third, first, second] if sort == "created" else [first, second, third]

        response = self.get(url_for("api.organizations", sort=sort))
        assert200(response)
        assert [o["id"] for o in response.json["data"]] == [str(o.id) for o in ascending]

        response = self.get(url_for("api.organizations", sort=f"-{sort}"))
        assert200(response)
        assert [o["id"] for o in response.json["data"]] == [str(o.id) for o in ascending[::-1]]

    def test_organization_api_list_default_sort(self):
        first = OrganizationFactory(created_at=datetime(2020, 1, 2, tzinfo=UTC))
        second = OrganizationFactory(created_at=datetime(2020, 1, 3, tzinfo=UTC))
        third = OrganizationFactory(created_at=datetime(2020, 1, 1, tzinfo=UTC))

        response = self.get(url_for("api.organizations"))
        assert200(response)
        assert [o["id"] for o in response.json["data"]] == [
            str(second.id),
            str(first.id),
            str(third.id),
        ]

    def test_organization_api_list_unknown_sort(self):
        response = self.get(url_for("api.organizations", sort="unknown"))
        assert400(response)

    def test_organization_api_list_search(self):
        # Created first, so the default `-created_at` order would put it last.
        best = OrganizationFactory(name="open data open data")
        other = OrganizationFactory(name="open data portal")
        OrganizationFactory(name="open portal")

        # Without an explicit sort, results are ranked by relevance.
        response = self.get(url_for("api.organizations", q="open data"))
        assert200(response)
        assert [o["id"] for o in response.json["data"]] == [str(best.id), str(other.id)]

        # An explicit sort takes precedence over relevance.
        response = self.get(url_for("api.organizations", q="open data", sort="-created"))
        assert200(response)
        assert [o["id"] for o in response.json["data"]] == [str(other.id), str(best.id)]

    def test_organization_api_list_pagination(self):
        OrganizationFactory.create_batch(3)

        response = self.get(url_for("api.organizations", page=2, page_size=2))
        assert200(response)
        assert response.json["total"] == 3
        assert response.json["page"] == 2
        assert response.json["page_size"] == 2
        assert len(response.json["data"]) == 1

    @pytest.mark.parametrize("param", ["q", "name", "business_number_id"])
    def test_organization_api_list_empty_filter_is_ignored(self, param):
        organizations = OrganizationFactory.create_batch(2)

        response = self.get(url_for("api.organizations") + f"?{param}=")
        assert200(response)
        assert len(response.json["data"]) == len(organizations)

    def test_organization_api_list_with_filters(self):
        """It should filter the organization list"""
        org = OrganizationFactory(business_number_id="13002526500013")
        org_public_service = OrganizationFactory()
        org_public_service.add_badge(org_constants.PUBLIC_SERVICE)

        #### Badges ####
        response = self.get(url_for("api.organizations", badge=org_constants.PUBLIC_SERVICE))
        assert200(response)
        assert len(response.json["data"]) == 1
        assert response.json["data"][0]["id"] == str(org_public_service.id)

        response = self.get(url_for("api.organizations", badge="bad-badge"))
        assert400(response)

        #### Name ####
        response = self.get(url_for("api.organizations", name=org.name))
        assert200(response)
        assert len(response.json["data"]) == 1
        assert response.json["data"][0]["id"] == str(org.id)

        response = self.get(url_for("api.organizations", name=org.name.upper()))
        assert200(response)
        assert len(response.json["data"]) == 1
        assert response.json["data"][0]["id"] == str(org.id)

        response = self.get(url_for("api.organizations", name="Some other name"))
        assert200(response)
        assert len(response.json["data"]) == 0

        #### SIRET ####
        response = self.get(url_for("api.organizations", business_number_id=org.business_number_id))
        assert200(response)
        assert len(response.json["data"]) == 1
        assert response.json["data"][0]["id"] == str(org.id)

        response = self.get(url_for("api.organizations", business_number_id="xxx"))
        assert200(response)
        assert len(response.json["data"]) == 0

    def test_organization_role_api_get(self):
        """It should fetch an organization's roles list from the API"""
        response = self.get(url_for("api.org_roles"))
        assert200(response)

        assert response.json == [
            {
                "id": "admin",
                "label": "Administrateur",
                "description": "Peut gérer l'organisation, les membres et tous les contenus.",
            },
            {
                "id": "editor",
                "label": "Éditeur",
                "description": "Peut créer et modifier tous les contenus de l'organisation.",
            },
            {
                "id": "partial_editor",
                "label": "Éditeur partiel",
                "description": "Peut créer des contenus et modifier seulement certains contenus.",
            },
        ]

    def test_organization_api_get(self):
        """It should fetch an organization from the API"""
        organization = OrganizationFactory()
        response = self.get(url_for("api.organization", org=organization))
        assert200(response)

    def test_organization_api_get_member_user_is_nested_object(self):
        """Member user must be serialized as a nested object, not a string."""
        user = UserFactory(first_name="Normal", last_name="User")
        organization = OrganizationFactory(members=[Member(user=user, role="editor")])
        response = self.get(url_for("api.organization", org=organization))
        assert200(response)
        member = response.json["members"][0]
        assert isinstance(member["user"], dict), (
            f"member.user should be a dict, got {type(member['user'])}: {member['user']}"
        )
        assert member["user"]["first_name"] == "Normal"
        assert member["user"]["last_name"] == "User"
        assert "id" in member["user"]

    def test_organization_logo_upload(self):
        """A member with edit permission should upload a logo"""
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        response = self.post(
            url_for("api.organization_logo", org=org),
            {"file": (create_test_image(), "test.png")},
            json=False,
        )
        assert200(response)
        assert response.json["success"]

        org.reload()
        assert org.logo
        assert org.logo.filename in storages.avatars
        assert org.logo.original in storages.avatars
        assert response.json["image"] == storages.avatars.url(org.logo.filename, external=True)

    def test_organization_logo_upload_with_crop(self):
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        response = self.post(
            url_for("api.organization_logo", org=org),
            {"file": (create_test_image(), "test.png"), "bbox": "10,10,40,40"},
            json=False,
        )
        assert200(response)
        assert org.reload().logo.bbox == [10, 10, 40, 40]

    def test_organization_logo_replacement_removes_previous_files(self):
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        for _attempt in range(2):
            response = self.post(
                url_for("api.organization_logo", org=org),
                {"file": (create_test_image(), "test.png")},
                json=False,
            )
            assert200(response)

        current = storages.stored_image_files(org.reload().logo)
        assert set(storages.avatars.list_files()) == current

    def test_organization_logo_of_an_invalid_organization_leaves_the_files_unchanged(self):
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        url = url_for("api.organization_logo", org=org)
        assert200(self.post(url, {"file": (create_test_image(), "test.png")}, json=False))
        previous = storages.stored_image_files(org.reload().logo)
        # Written directly: the model refuses this color, hence any save of the organization.
        Organization._get_collection().update_one(
            {"_id": org.id}, {"$set": {"banner_color": "white"}}
        )

        assert400(self.post(url, {"file": (create_test_image(), "test.png")}, json=False))
        assert storages.stored_image_files(org.reload().logo) == previous
        assert set(storages.avatars.list_files()) == previous

    def test_organization_logo_too_thin_for_a_thumbnail_leaves_the_files_unchanged(self):
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        url = url_for("api.organization_logo", org=org)
        assert200(self.post(url, {"file": (create_test_image(), "test.png")}, json=False))
        previous = storages.stored_image_files(org.reload().logo)

        # Scaled down to 25 pixels wide, its height rounds to 0: refused after the first files.
        thin = BytesIO()
        Image.new("RGB", (600, 10)).save(thin, "png")
        thin.seek(0)
        assert400(self.post(url, {"file": (thin, "test.png")}, json=False))
        assert storages.stored_image_files(org.reload().logo) == previous
        assert set(storages.avatars.list_files()) == previous

    def test_organization_logo_replacement_survives_a_failing_cleanup(self, monkeypatch, caplog):
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        url = url_for("api.organization_logo", org=org)
        assert200(self.post(url, {"file": (create_test_image(), "test.png")}, json=False))
        previous = org.reload().logo.filename
        previous_files = storages.stored_image_files(org.logo)

        delete = storages.avatars.delete
        attempts = []

        def fail_first(filename):
            attempts.append(filename)
            if len(attempts) == 1:
                raise ConnectionError("storage unavailable")
            delete(filename)

        monkeypatch.setattr(storages.avatars, "delete", fail_first)
        response = self.post(url, {"file": (create_test_image(), "test.png")}, json=False)
        assert200(response)
        current = org.reload().logo.filename
        assert current != previous
        assert response.json["image"] == storages.avatars.url(current, external=True)
        # Only the file that could not be deleted is left, and the log names it.
        assert previous_files & set(storages.avatars.list_files()) == {attempts[0]}
        errors = [record.getMessage() for record in caplog.records if record.levelname == "ERROR"]
        assert errors == [
            f"Could not delete the unreferenced image {attempts[0]} from the avatars storage"
        ]

    def test_organization_logo_replacement_deletes_files_the_storage_says_missing(
        self, monkeypatch
    ):
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        url = url_for("api.organization_logo", org=org)
        assert200(self.post(url, {"file": (create_test_image(), "test.png")}, json=False))

        # The S3 backend answers this for any error of the check, an unavailable service included.
        monkeypatch.setattr(storages.avatars.backend, "exists", lambda filename: False)
        assert200(self.post(url, {"file": (create_test_image(), "test.png")}, json=False))
        current = storages.stored_image_files(org.reload().logo)
        assert set(storages.avatars.list_files()) == current

    def test_organization_logo_replacement_ignores_files_already_missing(self, caplog):
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        url = url_for("api.organization_logo", org=org)
        assert200(self.post(url, {"file": (create_test_image(), "test.png")}, json=False))
        storages.avatars.delete(org.reload().logo.original)

        assert200(self.post(url, {"file": (create_test_image(), "test.png")}, json=False))
        current = storages.stored_image_files(org.reload().logo)
        assert set(storages.avatars.list_files()) == current
        assert not [record for record in caplog.records if record.levelname == "ERROR"]

    def test_organization_logo_upload_forbidden_for_non_member(self):
        """It should forbid a non-member from uploading a logo"""
        self.login()
        org = OrganizationFactory()
        response = self.post(
            url_for("api.organization_logo", org=org),
            {"file": (create_test_image(), "test.png")},
            json=False,
        )
        assert403(response)

    def test_organization_logo_upload_rejects_non_image(self):
        """It should reject a non-image file"""
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        response = self.post(
            url_for("api.organization_logo", org=org),
            {"file": (BytesIO(b"not an image"), "payload.txt")},
            json=False,
        )
        assert400(response)

    def test_organization_api_get_never_exposes_requests(self):
        """Membership requests are served by /membership/, never by the organization"""
        applicant = UserFactory()
        membership_request = MembershipRequest(user=applicant, comment="secret comment")
        organization = OrganizationFactory(requests=[membership_request])

        response = self.get(url_for("api.organization", org=organization))
        assert200(response)
        assert "requests" not in response.json

    def test_organization_api_get_never_exposes_requests_to_org_admin(self):
        """Not even to the members allowed to handle them: they use /membership/"""
        admin = self.login()
        applicant = UserFactory()
        membership_request = MembershipRequest(user=applicant, comment="secret comment")
        organization = OrganizationFactory(
            members=[Member(user=admin, role="admin")], requests=[membership_request]
        )

        response = self.get(url_for("api.organization", org=organization))
        assert200(response)
        assert "requests" not in response.json

    def test_organization_api_get_requests_cannot_be_asked_through_x_fields(self):
        """The field is not part of the model at all, so no mask can bring it back"""
        applicant = UserFactory()
        membership_request = MembershipRequest(user=applicant, comment="secret comment")
        organization = OrganizationFactory(requests=[membership_request])

        response = self.get(
            url_for("api.organization", org=organization), headers={"X-Fields": "requests"}
        )
        assert200(response)
        assert "requests" not in response.json

    def test_organization_api_list_never_exposes_requests(self):
        """Membership requests are not exposed through the organization list either"""
        applicant = UserFactory()
        membership_request = MembershipRequest(user=applicant, comment="secret comment")
        OrganizationFactory(requests=[membership_request])

        response = self.get(url_for("api.organizations"))
        assert200(response)
        assert "requests" not in response.json["data"][0]

    def test_organization_api_get_deleted(self):
        """It should not fetch a deleted organization from the API"""
        organization = OrganizationFactory(deleted=datetime.now(UTC))
        response = self.get(url_for("api.organization", org=organization))
        assert410(response)

    def test_organization_api_get_deleted_but_authorized(self):
        """It should fetch a deleted organization from the API if authorized"""
        user = self.login()
        member = Member(user=user, role="editor")
        organization = OrganizationFactory(deleted=datetime.now(UTC), members=[member])
        response = self.get(url_for("api.organization", org=organization))
        assert200(response)

    def test_organization_api_create(self):
        """It should create an organization from the API"""
        data = OrganizationFactory.as_dict()
        user = self.login()
        response = self.post(url_for("api.organizations"), data)
        assert201(response)
        assert Organization.objects.count() == 1

        org = Organization.objects.first()
        member = org.member(user)
        assert member is not None, "Current user should be a member"
        assert member.role == "admin", "Current user should be an administrator"
        assert org.get_metrics()["members"] == 1

    def test_organization_api_update(self):
        """It should update an organization from the API"""
        user = self.login()
        member = Member(user=user, role="admin")
        org = OrganizationFactory(members=[member])
        data = org.to_dict()
        data["description"] = "new description"
        response = self.put(url_for("api.organization", org=org), data)
        assert200(response)
        assert Organization.objects.count() == 1
        assert Organization.objects.first().description == "new description"

    def test_organization_api_update_preserves_logo(self):
        """Updating an org via PUT must not touch its logo when the client
        echoes the logo URL back in the payload.

        Regression: the logo ImageField was writable, so patch() rebuilt it
        from the raw URL, corrupting the filename and dropping thumbnails and
        original. Logo changes go through the dedicated upload endpoint only.
        """
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])

        # Give the org a real logo with generated thumbnails and original.
        self.post(
            url_for("api.organization_logo", org=org),
            {"file": (create_test_image(), "test.png")},
            json=False,
        )
        org.reload()
        filename = org.logo.filename
        original = org.logo.original
        thumbnails = dict(org.logo.thumbnails)
        assert filename

        # The client fetches the org (logo marshalled as a full URL) and PUTs
        # the whole payload back to change only the description.
        data = self.get(url_for("api.organization", org=org)).json
        assert data["logo"], "The logo URL should be part of the GET payload"
        data["description"] = "new description"
        response = self.put(url_for("api.organization", org=org), data)
        assert200(response)

        org.reload()
        assert org.description == "new description"
        assert org.logo.filename == filename
        assert org.logo.original == original
        assert dict(org.logo.thumbnails) == thumbnails

    def test_organization_api_update_empty_logo_preserves_logo(self):
        """Sending an empty/absent logo in the PUT payload must not wipe the
        stored logo (same regression, wipe path instead of corruption)."""
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])

        self.post(
            url_for("api.organization_logo", org=org),
            {"file": (create_test_image(), "test.png")},
            json=False,
        )
        org.reload()
        filename = org.logo.filename

        data = org.to_dict()
        data["logo"] = ""
        data["description"] = "new description"
        response = self.put(url_for("api.organization", org=org), data)
        assert200(response)

        org.reload()
        assert org.description == "new description"
        assert org.logo.filename == filename

    def test_organization_api_update_business_number_id(self):
        """It should update an organization from the API by adding a business number id"""
        user = self.login()
        member = Member(user=user, role="admin")
        org = OrganizationFactory(members=[member])
        data = org.to_dict()
        data["business_number_id"] = "13002526500013"
        response = self.put(url_for("api.organization", org=org), data)
        assert200(response)
        assert Organization.objects.count() == 1
        assert Organization.objects.first().business_number_id == "13002526500013"

    def test_organization_api_update_business_number_id_failing(self):
        """It should update an organization from the API by adding a business number id"""
        user = self.login()
        member = Member(user=user, role="admin")
        org = OrganizationFactory(members=[member])
        data = org.to_dict()
        data["business_number_id"] = "110014016"
        response = self.put(url_for("api.organization", org=org), data)
        assert400(response)
        assert response.json["errors"]["business_number_id"] == str(
            _("A siret number is made of 14 digits")
        )

        data["business_number_id"] = "12345678901234"
        response = self.put(url_for("api.organization", org=org), data)
        assert400(response)
        assert response.json["errors"]["business_number_id"] == str(_("Invalid Siret number"))

        data["business_number_id"] = "tttttttttttttt"
        response = self.put(url_for("api.organization", org=org), data)
        assert400(response)
        assert response.json["errors"]["business_number_id"] == str(
            _("A siret number is only made of digits")
        )

    def test_organization_api_update_deleted(self):
        """It should not update a deleted organization from the API"""
        org = OrganizationFactory(deleted=datetime.now(UTC))
        data = org.to_dict()
        data["description"] = "new description"
        self.login()
        response = self.put(url_for("api.organization", org=org), data)
        assert410(response)
        assert Organization.objects.first().description == org.description

    def test_organization_api_restore_deleted(self):
        """It should restore a deleted organization from the API"""
        user = self.login()
        org = OrganizationFactory(
            deleted=datetime.now(UTC), members=[Member(user=user, role="admin")]
        )
        response = self.put(url_for("api.organization", org=org), {"deleted": None})
        assert200(response)
        assert response.json["deleted"] is None
        org.reload()
        assert org.deleted is None

    def test_organization_api_restore_deleted_as_editor_forbidden(self):
        """It should not restore a deleted organization from the API if not admin"""
        user = self.login()
        org = OrganizationFactory(
            deleted=datetime.now(UTC), members=[Member(user=user, role="editor")]
        )
        response = self.put(url_for("api.organization", org=org), {"deleted": None})
        assert403(response)
        org.reload()
        assert org.deleted is not None

    def test_organization_api_update_with_non_object_body(self):
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])

        for body in ([1, 2, 3], 1, "deleted"):
            response = self.put(url_for("api.organization", org=org), body)
            assert400(response)
            assert response.json["errors"] == {"request": "expecting a JSON object"}

        assert Organization.objects.first().description == org.description

    def test_organization_api_update_forbidden(self):
        """It should not update an organization from the API if not admin"""
        org = OrganizationFactory()
        data = org.to_dict()
        data["description"] = "new description"
        self.login()
        response = self.put(url_for("api.organization", org=org), data)
        assert403(response)
        assert Organization.objects.count() == 1
        assert Organization.objects.first().description == org.description

    def test_organization_api_delete(self):
        """It should delete an organization from the API"""
        user = self.login()
        member = Member(user=user, role="admin")
        org = OrganizationFactory(members=[member])
        response = self.delete(url_for("api.organization", org=org))
        assert204(response)
        assert Organization.objects.count() == 1
        assert Organization.objects[0].deleted is not None

    def test_organization_api_delete_deleted(self):
        """It should not delete a deleted organization from the API"""
        self.login()
        organization = OrganizationFactory(deleted=datetime.now(UTC))
        response = self.delete(url_for("api.organization", org=organization))
        assert410(response)
        assert Organization.objects[0].deleted is not None

    def test_organization_api_delete_as_editor_forbidden(self):
        """It should not delete an organization from the API if not admin"""
        user = self.login()
        member = Member(user=user, role="editor")
        org = OrganizationFactory(members=[member])
        response = self.delete(url_for("api.organization", org=org))
        assert403(response)
        assert Organization.objects.count() == 1
        assert Organization.objects[0].deleted is None

    def test_organization_api_delete_as_non_member_forbidden(self):
        """It should delete an organization from the API if not member"""
        self.login()
        org = OrganizationFactory()
        response = self.delete(url_for("api.organization", org=org))
        assert403(response)
        assert Organization.objects.count() == 1
        assert Organization.objects[0].deleted is None


class OrganizationBannerAPITest(PytestOnlyAPITestCase):
    def upload_banner(self, org):
        return self.post(
            url_for("api.organization_banner", org=org),
            {"file": (create_test_image(), "test.png")},
            json=False,
        )

    def test_organization_banner_upload(self):
        """An admin should upload a banner image"""
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        response = self.put(url_for("api.organization", org=org), {"banner_image_position": 0})
        assert200(response)

        response = self.upload_banner(org)
        assert200(response)
        assert response.json["success"]

        org.reload()
        assert org.banner_image
        assert org.banner_image.filename in storages.images
        assert org.banner_image.original in storages.images
        assert response.json["image"] == storages.images.url(
            org.banner_image.filename, external=True
        )
        # The vertical crop belonged to the previous image
        assert org.banner_image_position == 50

    def test_organization_banner_reupload_removes_previous_files(self):
        """Re-uploading a banner should delete the files it replaces"""
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        self.upload_banner(org)
        org.reload()
        previous = {org.banner_image.filename, org.banner_image.original}

        self.upload_banner(org)
        org.reload()
        current = {org.banner_image.filename, org.banner_image.original}

        assert not previous & current, "the re-upload should store new files"
        assert not any(filename in storages.images for filename in previous), (
            "the replaced files should be removed from storage"
        )
        assert all(filename in storages.images for filename in current)

    def test_organization_banner_upload_forbidden_for_non_member(self):
        """It should forbid a non-member from uploading a banner"""
        self.login()
        org = OrganizationFactory()
        response = self.upload_banner(org)
        assert403(response)

    def test_organization_banner_upload_forbidden_for_editor(self):
        """An editor should not upload a banner: only admins can"""
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="editor")])
        response = self.upload_banner(org)
        assert403(response)

    def test_organization_banner_upload_rejects_non_image(self):
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        response = self.post(
            url_for("api.organization_banner", org=org),
            {"file": (BytesIO(b"not an image"), "payload.txt")},
            json=False,
        )
        assert400(response)

    def test_organization_banner_upload_rejects_oversize(self):
        """A banner above BANNER_MAX_SIZE should be refused before it is stored"""
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        oversized = BytesIO(b"\x00" * (org_constants.BANNER_MAX_SIZE + 1))
        response = self.post(
            url_for("api.organization_banner", org=org),
            {"file": (oversized, "big.png")},
            json=False,
        )
        assert_status(response, 413)

    def test_organization_banner_delete(self):
        """Deleting the banner image clears the field and removes the stored files"""
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        self.upload_banner(org)
        org.reload()
        assert org.banner_image
        filenames = {org.banner_image.filename, org.banner_image.original}
        assert all(filename in storages.images for filename in filenames)
        response = self.put(url_for("api.organization", org=org), {"banner_image_position": 0})
        assert200(response)

        response = self.delete(url_for("api.organization_banner", org=org))
        assert_status(response, 204)

        org.reload()
        assert not org.banner_image
        # The vertical crop belonged to the deleted image
        assert org.banner_image_position == 50
        assert not any(filename in storages.images for filename in filenames), (
            "the files should be removed from storage"
        )

    def test_organization_banner_delete_survives_a_failing_cleanup(self, monkeypatch):
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        self.upload_banner(org)

        def unavailable(filename):
            raise ConnectionError("storage unavailable")

        monkeypatch.setattr(storages.images, "delete", unavailable)
        response = self.delete(url_for("api.organization_banner", org=org))
        assert_status(response, 204)
        assert not org.reload().banner_image

    def test_organization_banner_delete_without_banner(self):
        """Deleting when no banner is set is a no-op, not an error"""
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        response = self.delete(url_for("api.organization_banner", org=org))
        assert_status(response, 204)
        org.reload()
        assert not org.banner_image

    def test_organization_banner_delete_forbidden_for_non_member(self):
        self.login()
        org = OrganizationFactory()
        response = self.delete(url_for("api.organization_banner", org=org))
        assert403(response)

    def test_organization_banner_delete_forbidden_for_editor(self):
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="editor")])
        response = self.delete(url_for("api.organization_banner", org=org))
        assert403(response)

    def test_organization_api_update_banner_color_and_position(self):
        """banner_color and banner_image_position are writable via PUT"""
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])

        response = self.put(
            url_for("api.organization", org=org),
            {"banner_color": "#000091", "banner_image_position": 0},
        )
        assert200(response)
        org.reload()
        assert org.banner_color == "#000091"
        assert org.banner_image_position == 0

    def test_organization_api_update_banner_position_out_of_range(self):
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        response = self.put(url_for("api.organization", org=org), {"banner_image_position": 101})
        assert400(response)

    def test_organization_api_update_banner_color_null_clears(self):
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")], banner_color="#000091")
        response = self.put(url_for("api.organization", org=org), {"banner_color": None})
        assert200(response)
        org.reload()
        assert org.banner_color is None

    def test_organization_api_update_banner_color_invalid_format(self):
        """Any API client can write this field: the format is validated"""
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        response = self.put(url_for("api.organization", org=org), {"banner_color": "white"})
        assert400(response)
        org.reload()
        assert org.banner_color is None

    def test_organization_api_get_exposes_banner_fields(self):
        org = OrganizationFactory(banner_color="#000091", banner_image_position=25)
        response = self.get(url_for("api.organization", org=org))
        assert200(response)
        assert response.json["banner_color"] == "#000091"
        assert response.json["banner_image_position"] == 25
        assert response.json["banner_image"] is None

    def test_organization_api_list_exposes_banner_fields(self):
        org = OrganizationFactory(banner_color="#000091")
        response = self.get(url_for("api.organizations"))
        assert200(response)
        listed = next(o for o in response.json["data"] if o["id"] == str(org.id))
        assert listed["banner_color"] == "#000091"
        assert listed["banner_image_position"] == 50

    def test_organization_api_update_preserves_banner_image(self):
        """Updating an org via PUT must not touch its banner image when the
        client echoes the banner image URL back in the payload (same
        regression as the logo, test_organization_api_update_preserves_logo)."""
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        self.upload_banner(org)
        org.reload()
        filename = org.banner_image.filename
        original = org.banner_image.original

        response = self.get(url_for("api.organization", org=org))
        data = response.json
        assert data["banner_image"], "The banner image URL should be in the GET payload"

        data["banner_color"] = "#000091"
        response = self.put(url_for("api.organization", org=org), data)
        assert200(response)

        org.reload()
        assert org.banner_image.filename == filename
        assert org.banner_image.original == original


def welcome_section():
    return SectionBloc(blocs=[TitleBloc(title="Welcome"), MarkdownBloc(content="Hello")])


WELCOME_SECTION_PAYLOAD = {
    "class": "SectionBloc",
    "blocs": [
        {"class": "TitleBloc", "title": "Welcome"},
        {"class": "MarkdownBloc", "content": "Hi"},
    ],
}


class OrganizationBlocsAPITest(PytestOnlyAPITestCase):
    def test_blocs_hidden_by_default(self):
        """Blocs are an opt-in field — they should not appear in the default response."""
        org = OrganizationFactory(presentation_blocs=[welcome_section()])
        response = self.get(url_for("api.organization", org=org))
        assert200(response)
        assert "presentation_blocs" not in response.json

    def test_blocs_returned_with_x_fields(self):
        org = OrganizationFactory(
            presentation_blocs=[welcome_section()],
            presentation_blocs_published_at=datetime(2020, 1, 1, tzinfo=UTC),
        )
        response = self.get(
            url_for("api.organization", org=org),
            headers={"X-Fields": "{*}"},
        )
        assert200(response)
        assert len(response.json["presentation_blocs"]) == 1
        title, markdown = response.json["presentation_blocs"][0]["blocs"]
        assert (title["class"], title["title"]) == ("TitleBloc", "Welcome")
        assert (markdown["class"], markdown["content"]) == ("MarkdownBloc", "Hello")

    def test_blocs_references_are_batched(self):
        """The cards embedded in an organization's blocs must not be dereferenced one
        by one: the query count has to stay flat as the number of cards grows."""

        def query_count(nb_cards):
            owners = [UserFactory() for _ in range(4)]
            datasets = [DatasetFactory(owner=owners[i % len(owners)]) for i in range(nb_cards)]
            org = OrganizationFactory(
                presentation_blocs=[
                    SectionBloc(blocs=[DatasetBloc(dataset=d, width="1/2") for d in datasets])
                ],
                presentation_blocs_published_at=datetime(2020, 1, 1, tzinfo=UTC),
            )
            url = url_for("api.organization", org=org)
            headers = {"X-Fields": "{presentation_blocs}"}
            assert200(self.get(url, headers=headers))  # warm up one-time queries
            with query_counter() as counter:
                response = self.get(url, headers=headers)
                count = int(counter)
            assert200(response)
            blocs = response.json["presentation_blocs"][0]["blocs"]
            assert [bloc["dataset"]["id"] for bloc in blocs] == [str(d.id) for d in datasets]
            return count

        many, few = query_count(20), query_count(2)
        assert many == few, (
            f"the query count grows with the number of cards ({many} for 20 cards, "
            f"{few} for 2): the references are dereferenced one by one"
        )

    def test_draft_blocs_hidden_from_public(self):
        """Without a publication date, blocs are a draft and never shown to the public."""
        org = OrganizationFactory(presentation_blocs=[welcome_section()])
        response = self.get(
            url_for("api.organization", org=org),
            headers={"X-Fields": "{*}"},
        )
        assert200(response)
        assert response.json["presentation_blocs"] == []

    def test_draft_blocs_visible_to_admin(self):
        """Admins always see the blocs so they can prepare the edito before publishing."""
        user = self.login()
        org = OrganizationFactory(
            members=[Member(user=user, role="admin")],
            presentation_blocs=[welcome_section()],
        )
        response = self.get(
            url_for("api.organization", org=org),
            headers={"X-Fields": "{*}"},
        )
        assert200(response)
        assert len(response.json["presentation_blocs"]) == 1
        assert response.json["presentation_blocs"][0]["blocs"][0]["title"] == "Welcome"

    def test_draft_blocs_hidden_from_editor(self):
        """Only organization administrators see draft blocs: an editor (who cannot edit
        the organization) is treated like the public and must not see them."""
        user = self.login()
        org = OrganizationFactory(
            members=[Member(user=user, role="editor")],
            presentation_blocs=[welcome_section()],
        )
        response = self.get(
            url_for("api.organization", org=org),
            headers={"X-Fields": "{*}"},
        )
        assert200(response)
        assert response.json["presentation_blocs"] == []

    def test_admin_can_publish_blocs(self):
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        data = org.to_dict()
        data["presentation_blocs"] = [
            {"class": "SectionBloc", "blocs": [{"class": "MarkdownBloc", "content": "**Hi**"}]}
        ]
        data["presentation_blocs_published_at"] = "2020-01-01T00:00:00+00:00"
        response = self.put(url_for("api.organization", org=org), data)
        assert200(response)

        org.reload()
        assert org.presentation_blocs_published_at is not None

    def test_admin_can_update_blocs(self):
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        data = org.to_dict()
        data["presentation_blocs"] = [
            {
                "class": "SectionBloc",
                "blocs": [
                    {"class": "TitleBloc", "title": "Edito"},
                    {"class": "MarkdownBloc", "content": "**Hi**"},
                    {
                        "class": "LinksListBloc",
                        "links": [{"title": "Doc", "url": "https://example.com"}],
                    },
                ],
            }
        ]
        response = self.put(url_for("api.organization", org=org), data)
        assert200(response)

        org.reload()
        title, markdown, links = org.presentation_blocs[0].blocs
        assert (title.__class__.__name__, title.title) == ("TitleBloc", "Edito")
        assert (markdown.__class__.__name__, markdown.content) == ("MarkdownBloc", "**Hi**")
        assert links.__class__.__name__ == "LinksListBloc"
        assert links.links[0].title == "Doc"

    def test_editor_cannot_update_blocs(self):
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="editor")])
        data = org.to_dict()
        data["presentation_blocs"] = [WELCOME_SECTION_PAYLOAD]
        response = self.put(url_for("api.organization", org=org), data)
        assert403(response)
        org.reload()
        assert org.presentation_blocs == []

    def test_non_member_cannot_update_blocs(self):
        self.login()
        org = OrganizationFactory()
        data = org.to_dict()
        data["presentation_blocs"] = [WELCOME_SECTION_PAYLOAD]
        response = self.put(url_for("api.organization", org=org), data)
        assert403(response)
        org.reload()
        assert org.presentation_blocs == []

    def test_accordion_blocs_serialized_recursively(self):
        """A generic bloc nested inside an accordion item must serialize with its concrete
        class and fields. This exercises the generic resolution at three levels
        (`Organization.blocs` -> `SectionBloc.blocs` -> `AccordionItemBloc.content`), the
        path most affected by resolving the allowed subclasses at marshalling time."""
        org = OrganizationFactory(
            presentation_blocs=[
                SectionBloc(
                    blocs=[
                        AccordionListBloc(
                            items=[
                                AccordionItemBloc(
                                    title="Question",
                                    content=[MarkdownBloc(content="**Hello**")],
                                )
                            ],
                        )
                    ]
                )
            ],
            presentation_blocs_published_at=datetime(2020, 1, 1, tzinfo=UTC),
        )
        response = self.get(
            url_for("api.organization", org=org),
            headers={"X-Fields": "{*}"},
        )
        assert200(response)
        accordion = response.json["presentation_blocs"][0]["blocs"][0]
        assert accordion["class"] == "AccordionListBloc"
        item = accordion["items"][0]
        assert item["title"] == "Question"
        nested = item["content"][0]
        assert nested["class"] == "MarkdownBloc"
        assert nested["content"] == "**Hello**"

    def test_rejects_blocs_out_of_layout(self):
        """`check_blocs_layout` runs on the organization blocs too."""
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        data = org.to_dict()
        data["presentation_blocs"] = [
            {
                "class": "SectionBloc",
                "blocs": [
                    {
                        "class": "AccordionListBloc",
                        "items": [
                            {
                                "title": "Question",
                                "content": [
                                    {
                                        "class": "SectionBloc",
                                        "blocs": [{"class": "TitleBloc", "title": "nope"}],
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
        ]
        response = self.put(url_for("api.organization", org=org), data)
        assert400(response)
        org.reload()
        assert org.presentation_blocs == []

    def test_rejects_colored_sections(self):
        """The organization page sits under the organization's own banner: its sections keep
        neutral backgrounds, unlike the sections of a post or of the site."""
        user = self.login()
        org = OrganizationFactory(members=[Member(user=user, role="admin")])
        data = org.to_dict()
        section = {"class": "SectionBloc", "blocs": [{"class": "TitleBloc", "title": "T"}]}

        data["presentation_blocs"] = [{**section, "color": "green"}]
        assert400(self.put(url_for("api.organization", org=org), data))

        data["presentation_blocs"] = [section]
        assert200(self.put(url_for("api.organization", org=org), data))
        org.reload()
        assert org.presentation_blocs[0].color is None

    @pytest.mark.parametrize(
        "bloc",
        [
            {"title": "no class"},
            {"class": "UnknownBloc", "title": "unknown class"},
            # A class registered with `generate_fields`, but not a bloc.
            {"class": "Organization", "name": "not a bloc"},
            "not an object",
        ],
    )
    def test_create_rejects_bloc_without_valid_class(self, bloc):
        self.login()
        data = OrganizationFactory.as_dict()
        data["presentation_blocs"] = [bloc]
        response = self.post(url_for("api.organizations"), data)
        assert400(response)
        assert "presentation_blocs" in response.json["errors"]
        assert Organization.objects.count() == 0


class MembershipAPITest(PytestOnlyAPITestCase):
    def test_request_membership(self):
        organization = OrganizationFactory()
        user = self.login()
        data = {"comment": "a comment"}

        response = self.post(url_for("api.request_membership", org=organization), data)
        assert201(response)

        organization.reload()
        assert len(organization.requests) == 1
        assert len(organization.pending_requests) == 1
        assert len(organization.refused_requests) == 0
        assert len(organization.accepted_requests) == 0

        request = organization.requests[0]
        assert request.user == user
        assert request.status == "pending"
        assert request.comment == "a comment"
        assert request.handled_on is None
        assert request.handled_by is None
        assert request.refusal_comment is None

    def test_applicant_cannot_choose_their_assignments(self):
        organization = OrganizationFactory()
        dataset = DatasetFactory(organization=organization)
        self.login()

        response = self.post(
            url_for("api.request_membership", org=organization),
            {
                "comment": "a comment",
                "assignments": [{"class": "Dataset", "id": str(dataset.id)}],
            },
        )
        assert201(response)

        organization.reload()
        assert organization.requests[0].assignments == []

    def test_request_membership_without_comment(self):
        organization = OrganizationFactory()
        self.login()

        response = self.post(url_for("api.request_membership", org=organization), {})
        assert400(response)

        organization.reload()
        assert len(organization.requests) == 0

    def test_request_membership_with_an_empty_comment(self):
        """An empty comment is no comment: it must be rejected like an absent one,
        otherwise the request is created and the notification mail crashes on it."""
        organization = OrganizationFactory()
        self.login()

        for comment in ["", "   "]:
            response = self.post(
                url_for("api.request_membership", org=organization), {"comment": comment}
            )
            assert400(response)

        organization.reload()
        assert len(organization.requests) == 0

    def test_request_existing_pending_membership_do_not_duplicate_it(self):
        user = self.login()
        previous_request = MembershipRequest(user=user, comment="previous")
        organization = OrganizationFactory(requests=[previous_request])
        data = {"comment": "a comment"}

        response = self.post(url_for("api.request_membership", org=organization), data)
        assert200(response)

        organization.reload()
        assert len(organization.requests) == 1
        assert len(organization.pending_requests) == 1
        assert len(organization.refused_requests) == 0
        assert len(organization.accepted_requests) == 0

        request = organization.requests[0]
        assert request.user == user
        assert request.status == "pending"
        assert request.comment == "a comment"
        assert request.handled_on is None
        assert request.handled_by is None
        assert request.refusal_comment is None

    def test_updating_a_pending_membership_request_pings_the_admins_again(self):
        """Updating a request creates nothing, so `after_create` does not fire: the
        admins are reached from the endpoint instead."""
        user = self.login()
        admin = UserFactory()
        organization = OrganizationFactory(members=[Member(user=admin, role="admin")])
        organization.add_membership_request(MembershipRequest(user=user, comment="previous"))

        with capture_mails() as mails:
            response = self.post(
                url_for("api.request_membership", org=organization), {"comment": "a comment"}
            )
        assert200(response)

        assert len(mails) == 1
        assert mails[0].recipients == [admin.email]

        # The admin already has one, and an unanswered request is not worth a second.
        notifications = Notification.objects(user=admin, handled_at=None)
        assert notifications.count() == 1
        assert notifications.first().type == NotificationType.ORGANIZATION_MEMBERSHIP_REQUESTED
        assert notifications.first().details.request_user == user

    def test_member_cannot_request_membership(self):
        """Accepting such a request could only fail, leaving it pending forever."""
        user = self.login()
        organization = OrganizationFactory(members=[Member(user=user, role="editor")])

        response = self.post(
            url_for("api.request_membership", org=organization), {"comment": "a comment"}
        )
        assert400(response)

        organization.reload()
        assert len(organization.requests) == 0

    def test_invited_user_cannot_request_membership(self):
        """Joining through one of two pending entries would leave the other one pending."""
        user = self.login()
        invitation = MembershipRequest(kind="invitation", user=user, created_by=UserFactory())
        organization = OrganizationFactory(requests=[invitation])

        response = self.post(
            url_for("api.request_membership", org=organization), {"comment": "a comment"}
        )
        assert400(response)

        organization.reload()
        assert [r.id for r in organization.requests] == [invitation.id]

    @pytest.mark.parametrize("status", ["refused", "canceled"])
    def test_user_with_a_handled_invitation_can_request_membership(self, status: str):
        user = self.login()
        invitation = MembershipRequest(
            kind="invitation", user=user, created_by=UserFactory(), status=status
        )
        organization = OrganizationFactory(requests=[invitation])

        response = self.post(
            url_for("api.request_membership", org=organization), {"comment": "a comment"}
        )
        assert201(response)

        organization.reload()
        assert [(r.kind, r.status, r.user) for r in organization.requests] == [
            ("invitation", status, user),
            ("request", "pending", user),
        ]

    def test_get_membership_requests(self):
        user = self.login()
        applicant = UserFactory(email="thibaud@example.org")
        membership_request = MembershipRequest(user=applicant, comment="test")
        member = Member(user=user, role="admin")
        organization = OrganizationFactory(members=[member], requests=[membership_request])

        response = self.get(url_for("api.request_membership", org=organization))
        assert200(response)

        assert len(response.json) == 1
        assert response.json[0]["comment"] == "test"
        assert (
            response.json[0]["user"]["email"] == "th*****@example.org"
        )  # Can see partially obfuscated email of applicant

    def test_membership_request_json(self):
        """Who handled a request and why it was refused stay out of the API."""
        admin = self.login()
        dataset = DatasetFactory()
        invitation = MembershipRequest(
            kind="invitation",
            email="invited@example.org",
            role="partial_editor",
            comment="Welcome!",
            status="refused",
            created_by=admin,
            handled_by=admin,
            handled_on=datetime.now(UTC),
            refusal_comment="secret comment",
            assignments=[dataset],
        )
        organization = OrganizationFactory(
            members=[Member(user=admin, role="admin")], requests=[invitation]
        )

        response = self.get(url_for("api.request_membership", org=organization))

        assert200(response)
        organization.reload()
        assert response.json == [
            {
                "id": str(invitation.id),
                "user": None,
                "email": "invited@example.org",
                "kind": "invitation",
                "created": f"{organization.requests[0].created.isoformat()}+00:00",
                "status": "refused",
                "role": "partial_editor",
                "comment": "Welcome!",
                "assignments": [{"class": "Dataset", "id": str(dataset.id)}],
            }
        ]

    def test_only_org_member_can_get_membership_requests(self):
        self.login()
        applicant = UserFactory(email="thibaud@example.org")
        membership_request = MembershipRequest(user=applicant, comment="test")
        organization = OrganizationFactory(members=[], requests=[membership_request])

        response = self.get(url_for("api.request_membership", org=organization))
        assert403(response)

    def test_applicant_can_get_their_membership_requests(self):
        applicant = self.login()
        membership_request = MembershipRequest(user=applicant, comment="test")
        organization = OrganizationFactory(members=[], requests=[membership_request])

        response = self.get(
            url_for("api.request_membership", org=organization),
            query_string={"user": str(applicant.id)},
        )
        assert200(response)

    def test_get_membership_requests_filtered_by_user_skips_orphan_requests(self):
        # An email invitation has no user attached (user=None). Filtering by
        # user id must not crash on those entries (regression: AttributeError
        # 'NoneType' object has no attribute 'id').
        applicant = self.login()
        orphan_invitation = MembershipRequest(user=None, email="invited@example.org")
        applicant_request = MembershipRequest(user=applicant, comment="test")
        organization = OrganizationFactory(
            members=[], requests=[orphan_invitation, applicant_request]
        )

        response = self.get(
            url_for("api.request_membership", org=organization),
            query_string={"user": str(applicant.id)},
        )
        assert200(response)
        assert len(response.json) == 1
        assert response.json[0]["comment"] == "test"

    def test_get_membership_requests_filtered_by_user_and_status_skips_orphan_requests(self):
        # Same regression as above but on the branch where ``status`` is also
        # provided — both list comprehensions must guard against r.user=None.
        applicant = self.login()
        orphan_invitation = MembershipRequest(user=None, email="invited@example.org")
        applicant_request = MembershipRequest(user=applicant, comment="test")
        organization = OrganizationFactory(
            members=[], requests=[orphan_invitation, applicant_request]
        )

        response = self.get(
            url_for("api.request_membership", org=organization),
            query_string={"user": str(applicant.id), "status": "pending"},
        )
        assert200(response)
        assert len(response.json) == 1
        assert response.json[0]["comment"] == "test"

    @pytest.mark.parametrize(
        "searched_status",
        [
            "pending",
            "accepted",
            "refused",
        ],
    )
    def test_applicant_can_get_their_membership_requests_with_status(self, searched_status: str):
        applicant = self.login()
        membership_request = MembershipRequest(user=applicant, comment="test")
        organization = OrganizationFactory(members=[], requests=[membership_request])
        response = self.get(
            url_for("api.request_membership", org=organization),
            query_string={"user": str(applicant.id), "status": searched_status},
        )
        assert200(response)
        requests = response.json
        if searched_status == "pending":
            assert len(requests) == 1
        else:
            assert len(requests) == 0

    def test_get_members_with_or_without_email(self):
        admin = Member(
            user=UserFactory(email="admin@example.org"), role="admin", since="2024-04-14"
        )
        editor = Member(user=UserFactory(email="editor@example.org"), role="editor")
        other = UserFactory(email="other@example.org")

        organization = OrganizationFactory(members=[admin, editor])

        # Organization admin can partially see emails
        self.login(admin.user)
        response = self.get(url_for("api.organization", org=organization))
        assert200(response)

        members = response.json["members"]
        assert len(members) == 2
        assert members[0]["role"] == "admin"
        assert members[0]["since"] == "2024-04-14T00:00:00+00:00"
        assert members[0]["user"]["email"] == "ad***@example.org"

        assert members[1]["role"] == "editor"
        assert members[1]["user"]["email"] == "ed****@example.org"

        # Organization editor can partially see emails
        self.login(editor.user)
        response = self.get(url_for("api.organization", org=organization))
        assert200(response)

        members = response.json["members"]
        assert len(members) == 2
        assert members[0]["role"] == "admin"
        assert members[0]["since"] == "2024-04-14T00:00:00+00:00"
        assert members[0]["user"]["email"] == "ad***@example.org"

        assert members[1]["role"] == "editor"
        assert members[1]["user"]["email"] == "ed****@example.org"

        # Others cannot see emails
        self.login(other)
        response = self.get(url_for("api.organization", org=organization))
        assert200(response)

        members = response.json["members"]
        assert len(members) == 2
        assert members[0]["role"] == "admin"
        assert members[0]["since"] == "2024-04-14T00:00:00+00:00"
        assert members[0]["user"]["email"] == "***@example.org"

        assert members[1]["role"] == "editor"
        assert members[1]["user"]["email"] == "***@example.org"

        # Super admin of udata can see emails
        self.login(AdminFactory())
        response = self.get(url_for("api.organization", org=organization))
        assert200(response)

        members = response.json["members"]
        assert len(members) == 2
        assert members[0]["role"] == "admin"
        assert members[0]["since"] == "2024-04-14T00:00:00+00:00"
        assert members[0]["user"]["email"] == "admin@example.org"

        assert members[1]["role"] == "editor"
        assert members[1]["user"]["email"] == "editor@example.org"

    def test_get_members_last_login_at(self):
        last_login = datetime(2025, 1, 15, 10, 0, 0, tzinfo=UTC)
        admin = Member(user=UserFactory(current_login_at=last_login), role="admin")
        editor = Member(user=UserFactory(current_login_at=last_login), role="editor")
        other = UserFactory()

        organization = OrganizationFactory(members=[admin, editor])

        # Organization admin sees last_login_at for each member
        self.login(admin.user)
        response = self.get(url_for("api.organization", org=organization))
        assert200(response)
        members = response.json["members"]
        assert members[0]["user"]["last_login_at"] is not None
        assert members[1]["user"]["last_login_at"] is not None
        assert "current_login_at" not in members[0]["user"]

        # Organization editor also sees last_login_at
        self.login(editor.user)
        response = self.get(url_for("api.organization", org=organization))
        assert200(response)
        members = response.json["members"]
        assert members[0]["user"]["last_login_at"] is not None
        assert members[1]["user"]["last_login_at"] is not None

        # Non-member user does not see last_login_at
        self.login(other)
        response = self.get(url_for("api.organization", org=organization))
        assert200(response)
        members = response.json["members"]
        assert members[0]["user"]["last_login_at"] is None
        assert members[1]["user"]["last_login_at"] is None

        # Sysadmin sees last_login_at
        self.login(AdminFactory())
        response = self.get(url_for("api.organization", org=organization))
        assert200(response)
        members = response.json["members"]
        assert members[0]["user"]["last_login_at"] is not None
        assert members[1]["user"]["last_login_at"] is not None

    def test_accept_membership(self):
        user = self.login()
        applicant = UserFactory()
        membership_request = MembershipRequest(user=applicant, comment="test")
        member = Member(user=user, role="admin")
        organization = OrganizationFactory(members=[member], requests=[membership_request])

        api_url = url_for("api.accept_membership", org=organization, id=membership_request.id)
        response = self.post(api_url)
        assert200(response)

        assert response.json["role"] == "editor"

        organization.reload()
        assert len(organization.requests) == 1
        assert len(organization.pending_requests) == 0
        assert len(organization.refused_requests) == 0
        assert len(organization.accepted_requests) == 1
        assert organization.is_member(applicant)

        request = organization.requests[0]
        assert request.user == applicant
        assert request.status == "accepted"
        assert request.comment == "test"
        assert request.handled_by == user
        assert request.handled_on is not None
        assert request.refusal_comment is None

        # test accepting twice will raise 409
        api_url = url_for("api.accept_membership", org=organization, id=membership_request.id)
        response = self.post(api_url)
        assert_status(response, 409)

    def test_applicant_cannot_choose_the_role_granted_on_acceptance(self):
        admin = UserFactory()
        organization = OrganizationFactory(members=[Member(user=admin, role="admin")])
        applicant = self.login()

        response = self.post(
            url_for("api.request_membership", org=organization),
            {"comment": "a comment", "role": "admin"},
        )
        assert201(response)

        self.login(admin)
        organization.reload()
        api_url = url_for("api.accept_membership", org=organization, id=organization.requests[0].id)
        response = self.post(api_url)
        assert200(response)

        assert response.json["role"] == "editor"
        assert organization.reload().member(applicant).role == "editor"

    def test_only_admin_can_accept_membership(self):
        user = self.login()
        applicant = UserFactory()
        membership_request = MembershipRequest(user=applicant, comment="test")
        member = Member(user=user, role="editor")
        organization = OrganizationFactory(members=[member], requests=[membership_request])

        api_url = url_for("api.accept_membership", org=organization, id=membership_request.id)
        response = self.post(api_url)
        assert403(response)

    def test_accept_membership_404(self):
        user = self.login()
        member = Member(user=user, role="admin")
        organization = OrganizationFactory(members=[member])

        api_url = url_for("api.accept_membership", org=organization, id=MembershipRequest().id)
        response = self.post(api_url)
        assert404(response)

        assert response.json["message"] == "Unknown membership request id"

    def test_refuse_membership(self):
        user = self.login()
        applicant = UserFactory()
        membership_request = MembershipRequest(user=applicant, comment="test")
        member = Member(user=user, role="admin")
        organization = OrganizationFactory(members=[member], requests=[membership_request])
        data = {"comment": "no"}

        api_url = url_for("api.refuse_membership", org=organization, id=membership_request.id)
        response = self.post(api_url, data)
        assert200(response)

        organization.reload()
        assert len(organization.requests) == 1
        assert len(organization.pending_requests) == 0
        assert len(organization.refused_requests) == 1
        assert len(organization.accepted_requests) == 0
        assert not organization.is_member(applicant)

        request = organization.requests[0]
        assert request.user == applicant
        assert request.status == "refused"
        assert request.comment == "test"
        assert request.refusal_comment == "no"
        assert request.handled_by == user
        assert request.handled_on is not None

    def test_only_admin_can_refuse_membership(self):
        user = self.login()
        applicant = UserFactory()
        membership_request = MembershipRequest(user=applicant, comment="test")
        member = Member(user=user, role="editor")
        organization = OrganizationFactory(members=[member], requests=[membership_request])
        data = {"comment": "no"}

        api_url = url_for("api.refuse_membership", org=organization, id=membership_request.id)
        response = self.post(api_url, data)
        assert403(response)

    def test_refuse_membership_404(self):
        user = self.login()
        member = Member(user=user, role="admin")
        organization = OrganizationFactory(members=[member])

        api_url = url_for("api.refuse_membership", org=organization, id=MembershipRequest().id)
        response = self.post(api_url)
        assert404(response)

        assert response.json["message"] == "Unknown membership request id"

    def test_refuse_membership_without_comment(self):
        user = self.login()
        applicant = UserFactory()
        membership_request = MembershipRequest(user=applicant, comment="test")
        member = Member(user=user, role="admin")
        organization = OrganizationFactory(members=[member], requests=[membership_request])

        api_url = url_for("api.refuse_membership", org=organization, id=membership_request.id)
        response = self.post(api_url, {"comment": ""})
        assert200(response)

        organization.reload()
        assert organization.requests[0].status == "refused"
        assert organization.requests[0].refusal_comment is None

    def test_refuse_membership_and_invite_member_with_non_object_body(self):
        user = self.login()
        membership_request = MembershipRequest(user=UserFactory(), comment="test")
        organization = OrganizationFactory(
            members=[Member(user=user, role="admin")], requests=[membership_request]
        )

        for url in (
            url_for("api.refuse_membership", org=organization, id=membership_request.id),
            url_for("api.invite_member", org=organization),
        ):
            for body in ([1, 2, 3], 1, "comment"):
                response = self.post(url, body)
                assert400(response)
                assert response.json["errors"] == {"request": "expecting a JSON object"}

        organization.reload()
        assert len(organization.requests) == 1
        assert organization.requests[0].status == "pending"

    def test_accept_membership_rejects_invitation(self):
        """Test that accept_membership rejects invitations."""
        user = self.login()
        invited_user = UserFactory()
        invitation = MembershipRequest(
            kind="invitation", user=invited_user, created_by=user, role="editor"
        )
        organization = OrganizationFactory(
            members=[Member(user=user, role="admin")], requests=[invitation]
        )

        api_url = url_for("api.accept_membership", org=organization, id=invitation.id)
        response = self.post(api_url)

        assert400(response)

        organization.reload()
        assert organization.requests[0].status == "pending"

    def test_refuse_membership_rejects_invitation(self):
        """Test that refuse_membership rejects invitations."""
        user = self.login()
        invited_user = UserFactory()
        invitation = MembershipRequest(
            kind="invitation", user=invited_user, created_by=user, role="editor"
        )
        organization = OrganizationFactory(
            members=[Member(user=user, role="admin")], requests=[invitation]
        )

        api_url = url_for("api.refuse_membership", org=organization, id=invitation.id)
        response = self.post(api_url)

        assert400(response)

        organization.reload()
        assert organization.requests[0].status == "pending"

    def test_invite_member_by_user_id(self):
        """Test inviting a user by their user ID creates an invitation."""
        user = self.login()
        invited_user = UserFactory()
        organization = OrganizationFactory(
            members=[
                Member(user=user, role="admin"),
            ]
        )

        api_url = url_for("api.invite_member", org=organization)
        response = self.post(api_url, {"user": str(invited_user.id), "role": "admin"})

        assert201(response)

        assert response.json["kind"] == "invitation"
        assert response.json["role"] == "admin"
        assert response.json["status"] == "pending"

        organization.reload()
        assert not organization.is_member(invited_user)
        assert len(organization.requests) == 1
        assert organization.requests[0].kind == "invitation"
        assert organization.requests[0].user == invited_user

    def test_invite_member_creates_notification_for_invited_user(self):
        """Test that inviting a user creates a notification for the invited user, not the admins."""
        user = self.login()
        invited_user = UserFactory()
        organization = OrganizationFactory(
            members=[Member(user=user, role="admin")],
        )

        api_url = url_for("api.invite_member", org=organization)
        with capture_mails() as mails:
            self.post(api_url, {"user": str(invited_user.id), "role": "editor"})

        # The invitee answers it, so they are the only one to hear about it: the admins
        # used to get the request mail on this path too.
        assert len(mails) == 1
        assert mails[0].recipients == [invited_user.email]

        notifications = Notification.objects(user=invited_user)
        assert notifications.count() == 1
        assert notifications.first().details.request_organization == organization
        assert notifications.first().type == NotificationType.ORGANIZATION_MEMBERSHIP_INVITED

        admin_notifications = Notification.objects(user=user)
        assert admin_notifications.count() == 0

    def test_invite_member_by_email(self):
        """Test inviting by email when user doesn't exist yet."""
        user = self.login()
        organization = OrganizationFactory(
            members=[
                Member(user=user, role="admin"),
            ]
        )

        api_url = url_for("api.invite_member", org=organization)
        with capture_mails() as mails:
            response = self.post(api_url, {"email": "newuser@example.com", "role": "editor"})

        assert201(response)

        assert response.json["kind"] == "invitation"
        assert response.json["email"] == "newuser@example.com"
        assert response.json["role"] == "editor"

        # The address is the only channel there is: an in-app notification would need an
        # account to hang on.
        assert len(mails) == 1
        assert mails[0].recipients == ["newuser@example.com"]
        assert Notification.objects.count() == 0

        organization.reload()
        assert len(organization.requests) == 1
        assert organization.requests[0].email == "newuser@example.com"
        assert organization.requests[0].user is None

    def test_invite_member_by_email_existing_user(self):
        """Test inviting by email when user already exists links to the user."""
        user = self.login()
        existing_user = UserFactory(email="existing@example.com")
        organization = OrganizationFactory(
            members=[
                Member(user=user, role="admin"),
            ]
        )

        api_url = url_for("api.invite_member", org=organization)
        response = self.post(api_url, {"email": "existing@example.com", "role": "editor"})

        assert201(response)

        assert response.json["user"]["id"] == str(existing_user.id)
        assert response.json["email"] is None

        organization.reload()
        assert len(organization.requests) == 1
        assert organization.requests[0].user == existing_user
        assert organization.requests[0].email is None

    def test_invite_member_by_email_existing_user_ignores_case(self):
        """An unlinked invitation is invisible to the user, who then asks to join instead."""
        user = self.login()
        existing_user = UserFactory(email="John.Doe@example.com")
        organization = OrganizationFactory(members=[Member(user=user, role="admin")])

        response = self.post(
            url_for("api.invite_member", org=organization),
            {"email": "john.doe@example.com", "role": "editor"},
        )
        assert201(response)

        organization.reload()
        assert organization.requests[0].user == existing_user
        assert organization.requests[0].email is None

    def test_only_admin_can_invite_member(self):
        user = self.login()
        invited_user = UserFactory()
        organization = OrganizationFactory(
            members=[
                Member(user=user, role="editor"),
            ]
        )

        api_url = url_for("api.invite_member", org=organization)
        response = self.post(api_url, {"user": str(invited_user.id), "role": "editor"})

        assert403(response)

        organization.reload()
        assert len(organization.requests) == 0

    def test_invite_member_already_member(self):
        user = self.login()
        existing_member = UserFactory()
        organization = OrganizationFactory(
            members=[Member(user=user, role="admin"), Member(user=existing_member, role="editor")]
        )

        api_url = url_for("api.invite_member", org=organization)
        response = self.post(api_url, {"user": str(existing_member.id), "role": "admin"})

        assert400(response)

        organization.reload()
        assert len(organization.requests) == 0

    def test_invite_member_duplicate_invitation(self):
        """Test that we can't create duplicate invitations."""
        user = self.login()
        invited_user = UserFactory()
        existing_invitation = MembershipRequest(
            kind="invitation", user=invited_user, created_by=user, role="editor"
        )
        organization = OrganizationFactory(
            members=[Member(user=user, role="admin")], requests=[existing_invitation]
        )

        api_url = url_for("api.invite_member", org=organization)
        response = self.post(api_url, {"user": str(invited_user.id), "role": "admin"})

        assert400(response)

        organization.reload()
        assert len(organization.requests) == 1

    def test_invite_member_invalid_email(self):
        """Test that inviting with an invalid email is rejected."""
        user = self.login()
        organization = OrganizationFactory(members=[Member(user=user, role="admin")])

        api_url = url_for("api.invite_member", org=organization)
        response = self.post(api_url, {"email": "not-an-email", "role": "editor"})

        assert400(response)

        organization.reload()
        assert len(organization.requests) == 0

    def test_invite_member_unknown_user_id(self):
        """Test that inviting with an unknown user ID is rejected."""
        user = self.login()
        organization = OrganizationFactory(members=[Member(user=user, role="admin")])

        api_url = url_for("api.invite_member", org=organization)
        response = self.post(api_url, {"user": "deadbeefdeadbeefdeadbeef", "role": "editor"})

        assert400(response)

        organization.reload()
        assert len(organization.requests) == 0

    def test_invite_member_requires_user_or_email(self):
        """Test that inviting without user or email is rejected."""
        user = self.login()
        organization = OrganizationFactory(members=[Member(user=user, role="admin")])

        api_url = url_for("api.invite_member", org=organization)
        response = self.post(api_url, {"role": "editor"})

        assert400(response)

        organization.reload()
        assert len(organization.requests) == 0

    def test_invite_member_cannot_provide_both_user_and_email(self):
        """Test that providing both user and email is rejected."""
        user = self.login()
        invited_user = UserFactory()
        organization = OrganizationFactory(members=[Member(user=user, role="admin")])

        api_url = url_for("api.invite_member", org=organization)
        response = self.post(
            api_url,
            {"user": str(invited_user.id), "email": "other@example.com", "role": "editor"},
        )

        assert400(response)

        organization.reload()
        assert len(organization.requests) == 0

    def test_cancel_invitation(self):
        """Test that an admin can cancel a pending invitation."""
        user = self.login()
        invited_user = UserFactory()
        invitation = MembershipRequest(
            kind="invitation", user=invited_user, created_by=user, role="editor"
        )
        organization = OrganizationFactory(
            members=[Member(user=user, role="admin")], requests=[invitation]
        )

        api_url = url_for("api.cancel_membership", org=organization, id=invitation.id)
        response = self.post(api_url)

        assert200(response)

        organization.reload()
        assert organization.requests[0].status == "canceled"

    def test_cancel_invitation_not_pending(self):
        """Test that canceling an already handled invitation fails."""
        user = self.login()
        invited_user = UserFactory()
        invitation = MembershipRequest(
            kind="invitation",
            user=invited_user,
            created_by=user,
            role="editor",
            status="accepted",
        )
        organization = OrganizationFactory(
            members=[Member(user=user, role="admin"), Member(user=invited_user, role="editor")],
            requests=[invitation],
        )

        api_url = url_for("api.cancel_membership", org=organization, id=invitation.id)
        response = self.post(api_url)

        assert400(response)

    def test_cancel_request_not_allowed(self):
        """Test that a membership request (not invitation) cannot be canceled."""
        user = self.login()
        requesting_user = UserFactory()
        request = MembershipRequest(kind="request", user=requesting_user, comment="Please add me")
        organization = OrganizationFactory(
            members=[Member(user=user, role="admin")], requests=[request]
        )

        api_url = url_for("api.cancel_membership", org=organization, id=request.id)
        response = self.post(api_url)

        assert400(response)

        organization.reload()
        assert organization.requests[0].status == "pending"

    def test_cancel_invitation_marks_notification_as_handled(self):
        """Test that canceling an invitation marks the related notification as handled."""
        user = self.login()
        invited_user = UserFactory()
        invitation = MembershipRequest(
            kind="invitation", user=invited_user, created_by=user, role="editor"
        )
        organization = OrganizationFactory(
            members=[Member(user=user, role="admin")], requests=[invitation]
        )
        notification = MembershipRequestNotificationFactory(
            user=invited_user,
            request_organization=organization,
            request_user=invited_user,
            invitation=True,
        )

        api_url = url_for("api.cancel_membership", org=organization, id=invitation.id)
        self.post(api_url)

        notification.reload()
        assert notification.handled_at is not None

    def test_update_member(self):
        user = self.login()
        updated_user = UserFactory()
        organization = OrganizationFactory(
            members=[Member(user=user, role="admin"), Member(user=updated_user, role="editor")]
        )

        api_url = url_for("api.member", org=organization, user=updated_user)
        response = self.put(api_url, {"role": "admin"})

        assert200(response)

        assert response.json["role"] == "admin"

        organization.reload()
        assert organization.is_member(updated_user)
        assert organization.is_admin(updated_user)

    def test_update_member_not_in_organization(self):
        user = self.login()
        other_user = UserFactory()
        organization = OrganizationFactory(members=[Member(user=user, role="admin")])

        api_url = url_for("api.member", org=organization, user=other_user)
        response = self.put(api_url, {"role": "admin"})

        assert404(response)

        organization.reload()
        assert not organization.is_member(other_user)

    def test_only_admin_can_update_member(self):
        user = self.login()
        updated_user = UserFactory()
        organization = OrganizationFactory(
            members=[Member(user=user, role="editor"), Member(user=updated_user, role="editor")]
        )

        api_url = url_for("api.member", org=organization, user=updated_user)
        response = self.put(api_url, {"role": "admin"})

        assert403(response)

        organization.reload()
        assert organization.is_member(updated_user)
        assert not organization.is_admin(updated_user)

    def test_delete_member(self):
        user = self.login()
        deleted_user = UserFactory()
        organization = OrganizationFactory(
            members=[Member(user=user, role="admin"), Member(user=deleted_user, role="editor")]
        )

        api_url = url_for("api.member", org=organization, user=deleted_user)
        response = self.delete(api_url)
        assert204(response)

        organization.reload()
        assert not organization.is_member(deleted_user)
        assert organization.get_metrics()["members"] == 1

    def test_only_admin_can_delete_member(self):
        user = self.login()
        deleted_user = UserFactory()
        organization = OrganizationFactory(
            members=[Member(user=user, role="editor"), Member(user=deleted_user, role="editor")]
        )

        api_url = url_for("api.member", org=organization, user=deleted_user)
        response = self.delete(api_url)
        assert403(response)

        organization.reload()
        assert organization.is_member(deleted_user)

    def test_follow_org(self):
        """It should follow an organization on POST"""
        user = self.login()
        to_follow = OrganizationFactory()

        url = url_for("api.organization_followers", id=to_follow.id)
        response = self.post(url)
        assert201(response)

        to_follow.count_followers()
        assert to_follow.get_metrics()["followers"] == 1

        assert Follow.objects.following(to_follow).count() == 0
        assert Follow.objects.followers(to_follow).count() == 1
        follow = Follow.objects.followers(to_follow).first()
        assert isinstance(follow.following, Organization)
        assert Follow.objects.following(user).count() == 1
        assert Follow.objects.followers(user).count() == 0

    def test_unfollow_org(self):
        """It should unfollow the organization on DELETE"""
        user = self.login()
        to_follow = OrganizationFactory()
        Follow.objects.create(follower=user, following=to_follow)

        url = url_for("api.organization_followers", id=to_follow.id)
        response = self.delete(url)
        assert200(response)

        nb_followers = Follow.objects.followers(to_follow).count()

        assert nb_followers == 0
        assert response.json["followers"] == nb_followers

        assert Follow.objects.following(to_follow).count() == 0
        assert Follow.objects.following(user).count() == 0
        assert Follow.objects.followers(user).count() == 0

    def test_suggest_organizations_api(self):
        """It should suggest organizations"""
        for i in range(3):
            OrganizationFactory(
                name=f"test-{i}" if i % 2 else faker.word(), metrics={"followers": i}
            )
        max_follower_organization = OrganizationFactory(name="test-4", metrics={"followers": 10})
        response = self.get(url_for("api.suggest_organizations", q="tes", size=5))
        assert200(response)

        assert len(response.json) <= 5
        assert len(response.json) > 1

        for suggestion in response.json:
            assert "id" in suggestion
            assert "slug" in suggestion
            assert "name" in suggestion
            assert "image_url" in suggestion
            assert "acronym" in suggestion
            assert "tes" in suggestion["name"]
            assert response.json[0]["id"] == str(max_follower_organization.id)

    def test_suggest_organizations_with_special_chars(self):
        """It should suggest organizations with special caracters"""
        for i in range(4):
            OrganizationFactory(name=f"testé-{i}" if i % 2 else faker.word())

        response = self.get(url_for("api.suggest_organizations", q="testé", size=5))
        assert200(response)

        assert len(response.json) <= 5
        assert len(response.json) > 1

        for suggestion in response.json:
            assert "id" in suggestion
            assert "slug" in suggestion
            assert "name" in suggestion
            assert "image_url" in suggestion
            assert "testé" in suggestion["name"]

    def test_suggest_organizations_with_multiple_words(self):
        """It should suggest organizations with words"""
        for i in range(4):
            OrganizationFactory(name=f"mon testé-{i}" if i % 2 else faker.word())

        response = self.get(url_for("api.suggest_organizations", q="mon testé", size=5))
        assert200(response)

        assert len(response.json) <= 5
        assert len(response.json) > 1

        for suggestion in response.json:
            assert "id" in suggestion
            assert "slug" in suggestion
            assert "name" in suggestion
            assert "image_url" in suggestion
            assert "mon testé" in suggestion["name"]

    def test_suggest_organizations_with_apostrophe(self):
        """It should suggest organizations with words"""
        for i in range(4):
            OrganizationFactory(name=f"Ministère de l'intérieur {i}" if i % 2 else faker.word())

        response = self.get(url_for("api.suggest_organizations", q="Ministère", size=5))
        assert200(response)

        assert len(response.json) <= 5
        assert len(response.json) > 1

        for suggestion in response.json:
            assert "id" in suggestion
            assert "slug" in suggestion
            assert "name" in suggestion
            assert "image_url" in suggestion
            assert "Ministère" in suggestion["name"]

    def test_suggest_organizations_api_no_match(self):
        """It should not provide organization suggestion if no match"""
        OrganizationFactory.create_batch(3)

        response = self.get(url_for("api.suggest_organizations", q="xxxxxx", size=5))
        assert200(response)
        assert len(response.json) == 0

    def test_suggest_organizations_api_empty(self):
        """It should not provide organization suggestion if no data"""
        response = self.get(url_for("api.suggest_organizations", q="xxxxxx", size=5))
        assert200(response)
        assert len(response.json) == 0

    def test_suggest_organizations_homonyms(self):
        """It should suggest organizations and not deduplicate homonyms"""
        OrganizationFactory.create_batch(2, name="homonym")

        response = self.get(url_for("api.suggest_organizations", q="homonym", size=5))
        assert200(response)

        assert len(response.json) == 2

        for suggestion in response.json:
            assert suggestion["name"] == "homonym"

    def test_suggest_organizations_acronym(self):
        """Should suggest organizations based on acronym"""

        for i in range(3):
            OrganizationFactory(
                name=faker.word(),
                acronym=f"UDATA{i}" if i % 2 else faker.word(),
                metrics={"followers": i},
            )
        max_follower_organization = OrganizationFactory(
            name=faker.word(), acronym="UDATA4", metrics={"followers": 10}
        )
        response = self.get(url_for("api.suggest_organizations", q="uDaTa", size=5))
        assert200(response)

        assert len(response.json) == 2

        for suggestion in response.json:
            assert "id" in suggestion
            assert "slug" in suggestion
            assert "name" in suggestion
            assert "image_url" in suggestion
            assert "acronym" in suggestion
            assert "UDATA" in suggestion["acronym"]
            assert response.json[0]["id"] == str(max_follower_organization.id)


class OrganizationDatasetsAPITest(PytestOnlyAPITestCase):
    def test_list_org_datasets(self):
        """Should list organization datasets"""
        org = OrganizationFactory()
        datasets = DatasetFactory.create_batch(3, organization=org)

        response = self.get(url_for("api.org_datasets", org=org))

        assert200(response)
        assert len(response.json["data"]) == len(datasets)

    def test_list_org_datasets_private(self):
        """Should include private datasets when member"""
        user = self.login()
        member = Member(user=user, role="admin")
        org = OrganizationFactory(members=[member])
        datasets = DatasetFactory.create_batch(3, organization=org, private=True)

        response = self.get(url_for("api.org_datasets", org=org))

        assert200(response)
        assert len(response.json["data"]) == len(datasets)

    def test_list_org_datasets_hide_private(self):
        """Should not include private datasets when not member"""
        org = OrganizationFactory()
        datasets = DatasetFactory.create_batch(3, organization=org)
        DatasetFactory.create_batch(2, organization=org, private=True)

        response = self.get(url_for("api.org_datasets", org=org))

        assert200(response)
        assert len(response.json["data"]) == len(datasets)

    def test_list_org_datasets_with_size(self):
        """Should list organization datasets"""
        org = OrganizationFactory()
        DatasetFactory.create_batch(3, organization=org)

        response = self.get(url_for("api.org_datasets", org=org, page_size=2))

        assert200(response)
        assert len(response.json["data"]) == 2

    @pytest.mark.parametrize("viewer", ["anonymous", "outsider", "member", "sysadmin"])
    def test_list_org_datasets_shows_what_the_datasets_listing_shows(self, viewer):
        members = []
        if viewer != "anonymous":
            user = self.login(AdminFactory() if viewer == "sysadmin" else None)
            if viewer == "member":
                members = [Member(user=user, role="editor")]
        org = OrganizationFactory(members=members)
        DatasetFactory(organization=org, title="public")
        DatasetFactory(organization=org, title="private", private=True)
        DatasetFactory(organization=org, title="deleted", deleted=datetime.now(UTC))
        DatasetFactory(organization=org, title="archived", archived=datetime.now(UTC))
        DatasetFactory(title="of another organization", organization=OrganizationFactory())

        response = self.get(url_for("api.org_datasets", org=org))
        listing = self.get(url_for("api.datasets", organization=org.id))

        assert200(response)
        titles = {dataset["title"] for dataset in response.json["data"]}
        if viewer in ("member", "sysadmin"):
            assert titles == {"public", "private", "deleted", "archived"}
        else:
            assert titles == {"public"}
        assert response.json["data"] == listing.json["data"]

    @pytest.mark.parametrize("params", [{"tag": "tag-a"}, {"q": "water"}])
    def test_list_org_datasets_filters(self, params):
        org = OrganizationFactory()
        DatasetFactory(organization=org, title="water quality", tags=["tag-a"])
        DatasetFactory(organization=org, title="roads", tags=["tag-b"])
        DatasetFactory(title="water of another organization", tags=["tag-a"])

        response = self.get(url_for("api.org_datasets", org=org, **params))

        assert200(response)
        assert [dataset["title"] for dataset in response.json["data"]] == ["water quality"]

    def test_list_org_datasets_sort(self):
        org = OrganizationFactory()
        for title in ("b", "a", "c"):
            DatasetFactory(organization=org, title=title)

        by_default = self.get(url_for("api.org_datasets", org=org))
        by_title = self.get(url_for("api.org_datasets", org=org, sort="title"))

        assert [dataset["title"] for dataset in by_default.json["data"]] == ["c", "a", "b"]
        assert [dataset["title"] for dataset in by_title.json["data"]] == ["a", "b", "c"]


class OrganizationReusesAPITest(PytestOnlyAPITestCase):
    def test_list_org_reuses(self):
        """Should list organization reuses"""
        org = OrganizationFactory()
        reuses = ReuseFactory.create_batch(3, organization=org)

        response = self.get(url_for("api.org_reuses", org=org))

        assert200(response)
        assert len(response.json) == len(reuses)

    def test_list_org_reuses_private(self):
        """Should include private reuses when member"""
        user = self.login()
        member = Member(user=user, role="admin")
        org = OrganizationFactory(members=[member])
        reuses = ReuseFactory.create_batch(3, organization=org, private=True)

        response = self.get(url_for("api.org_reuses", org=org))

        assert200(response)
        assert len(response.json) == len(reuses)

    def test_list_org_reuses_hide_private(self):
        """Should not include private reuses when not member"""
        org = OrganizationFactory()
        reuses = ReuseFactory.create_batch(3, organization=org)
        ReuseFactory.create_batch(2, organization=org, private=True)

        response = self.get(url_for("api.org_reuses", org=org))

        assert200(response)
        assert len(response.json) == len(reuses)

    @pytest.mark.parametrize("viewer", ["anonymous", "outsider", "member", "sysadmin"])
    def test_list_org_reuses_shows_what_the_reuses_listing_shows(self, viewer):
        members = []
        if viewer != "anonymous":
            user = self.login(AdminFactory() if viewer == "sysadmin" else None)
            if viewer == "member":
                members = [Member(user=user, role="editor")]
        org = OrganizationFactory(members=members)
        ReuseFactory(organization=org, title="public")
        ReuseFactory(organization=org, title="private", private=True)
        ReuseFactory(organization=org, title="deleted", deleted=datetime.now(UTC))
        ReuseFactory(organization=org, title="archived", archived=datetime.now(UTC))
        ReuseFactory(title="of another organization", organization=OrganizationFactory())

        response = self.get(url_for("api.org_reuses", org=org))
        listing = self.get(url_for("api.reuses", organization=org.id))

        assert200(response)
        titles = [reuse["title"] for reuse in response.json]
        if viewer in ("member", "sysadmin"):
            assert set(titles) == {"public", "private", "deleted", "archived"}
        else:
            assert set(titles) == {"public", "archived"}
        assert titles == [reuse["title"] for reuse in listing.json["data"]]

    @pytest.mark.parametrize("params", [{"tag": "tag-a"}, {"q": "water"}])
    def test_list_org_reuses_filters(self, params):
        org = OrganizationFactory()
        ReuseFactory(organization=org, title="water quality", tags=["tag-a"])
        ReuseFactory(organization=org, title="roads", tags=["tag-b"])
        ReuseFactory(title="water of another organization", tags=["tag-a"])

        response = self.get(url_for("api.org_reuses", org=org, **params))

        assert200(response)
        assert [reuse["title"] for reuse in response.json] == ["water quality"]

    def test_list_org_reuses_is_not_paginated(self):
        org = OrganizationFactory()
        ReuseFactory.create_batch(3, organization=org)

        response = self.get(url_for("api.org_reuses", org=org, page_size=2))

        assert200(response)
        assert len(response.json) == 3


class OrganizationDiscussionsAPITest(PytestOnlyAPITestCase):
    def test_list_org_discussions(self):
        """Should list organization discussions"""
        user = UserFactory()
        org = OrganizationFactory()
        reuse = ReuseFactory(organization=org)
        dataset = DatasetFactory(organization=org)
        discussions = [
            Discussion.objects.create(subject=dataset, title="", user=user),
            Discussion.objects.create(subject=reuse, title="", user=user),
        ]

        response = self.get(url_for("api.org_discussions", org=org))

        assert200(response)
        assert len(response.json) == len(discussions)

        discussions_ids = [str(d.id) for d in discussions]
        for discussion in response.json:
            assert discussion["id"] in discussions_ids


class OrganizationBadgeAPITest(PytestOnlyAPITestCase):
    @pytest.fixture(autouse=True)
    def setup_func(self):
        self.factory = badge_factory(Organization)
        self.user = self.login(AdminFactory())
        self.organization = OrganizationFactory()

    def test_list(self):
        response = self.get(url_for("api.available_organization_badges"))
        assert200(response)
        assert len(response.json) == len(Organization.__badges__)
        for kind, label in Organization.__badges__.items():
            assert kind in response.json
            assert response.json[kind] == label

    def test_create(self):
        data = self.factory.as_dict()
        url = url_for("api.organization_badges", org=self.organization)
        with assert_emit(on_badge_added):
            response = self.post(url, data)
            assert201(response)
        self.organization.reload()
        assert len(self.organization.badges) == 1

    def test_create_same(self):
        data = self.factory.as_dict()
        url = url_for("api.organization_badges", org=self.organization)
        with assert_emit(on_badge_added):
            self.post(url, data)
        with assert_not_emit(on_badge_added):
            response = self.post(url, data)
            assert200(response)
        self.organization.reload()
        assert len(self.organization.badges) == 1

    def test_create_2nd(self):
        # Explicitely setting the kind to avoid collisions given the
        # small number of choices for kinds.
        kinds_keys = list(Organization.__badges__)
        self.organization.add_badge(kinds_keys[0])
        data = self.factory.as_dict()
        data["kind"] = kinds_keys[1]
        url = url_for("api.organization_badges", org=self.organization)
        response = self.post(url, data)
        assert201(response)
        self.organization.reload()
        assert len(self.organization.badges) == 2

    def test_delete(self):
        badge = self.factory()
        self.organization.add_badge(badge.kind)
        self.organization.save()
        url = url_for("api.organization_badge", org=self.organization, badge_kind=str(badge.kind))
        with assert_emit(on_badge_removed):
            response = self.delete(url)
            assert204(response)
        self.organization.reload()
        assert len(self.organization.badges) == 0

    def test_delete_404(self):
        kind = str(self.factory().kind)
        url = url_for("api.organization_badge", org=self.organization, badge_kind=kind)
        response = self.delete(url)
        assert404(response)


class OrganizationContactPointsAPITest(PytestOnlyAPITestCase):
    def test_org_contact_points(self):
        user = self.login()
        member = Member(user=user, role="admin")
        org = OrganizationFactory(members=[member])
        data = {
            "email": "mooneywayne@cobb-cochran.com",
            "name": "Martin Schultz",
            "organization": str(org.id),
            "role": "contact",
        }
        response = self.post(url_for("api.contact_points"), data)
        assert201(response)
        contact_point_id = response.json["id"]

        response = self.get(url_for("api.org_contact_points", org=org))
        assert200(response)

        assert response.json["data"] == [
            {
                "id": contact_point_id,
                "name": data["name"],
                "email": data["email"],
                "contact_form": None,
                "role": "contact",
            }
        ]

    def test_org_contact_points_suggest(self):
        user = self.login()
        member = Member(user=user, role="admin")
        org = OrganizationFactory(members=[member])
        data = {
            "email": "mooneywayne@cobb-cochran.com",
            "name": "Martin Schultz",
            "organization": str(org.id),
            "role": "contact",
        }
        response = self.post(url_for("api.contact_points"), data)
        assert201(response)

        response = self.get(url_for("api.suggest_org_contact_points", org=org, q="mooneywayne"))
        assert200(response)

        assert response.json[0]["name"] == data["name"]
        assert response.json[0]["email"] == data["email"]

        response = self.get(
            url_for("api.suggest_org_contact_points", org=org, q="mooneeejnknywayne")
        )
        assert200(response)

        assert len(response.json) == 0


class OrganizationCsvExportsTest(PytestOnlyAPITestCase):
    def test_datasets_csv(self):
        org = OrganizationFactory()
        [DatasetFactory(organization=org, resources=[ResourceFactory()]) for _ in range(3)]

        response = self.get(url_for("api.organization_datasets_csv", org=org))

        assert200(response)
        assert response.mimetype == "text/csv"

        csvfile = StringIO(response.data.decode("utf-8"))
        reader = csv.get_reader(csvfile)
        header = next(reader)

        assert header[0] == "id"
        assert "title" in header
        assert "url" in header
        assert "description" in header
        assert "created_at" in header
        assert "last_modified" in header
        assert "tags" in header
        assert "metric.reuses" in header

    def test_resources_csv(self):
        org = OrganizationFactory()
        datasets = [
            DatasetFactory(organization=org, resources=[ResourceFactory(), ResourceFactory()])
            for _ in range(3)
        ]
        not_org_dataset = DatasetFactory(resources=[ResourceFactory()])
        hidden_dataset = DatasetFactory(private=True)

        response = self.get(url_for("api.organization_datasets_resources_csv", org=org))

        assert200(response)
        assert response.mimetype == "text/csv"

        csvfile = StringIO(response.data.decode("utf-8"))
        reader = csv.get_reader(csvfile)
        header = next(reader)

        assert header[0] == "dataset.id"
        assert "dataset.title" in header
        assert "dataset.url" in header
        assert "title" in header
        assert "filetype" in header
        assert "url" in header
        assert "created_at" in header
        assert "modified" in header
        assert "downloads" in header

        resource_id_index = header.index("id")

        rows = list(reader)
        ids = [(row[0], row[resource_id_index]) for row in rows]

        assert len(rows) == sum(len(d.resources) for d in datasets)
        for dataset in datasets:
            for resource in dataset.resources:
                assert (str(dataset.id), str(resource.id)) in ids

        dataset_ids = {row[0] for row in rows}
        assert str(hidden_dataset.id) not in dataset_ids
        assert str(not_org_dataset.id) not in dataset_ids

    def test_dataservices_csv(self):
        org = OrganizationFactory()
        [DataserviceFactory(organization=org) for _ in range(3)]

        response = self.get(url_for("api.organization_dataservices_csv", org=org))

        assert200(response)
        assert response.mimetype == "text/csv"

        csvfile = StringIO(response.data.decode("utf-8"))
        reader = csv.get_reader(csvfile)
        header = next(reader)

        assert header[0] == "id"
        assert "title" in header
        assert "url" in header
        assert "description" in header
        assert "created_at" in header
        assert "metadata_modified_at" in header
        assert "tags" in header
        assert "metric.views" in header
        assert "datasets" in header

    def test_discussions_csv_content_empty(self):
        organization = OrganizationFactory()
        response = self.get(url_for("api.organization_discussions_csv", org=organization))
        assert200(response)

        assert response.data.decode("utf8") == (
            '"id";"user";"subject";"subject_class";"subject_id";"title";"size";"participants";'
            '"messages";"created";"closed";"closed_by";"closed_by_id";"closed_by_organization";'
            '"closed_by_organization_id"\r\n'
        )

    def test_discussions_csv_content_filled(self):
        organization = OrganizationFactory()
        dataset = DatasetFactory(organization=organization)
        user = UserFactory(first_name="John", last_name="Snow")
        discussion = DiscussionFactory(subject=dataset, user=user)
        response = self.get(url_for("api.organization_discussions_csv", org=organization))
        assert200(response)

        _headers, data = response.data.decode("utf-8").strip().split("\r\n")
        expected = '"{discussion.id}";"{discussion.user}"'
        assert_starts_with(data, expected.format(discussion=discussion))


class OrganizationPermissionsAPITest(PytestOnlyAPITestCase):
    def test_get_organization_permissions_as_anonymous(self):
        """It should return all permissions as False for anonymous users"""
        organization = OrganizationFactory()

        url = url_for("api.organization", org=organization)
        response = self.get(url)
        assert200(response)

        assert "permissions" in response.json
        permissions = response.json["permissions"]
        assert permissions["edit"] is False
        assert permissions["delete"] is False
        assert permissions["members"] is False
        assert permissions["harvest"] is False
        assert permissions["private"] is False

    def test_get_organization_permissions_as_org_admin(self):
        """It should return admin permissions as True for org admins"""
        user = self.login()
        member = Member(user=user, role="admin")
        organization = OrganizationFactory(members=[member])

        url = url_for("api.organization", org=organization)
        response = self.get(url)
        assert200(response)

        permissions = response.json["permissions"]
        assert permissions["edit"] is True
        assert permissions["delete"] is True
        assert permissions["members"] is True
        assert permissions["harvest"] is True
        assert permissions["private"] is True

    def test_get_organization_permissions_as_org_editor(self):
        """It should return limited permissions as True for org editors"""
        user = self.login()
        member = Member(user=user, role="editor")
        organization = OrganizationFactory(members=[member])

        url = url_for("api.organization", org=organization)
        response = self.get(url)
        assert200(response)

        permissions = response.json["permissions"]
        assert permissions["edit"] is False
        assert permissions["delete"] is False
        assert permissions["members"] is False
        assert permissions["harvest"] is False
        assert permissions["private"] is True

    def test_get_organization_permissions_as_superadmin(self):
        """It should return all permissions as True for admin users"""
        self.login(AdminFactory())
        organization = OrganizationFactory()

        url = url_for("api.organization", org=organization)
        response = self.get(url)
        assert200(response)

        permissions = response.json["permissions"]
        assert permissions["edit"] is True
        assert permissions["delete"] is True
        assert permissions["members"] is True
        assert permissions["harvest"] is True
        assert permissions["private"] is True

    def test_get_organization_permissions_as_other_user(self):
        """It should return all permissions as False for non-member users"""
        self.login()
        organization = OrganizationFactory()  # no members

        url = url_for("api.organization", org=organization)
        response = self.get(url)
        assert200(response)

        permissions = response.json["permissions"]
        assert permissions["edit"] is False
        assert permissions["delete"] is False
        assert permissions["members"] is False
        assert permissions["harvest"] is False
        assert permissions["private"] is False
