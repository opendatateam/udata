"""The filters and sorts of the listings, whichever endpoint reads them."""

from datetime import UTC, datetime, timedelta

import pytest
from bson import ObjectId
from flask import url_for

from udata.core.access_type.constants import AccessType
from udata.core.dataservices.factories import DataserviceFactory
from udata.core.dataset.factories import CommunityResourceFactory, DatasetFactory
from udata.core.followers.models import Follow
from udata.core.organization.constants import PUBLIC_SERVICE
from udata.core.organization.factories import OrganizationFactory
from udata.core.reuse.factories import ReuseFactory
from udata.core.spatial.factories import SpatialCoverageFactory
from udata.core.spatial.tests.test_api import create_geozones_fixtures
from udata.core.topic.factories import (
    TopicElementDatasetFactory,
    TopicElementFactory,
    TopicFactory,
)
from udata.core.user.factories import AdminFactory, UserFactory
from udata.features.transfer.factories import TransferFactory
from udata.tests.api import PytestOnlyAPITestCase

NOW = datetime(2024, 6, 1, tzinfo=UTC)
OLDER = NOW - timedelta(days=2)
NEWER = NOW + timedelta(days=2)


class ListingTestCase(PytestOnlyAPITestCase):
    def list(self, endpoint, **params):
        response = self.get(url_for(endpoint, **params))
        assert response.status_code == 200, response.json
        return response.json

    def names(self, endpoint, key="title", **params):
        return [item[key] for item in self.list(endpoint, **params)["data"]]

    def status(self, endpoint, **params):
        return self.get(url_for(endpoint, **params)).status_code


@pytest.mark.parametrize("endpoint", ["api.datasets", "apiv2.datasets"])
class DatasetListingTest(ListingTestCase):
    @pytest.mark.parametrize(
        "sort,low,high",
        [
            ("title", {"title": "a"}, {"title": "b"}),
            ("created", {"created_at_internal": OLDER}, {"created_at_internal": NEWER}),
            ("last_update", {"last_update": OLDER}, {"last_update": NEWER}),
            ("reuses", {"metrics": {"reuses": 1}}, {"metrics": {"reuses": 2}}),
            ("followers", {"metrics": {"followers": 1}}, {"metrics": {"followers": 2}}),
            ("views", {"metrics": {"views": 1}}, {"metrics": {"views": 2}}),
        ],
    )
    def test_sorts(self, endpoint, sort, low, high):
        # The creation dates contradict the sort, to tell it from the default one.
        dates = {"created_at_internal": NEWER}, {"created_at_internal": OLDER}
        low = str(DatasetFactory(**{**dates[0], **low}).id)
        high = str(DatasetFactory(**{**dates[1], **high}).id)

        assert self.names(endpoint, "id", sort=sort) == [low, high]
        assert self.names(endpoint, "id", sort=f"-{sort}") == [high, low]

    def test_default_sort_is_the_newest_first(self, endpoint):
        DatasetFactory(title="middle", created_at_internal=NOW)
        DatasetFactory(title="newest", created_at_internal=NEWER)
        DatasetFactory(title="oldest", created_at_internal=OLDER)

        assert self.names(endpoint) == ["newest", "middle", "oldest"]

    def test_unknown_sort(self, endpoint):
        assert self.status(endpoint, sort="nope") == 400

    def test_search_wants_every_word_and_ranks_by_relevance(self, endpoint):
        DatasetFactory(title="water quality", created_at_internal=OLDER)
        DatasetFactory(title="water quality of the long northern rivers", created_at_internal=NEWER)
        DatasetFactory(title="water")

        assert self.names(endpoint, q="water quality") == [
            "water quality",
            "water quality of the long northern rivers",
        ]
        assert self.names(endpoint, q="water quality", sort="-created") == [
            "water quality of the long northern rivers",
            "water quality",
        ]

    @pytest.mark.parametrize(
        "param",
        ["organization", "owner", "followed_by", "parent", "topic", "dataservice", "reuse"],
    )
    def test_malformed_identifier(self, endpoint, param):
        assert self.status(endpoint, **{param: "not-an-id"}) == 400

    @pytest.mark.parametrize("param", ["access_type", "badge", "organization_badge"])
    def test_unknown_choice(self, endpoint, param):
        assert self.status(endpoint, **{param: "nope"}) == 400

    @pytest.mark.parametrize("param", ["organization", "owner", "followed_by", "parent"])
    def test_unknown_reference_matches_nothing(self, endpoint, param):
        DatasetFactory()
        assert self.list(endpoint, **{param: str(ObjectId())})["total"] == 0

    @pytest.mark.parametrize("param", ["topic", "dataservice", "reuse"])
    def test_unknown_container_is_ignored(self, endpoint, param):
        DatasetFactory()
        assert self.list(endpoint, **{param: str(ObjectId())})["total"] == 1

    def test_unknown_license_matches_nothing(self, endpoint):
        DatasetFactory()
        assert self.list(endpoint, license="nope")["total"] == 0

    @pytest.mark.parametrize(
        "param",
        [
            "q",
            "tag",
            "license",
            "geozone",
            "granularity",
            "temporal_coverage",
            "organization",
            "owner",
            "followed_by",
            "format",
            "schema",
            "schema_version",
            "topic",
            "parent",
            "dataservice",
            "reuse",
        ],
    )
    def test_empty_value_is_ignored(self, endpoint, param):
        DatasetFactory()
        assert self.list(endpoint, **{param: ""})["total"] == 1

    @pytest.mark.parametrize("param", ["archived", "deleted", "private"])
    @pytest.mark.parametrize("value", ["true", "false"])
    def test_restricted_filters_need_an_account(self, endpoint, param, value):
        assert self.status(endpoint, **{param: value}) == 401

    def test_restricted_filters(self, endpoint):
        user = self.login()
        DatasetFactory(owner=user, title="visible")
        DatasetFactory(owner=user, title="archived", archived=NOW)
        DatasetFactory(owner=user, title="deleted", deleted=NOW)
        DatasetFactory(owner=user, title="private", private=True)
        titles = {"visible", "archived", "deleted", "private"}

        for param in "archived", "deleted", "private":
            assert self.names(endpoint, **{param: "true"}) == [param]
            assert set(self.names(endpoint, **{param: "false"})) == titles - {param}

    def test_followed_by(self, endpoint):
        user = UserFactory()
        followed = DatasetFactory()
        DatasetFactory()
        Follow.objects.create(follower=user, following=followed)

        assert self.names(endpoint, "id", followed_by=str(user.id)) == [str(followed.id)]


