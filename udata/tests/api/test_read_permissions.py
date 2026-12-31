from datetime import UTC, datetime

from flask import url_for

from udata.auth.grants import Action
from udata.core.api_token.models import ApiToken
from udata.core.dataset.factories import DatasetFactory
from udata.core.organization.factories import OrganizationFactory
from udata.core.post.factories import PostFactory
from udata.core.user.factories import UserFactory
from udata.tests.api import PytestOnlyAPITestCase

from .permission_helpers import grantee, key_headers


def listed(response) -> set[str]:
    return {item["id"] for item in response.json["data"]}


class ReadPermissionsTest(PytestOnlyAPITestCase):
    def assert_reads_but_cannot_edit(self, dataset, headers=None):
        headers = headers or {}
        url = url_for("api.dataset", dataset=dataset)
        response = self.get(url, headers=headers)
        self.assert200(response)
        assert response.json["permissions"] == ["dataset:read"]
        self.assert403(self.put(url, {"title": "Denied"}, headers=headers))

    def test_personal_key_can_be_limited_to_reading_its_holder_private_datasets(self):
        user = UserFactory()
        draft = DatasetFactory(owner=user, private=True)
        deleted = DatasetFactory(owner=user, deleted=datetime.now(UTC))
        other = DatasetFactory(private=True)
        headers = key_headers(user, Action.READ_DATASET, target=user)

        response = self.get(url_for("api.datasets"), headers=headers)
        self.assert200(response)
        assert {str(draft.id), str(deleted.id)} <= listed(response)
        assert str(other.id) not in listed(response)
        self.assert_reads_but_cannot_edit(draft, headers)
        self.assert200(self.get(url_for("api.dataset", dataset=deleted), headers=headers))
        self.assert404(self.get(url_for("api.dataset", dataset=other), headers=headers))

    def test_organization_key_can_be_read_only(self):
        org = OrganizationFactory()
        draft = DatasetFactory(organization=org, private=True)
        other = DatasetFactory(organization=OrganizationFactory(), private=True)
        headers = key_headers(org, Action.READ_DATASET)

        response = self.get(url_for("api.org_datasets", org=org), headers=headers)
        self.assert200(response)
        assert listed(response) == {str(draft.id)}
        self.assert_reads_but_cannot_edit(draft, headers)
        self.assert404(self.get(url_for("api.dataset", dataset=other), headers=headers))

    def test_reading_an_organization_can_be_granted_to_a_non_member(self):
        org = OrganizationFactory()
        draft = DatasetFactory(organization=org, private=True)
        deleted = DatasetFactory(organization=org, deleted=datetime.now(UTC))
        self.login(grantee(Action.READ_DATASET, target=org))

        response = self.get(url_for("api.org_datasets", org=org))
        assert listed(response) == {str(draft.id), str(deleted.id)}
        self.assert_reads_but_cannot_edit(draft)

    def test_member_without_a_role_reads_the_hidden_content_of_the_organization(self):
        user = UserFactory()
        org = OrganizationFactory(readers=[user])
        draft = DatasetFactory(organization=org, private=True)
        deleted = DatasetFactory(organization=org, deleted=datetime.now(UTC))
        page = PostFactory(organization_page=True, organization=org, published=None)
        self.login(user)

        assert listed(self.get(url_for("api.org_datasets", org=org))) == {
            str(draft.id),
            str(deleted.id),
        }
        self.assert_reads_but_cannot_edit(draft)
        self.assert200(self.get(url_for("api.dataset", dataset=deleted)))
        self.assert200(self.get(url_for("api.post", post=page.id)))

    def test_editing_a_dataset_does_not_show_the_deleted_ones(self):
        org = OrganizationFactory()
        draft = DatasetFactory(organization=org, private=True)
        deleted = DatasetFactory(organization=org, deleted=datetime.now(UTC))
        self.login(grantee(Action.UPDATE_DATASET, target=org))

        assert listed(self.get(url_for("api.org_datasets", org=org))) == {str(draft.id)}
        self.assert200(self.get(url_for("api.dataset", dataset=draft)))
        self.assert410(self.get(url_for("api.dataset", dataset=deleted)))

    def test_member_contacts_are_a_permission(self):
        member, other = UserFactory(email="jeanne@example.org"), UserFactory()
        org = OrganizationFactory(readers=[member, other])
        url = url_for("api.organization", org=org)

        def emails(headers=None):
            response = self.get(url, headers=headers or {})
            return {member["user"]["email"] for member in response.json["members"]}

        assert "je****@example.org" not in emails()
        assert "je****@example.org" in emails(key_headers(org, Action.READ_MEMBER_CONTACTS))
        assert "je****@example.org" not in emails(key_headers(org, Action.READ_DATASET))
        self.login(other)
        assert "je****@example.org" in emails()

    def test_personal_key_reads_the_name_of_its_holder_keys_with_the_tokens_permission(self):
        user = UserFactory()
        ApiToken.generate(user, name="laptop")
        url = url_for("api.api_tokens", owner=str(user.id))
        response = self.get(url, headers=key_headers(user, Action.READ_TOKENS))
        self.assert200(response)
        assert "laptop" in {token["name"] for token in response.json}

    def test_site_drafts_require_a_platform_permission_on_posts(self):
        author = grantee(Action.CREATE_POST)
        draft = PostFactory(published=None, owner=author)
        self.login(author)
        assert self.get(url_for("api.posts", with_drafts=True)).json["data"] == []
        self.assert404(self.get(url_for("api.post", post=draft.id)))

        self.login(grantee(Action.READ_POST))
        assert listed(self.get(url_for("api.posts", with_drafts=True))) == {str(draft.id)}
        url = url_for("api.post", post=draft.id)
        self.assert200(self.get(url))
        self.assert403(self.put(url, {"name": "Denied"}))

    def test_organization_no_longer_exposes_membership(self):
        user = self.login()
        org = OrganizationFactory(readers=[user])
        response = self.get(url_for("api.organization", org=org))
        assert "is_member" not in response.json
        assert {"dataset:read", "organization:read", "organization:read_member_contacts"} <= set(
            response.json["permissions"]
        )
