from datetime import UTC, datetime
from unittest.mock import patch

from bson import ObjectId
from flask import url_for
from mongoengine.fields import ReferenceField
from werkzeug.test import TestResponse

from udata.api.factories import OAuth2TokenFactory
from udata.api.oauth2 import OAuth2Client
from udata.auth.grants import Action, Grant, Scope
from udata.core.activity.models import Activity
from udata.core.api_token.models import ApiToken
from udata.core.dataset.activities import UserUpdatedDataset
from udata.core.dataset.factories import DatasetFactory
from udata.core.dataset.models import Dataset, HarvestDatasetMetadata
from udata.core.organization.activities import UserCreatedOrganization
from udata.core.organization.factories import OrganizationFactory
from udata.core.reuse.factories import ReuseFactory
from udata.core.reuse.models import Reuse
from udata.core.topic.factories import TopicFactory
from udata.core.topic.models import Topic
from udata.core.user.factories import AdminFactory, UserFactory
from udata.core.user.models import User
from udata.harvest import actions
from udata.harvest.tests.factories import HarvestSourceFactory
from udata.i18n import lazy_gettext as _
from udata.tests.api import APITestCase
from udata.tests.helpers import assert200, assert400


class FakeDatasetActivity(Activity):
    key = "fakeDataset"
    # Lazy, as every real activity label is: it has to be resolved when serialized.
    label = _("did something to a dataset")
    related_to = ReferenceField(Dataset, required=True)


class FakeReuseActivity(Activity):
    key = "fakeReuse"
    related_to = ReferenceField(Reuse, required=True)


class FakeTopicActivity(Activity):
    key = "fakeTopic"
    related_to = ReferenceField(Topic, required=True)