class DatasetCallersTest(ListingTestCase):
    def test_organization_datasets_keep_their_sorts_and_pagination(self):
        org = OrganizationFactory()
        for title in "b", "a", "c":
            DatasetFactory(title=title, organization=org)

        assert self.names("api.org_datasets", org=org, sort="title") == ["a", "b", "c"]
        assert self.names("api.org_datasets", org=org, sort="-title", page_size=1, page=2) == ["b"]

    def test_mongo_search(self):
        org = OrganizationFactory()
        org.add_badge(PUBLIC_SERVICE)
        DatasetFactory(title="water quality", organization=org, tags=["tag-a", "tag-b"])
        DatasetFactory(title="water levels", tags=["tag-a"])

        search = "apiv2.dataset_search"
        assert self.names(search, q="water", organization_badge=PUBLIC_SERVICE) == ["water quality"]
        assert self.names(search, tag=["tag-a", "tag-b"]) == ["water quality"]
        assert self.names(search, sort="created") == ["water quality", "water levels"]

    def test_mongo_search_in_the_ancestors_of_a_zone(self):
        paca, bdr, _arles = create_geozones_fixtures()
        bdr.modify(ancestors=[paca.id])
        DatasetFactory(title="region", spatial=SpatialCoverageFactory(zones=[paca.id]))
        DatasetFactory(title="department", spatial=SpatialCoverageFactory(zones=[bdr.id]))

        search = "apiv2.dataset_search"
        assert self.names(search, geozone=bdr.id) == ["department"]
        assert set(self.names(search, geozone=bdr.id, include_geozone_ancestors=True)) == {
            "region",
            "department",
        }

    @pytest.mark.parametrize("scope", ["site", "organization"])
    def test_catalog(self, scope):
        """The catalog parameters filter its datasets. Only the ones that mean the same thing for
        a dataservice filter its dataservices."""
        org = OrganizationFactory()
        DatasetFactory(title="dataset-kept", organization=org, tags=["tag-a"], featured=True)
        DatasetFactory(title="dataset-other", organization=org, tags=["tag-b"])
        DataserviceFactory(title="service-kept", organization=org, tags=["tag-a"], featured=True)
        DataserviceFactory(title="service-other", organization=org, tags=["tag-b"])

        def catalog(**params):
            if scope == "site":
                url = url_for("api.site_rdf_catalog_format", _format="ttl", **params)
            else:
                url = url_for("api.organization_rdf_format", org=org, _format="ttl", **params)
            response = self.get(url)
            assert response.status_code == 200
            content = response.data.decode()
            titles = "dataset-kept", "dataset-other", "service-kept", "service-other"
            return {title for title in titles if f'"{title}"' in content}

        assert catalog(tag="tag-a") == {"dataset-kept", "service-kept"}
        assert catalog(featured="true") == {"dataset-kept", "service-kept"}
        assert catalog(featured="false") == {"dataset-other", "service-kept", "service-other"}
        assert catalog(license="nope") == {"service-kept", "service-other"}
        assert catalog(topic=str(TopicFactory().id)) == {"service-kept", "service-other"}
        assert catalog(owner=str(ObjectId())) == {"service-kept", "service-other"}
        assert catalog(organization_badge=PUBLIC_SERVICE) == {"service-kept", "service-other"}

    @pytest.mark.parametrize("page_size,status", [(1000, 200), (1001, 400)])
    def test_catalog_page_size_is_bounded(self, page_size, status):
        endpoint = "api.site_rdf_catalog_format"
        assert self.status(endpoint, _format="ttl", page_size=page_size) == status

    def test_csv_ignores_the_parameters_the_search_does_not_have(self):
        DatasetFactory(title="exported")

        for param in "archived", "private", "followed_by":
            response = self.get(url_for("api.site_datasets_csv", **{param: "true"}))
            assert response.status_code == 200
            assert "exported" in response.data.decode()


