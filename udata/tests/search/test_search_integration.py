from datetime import datetime
from unittest.mock import patch

import pytest
from bson import DBRef
from flask import url_for
from mongoengine.connection import get_db

from udata.core.access_type.constants import AccessType
from udata.core.dataservices.factories import DataserviceFactory
from udata.core.dataset.factories import DatasetFactory, LicenseFactory, ResourceFactory
from udata.core.dataset.models import Dataset
from udata.core.discussions.factories import DiscussionFactory
from udata.core.discussions.models import Discussion
from udata.core.organization import constants as org_constants
from udata.core.organization.constants import COMPANY, PUBLIC_SERVICE
from udata.core.organization.factories import OrganizationFactory
from udata.core.post.factories import PostFactory
from udata.core.reuse.factories import VisibleReuseFactory
from udata.core.spatial.factories import GeoZoneFactory, SpatialCoverageFactory
from udata.core.spatial.models import SpatialCoverage
from udata.core.topic.factories import (
    TopicElementDatasetFactory,
    TopicElementFactory,
    TopicFactory,
)
from udata.core.user.factories import AdminFactory, UserFactory
from udata.db.migrations import load_migration
from udata.search import get_elastic_client
from udata.search.commands import (
    default_index_suffix_name,
    finalize_reindex,
    index_alias,
    iter_adapters,
)
from udata.tests.api import APITestCase
from udata.tests.helpers import requires_search_service