class ActivityAPITest(APITestCase):
    def test_purge_deletes_activities_in_bulk(self):
        dataset = DatasetFactory()
        for _index in range(3):
            FakeDatasetActivity.objects.create(actor=UserFactory(), related_to=dataset)
        collection = type(Activity._get_collection())
        with patch.object(
            collection, "delete_many", autospec=True, side_effect=collection.delete_many
        ) as delete:
            Activity.objects(related_to=dataset).delete()
        assert not Activity.objects(related_to=dataset).count()
        delete.assert_called_once()

    def test_activity_api_list(self) -> None:
        """It should fetch an activity list from the API"""
        activities: list[Activity] = [
            FakeDatasetActivity.objects.create(actor=UserFactory(), related_to=DatasetFactory()),
            FakeReuseActivity.objects.create(actor=UserFactory(), related_to=ReuseFactory()),
        ]

        response: TestResponse = self.get(url_for("api.activity"))
        assert200(response)
        assert len(response.json["data"]) == len(activities)

    def test_activity_api_payload_shape(self) -> None:
        """Pins the serialized keys, which the front reads by name."""
        actor: User = UserFactory()
        dataset: Dataset = DatasetFactory()
        activity: Activity = FakeDatasetActivity.objects.create(
            actor=actor, related_to=dataset, changes=["title"], extras={"some": "extra"}
        )
        # Mongo stores milliseconds, so read back the value that is actually serialized.
        activity.reload()

        response: TestResponse = self.get(url_for("api.activity"))
        assert200(response)

        data = response.json["data"][0]
        assert data == {
            "id": str(activity.id),
            "actor": {
                "id": str(actor.id),
                "class": "User",
                "slug": actor.slug,
                "first_name": actor.first_name,
                "last_name": actor.last_name,
                "avatar": None,
                "avatar_thumbnail": None,
                "deleted": None,
                "page": actor.self_web_url(),
                "uri": actor.self_api_url(),
            },
            "organization": None,
            "related_to": dataset.title,
            "related_to_id": str(dataset.id),
            "related_to_kind": "Dataset",
            "related_to_url": dataset.self_api_url(),
            "created_at": activity.created_at.replace(tzinfo=UTC).isoformat(),
            "label": str(FakeDatasetActivity.label),
            "key": "fakeDataset",
            "icon": FakeDatasetActivity.icon,
            "changes": ["title"],
            "extras": {"some": "extra"},
        }

    def test_activity_api_list_filter_by_bogus_related_to(self) -> None:
        """It should return a 400 error if the `related_to` parameter isn't a valid ObjectId."""
        response: TestResponse = self.get(url_for("api.activity", related_to="foobar"))
        assert400(response)

    def test_activity_api_list_filter_by_bogus_organization(self) -> None:
        """It should return a 400 error if the `organization` parameter isn't a valid ObjectId."""
        response: TestResponse = self.get(url_for("api.activity", organization="foobar"))
        assert400(response)

    def test_activity_api_list_filtered_by_organization(self) -> None:
        """It returns what an organization did and what was done to it, nothing else."""
        org = OrganizationFactory()
        done_by = FakeDatasetActivity.objects.create(
            actor=UserFactory(), related_to=DatasetFactory(), organization=org
        )
        done_to = UserCreatedOrganization.objects.create(actor=UserFactory(), related_to=org)
        FakeDatasetActivity.objects.create(actor=UserFactory(), related_to=DatasetFactory())

        response: TestResponse = self.get(url_for("api.activity", organization=org.id))
        assert200(response)
        assert {activity["id"] for activity in response.json["data"]} == {
            str(done_by.id),
            str(done_to.id),
        }

    def test_activity_api_list_filtered_by_related_to(self) -> None:
        """It should only return activities that correspond to the `related_to` parameter."""
        dataset1: Dataset = DatasetFactory()
        dataset2: Dataset = DatasetFactory()
        reuse: Reuse = ReuseFactory()
        _activities: list[Activity] = [
            FakeDatasetActivity.objects.create(actor=UserFactory(), related_to=dataset1),
            FakeDatasetActivity.objects.create(actor=UserFactory(), related_to=dataset1),
            FakeDatasetActivity.objects.create(actor=UserFactory(), related_to=dataset2),
            FakeReuseActivity.objects.create(actor=UserFactory(), related_to=reuse),
        ]

        response: TestResponse = self.get(url_for("api.activity", related_to=dataset1.id))
        assert200(response)
        assert len(response.json["data"]) == 2
        assert response.json["data"][0]["related_to"] == dataset1.title
        assert response.json["data"][1]["related_to"] == dataset1.title

        response: TestResponse = self.get(url_for("api.activity", related_to=reuse.id))
        assert200(response)
        assert len(response.json["data"]) == 1
        assert response.json["data"][0]["related_to"] == reuse.title

    def test_activity_api_list_filtered_by_user(self) -> None:
        """It should only return activities whose actor is the `user` parameter."""
        actor: User = UserFactory()
        FakeDatasetActivity.objects.create(actor=actor, related_to=DatasetFactory())
        FakeDatasetActivity.objects.create(actor=UserFactory(), related_to=DatasetFactory())

        response: TestResponse = self.get(url_for("api.activity", user=actor.id))
        assert200(response)
        assert len(response.json["data"]) == 1
        assert response.json["data"][0]["actor"]["id"] == str(actor.id)
        assert response.json["data"][0]["actor"]["class"] == "User"

    def test_activity_api_list_with_a_non_user_actor(self) -> None:
        """A non-human actor is serialized with its own shape, not as a broken user."""
        source = HarvestSourceFactory()
        FakeDatasetActivity.objects.create(actor=source, related_to=DatasetFactory())

        response: TestResponse = self.get(url_for("api.activity"))
        assert200(response)
        assert response.json["data"][0]["actor"] == {
            "id": str(source.id),
            "class": "HarvestSource",
            "name": source.name,
        }

    def test_an_edit_through_an_api_token_is_attributed_to_the_token(self) -> None:
        owner = UserFactory()
        dataset = DatasetFactory(owner=owner)

        with self.api_user(owner):
            assert200(self.put(url_for("api.dataset", dataset=dataset), {"title": "New title"}))

        token = ApiToken.objects.get(user=owner)
        assert [activity.actor for activity in UserUpdatedDataset.objects(related_to=dataset)] == [
            token
        ]

    def test_an_organization_key_is_the_actor_even_without_a_user(self) -> None:
        manager = UserFactory()
        org = OrganizationFactory(admins=[manager])
        dataset = DatasetFactory(organization=org)
        token, secret = ApiToken.generate(
            org,
            name="CI prod",
            grants=[
                Grant(scope=Scope.ORGANIZATION, target=org.id, permission=Action.UPDATE_DATASET)
            ],
        )
        assert200(
            self.put(
                url_for("api.dataset", dataset=dataset),
                {"title": "Correction"},
                headers={"X-API-KEY": secret},
            )
        )
        assert UserUpdatedDataset.objects.get(related_to=dataset).actor == token
        response = self.get(url_for("api.activity"))
        assert200(response)
        actor = response.json["data"][0]["actor"]
        assert actor["owner_type"] == "organization"
        assert actor["organization"]["id"] == str(org.id)
        assert actor["owner"] is None and actor["name"] is None
        self.login(manager)
        assert self.get(url_for("api.activity")).json["data"][0]["actor"]["name"] == "CI prod"
        self.login(AdminFactory())
        assert self.get(url_for("api.activity")).json["data"][0]["actor"]["name"] == "CI prod"

    def test_an_api_token_actor_shows_its_owner_but_hides_its_name_from_the_public(self) -> None:
        owner = UserFactory()
        token, _plaintext = ApiToken.generate(owner, name="CI prod")
        FakeDatasetActivity.objects.create(actor=token, related_to=DatasetFactory())

        response: TestResponse = self.get(url_for("api.activity"))
        assert200(response)
        assert response.json["data"][0]["actor"] == {
            "id": str(token.id),
            "class": "ApiToken",
            "owner_type": "user",
            "organization": None,
            "name": None,
            "owner": {
                "id": str(owner.id),
                "class": "User",
                "slug": owner.slug,
                "first_name": owner.first_name,
                "last_name": owner.last_name,
                "avatar": None,
                "avatar_thumbnail": None,
                "deleted": None,
                "page": owner.self_web_url(),
                "uri": owner.self_api_url(),
            },
        }

    def test_an_api_token_name_is_hidden_from_another_user(self) -> None:
        token, _plaintext = ApiToken.generate(UserFactory(), name="CI prod")
        FakeDatasetActivity.objects.create(actor=token, related_to=DatasetFactory())
        self.login()

        response: TestResponse = self.get(url_for("api.activity"))
        assert200(response)
        assert response.json["data"][0]["actor"]["name"] is None

    def test_restricted_key_cannot_read_its_holders_other_key_names(self) -> None:
        owner = UserFactory()
        token, _ = ApiToken.generate(owner, name="CI prod")
        FakeDatasetActivity.objects.create(actor=token, related_to=DatasetFactory())
        grant = Grant(scope=Scope.USER, target=owner.id, permission=Action.UPDATE_DATASET)
        _, secret = ApiToken.generate(owner, grants=[grant])

        response = self.get(url_for("api.activity"), headers={"X-API-KEY": secret})
        assert200(response)
        assert response.json["data"][0]["actor"]["name"] is None

    def test_an_api_token_name_is_shown_to_its_owner(self) -> None:
        owner = UserFactory()
        token, _plaintext = ApiToken.generate(owner, name="CI prod")
        FakeDatasetActivity.objects.create(actor=token, related_to=DatasetFactory())
        self.login(owner)

        response: TestResponse = self.get(url_for("api.activity"))
        assert200(response)
        assert response.json["data"][0]["actor"]["name"] == "CI prod"

    def test_an_api_token_name_is_shown_to_a_sysadmin(self) -> None:
        token, _plaintext = ApiToken.generate(UserFactory(), name="CI prod")
        FakeDatasetActivity.objects.create(actor=token, related_to=DatasetFactory())
        self.login(AdminFactory())

        response: TestResponse = self.get(url_for("api.activity"))
        assert200(response)
        assert response.json["data"][0]["actor"]["name"] == "CI prod"

    def test_activity_api_list_filtered_by_user_includes_their_api_tokens(self) -> None:
        """What a token did on someone's behalf belongs to their activity, revoked or not."""
        owner = UserFactory()
        token, _plaintext = ApiToken.generate(owner)
        revoked, _plaintext = ApiToken.generate(owner)
        revoked.revoke()
        someone_elses, _plaintext = ApiToken.generate(UserFactory())
        by_hand = FakeDatasetActivity.objects.create(actor=owner, related_to=DatasetFactory())
        by_token = FakeDatasetActivity.objects.create(actor=token, related_to=DatasetFactory())
        by_revoked = FakeDatasetActivity.objects.create(actor=revoked, related_to=DatasetFactory())
        FakeDatasetActivity.objects.create(actor=someone_elses, related_to=DatasetFactory())

        response: TestResponse = self.get(url_for("api.activity", user=owner.id))
        assert200(response)
        assert {activity["id"] for activity in response.json["data"]} == {
            str(by_hand.id),
            str(by_token.id),
            str(by_revoked.id),
        }

    def test_activity_api_list_filtered_by_actor_kind(self) -> None:
        """Lists what harvesting did, e.g. to see what a deployment changed in it."""
        by_harvest = FakeDatasetActivity.objects.create(
            actor=HarvestSourceFactory(), related_to=DatasetFactory()
        )
        token, _plaintext = ApiToken.generate(UserFactory())
        by_token = FakeDatasetActivity.objects.create(actor=token, related_to=DatasetFactory())
        FakeDatasetActivity.objects.create(actor=UserFactory(), related_to=DatasetFactory())

        response: TestResponse = self.get(url_for("api.activity", actor_kind="HarvestSource"))
        assert200(response)
        assert [activity["id"] for activity in response.json["data"]] == [str(by_harvest.id)]

        response = self.get(url_for("api.activity", actor_kind=["HarvestSource", "ApiToken"]))
        assert200(response)
        assert {activity["id"] for activity in response.json["data"]} == {
            str(by_harvest.id),
            str(by_token.id),
        }

    def test_activity_api_list_filtered_by_an_unknown_actor_kind(self) -> None:
        response: TestResponse = self.get(url_for("api.activity", actor_kind="Dataset"))
        assert400(response)

    def test_an_edit_through_an_oauth2_token_is_attributed_to_the_token(self) -> None:
        owner = UserFactory()
        dataset = DatasetFactory(owner=owner)
        token = OAuth2TokenFactory(user=owner, access="access-token")

        response = self.put(
            url_for("api.dataset", dataset=dataset),
            {"title": "New title"},
            headers={"Authorization": "Bearer access-token"},
        )

        assert200(response)
        assert [activity.actor for activity in UserUpdatedDataset.objects(related_to=dataset)] == [
            token
        ]

    def test_an_oauth2_token_actor_shows_its_owner_and_its_application_only(self) -> None:
        """Neither the access and refresh tokens nor the client secret are exposed."""
        owner = UserFactory()
        token = OAuth2TokenFactory(user=owner)
        FakeDatasetActivity.objects.create(actor=token, related_to=DatasetFactory())

        response: TestResponse = self.get(url_for("api.activity"))
        assert200(response)
        assert response.json["data"][0]["actor"] == {
            "id": str(token.id),
            "class": "OAuth2Token",
            "client": {
                "id": str(token.client.id),
                "class": "OAuth2Client",
                "name": token.client.name,
            },
            "owner": {
                "id": str(owner.id),
                "class": "User",
                "slug": owner.slug,
                "first_name": owner.first_name,
                "last_name": owner.last_name,
                "avatar": None,
                "avatar_thumbnail": None,
                "deleted": None,
                "page": owner.self_web_url(),
                "uri": owner.self_api_url(),
            },
        }

    def test_activity_api_list_filtered_by_user_includes_their_oauth2_tokens(self) -> None:
        """Revoked or not: a refresh and a revocation only flag the token."""
        owner = UserFactory()
        by_token = FakeDatasetActivity.objects.create(
            actor=OAuth2TokenFactory(user=owner), related_to=DatasetFactory()
        )
        by_revoked = FakeDatasetActivity.objects.create(
            actor=OAuth2TokenFactory(user=owner, revoked=True), related_to=DatasetFactory()
        )
        FakeDatasetActivity.objects.create(
            actor=OAuth2TokenFactory(user=UserFactory()), related_to=DatasetFactory()
        )

        response: TestResponse = self.get(url_for("api.activity", user=owner.id))
        assert200(response)
        assert {activity["id"] for activity in response.json["data"]} == {
            str(by_token.id),
            str(by_revoked.id),
        }

    def test_activity_api_list_with_an_actor_stored_as_a_bare_user_id(self) -> None:
        """An actor still stored in the pre-generic-reference format is read as a user.

        Those are left by workers on the previous code, and by the ones the migration
        has not reached yet: they must not break the whole page.
        """
        user = UserFactory()
        activity = FakeDatasetActivity.objects.create(actor=user, related_to=DatasetFactory())
        Activity._get_collection().update_one({"_id": activity.id}, {"$set": {"actor": user.id}})

        response: TestResponse = self.get(url_for("api.activity"))
        assert200(response)
        assert response.json["data"][0]["actor"]["id"] == str(user.id)
        assert response.json["data"][0]["actor"]["class"] == "User"

    def test_activity_api_list_filtered_by_unknown_user(self) -> None:
        """An id matching no user matches no activity."""
        FakeDatasetActivity.objects.create(actor=UserFactory(), related_to=DatasetFactory())

        response: TestResponse = self.get(url_for("api.activity", user=ObjectId()))
        assert200(response)
        assert response.json["data"] == []

    def test_activity_api_list_filter_by_bogus_user(self) -> None:
        """It should return a 400 error if the `user` parameter isn't a valid ObjectId."""
        response: TestResponse = self.get(url_for("api.activity", user="foobar"))
        assert400(response)

    def test_activity_api_list_filtered_by_key(self) -> None:
        """It should only return activities whose key is among the `key` parameters."""
        FakeDatasetActivity.objects.create(actor=UserFactory(), related_to=DatasetFactory())
        FakeReuseActivity.objects.create(actor=UserFactory(), related_to=ReuseFactory())
        FakeTopicActivity.objects.create(actor=UserFactory(), related_to=TopicFactory())

        response: TestResponse = self.get(url_for("api.activity", key="fakeDataset"))
        assert200(response)
        assert [activity["key"] for activity in response.json["data"]] == ["fakeDataset"]

        response = self.get(
            url_for("api.activity") + "?key=fakeDataset&key=fakeReuse",
        )
        assert200(response)
        assert sorted(activity["key"] for activity in response.json["data"]) == [
            "fakeDataset",
            "fakeReuse",
        ]

    def test_activity_api_list_filter_by_unknown_key(self) -> None:
        """It should return a 400 error listing the keys it does not know."""
        response: TestResponse = self.get(url_for("api.activity", key="fakeUnicorn"))
        assert400(response)

    def test_activity_api_list_sorted(self) -> None:
        """It should honour the `sort` parameter, most recent first by default."""
        dataset: Dataset = DatasetFactory()
        oldest: Activity = FakeDatasetActivity.objects.create(
            actor=UserFactory(), related_to=dataset, created_at=datetime(2024, 1, 1, tzinfo=UTC)
        )
        newest: Activity = FakeDatasetActivity.objects.create(
            actor=UserFactory(), related_to=dataset, created_at=datetime(2026, 1, 1, tzinfo=UTC)
        )

        response: TestResponse = self.get(url_for("api.activity"))
        assert200(response)
        assert [a["created_at"] for a in response.json["data"]] == [
            newest.created_at.isoformat(),
            oldest.created_at.isoformat(),
        ]

        response = self.get(url_for("api.activity", sort="created_at"))
        assert200(response)
        assert [a["created_at"] for a in response.json["data"]] == [
            oldest.created_at.isoformat(),
            newest.created_at.isoformat(),
        ]

    def test_activity_api_list_with_bogus_sort(self) -> None:
        """It should return a 400 error on a sort it does not support."""
        response: TestResponse = self.get(url_for("api.activity", sort="-actor"))
        assert400(response)

    def test_activity_api_list_with_private(self) -> None:
        """It should fetch an activity list from the API"""
        activities: list[Activity] = [
            FakeDatasetActivity.objects.create(
                actor=UserFactory(), related_to=DatasetFactory(private=True)
            ),
            FakeReuseActivity.objects.create(
                actor=UserFactory(), related_to=ReuseFactory(private=True)
            ),
        ]

        # Anonymised user won't see activities about private documents
        response: TestResponse = self.get(url_for("api.activity"))
        assert200(response)
        assert len(response.json["data"]) == 0

        # Lambda user won't see activities about private documents
        self.login()
        response: TestResponse = self.get(url_for("api.activity"))
        assert200(response)
        assert len(response.json["data"]) == 0

        # Sysadmin user will see activities about private documents
        self.login(AdminFactory())
        response: TestResponse = self.get(url_for("api.activity"))
        assert200(response)
        assert len(response.json["data"]) == len(activities)

    def test_activity_api_with_topic(self) -> None:
        """It should fetch topic activities from the API"""
        topic: Topic = TopicFactory()
        FakeTopicActivity.objects.create(actor=UserFactory(), related_to=topic)

        response: TestResponse = self.get(url_for("api.activity"))
        assert200(response)
        assert len(response.json["data"]) == 1

        activity_data = response.json["data"][0]
        assert activity_data["related_to"] == topic.name
        assert activity_data["related_to_id"] == str(topic.id)
        assert activity_data["related_to_kind"] == "Topic"
        assert activity_data["related_to_url"] == topic.self_api_url()

    def test_activity_api_list_with_private_visible_to_owner(self) -> None:
        """Owner should see activities about their own private objects."""
        owner = UserFactory()
        dataset = DatasetFactory(private=True, owner=owner)
        FakeDatasetActivity.objects.create(actor=UserFactory(), related_to=dataset)

        # Anonymous user won't see it
        response = self.get(url_for("api.activity"))
        assert200(response)
        assert len(response.json["data"]) == 0

        # Owner should see their own private dataset activity
        self.login(owner)
        response = self.get(url_for("api.activity"))
        assert200(response)
        assert len(response.json["data"]) == 1

    def test_activity_api_list_with_private_visible_to_org_member(self) -> None:
        """Organization members should see activities about their org's private objects."""
        member = UserFactory()
        org = OrganizationFactory(admins=[member])
        dataset = DatasetFactory(private=True, organization=org)
        FakeDatasetActivity.objects.create(actor=UserFactory(), related_to=dataset)

        # Anonymous user won't see it
        response = self.get(url_for("api.activity"))
        assert200(response)
        assert len(response.json["data"]) == 0

        # Org member should see the private dataset activity
        self.login(member)
        response = self.get(url_for("api.activity"))
        assert200(response)
        assert len(response.json["data"]) == 1

    def test_activity_api_list_with_deleted_actor(self) -> None:
        """It should not crash when an activity actor has been deleted."""
        actor = UserFactory()
        FakeDatasetActivity.objects.create(actor=actor, related_to=DatasetFactory())

        actor.deleted = datetime.now(UTC)
        actor.save()

        response: TestResponse = self.get(url_for("api.activity"))
        assert200(response)

    def test_activity_api_list_with_deleted_organization(self) -> None:
        """It should not crash when an activity organization has been deleted."""
        org = OrganizationFactory()
        FakeDatasetActivity.objects.create(
            actor=UserFactory(), related_to=DatasetFactory(), organization=org
        )

        org.deleted = datetime.now(UTC)
        org.save()

        response: TestResponse = self.get(url_for("api.activity"))
        assert200(response)

    def test_activity_api_list_with_dangling_related_to(self) -> None:
        """It should not crash when an activity references a deleted object."""
        dataset = DatasetFactory()
        FakeDatasetActivity.objects.create(actor=UserFactory(), related_to=dataset)

        # Simulate a manual/document purge that leaves the activity with a DBRef.
        Dataset._get_collection().delete_one({"_id": dataset.id})

        response: TestResponse = self.get(url_for("api.activity"))
        assert200(response)
        assert len(response.json["data"]) == 0

    def test_activity_api_list_with_a_token_whose_user_is_gone(self) -> None:
        """It should not crash when the user of a token actor has been hard-deleted."""
        owner = UserFactory()
        token, _plaintext = ApiToken.generate(owner)
        FakeDatasetActivity.objects.create(actor=token, related_to=DatasetFactory())

        # Simulate a manual hard-delete of the user, which leaves the token behind.
        User._get_collection().delete_one({"_id": owner.id})

        response: TestResponse = self.get(url_for("api.activity"))
        assert200(response)
        assert len(response.json["data"]) == 0

    def test_the_activities_of_a_purged_harvest_source_stay_listed(self) -> None:
        """The datasets a purged source harvested stay archived, with their history."""
        source = HarvestSourceFactory(deleted=datetime.now(UTC))
        dataset = DatasetFactory(harvest=HarvestDatasetMetadata(source_id=str(source.id)))
        activity = FakeDatasetActivity.objects.create(actor=source, related_to=dataset)

        actions.purge_sources()

        response: TestResponse = self.get(url_for("api.activity", related_to=dataset.id))
        assert200(response)
        assert [(item["id"], item["actor"]) for item in response.json["data"]] == [
            (str(activity.id), {"id": str(source.id), "class": "HarvestSource", "name": None})
        ]

    def test_activity_api_list_with_an_oauth2_token_whose_client_is_gone(self) -> None:
        """It should not crash when the application of a token actor has been hard-deleted."""
        token = OAuth2TokenFactory()
        FakeDatasetActivity.objects.create(actor=token, related_to=DatasetFactory())

        OAuth2Client._get_collection().delete_one({"_id": token.client.id})

        response: TestResponse = self.get(url_for("api.activity"))
        assert200(response)
        assert len(response.json["data"]) == 0

    def test_activity_api_list_with_dangling_actor(self) -> None:
        """It should not crash when an activity actor has been hard-deleted."""
        actor = UserFactory()
        FakeDatasetActivity.objects.create(actor=actor, related_to=DatasetFactory())

        # Simulate a manual hard-delete of the user leaving a dangling DBRef in the activity.
        User._get_collection().delete_one({"_id": actor.id})

        response: TestResponse = self.get(url_for("api.activity"))
        assert200(response)
        assert len(response.json["data"]) == 0