class SearchWithoutElasticsearchTest(ListingTestCase):
    def test_reuses(self):
        org = OrganizationFactory()
        dataset = DatasetFactory()
        ReuseFactory(title="kept", organization=org, tags=["tag-a"], datasets=[dataset])
        ReuseFactory(title="other", tags=["tag-b"], datasets=[dataset])

        search = "apiv2.reuse_search"
        assert self.names(search, organization=str(org.id)) == ["kept"]
        assert self.names(search, tag="tag-a") == ["kept"]
        assert self.names(search, q="kept") == ["kept"]
        assert self.names(search) == ["other", "kept"]
        assert self.status(search, organization="not-an-id") == 400

    def test_dataservices(self):
        DataserviceFactory(title="open", access_type=AccessType.OPEN)
        DataserviceFactory(title="account", access_type=AccessType.OPEN_WITH_ACCOUNT)
        DataserviceFactory(title="restricted", access_type=AccessType.RESTRICTED, tags=["tag-a"])

        search = "apiv2.dataservice_search"
        assert self.names(search, is_restricted="true") == ["restricted"]
        assert set(self.names(search, is_restricted="false")) == {"open", "account"}
        assert self.names(search, access_type="open") == ["open"]
        assert self.names(search, tag="tag-a") == ["restricted"]
        assert self.names(search, q="account") == ["account"]
        assert self.names(search, sort="created") == ["open", "account", "restricted"]