@requires_search_service
@pytest.mark.options(ELASTICSEARCH_URL="http://localhost:9200", AUTO_INDEX=True)
class SearchIntegrationTest(APITestCase):
    """Integration tests that require a running search-service and Elasticsearch."""

    @pytest.fixture(autouse=True)
    def clean_es(self, app):
        es_client = get_elastic_client()
        es_client.es.indices.delete(index="udata-test-*", ignore=[404])
        es_client.init_indices()
        yield

    def refresh_index(self):
        """Force an ES refresh so freshly indexed documents become searchable.

        Tasks run eagerly in tests, so indexing is synchronous: the only thing
        missing is the refresh. Forcing it is deterministic, unlike relying on
        ES' ~1s auto-refresh interval (which made these tests flaky).
        """
        get_elastic_client().es.indices.refresh(index="udata-test-*")

    def test_finalize_reindex_aliases_the_new_index_when_no_alias_exists(self):
        """`udata search index -r` without `init-es` first, or after `clean-es`: the alias
        lookup finds nothing, and the new index must still get the alias."""
        es = get_elastic_client().es
        start = datetime(2022, 2, 20, 20, 2)
        alias = index_alias("dataset")
        new_index = f"{alias}-{default_index_suffix_name(start)}"
        es.indices.delete(index=f"{alias}*", ignore=[404])
        es.indices.create(index=new_index)

        finalize_reindex(["dataset"], start)

        assert list(es.indices.get_alias(name=alias)) == [new_index]

    def test_init_creates_search_indices(self):
        """`udata init` on a fresh Elasticsearch: the search API must not fail on a missing index."""
        es = get_elastic_client().es
        es.indices.delete(index="udata-test-*", ignore=[404])

        with patch("udata.commands.init.IS_TTY", False):
            self.cli("init")

        for adapter in iter_adapters():
            assert es.indices.exists_alias(name=index_alias(adapter.model.__name__.lower()))

    def test_dataset_fuzzy_search(self):
        """
        Test that Elasticsearch fuzzy search works.

        A typo in the search query ("spectakulaire" instead of "spectaculaire")
        should still find the dataset thanks to ES fuzzy matching.
        """
        DatasetFactory(title="Données spectaculaires sur les transports")

        # Small delay to let ES index the document
        self.refresh_index()

        # Search with a typo - only ES fuzzy search can handle this
        response = self.get("/api/2/datasets/search/?q=spectakulaire")
        self.assert200(response)
        assert response.json["total"] >= 1

        titles = [d["title"] for d in response.json["data"]]
        assert "Données spectaculaires sur les transports" in titles

    def test_dataset_punctuation_search(self):
        """Dots and underscores vs spaces in titles should match in both directions."""
        DatasetFactory(title="Catalogue data.gouv.fr")
        DatasetFactory(title="Portail data gouv")
        DatasetFactory(title="Export data_gouv")

        self.refresh_index()

        response = self.get("/api/2/datasets/search/?q=data gouv")
        self.assert200(response)
        titles = [d["title"] for d in response.json["data"]]
        assert "Catalogue data.gouv.fr" in titles
        assert "Portail data gouv" in titles
        assert "Export data_gouv" in titles

        response = self.get("/api/2/datasets/search/?q=data.gouv")
        self.assert200(response)
        titles = [d["title"] for d in response.json["data"]]
        assert "Catalogue data.gouv.fr" in titles
        assert "Portail data gouv" in titles
        assert "Export data_gouv" in titles

    def test_dataset_punctuation_search_across_description(self):
        """A dotted title and a description word match in the same query."""
        DatasetFactory(title="Catalogue data.gouv.fr", description="statistiques nationales")
        DatasetFactory(title="Autre catalogue", description="statistiques nationales")

        self.refresh_index()

        response = self.get("/api/2/datasets/search/?q=data gouv statistiques")
        self.assert200(response)
        titles = [d["title"] for d in response.json["data"]]
        assert "Catalogue data.gouv.fr" in titles
        assert "Autre catalogue" not in titles

    def test_dataset_punctuation_search_in_description(self):
        """Dots in the description match a spaced query, same as in a title.

        Description uses the same analyzer as title, so the match does not
        have to come from the title.
        """
        DatasetFactory(title="Sans rapport", description="Publié sur data.gouv.fr")
        DatasetFactory(title="Autre sujet", description="Rien à voir ici")

        self.refresh_index()

        response = self.get("/api/2/datasets/search/?q=data gouv")
        self.assert200(response)
        titles = [d["title"] for d in response.json["data"]]
        assert "Sans rapport" in titles
        assert "Autre sujet" not in titles

        response = self.get("/api/2/datasets/search/?q=data.gouv")
        self.assert200(response)
        titles = [d["title"] for d in response.json["data"]]
        assert "Sans rapport" in titles
        assert "Autre sujet" not in titles

    def test_dataset_decimal_not_split(self):
        """q=2.5 matches a decimal, not a title that only has 2 and 5 apart."""
        DatasetFactory(title="Indice 2.5", description="air")
        DatasetFactory(title="Pollution PM2.5", description="air")
        DatasetFactory(title="Ligne 2 et 5", description="air")
        self.refresh_index()

        response = self.get("/api/2/datasets/search/?q=2.5")
        self.assert200(response)
        assert [d["title"] for d in response.json["data"]] == ["Indice 2.5"]

    def test_dataset_dotted_acronym_matches_plain(self):
        """C.C.A.S. and M.E.N. match their plain forms, and the query does not collapse to "a"."""
        DatasetFactory(title="Budget du C.C.A.S.")
        DatasetFactory(title="Aides du CCAS")
        DatasetFactory(title="Circulaire du M.E.N.")
        DatasetFactory(title="Site du MEN")
        DatasetFactory(title="Un a dans le titre")
        self.refresh_index()

        for term in ("C.C.A.S.", "C.C.A.S", "CCAS"):
            response = self.get("/api/2/datasets/search/", query_string={"q": term})
            self.assert200(response)
            titles = [d["title"] for d in response.json["data"]]
            assert "Budget du C.C.A.S." in titles
            assert "Aides du CCAS" in titles
            assert "Circulaire du M.E.N." not in titles
            assert "Un a dans le titre" not in titles

        for term in ("M.E.N", "M.E.N.", "MEN"):
            response = self.get("/api/2/datasets/search/", query_string={"q": term})
            self.assert200(response)
            titles = [d["title"] for d in response.json["data"]]
            assert "Circulaire du M.E.N." in titles
            assert "Site du MEN" in titles
            assert "Budget du C.C.A.S." not in titles
            assert "Un a dans le titre" not in titles

    def test_dataset_filter_by_format_family(self):
        """Test filtering datasets by format_family."""
        csv_resource = ResourceFactory(format="csv")
        json_resource = ResourceFactory(format="json")
        DatasetFactory(title="Dataset tabular", resources=[csv_resource])
        DatasetFactory(title="Dataset machine readable", resources=[json_resource])

        self.refresh_index()

        response = self.get("/api/2/datasets/search/?format_family=tabular")
        self.assert200(response)
        assert response.json["total"] >= 1
        titles = [d["title"] for d in response.json["data"]]
        assert "Dataset tabular" in titles
        assert "Dataset machine readable" not in titles

    def test_dataset_filter_by_producer_type(self):
        """Test filtering datasets by producer_type."""
        org = OrganizationFactory()
        org.add_badge(PUBLIC_SERVICE)
        user = UserFactory()

        DatasetFactory(title="Dataset public service", organization=org)
        DatasetFactory(title="Dataset user", owner=user, organization=None)

        self.refresh_index()

        response = self.get("/api/2/datasets/search/?producer_type=public-service")
        self.assert200(response)
        assert response.json["total"] >= 1
        titles = [d["title"] for d in response.json["data"]]
        assert "Dataset public service" in titles
        assert "Dataset user" not in titles

    def test_dataset_facets_counts(self):
        """Test that facets return correct counts, including the 'all' total."""
        license_cc = LicenseFactory(id="cc-by")
        license_odbl = LicenseFactory(id="odc-odbl")
        DatasetFactory(title="DS1", license=license_cc, tags=["transport"])
        DatasetFactory(title="DS2", license=license_cc, tags=["sante"])
        DatasetFactory(title="DS3", license=license_odbl, tags=["transport"])

        self.refresh_index()

        # Without filter: all 3 datasets, facets show totals
        response = self.get("/api/2/datasets/search/")
        self.assert200(response)
        assert response.json["total"] == 3
        facets = response.json["facets"]
        license_facet = facets["license"]
        license_all = next(f for f in license_facet if f["name"] == "all")
        assert license_all["count"] == 3
        license_cc_bucket = next(f for f in license_facet if f["name"] == "cc-by")
        assert license_cc_bucket["count"] == 2
        license_odbl_bucket = next(f for f in license_facet if f["name"] == "odc-odbl")
        assert license_odbl_bucket["count"] == 1

        # With a tag filter: facet "all" for license should still be 2
        # (docs matching tag=transport, regardless of license)
        response = self.get("/api/2/datasets/search/?tag=transport")
        self.assert200(response)
        assert response.json["total"] == 2
        facets = response.json["facets"]
        license_facet = facets["license"]
        license_all = next(f for f in license_facet if f["name"] == "all")
        assert license_all["count"] == 2

    def test_reuse_search(self):
        """Test reuse search endpoint."""
        VisibleReuseFactory(title="Réutilisation de données ouvertes")

        self.refresh_index()

        response = self.get("/api/2/reuses/search/?q=ouvertes")
        self.assert200(response)
        assert response.json["total"] >= 1
        titles = [r["title"] for r in response.json["data"]]
        assert "Réutilisation de données ouvertes" in titles

    def test_reuse_filter_by_producer_type(self):
        """Test filtering reuses by producer_type."""
        org = OrganizationFactory()
        org.add_badge(PUBLIC_SERVICE)
        user = UserFactory()

        VisibleReuseFactory(title="Reuse public service", organization=org)
        VisibleReuseFactory(title="Reuse by user", owner=user, organization=None)

        self.refresh_index()

        response = self.get("/api/2/reuses/search/?producer_type=public-service")
        self.assert200(response)
        assert response.json["total"] >= 1
        titles = [r["title"] for r in response.json["data"]]
        assert "Reuse public service" in titles
        assert "Reuse by user" not in titles

        response = self.get("/api/2/reuses/search/?producer_type=user")
        self.assert200(response)
        assert response.json["total"] >= 1
        titles = [r["title"] for r in response.json["data"]]
        assert "Reuse by user" in titles
        assert "Reuse public service" not in titles

    def test_dataservice_search(self):
        """Test dataservice search endpoint."""
        dataservice = DataserviceFactory(title="API des transports en commun")

        self.refresh_index()

        response = self.get("/api/2/dataservices/search/?q=transports")
        self.assert200(response)
        assert response.json["total"] >= 1
        titles = [d["title"] for d in response.json["data"]]
        assert "API des transports en commun" in titles

        # TODO: Temporary workaround until udata-search-service is migrated into udata.
        # drop_database doesn't trigger MongoEngine signals, so we need to manually delete
        # to trigger unindex and avoid polluting ES for subsequent tests.
        # There's no HTTP endpoint to trigger clean-es remotely on the search service.
        dataservice.delete()
        self.refresh_index()

        response = self.get("/api/2/dataservices/search/?q=transports")
        self.assert200(response)
        assert response.json["total"] == 0

    def test_organization_search(self):
        """Test organization search endpoint."""
        OrganizationFactory(name="Direction du numérique")

        self.refresh_index()

        response = self.get("/api/2/organizations/search/?q=numérique")
        self.assert200(response)
        assert response.json["total"] >= 1
        names = [o["name"] for o in response.json["data"]]
        assert "Direction du numérique" in names

    def test_topic_search(self):
        """Test topic search endpoint."""
        TopicFactory(name="Transports et mobilité", private=False)

        self.refresh_index()

        response = self.get("/api/2/topics/search/?q=mobilité")
        self.assert200(response)
        assert response.json["total"] >= 1
        names = [t["name"] for t in response.json["data"]]
        assert "Transports et mobilité" in names

    def test_topic_sort_by_name(self):
        TopicFactory(name="aaa topic", private=False)
        TopicFactory(name="zzz topic", private=False)

        self.refresh_index()

        response = self.get("/api/2/topics/search/?sort=name")
        self.assert200(response)
        assert response.json["total"] == 2
        names = [t["name"] for t in response.json["data"]]
        assert names[0] == "aaa topic"
        assert names[1] == "zzz topic"

        response = self.get("/api/2/topics/search/?sort=-name")
        self.assert200(response)
        names = [t["name"] for t in response.json["data"]]
        assert names[0] == "zzz topic"
        assert names[1] == "aaa topic"

    def test_topic_sort_by_created(self):
        TopicFactory(name="old topic", private=False, created_at=datetime(2020, 1, 1))
        TopicFactory(name="new topic", private=False, created_at=datetime(2024, 1, 1))

        self.refresh_index()

        response = self.get("/api/2/topics/search/?sort=created")
        self.assert200(response)
        assert response.json["total"] == 2
        names = [t["name"] for t in response.json["data"]]
        assert names[0] == "old topic"
        assert names[1] == "new topic"

        response = self.get("/api/2/topics/search/?sort=-created")
        self.assert200(response)
        names = [t["name"] for t in response.json["data"]]
        assert names[0] == "new topic"
        assert names[1] == "old topic"

    def test_topic_sort_by_last_modified(self):
        import time as time_mod

        TopicFactory(name="old topic", private=False)
        time_mod.sleep(1.5)
        TopicFactory(name="new topic", private=False)

        self.refresh_index()

        response = self.get("/api/2/topics/search/?sort=last_modified")
        self.assert200(response)
        assert response.json["total"] == 2
        names = [t["name"] for t in response.json["data"]]
        assert names[0] == "old topic"
        assert names[1] == "new topic"

        response = self.get("/api/2/topics/search/?sort=-last_modified")
        self.assert200(response)
        names = [t["name"] for t in response.json["data"]]
        assert names[0] == "new topic"
        assert names[1] == "old topic"

    def test_topic_search_by_element_title(self):
        """A topic should be findable by its elements' titles in ES."""
        topic = TopicFactory(name="unrelated topic name", description="unrelated description")
        TopicElementFactory(
            topic=topic, title="climate change data", description="some description"
        )
        TopicFactory(name="other topic", description="other description")

        self.refresh_index()

        response = self.get("/api/2/topics/search/?q=climate")
        self.assert200(response)
        ids = [t["id"] for t in response.json["data"]]
        assert str(topic.id) in ids
        assert response.json["total"] == 1

    def test_topic_search_by_element_description(self):
        """A topic should be findable by its elements' descriptions in ES."""
        topic = TopicFactory(name="unrelated topic name", description="unrelated description")
        TopicElementFactory(
            topic=topic, title="some title", description="environmental datasets about biodiversity"
        )
        TopicFactory(name="other topic", description="other description")

        self.refresh_index()

        response = self.get("/api/2/topics/search/?q=biodiversity")
        self.assert200(response)
        ids = [t["id"] for t in response.json["data"]]
        assert str(topic.id) in ids
        assert response.json["total"] == 1

    def test_topic_search_by_element_tag(self):
        """A topic should be findable by its elements' tags in ES."""
        topic = TopicFactory(name="unrelated topic name", description="unrelated description")
        TopicElementFactory(topic=topic, title="some title", tags=["renewable-energy"])
        TopicFactory(name="other topic", description="other description")

        self.refresh_index()

        response = self.get("/api/2/topics/search/?q=renewable-energy")
        self.assert200(response)
        ids = [t["id"] for t in response.json["data"]]
        assert str(topic.id) in ids
        assert response.json["total"] == 1

    def test_topic_search_element_deleted(self):
        """Deleting an element should remove its content from the topic's index."""
        topic = TopicFactory(name="unrelated topic name", description="unrelated description")
        elem = TopicElementFactory(
            topic=topic, title="climate change data", tags=["renewable-energy"]
        )
        TopicFactory(name="other topic", description="other description")

        self.refresh_index()

        response = self.get("/api/2/topics/search/?q=climate")
        self.assert200(response)
        assert response.json["total"] == 1

        elem.delete()
        self.refresh_index()

        response = self.get("/api/2/topics/search/?q=climate")
        self.assert200(response)
        assert response.json["total"] == 0

        response = self.get("/api/2/topics/search/?q=renewable-energy")
        self.assert200(response)
        assert response.json["total"] == 0

    def test_topic_search_element_updated(self):
        """Updating an element should reflect new content in the topic's index."""
        topic = TopicFactory(name="unrelated topic name", description="unrelated description")
        elem = TopicElementFactory(
            topic=topic, title="climate change data", tags=["renewable-energy"]
        )
        TopicFactory(name="other topic", description="other description")

        self.refresh_index()

        response = self.get("/api/2/topics/search/?q=climate")
        self.assert200(response)
        assert response.json["total"] == 1

        elem.title = "ocean biodiversity data"
        elem.tags = ["marine"]
        elem.save()
        self.refresh_index()

        response = self.get("/api/2/topics/search/?q=climate")
        self.assert200(response)
        assert response.json["total"] == 0

        response = self.get("/api/2/topics/search/?q=biodiversity")
        self.assert200(response)
        assert response.json["total"] == 1

    def test_discussion_search(self):
        """Test discussion search endpoint."""
        dataset = DatasetFactory()
        user = UserFactory()
        DiscussionFactory(title="Question sur les données", subject=dataset, user=user)

        self.refresh_index()

        response = self.get("/api/2/discussions/search/?q=données")
        self.assert200(response)
        assert response.json["total"] >= 1
        titles = [d["title"] for d in response.json["data"]]
        assert "Question sur les données" in titles

    def test_migration_unindexes_the_discussions_it_deletes(self):
        """The migration deletes with raw queries, so `post_delete` never fires.

        Without an explicit unindexing the deleted discussions would stay in the
        index, making the search total count documents that no longer exist.
        """
        discussion = DiscussionFactory(title="Discussion sur un sujet obsolète", user=UserFactory())
        license = LicenseFactory()

        self.refresh_index()
        response = self.get("/api/2/discussions/search/?q=obsolète")
        self.assert200(response)
        assert response.json["total"] == 1

        # Turn it into a discussion the model now rejects, as those written
        # before `Discussion.subject` was restricted.
        Discussion._get_collection().update_one(
            {"_id": discussion.id},
            {"$set": {"subject": {"_cls": "License", "_ref": DBRef("license", license.id)}}},
        )

        load_migration("2026-07-29-delete-discussions-on-unsupported-subjects.py").migrate(get_db())

        self.refresh_index()
        response = self.get("/api/2/discussions/search/?q=obsolète")
        self.assert200(response)
        assert response.json["total"] == 0

    def test_post_search(self):
        """Test post search endpoint."""
        PostFactory(name="Actualités open data", headline="Les dernières nouvelles")

        self.refresh_index()

        response = self.get("/api/2/posts/search/?q=actualités")
        self.assert200(response)
        assert response.json["total"] >= 1
        names = [p["name"] for p in response.json["data"]]
        assert "Actualités open data" in names
        # Like the listing, the search leaves out the blocs of each post
        assert all("blocs" not in p for p in response.json["data"])

    def test_post_search_follows_publication_state(self):
        """A post should be searchable only while it is published."""
        post = PostFactory(name="Draft not yet published", published=None)

        self.refresh_index()

        response = self.get("/api/2/posts/search/?q=draft")
        self.assert200(response)
        assert response.json["total"] == 0

        self.login(AdminFactory())
        self.assert200(self.post(url_for("api.publish_post", post=post)))

        self.refresh_index()

        response = self.get("/api/2/posts/search/?q=draft")
        self.assert200(response)
        assert [p["id"] for p in response.json["data"]] == [str(post.id)]

        self.assert200(self.delete(url_for("api.publish_post", post=post)))

        self.refresh_index()

        response = self.get("/api/2/posts/search/?q=draft")
        self.assert200(response)
        assert response.json["total"] == 0

    def test_post_filter_by_tags(self):
        both = PostFactory(tags=["transport", "environnement"])
        PostFactory(tags=["transport"])
        PostFactory(tags=["sante"])

        self.refresh_index()

        response = self.get("/api/2/posts/search/?tag=transport&tag=environnement")
        self.assert200(response)
        assert [p["id"] for p in response.json["data"]] == [str(both.id)]

    def test_dataset_filter_by_multiple_tags(self):
        """Test filtering datasets by multiple tags."""
        DatasetFactory(title="Dataset with both tags", tags=["transport", "environnement"])
        DatasetFactory(title="Dataset transport only", tags=["transport"])
        DatasetFactory(title="Dataset environnement only", tags=["environnement"])

        self.refresh_index()

        # Filter by both tags - should only return dataset with both
        response = self.get("/api/2/datasets/search/?tag=transport&tag=environnement")
        self.assert200(response)
        titles = [d["title"] for d in response.json["data"]]
        assert "Dataset with both tags" in titles

    def test_organization_filter_by_producer_type(self):
        """Test filtering organizations by producer_type."""
        org_ps = OrganizationFactory(name="Org service public")
        org_ps.add_badge(PUBLIC_SERVICE)
        org_ps.save()

        org_company = OrganizationFactory(name="Org entreprise")
        org_company.add_badge(COMPANY)
        org_company.save()

        self.refresh_index()

        response = self.get("/api/2/organizations/search/?producer_type=public-service")
        self.assert200(response)
        assert response.json["total"] >= 1
        ids = [o["id"] for o in response.json["data"]]
        assert str(org_ps.id) in ids
        assert str(org_company.id) not in ids

    def test_organization_search_with_badge_filter(self):
        """Test that organization search with badge filter returns matching organizations."""
        org = OrganizationFactory()
        org.add_badge(org_constants.PUBLIC_SERVICE)
        org.save()

        self.refresh_index()

        response = self.get("/api/2/organizations/search/?badge=public-service")
        self.assert200(response)
        assert response.json["total"] >= 1
        ids = [o["id"] for o in response.json["data"]]
        assert str(org.id) in ids

    def test_reuse_search_with_organization_filter(self):
        """
        Regression test for: 500 Server Error when None values are passed to search service.

        When searching reuses with only an organization filter, other params should not be
        sent as literal 'None' strings (e.g. ?q=None&tag=None).
        """
        org = OrganizationFactory()
        reuse = VisibleReuseFactory(organization=org)

        self.refresh_index()

        response = self.get(f"/api/2/reuses/search/?organization={org.id}")
        self.assert200(response)
        assert response.json["total"] >= 1
        ids = [r["id"] for r in response.json["data"]]
        assert str(reuse.id) in ids

    def test_organization_search_with_query(self):
        """
        Regression test for: 500 Server Error when None values are passed to search service.

        When searching organizations, other params should not be sent as literal
        'None' strings (e.g. ?badge=None).
        """
        org = OrganizationFactory(name="Organisation Unique Test")

        self.refresh_index()

        response = self.get("/api/2/organizations/search/?q=unique")
        self.assert200(response)
        assert response.json["total"] >= 1
        ids = [o["id"] for o in response.json["data"]]
        assert str(org.id) in ids

    def test_dataservice_search_with_is_restricted_filter(self):
        """
        Regression test for is_restricted filter when passed to search service.
        """
        restricted_dataservice = DataserviceFactory(access_type=AccessType.RESTRICTED)
        open_dataservice = DataserviceFactory(access_type=AccessType.OPEN)
        open_with_account_dataservice = DataserviceFactory(access_type=AccessType.OPEN_WITH_ACCOUNT)

        self.refresh_index()

        response = self.get("/api/2/dataservices/search/")
        self.assert200(response)
        assert response.json["total"] == 3

        response = self.get("/api/2/dataservices/search/?is_restricted=true")
        self.assert200(response)
        assert response.json["total"] == 1
        ids = [o["id"] for o in response.json["data"]]
        assert {str(restricted_dataservice.id)} == set(ids)

        response = self.get("/api/2/dataservices/search/?is_restricted=false")
        self.assert200(response)
        assert response.json["total"] == 2
        ids = [o["id"] for o in response.json["data"]]
        assert {str(open_dataservice.id), str(open_with_account_dataservice.id)} == set(ids)

    def test_dataset_sort_by_created(self):
        DatasetFactory(title="Ancien", created_at_internal=datetime(2020, 1, 1))
        DatasetFactory(title="Récent", created_at_internal=datetime(2024, 1, 1))

        self.refresh_index()

        response = self.get("/api/2/datasets/search/?sort=-created")
        self.assert200(response)
        assert response.json["total"] == 2
        titles = [d["title"] for d in response.json["data"]]
        assert titles[0] == "Récent"

    def test_dataset_filter_by_license(self):
        license_cc = LicenseFactory(id="cc-by")
        license_odbl = LicenseFactory(id="odc-odbl")
        DatasetFactory(title="CC-BY", license=license_cc)
        DatasetFactory(title="ODbL", license=license_odbl)

        self.refresh_index()

        response = self.get("/api/2/datasets/search/?license=cc-by")
        self.assert200(response)
        assert response.json["total"] >= 1
        titles = [d["title"] for d in response.json["data"]]
        assert "CC-BY" in titles
        assert "ODbL" not in titles

    def test_dataset_filter_by_geozone_with_ancestors(self):
        region = GeoZoneFactory(id="fr:region:53")
        departement = GeoZoneFactory(id="fr:departement:29", ancestors=[region.id])
        elsewhere = GeoZoneFactory(id="fr:departement:75")
        DatasetFactory(title="Département", spatial=SpatialCoverageFactory(zones=[departement]))
        DatasetFactory(title="Région", spatial=SpatialCoverageFactory(zones=[region]))
        DatasetFactory(title="Ailleurs", spatial=SpatialCoverageFactory(zones=[elsewhere]))

        self.refresh_index()

        response = self.get("/api/2/datasets/search/?geozone=fr:departement:29")
        self.assert200(response)
        assert {d["title"] for d in response.json["data"]} == {"Département"}

        response = self.get(
            "/api/2/datasets/search/?geozone=fr:departement:29&include_geozone_ancestors=true"
        )
        self.assert200(response)
        assert {d["title"] for d in response.json["data"]} == {"Département", "Région"}

    def test_dataset_filter_by_organization(self):
        org = OrganizationFactory()
        DatasetFactory(title="Dataset org", organization=org)
        DatasetFactory(title="Dataset autre")

        self.refresh_index()

        response = self.get(f"/api/2/datasets/search/?organization={org.id}")
        self.assert200(response)
        assert response.json["total"] >= 1
        titles = [d["title"] for d in response.json["data"]]
        assert "Dataset org" in titles
        assert "Dataset autre" not in titles

    def test_dataset_filter_by_owner(self):
        user = UserFactory()
        DatasetFactory(title="Dataset user", owner=user, organization=None)
        DatasetFactory(title="Dataset autre")

        self.refresh_index()

        response = self.get(f"/api/2/datasets/search/?owner={user.id}")
        self.assert200(response)
        assert response.json["total"] >= 1
        titles = [d["title"] for d in response.json["data"]]
        assert "Dataset user" in titles
        assert "Dataset autre" not in titles

    def test_dataset_filter_by_schema(self):
        from udata.core.dataset.models import Schema

        resource_with_schema = ResourceFactory(schema=Schema(name="etalab/schema-irve"))
        DatasetFactory(title="Avec schéma", resources=[resource_with_schema])
        DatasetFactory(title="Sans schéma")

        self.refresh_index()

        response = self.get("/api/2/datasets/search/?schema=etalab/schema-irve")
        self.assert200(response)
        assert response.json["total"] >= 1
        titles = [d["title"] for d in response.json["data"]]
        assert "Avec schéma" in titles

    def test_dataset_filter_by_badge(self):
        from udata.core.constants import HVD

        ds = DatasetFactory(title="Dataset avec badge")
        ds.add_badge(HVD)

        DatasetFactory(title="Dataset sans badge")

        self.refresh_index()

        response = self.get(f"/api/2/datasets/search/?badge={HVD}")
        self.assert200(response)
        assert response.json["total"] >= 1
        titles = [d["title"] for d in response.json["data"]]
        assert "Dataset avec badge" in titles

    def test_dataset_pagination(self):
        for i in range(4):
            DatasetFactory(title=f"Dataset {i}")

        self.refresh_index()

        response = self.get("/api/2/datasets/search/?page_size=2&page=1")
        self.assert200(response)
        assert len(response.json["data"]) == 2
        assert response.json["page"] == 1
        assert response.json["page_size"] == 2
        assert response.json["total"] == 4
        assert response.json["next_page"] is not None
        assert response.json["previous_page"] is None

        response = self.get("/api/2/datasets/search/?page_size=2&page=2")
        self.assert200(response)
        assert len(response.json["data"]) == 2
        assert response.json["page"] == 2
        assert response.json["previous_page"] is not None

    def test_reuse_filter_by_type(self):
        VisibleReuseFactory(title="API reuse", type="api")
        VisibleReuseFactory(title="App reuse", type="application")

        self.refresh_index()

        response = self.get("/api/2/reuses/search/?type=api")
        self.assert200(response)
        assert response.json["total"] >= 1
        titles = [r["title"] for r in response.json["data"]]
        assert "API reuse" in titles
        assert "App reuse" not in titles

    def test_reuse_filter_by_owner(self):
        user = UserFactory()
        VisibleReuseFactory(title="Reuse user", owner=user, organization=None)
        VisibleReuseFactory(title="Reuse autre")

        self.refresh_index()

        response = self.get(f"/api/2/reuses/search/?owner={user.id}")
        self.assert200(response)
        assert response.json["total"] >= 1
        titles = [r["title"] for r in response.json["data"]]
        assert "Reuse user" in titles
        assert "Reuse autre" not in titles

    def test_dataservice_filter_by_organization(self):
        org = OrganizationFactory()
        DataserviceFactory(title="DS org", organization=org)
        DataserviceFactory(title="DS autre")

        self.refresh_index()

        response = self.get(f"/api/2/dataservices/search/?organization={org.id}")
        self.assert200(response)
        assert response.json["total"] >= 1
        titles = [d["title"] for d in response.json["data"]]
        assert "DS org" in titles
        assert "DS autre" not in titles

    def test_dataset_geozone_filters_include_detected_zones_only_on_demand(self):
        """Detected zones are matched in addition to declared ones, only with the flag."""
        parent = GeoZoneFactory(id="fr:departement:05")
        child = GeoZoneFactory(id="fr:commune:05061", ancestors=[parent.id])
        declared = DatasetFactory(
            title="Declared on the departement", spatial=SpatialCoverageFactory(zones=[parent])
        )
        detected = DatasetFactory(
            title="Detected on the departement", extras={"analysis:spatial:zones": [parent.id]}
        )

        self.refresh_index()

        for params in (
            f"geozone={parent.id}",
            f"geozone={child.id}&include_geozone_ancestors=true",
        ):
            off = self.get(f"/api/2/datasets/search/?{params}")
            self.assert200(off)
            assert {d["id"] for d in off.json["data"]} == {str(declared.id)}

            on = self.get(f"/api/2/datasets/search/?{params}&include_detected_geozones=true")
            self.assert200(on)
            assert {d["id"] for d in on.json["data"]} == {str(declared.id), str(detected.id)}

    def test_detect_zones_command_makes_datasets_searchable_by_detected_zone(self):
        zone = GeoZoneFactory(id="fr:departement:05", bbox=[0.0, 0.0, 10.0, 10.0])
        dataset = DatasetFactory()
        # bypass signals to mimic a dataset created before detection existed
        Dataset.objects(id=dataset.id).update(
            set__spatial=SpatialCoverage(
                geom={
                    "type": "MultiPolygon",
                    "coordinates": [
                        [[[0.0, 0.0], [10.0, 0.0], [10.0, 10.0], [0.0, 10.0], [0.0, 0.0]]]
                    ],
                }
            )
        )

        self.cli("spatial detect-zones")
        self.refresh_index()

        response = self.get(
            f"/api/2/datasets/search/?geozone={zone.id}&include_detected_geozones=true"
        )
        self.assert200(response)
        assert [d["id"] for d in response.json["data"]] == [str(dataset.id)]

    def test_dataservice_filter_by_tags(self):
        DataserviceFactory(title="DS tagged", tags=["transport"])
        DataserviceFactory(title="DS other", tags=["sante"])

        self.refresh_index()

        response = self.get("/api/2/dataservices/search/?tag=transport")
        self.assert200(response)
        assert response.json["total"] >= 1
        titles = [d["title"] for d in response.json["data"]]
        assert "DS tagged" in titles
        assert "DS other" not in titles

    def test_suggest_organizations_with_dataset_count(self):
        """count_for=dataset annotates each suggestion and pushes empty orgs to the end."""
        org_two = OrganizationFactory(name="Count Alpha")
        org_one = OrganizationFactory(name="Count Beta")
        OrganizationFactory(name="Count Empty")
        DatasetFactory(organization=org_two)
        DatasetFactory(organization=org_two)
        DatasetFactory(organization=org_one)

        self.refresh_index()

        response = self.get(
            url_for("api.suggest_organizations", q="Count", size=10, count_for="dataset")
        )
        self.assert200(response)
        counts = {org["name"]: org["matching_count"] for org in response.json}
        assert counts == {"Count Alpha": 2, "Count Beta": 1, "Count Empty": 0}
        # The empty organization is demoted to the end, the others keep their ranking.
        assert response.json[-1]["name"] == "Count Empty"

    def test_suggest_organizations_count_scoped_by_filter(self):
        """The count respects the count_filter.* search context."""
        org = OrganizationFactory(name="Scoped Org")
        DatasetFactory(organization=org, tags=["transport"])
        DatasetFactory(organization=org, tags=["sante"])

        self.refresh_index()

        response = self.get(
            url_for(
                "api.suggest_organizations",
                q="Scoped",
                size=10,
                count_for="dataset",
                **{"count_filter.tag": "transport"},
            )
        )
        self.assert200(response)
        assert response.json[0]["name"] == "Scoped Org"
        assert response.json[0]["matching_count"] == 1

    def test_suggest_organizations_dataservice_count(self):
        """count_for=dataservice replaces the old "orgs with at least one API" flag."""
        org_api = OrganizationFactory(name="Api Provider")
        OrganizationFactory(name="Api Nothing")
        DataserviceFactory(organization=org_api)

        self.refresh_index()

        response = self.get(
            url_for("api.suggest_organizations", q="Api", size=10, count_for="dataservice")
        )
        self.assert200(response)
        counts = {org["name"]: org["matching_count"] for org in response.json}
        assert counts == {"Api Provider": 1, "Api Nothing": 0}
        assert response.json[-1]["name"] == "Api Nothing"

    def test_suggest_organizations_restricted_by_topic(self):
        """`topic` restricts candidates to orgs owning a dataset in the topic."""
        in_topic = OrganizationFactory(name="Topic Member")
        out_topic = OrganizationFactory(name="Topic Outsider")
        dataset_in = DatasetFactory(organization=in_topic)
        DatasetFactory(organization=out_topic)
        topic = TopicFactory()
        TopicElementDatasetFactory(topic=topic, element=dataset_in)

        self.refresh_index()

        response = self.get(
            url_for(
                "api.suggest_organizations",
                q="Topic",
                size=10,
                count_for="dataset",
                topic=str(topic.id),
            )
        )
        self.assert200(response)
        names = [org["name"] for org in response.json]
        assert names == ["Topic Member"]
        assert response.json[0]["matching_count"] == 1

    def test_suggest_organizations_facet_ids_surface_relevant_orgs(self):
        """count_facet_ids brings in result-having orgs beyond the follower-limited top."""
        org_top = OrganizationFactory(name="Facet One", metrics={"followers": 3})
        OrganizationFactory(name="Facet Two", metrics={"followers": 2})  # no dataset
        org_low = OrganizationFactory(name="Facet Three", metrics={"followers": 1})
        DatasetFactory(organization=org_top)
        DatasetFactory(organization=org_low)

        self.refresh_index()

        # size=2 → A (top followers) = One, Two ; Three is only reachable via the facet ids.
        response = self.get(
            url_for(
                "api.suggest_organizations",
                q="Facet",
                size=2,
                count_for="dataset",
                count_facet_ids=str(org_low.id),
            )
        )
        self.assert200(response)
        # "Two" (0 result) is demoted out, "Three" surfaces thanks to the facet ids.
        assert [org["name"] for org in response.json] == ["Facet One", "Facet Three"]
        assert [org["matching_count"] for org in response.json] == [1, 1]

    def test_suggest_organizations_reuse_count(self):
        """count_for=reuse counts reuses per organization."""
        org = OrganizationFactory(name="Reuse Org")
        VisibleReuseFactory(organization=org)
        VisibleReuseFactory(organization=org)

        self.refresh_index()

        response = self.get(
            url_for("api.suggest_organizations", q="Reuse", size=10, count_for="reuse")
        )
        self.assert200(response)
        assert response.json[0]["name"] == "Reuse Org"
        assert response.json[0]["matching_count"] == 2

    def test_suggest_organizations_ranked_by_followers_not_count(self):
        """Among orgs with results, ranking is by followers — never by number of matches."""
        popular = OrganizationFactory(name="Rank Popular", metrics={"followers": 100})
        prolific = OrganizationFactory(name="Rank Prolific", metrics={"followers": 1})
        DatasetFactory(organization=popular)
        DatasetFactory.create_batch(3, organization=prolific)

        self.refresh_index()

        response = self.get(
            url_for("api.suggest_organizations", q="Rank", size=10, count_for="dataset")
        )
        self.assert200(response)
        # Prolific has more datasets, but Popular has far more followers → Popular first.
        assert [org["name"] for org in response.json] == ["Rank Popular", "Rank Prolific"]
        assert {org["name"]: org["matching_count"] for org in response.json} == {
            "Rank Popular": 1,
            "Rank Prolific": 3,
        }

    def test_suggest_organizations_topic_restriction_and_count_are_independent(self):
        """`topic` restricts candidates; the count scope is driven separately by count_filter."""
        org = OrganizationFactory(name="Deco Org")
        dataset_in = DatasetFactory(organization=org)
        DatasetFactory(organization=org)  # second dataset, not in the topic
        topic = TopicFactory()
        TopicElementDatasetFactory(topic=topic, element=dataset_in)

        self.refresh_index()

        # Restricted to the topic universe, no count scope → counts all org datasets (2).
        response = self.get(
            url_for(
                "api.suggest_organizations",
                q="Deco",
                size=10,
                count_for="dataset",
                topic=str(topic.id),
            )
        )
        self.assert200(response)
        assert response.json[0]["matching_count"] == 2

        # Same candidates, but the count is scoped to the topic via count_filter → 1.
        response = self.get(
            url_for(
                "api.suggest_organizations",
                q="Deco",
                size=10,
                count_for="dataset",
                topic=str(topic.id),
                **{"count_filter.topic": str(topic.id)},
            )
        )
        self.assert200(response)
        assert response.json[0]["matching_count"] == 1
