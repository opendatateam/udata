import pytest
from flask import url_for
from mongoengine import ValidationError

from udata.auth.grants import Action, Grant, Role, Scope
from udata.core.api_token.models import ApiToken
from udata.core.dataset.factories import DatasetFactory, ResourceFactory
from udata.core.organization.factories import OrganizationFactory
from udata.core.organization.models import Member
from udata.core.user.factories import AdminFactory, UserFactory
from udata.models import Dataset

from . import APITestCase


class ScopedDatasetTest(APITestCase):
    def setUp(self):
        super().setUp()
        self.org = OrganizationFactory()
        self.dataset = DatasetFactory(
            organization=self.org,
            private=True,
            resources=[ResourceFactory.build(filetype="remote")],
        )
        self.url = url_for("api.dataset", dataset=self.dataset)
        self.rid = self.dataset.resources[0].id
        self.resource = url_for("api.resource", dataset=self.dataset, rid=self.rid)

    def test_personal_key_creation_checks_current_rights(self):
        self.login(UserFactory(grants=[Grant(scope=Scope.PLATFORM, roles=[Role.MODERATOR])]))
        url = url_for("api.my_api_tokens")
        for invalid in ([], None, [{"scope": "organization", "permission": "dataset:update"}]):
            self.assert400(self.post(url, {"grants": invalid}))
        grant = {"scope": f"dataset:{self.dataset.id}", "permission": "dataset:delete"}
        self.assert403(self.post(url, {"grants": [grant]}))
        grant["permission"] = "dataset:update"
        result = self.post(url, {"grants": [grant]})
        self.assert201(result)
        assert result.json["restricted"]
        assert self.get(url).json[0]["grants"] == [grant]

    def test_organization_key_management_is_local(self):
        user = self.login()
        self.org.members = [Member(user=user, role="admin")]
        self.org.save()
        url = url_for("api.organization_tokens", org=self.org)
        self.assert403(self.get(url_for("api.platform_tokens")))
        self.assert403(self.get(url_for("api.organization_tokens", org=OrganizationFactory())))
        grant = {"scope": "platform", "permission": "dataset:update"}
        self.assert400(self.post(url, {"grants": [grant]}))
        grant["scope"] = f"organization:{self.org.id}"
        result = self.post(url, {"name": "Publisher", "grants": [grant]})
        self.assert201(result)
        assert result.json["token"]
        listed = self.get(url).json
        assert len(listed) == 1 and "token" not in listed[0]
        assert listed[0]["name"] == "Publisher"
        assert self.get(url_for("api.my_api_tokens")).json == []
        token = ApiToken.objects.get(id=result.json["id"])
        assert token.created_by == user and token.user is None
        self.assert204(
            self.delete(url_for("api.organization_token", org=self.org, api_token=token.id))
        )
        assert self.get(url).json == []

    def test_platform_key_requires_a_platform_admin(self):
        url = url_for("api.platform_tokens")
        payload = {
            "grants": [{"scope": "platform", "permission": "resource:write_reserved_extras"}]
        }
        self.login()
        self.assert403(self.post(url, payload))
        self.logout()
        self.login(AdminFactory())
        result = self.post(url, payload)
        self.assert201(result)
        assert result.json["owner_type"] == "platform"
        assert self.get(url).json[0]["grants"] == payload["grants"]
        self.assert204(self.delete(url_for("api.platform_token", api_token=result.json["id"])))

    def test_external_editor_sees_only_drafts_in_scope(self):
        other = DatasetFactory(org=True, private=True)
        self.login(
            UserFactory(
                grants=[
                    Grant(scope=Scope.ORGANIZATION, target=self.org.id, permissions=[Action.UPDATE])
                ]
            )
        )
        self.assert200(self.get(self.url))
        self.assert404(self.get(url_for("api.dataset", dataset=other)))
        for endpoint in ("api.datasets", "apiv2.datasets"):
            result = self.get(url_for(endpoint, private="true", page_size=1))
            self.assert200(result)
            assert result.json["total"] == 1
            assert result.json["data"][0]["id"] == str(self.dataset.id)
        self.assert200(self.put(self.url, {"description": "Edited"}))
        self.assert403(self.put(self.url, {"private": False}))
        self.assert403(self.delete(self.url))
        self.assert403(self.put(self.resource, {"title": "Rejected"}))

    def test_moderator_cannot_change_resources_or_lifecycle(self):
        self.login(UserFactory(grants=[Grant(scope=Scope.PLATFORM, roles=[Role.MODERATOR])]))
        result = self.put(self.url, {"description": "Edited"})
        self.assert200(result)
        assert result.json["permissions"]["edit"]
        assert not result.json["permissions"]["delete"]
        nested = self.dataset.to_dict()["resources"]
        nested[0]["url"] = "https://example.org/replaced.csv"
        for changes in (
            {"resources": []},
            {"resources": nested},
            {"archived": "2025-01-01T00:00:00"},
            {"private": False},
        ):
            self.assert403(self.put(self.url, {"description": "Rejected", **changes}))
        self.assert403(self.delete(self.resource))
        self.dataset.reload()
        assert self.dataset.description == "Edited"
        assert len(self.dataset.resources) == 1

    def test_lifecycle_actions_without_metadata_access(self):
        self.login(
            UserFactory(
                grants=[
                    Grant(
                        scope=Scope.DATASET,
                        target=self.dataset.id,
                        permissions=[
                            Action.ARCHIVE,
                            Action.VISIBILITY,
                            Action.DELETE,
                            Action.RESTORE,
                        ],
                    )
                ]
            )
        )
        self.assert403(self.put(self.url, {"private": False, "title": "Denied"}))
        assert self.dataset.reload().private
        self.assert200(self.put(self.url, {"private": False}))
        assert not self.dataset.reload().private
        self.assert200(self.put(self.url, {"archived": "2025-01-01T00:00:00"}))
        assert self.dataset.reload().archived
        self.assert204(self.delete(self.url))
        assert self.dataset.reload().deleted
        self.assert200(self.put(self.url, {"deleted": None}))
        assert not self.dataset.reload().deleted

    def test_resource_metadata_grant_leaves_the_url_untouched(self):
        self.login(
            UserFactory(
                grants=[
                    Grant(
                        scope=Scope.DATASET,
                        target=self.dataset.id,
                        permissions=[Action.UPDATE_RESOURCE],
                    )
                ]
            )
        )
        self.assert200(self.put(self.resource, {"title": "Correction"}))
        self.assert403(self.put(self.resource, {"url": "https://example.org/other.csv"}))
        permissions = self.get(self.url).json["permissions"]
        assert permissions["update_resource_metadata"]
        assert not permissions["edit_resources"]
        assert self.dataset.reload().resources[0].title == "Correction"

    def test_reorder_does_not_grant_replacement(self):
        self.login(
            UserFactory(
                grants=[
                    Grant(scope=Scope.DATASET, target=self.dataset.id, permissions=[Action.REORDER])
                ]
            )
        )
        url = url_for("api.resources", dataset=self.dataset)
        self.assert200(self.put(url, [str(self.rid)]))
        self.assert403(
            self.put(url, [{"id": str(self.rid), "url": "https://example.org/file.csv"}])
        )

    def test_speaking_for_an_organization_is_independent_of_editing(self):
        user = UserFactory()
        other = DatasetFactory(organization=self.org)
        self.org.members = [
            Member(
                user=user,
                role="partial_editor",
                grants=[
                    Grant(scope=Scope.DATASET, target=self.dataset.id, permissions=[Action.SPEAK]),
                    Grant(scope=Scope.DATASET, target=other.id, permissions=[Action.UPDATE]),
                ],
            )
        ]
        self.org.save()
        self.login(user)
        self.assert403(self.put(self.url, {"description": "Rejected"}))
        for subject, expected in ((self.dataset, 201), (other, 400)):
            response = self.post(
                url_for("api.discussions"),
                {
                    "title": "Question",
                    "comment": "Details",
                    "organization": self.org.id,
                    "subject": {"class": "Dataset", "id": subject.id},
                },
            )
            assert response.status_code == expected

    def test_transfer_back_does_not_revive_targeted_rights(self):
        grant = Grant(scope=Scope.DATASET, target=self.dataset.id, permissions=[Action.UPDATE])
        user = UserFactory(grants=[grant])
        self.org.members = [
            Member(
                user=user,
                role="partial_editor",
                grants=[
                    Grant(scope=Scope.DATASET, target=self.dataset.id, roles=[Role.EDITOR]),
                ],
            )
        ]
        self.org.save()
        token, secret = ApiToken.generate(owner_type="platform", grants=[grant])
        headers = {"X-API-KEY": secret}
        self.assert200(self.put(self.url, {"description": "Allowed"}, headers=headers))
        for owner in (OrganizationFactory(), self.org):
            self.dataset.reload()
            self.dataset.organization = owner
            self.dataset.save()
            self.assert403(self.put(self.url, {"title": "Denied"}, headers=headers))
        assert not self.org.reload().member(user).grants
        assert not user.reload().grants
        assert not token.reload().grants

    def test_personal_key_is_bounded_by_current_membership(self):
        user = UserFactory()
        self.org.members = [Member(user=user, role="editor")]
        self.org.save()
        _, secret = ApiToken.generate(
            user,
            grants=[
                Grant(
                    scope=Scope.DATASET,
                    target=self.dataset.id,
                    permissions=[Action.UPDATE, Action.DELETE_RESOURCE],
                )
            ],
        )
        headers = {"X-API-KEY": secret}
        self.assert200(self.put(self.url, {"description": "Allowed"}, headers=headers))
        self.assert403(self.delete(self.url, headers=headers))
        self.org.update(set__members=[])
        self.assert403(self.put(self.url, {"title": "Denied"}, headers=headers))
        assert self.dataset.reload().description == "Allowed"

    def test_organization_key_survives_creator_and_stops_at_transfer(self):
        user = UserFactory()
        self.org.members = [Member(user=user, role="admin")]
        self.org.save()
        _, secret = ApiToken.generate(
            owner_type="organization",
            organization=self.org,
            created_by=user,
            grants=[
                Grant(scope=Scope.DATASET, target=self.dataset.id, permissions=[Action.REPLACE])
            ],
        )
        headers = {"X-API-KEY": secret}
        self.org.update(set__members=[])
        user.mark_as_deleted()
        self.assert200(
            self.put(self.resource, {"url": "https://example.org/forecast.csv"}, headers=headers)
        )
        self.assert403(self.put(self.resource, {"title": "No"}, headers=headers))
        self.assert403(self.get(url_for("api.me"), headers=headers))
        self.dataset.reload()
        assert self.dataset.resources[0].url == "https://example.org/forecast.csv"
        self.dataset.organization = OrganizationFactory()
        self.dataset.save()
        self.assert403(
            self.put(self.resource, {"url": "https://example.org/old.csv"}, headers=headers)
        )

    def test_restoring_an_organization_does_not_restore_its_keys(self):
        token, secret = ApiToken.generate(
            owner_type="organization",
            organization=self.org,
            grants=[
                Grant(scope=Scope.ORGANIZATION, target=self.org.id, permissions=[Action.UPDATE])
            ],
        )
        self.org.deleted = token.created_at
        self.org.save()
        self.org.deleted = None
        self.org.save()
        assert token.reload().revoked_at
        self.assert401(self.put(self.url, {"title": "Denied"}, headers={"X-API-KEY": secret}))

    def test_legacy_key_does_not_inherit_platform_grants(self):
        user = UserFactory(grants=[Grant(scope=Scope.PLATFORM, roles=[Role.MODERATOR])])
        _, secret = ApiToken.generate(user)
        self.assert403(self.put(self.url, {"title": "Denied"}, headers={"X-API-KEY": secret}))

    def test_service_key_only_writes_reserved_extras(self):
        token, secret = ApiToken.generate(
            owner_type="platform",
            grants=[Grant(scope=Scope.PLATFORM, permissions=[Action.RESOURCE_EXTRAS])],
        )
        headers = {"X-API-KEY": secret}
        url = url_for("apiv2.resource_extras", dataset=self.dataset, rid=self.rid)
        self.assert200(self.put(url, {"check:status": 200}, headers=headers))
        self.assert403(self.put(url, {"check:status": 400, "other": "x"}, headers=headers))
        self.assert403(self.delete(self.url, headers=headers))
        assert self.dataset.reload().resources[0].extras["check:status"] == 200
        token.revoke()
        self.assert401(self.put(url, {"check:status": 400}, headers=headers))

    def test_organization_key_creates_for_its_organization(self):
        _, secret = ApiToken.generate(
            owner_type="organization",
            organization=self.org,
            grants=[
                Grant(scope=Scope.ORGANIZATION, target=self.org.id, permissions=[Action.CREATE])
            ],
        )
        response = self.post(
            url_for("api.datasets"), DatasetFactory.as_dict(), headers={"X-API-KEY": secret}
        )
        self.assert201(response)
        created = Dataset.objects.get(id=response.json["id"])
        assert created.organization == self.org
        assert created.owner is None

    def test_no_role_or_platform_grant_on_an_organization_key(self):
        for grant in (
            Grant(scope=Scope.ORGANIZATION, target=self.org.id, roles=[Role.EDITOR]),
            Grant(scope=Scope.PLATFORM, permissions=[Action.UPDATE]),
            Grant(
                scope=Scope.ORGANIZATION, target=self.org.id, permissions=[Action.RESOURCE_EXTRAS]
            ),
        ):
            with pytest.raises(ValidationError):
                ApiToken.generate(owner_type="organization", organization=self.org, grants=[grant])