class TopicListingTest(ListingTestCase):
    endpoint = "apiv2.topics_list"

    @pytest.mark.parametrize("sort,key", [("created", "created_at"), ("name", "name")])
    def test_sorts(self, sort, key):
        values = {"created_at": (OLDER, NEWER), "name": ("a", "b")}[key]
        low, high = (str(TopicFactory(**{key: value}).id) for value in values)

        assert self.names(self.endpoint, "id", sort=sort) == [low, high]
        assert self.names(self.endpoint, "id", sort=f"-{sort}") == [high, low]

    def test_sort_by_last_modification(self):
        first, second = TopicFactory(name="first"), TopicFactory(name="second")
        first.color = 1
        first.save()

        assert self.names(self.endpoint, "name", sort="last_modified") == [second.name, first.name]

    def test_default_sort_is_the_newest_first(self):
        TopicFactory(name="newest", created_at=NEWER)
        TopicFactory(name="oldest", created_at=OLDER)

        assert self.names(self.endpoint, "name") == ["newest", "oldest"]

    def test_unknown_sort(self):
        assert self.status(self.endpoint, sort="nope") == 400

    def test_explicit_sort_wins_over_the_relevance(self):
        TopicFactory(name="water", created_at=OLDER)
        TopicFactory(name="water of the long northern rivers", created_at=NEWER)

        names = ["water", "water of the long northern rivers"]
        assert self.names(self.endpoint, "name", q="water") == names
        assert self.names(self.endpoint, "name", q="water", sort="-created") == names[::-1]

    def test_filters(self):
        paca, _, _ = create_geozones_fixtures()
        org, owner = OrganizationFactory(), UserFactory()
        TopicFactory(name="zone", spatial=SpatialCoverageFactory(zones=[paca.id], granularity="x"))
        TopicFactory(name="featured", featured=True, tags=["tag-a", "tag-b"])
        TopicFactory(name="org", organization=org, tags=["tag-a"])
        TopicFactory(name="owner", owner=owner)

        assert self.names(self.endpoint, "name", geozone=paca.id) == ["zone"]
        assert self.names(self.endpoint, "name", granularity="x") == ["zone"]
        assert self.names(self.endpoint, "name", featured="true") == ["featured"]
        assert self.names(self.endpoint, "name", tag=["tag-a", "tag-b"]) == ["featured"]
        assert self.names(self.endpoint, "name", organization=str(org.id)) == ["org"]
        assert self.names(self.endpoint, "name", owner=str(owner.id)) == ["owner"]

    @pytest.mark.parametrize("param", ["organization", "owner", "dataset", "reuse", "dataservice"])
    def test_references(self, param):
        TopicFactory()
        assert self.status(self.endpoint, **{param: "not-an-id"}) == 400
        assert self.list(self.endpoint, **{param: str(ObjectId())})["total"] == 0
        assert self.list(self.endpoint, **{param: ""})["total"] == 1

    def test_private(self):
        TopicFactory(name="public")
        assert self.status(self.endpoint, private="true") == 401
        assert self.status(self.endpoint, private="false") == 200

        TopicFactory(name="private", private=True, owner=self.login())
        assert self.names(self.endpoint, "name", private="true") == ["private"]

    def test_my_topics_are_filtered(self):
        user = self.login()
        TopicFactory(name="mine", owner=user, tags=["tag-a"])
        TopicFactory(name="mine-too", owner=user)
        TopicFactory(name="theirs", tags=["tag-a"])

        endpoint = "apiv2.my_org_topics"
        assert self.names(endpoint, "name", tag="tag-a") == ["mine"]
        assert self.names(endpoint, "name", sort="-name") == ["mine-too", "mine"]


class TopicElementListingTest(ListingTestCase):
    def test_filters(self):
        topic = TopicFactory()
        TopicElementDatasetFactory(topic=topic, title="dataset", tags=["tag-a", "tag-b"])
        TopicElementFactory(topic=topic, title="link", element=None, tags=["tag-a"])

        def titles(**params):
            return set(self.names("apiv2.topic_elements", topic=topic, **params))

        assert titles() == titles(**{"class": "", "q": ""}) == {"dataset", "link"}
        assert titles(**{"class": "Dataset"}) == {"dataset"}
        assert titles(**{"class": "None"}) == {"link"}
        assert titles(**{"class": "Nope"}) == set()
        assert titles(tag=["tag-a", "tag-b"]) == {"dataset"}
        assert titles(q="link") == {"link"}


class UserListingTest(ListingTestCase):
    endpoint = "api.users"

    @pytest.fixture(autouse=True)
    def admin(self):
        self.login(AdminFactory(first_name="0", last_name="0", created_at=OLDER))

    @pytest.mark.parametrize(
        "sort,low,high",
        [
            ("last_name", {"last_name": "a"}, {"last_name": "b"}),
            ("first_name", {"first_name": "a"}, {"first_name": "b"}),
            ("created", {"created_at": NOW}, {"created_at": NEWER}),
            *(
                (metric, {"metrics": {metric: 1}}, {"metrics": {metric: 2}})
                for metric in ("datasets", "reuses", "followers", "views")
            ),
        ],
    )
    def test_sorts(self, sort, low, high):
        dates = {"created_at": NEWER}, {"created_at": NOW}
        low = str(UserFactory(**{**dates[0], **low}).id)
        high = str(UserFactory(**{**dates[1], **high}).id)

        admin = str(self.user.id)
        assert [i for i in self.names(self.endpoint, "id", sort=sort) if i != admin] == [low, high]
        descending = self.names(self.endpoint, "id", sort=f"-{sort}")
        assert [i for i in descending if i != admin] == [high, low]

    def test_default_sort_is_the_newest_first(self):
        UserFactory(last_name="middle", created_at=NOW)
        UserFactory(last_name="newest", created_at=NEWER)

        assert self.names(self.endpoint, "last_name") == ["newest", "middle", "0"]

    def test_search_wants_any_word_and_ranks_by_relevance(self):
        UserFactory(first_name="Zoe", last_name="Martin", created_at=NOW)
        UserFactory(first_name="Lou", last_name="Martin", created_at=NEWER)

        names = ["Zoe", "Lou"]
        assert self.names(self.endpoint, "first_name", q="zoe martin") == names
        assert self.names(self.endpoint, "first_name", q="zoe martin", sort="-created") == [
            "Lou",
            "Zoe",
        ]
        assert self.list(self.endpoint, q="")["total"] == 3


class TransferListingTest(ListingTestCase):
    def test_filters(self):
        admin = self.login(AdminFactory())
        dataset, reuse = DatasetFactory(owner=admin), ReuseFactory(owner=admin)
        user, org = UserFactory(), OrganizationFactory()
        pending = TransferFactory(owner=admin, recipient=user, subject=dataset)
        refused = TransferFactory(owner=admin, recipient=user, subject=reuse, status="refused")
        to_org = TransferFactory(owner=admin, recipient=org, subject=dataset)

        def ids(**params):
            return {item["id"] for item in self.list("api.transfers", **params)}

        def expected(*transfers):
            return {str(transfer.id) for transfer in transfers}

        recipient = str(user.id)
        assert ids(subject=str(dataset.id)) == expected(pending, to_org)
        assert ids(recipient=recipient) == expected(pending, refused)
        assert ids(recipient=recipient, status="refused") == expected(refused)
        assert ids(recipient=recipient, subject_type="Dataset") == expected(pending)
        assert ids(recipient=recipient, subject="", status="refused") == expected(refused)
        assert ids(recipient=str(ObjectId())) == set()

    @pytest.mark.parametrize(
        "params",
        [
            {},
            {"status": "pending"},
            {"subject": ""},
            {"recipient": str(ObjectId()), "status": "nope"},
            {"recipient": str(ObjectId()), "subject_type": "Nope"},
        ],
    )
    def test_refused_parameters(self, params):
        self.login(AdminFactory())
        assert self.status("api.transfers", **params) == 400


class CommunityResourceListingTest(ListingTestCase):
    endpoint = "api.community_resources"

    def test_filters(self):
        org, owner, dataset = OrganizationFactory(), UserFactory(), DatasetFactory()
        CommunityResourceFactory(title="org", organization=org, dataset=DatasetFactory())
        CommunityResourceFactory(title="owner", owner=owner, dataset=DatasetFactory())
        CommunityResourceFactory(title="dataset", dataset=dataset)

        for param, value in {"organization": org, "owner": owner, "dataset": dataset}.items():
            assert self.names(self.endpoint, **{param: str(value.id)}) == [
                "org" if param == "organization" else param
            ]
            assert self.list(self.endpoint, **{param: str(ObjectId())})["total"] == 0
            assert self.list(self.endpoint, **{param: ""})["total"] == 3
            assert self.status(self.endpoint, **{param: "not-an-id"}) == 400

    def test_sorts_by_any_field(self):
        dataset = DatasetFactory()
        CommunityResourceFactory(title="a", dataset=dataset, created_at_internal=OLDER)
        CommunityResourceFactory(title="b", dataset=dataset, created_at_internal=NEWER)

        assert self.names(self.endpoint) == ["b", "a"]
        assert self.names(self.endpoint, sort="title") == ["a", "b"]
        assert self.names(self.endpoint, sort="created_at_internal") == ["a", "b"]
        assert self.names(self.endpoint, sort="-last_modified_internal") == ["b", "a"]
