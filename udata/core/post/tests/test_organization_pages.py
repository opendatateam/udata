from datetime import UTC, datetime

import pytest
from flask import url_for

from udata.auth.grants import Action, Grant, Scope
from udata.core.dataset.factories import DatasetFactory
from udata.core.discussions.factories import DiscussionFactory
from udata.core.organization.constants import CERTIFIED
from udata.core.organization.factories import OrganizationFactory
from udata.core.organization.models import OrganizationBadge
from udata.core.organization.tasks import purge_organizations
from udata.core.post.factories import PostFactory
from udata.core.post.models import Post
from udata.core.post.search import PostSearch
from udata.core.reports.constants import REASON_AUTO_SPAM, REASON_SPAM
from udata.core.reports.models import Report
from udata.core.reuse.factories import ReuseFactory
from udata.core.user.factories import AdminFactory, UserFactory
from udata.tests.api import PytestOnlyAPITestCase
from udata.tests.helpers import (
    assert200,
    assert201,
    assert204,
    assert400,
    assert403,
    assert404,
    capture_mails,
    create_test_image,
)


def page_data(org, **kwargs):
    return {
        "organization": str(org.id),
        "name": "Élections",
        "kind": "page",
        "body_type": "blocs",
        "headline": "Election results",
        **kwargs,
    }


@pytest.mark.options(CDATA_BASE_URL="https://www.data.gouv.fr")
class OrganizationPagesTest(PytestOnlyAPITestCase):
    def test_slug_is_local_to_the_organization_and_stable(self):
        editor = UserFactory()
        org = OrganizationFactory(editors=[editor])
        other = OrganizationFactory(editors=[editor])
        self.login(editor)
        for organization, slug in [(org, "elections"), (other, "elections"), (org, "elections-1")]:
            response = self.post(url_for("api.posts"), page_data(organization))
            assert201(response)
            data = response.json
            assert data["is_site"] is False
            assert data["owner"] is None
            assert data["organization"]["id"] == str(organization.id)
            assert data["published"] is None
            assert data["slug"] == f"{organization.id}-{slug}"
            assert data["page"].endswith(f"/organizations/{organization.slug}/pages/{slug}")
            url = url_for("api.post", post=data["slug"])
            assert200(self.get(url))
            renamed = self.put(url, {"name": "Results"})
            assert200(renamed)
            assert renamed.json["slug"] == data["slug"]

        self.login(AdminFactory())
        site = self.post(
            url_for("api.posts"), {"kind": "page", "name": "Élections", "body_type": "blocs"}
        )
        assert201(site)
        assert site.json["slug"] == "elections"
        assert site.json["is_site"] is True
        assert site.json["page"].endswith("/pages/elections")

    def test_editor_can_manage_and_publish_a_page(self):
        editor = UserFactory()
        org = OrganizationFactory(editors=[editor])
        self.login(editor)
        response = self.post(url_for("api.posts"), page_data(org, headline=None))
        assert201(response)
        page = Post.objects.get()
        publish = url_for("api.publish_post", post=page)
        url = url_for("api.post", post=page)
        assert400(self.post(publish))
        assert200(self.put(url, {"headline": "Results"}))
        assert200(
            self.post(
                url_for("api.post_image", post=page),
                {"file": (create_test_image(), "cover.png")},
                json=False,
            )
        )
        assert200(self.post(publish))
        assert200(self.get(url))
        assert400(self.put(url, {"headline": ""}))
        assert200(self.delete(publish))
        assert204(self.delete(url))

    def test_slug_falls_back_when_the_title_gives_none(self):
        editor = UserFactory()
        org = OrganizationFactory(editors=[editor])
        self.login(editor)
        for name, slug in [("🗳️", "page"), ("!!!", "page-1"), ("a" * 240, "a" * 230)]:
            response = self.post(url_for("api.posts"), page_data(org, name=name))
            assert201(response)
            assert response.json["slug"] == f"{org.id}-{slug}"

    def test_page_without_name_is_rejected(self):
        editor = UserFactory()
        org = OrganizationFactory(editors=[editor])
        page = PostFactory(organization_page=True, organization=org)
        self.login(editor)
        data = page_data(org)
        del data["name"]
        for response in [
            self.post(url_for("api.posts"), data),
            self.post(url_for("api.posts"), page_data(org, name=None)),
            self.put(url_for("api.post", post=page), {"name": None}),
        ]:
            assert400(response)
            assert "name" in response.json["errors"]

    def test_published_pages_can_be_filtered_by_organization_and_tag(self):
        self.login(AdminFactory())
        org = OrganizationFactory()
        for organization, tag in [
            (org, "cities"),
            (org, "regions"),
            (OrganizationFactory(), "cities"),
        ]:
            response = self.post(url_for("api.posts"), page_data(organization, tags=[tag]))
            assert201(response)
            assert200(self.post(url_for("api.publish_post", post=response.json["id"])))
        self.logout()
        response = self.get(url_for("api.posts", organization=org.id, tag="cities"))
        assert200(response)
        assert response.json["total"] == 1
        assert response.json["data"][0]["slug"] == f"{org.id}-elections"

    def test_members_read_their_organization_drafts(self):
        editor = UserFactory()
        org = OrganizationFactory(editors=[editor])
        page = PostFactory(organization_page=True, organization=org, published=None)
        drafts = url_for("api.posts", organization=org.id, with_drafts=True)
        self.login(editor)
        assert self.get(drafts).json["total"] == 1
        assert (
            self.get(url_for("api.posts", organization=org.id, with_drafts="false")).json["total"]
            == 0
        )
        assert200(self.get(url_for("api.post", post=page)))
        self.login(UserFactory())
        assert self.get(drafts).json["total"] == 0
        assert404(self.get(url_for("api.post", post=page)))

    @pytest.mark.parametrize(
        "method,endpoint",
        [
            ("post", "api.publish_post"),
            ("delete", "api.publish_post"),
            ("put", "api.post"),
            ("delete", "api.post"),
        ],
    )
    def test_third_parties_cannot_write_an_organization_page(self, method, endpoint):
        page = PostFactory(organization_page=True, published=None)
        self.login(UserFactory())
        response = getattr(self, method)(url_for(endpoint, post=page), {"name": "Changed"})
        assert403(response)
        assert Post.objects.get().name == page.name

    def test_site_and_organization_pages_are_listed_apart(self):
        editor = UserFactory()
        org = OrganizationFactory(editors=[editor])
        site = PostFactory(kind="page")
        page = PostFactory(organization_page=True, organization=org)
        PostFactory(kind="page", published=None)
        self.login(editor)
        assert self.get(url_for("api.posts", with_drafts=True)).json["total"] == 1
        self.logout()
        assert [
            p["id"] for p in self.get(url_for("api.posts", organization=org.id)).json["data"]
        ] == [str(page.id)]
        assert [p["id"] for p in self.get(url_for("api.posts", kind="page")).json["data"]] == [
            str(site.id)
        ]
        assert not PostSearch.is_indexable(page)
        assert self.get(url_for("apiv2.post_search")).json["total"] == 1

    def test_post_without_scope_in_database_is_a_site_post(self):
        # Posts created before organization pages have no `is_site` in MongoDB.
        editor = UserFactory()
        OrganizationFactory(editors=[editor])
        site = PostFactory(kind="page", published=None, owner=editor)
        Post.objects(id=site.id).update(unset__is_site=1)
        self.login(editor)
        assert404(self.get(url_for("api.post", post=site)))
        assert403(self.put(url_for("api.post", post=site), {"name": "Changed"}))
        self.login(AdminFactory())
        assert200(self.post(url_for("api.publish_post", post=site)))
        self.logout()
        assert [p["id"] for p in self.get(url_for("api.posts", kind="page")).json["data"]] == [
            str(site.id)
        ]

    def test_creation_requires_organization_or_sysadmin(self):
        user = UserFactory()
        org = OrganizationFactory()
        self.login(user)
        assert403(
            self.post(url_for("api.posts"), {"kind": "page", "name": "Test", "body_type": "blocs"})
        )
        assert400(self.post(url_for("api.posts"), page_data(org)))
        assert not Post.objects.count()

    def test_contributor_cannot_create_pages(self):
        contributor = self.login()
        org = OrganizationFactory(contributors=[contributor])
        assert400(self.post(url_for("api.posts"), page_data(org)))

    def test_member_with_post_create_manages_only_their_own_pages(self):
        creator = UserFactory()
        editor = UserFactory()
        org = OrganizationFactory(editors=[editor], readers=[creator])
        org.member(creator).grants.append(
            Grant(scope=Scope.ORGANIZATION, target=org.id, permission=Action.CREATE_POST)
        )
        org.save()
        self.login(editor)
        assert201(self.post(url_for("api.posts"), page_data(org, name="Budget")))
        colleague_page = Post.objects.get()

        self.login(creator)
        assert201(self.post(url_for("api.posts"), page_data(org)))
        page = Post.objects.get(id__ne=colleague_page.id)
        url = url_for("api.post", post=page)
        assert self.get(url).json["permissions"] == [
            "discussion:close",
            "discussion:speak_as_organization",
            "post:delete",
            "post:read",
            "post:update",
        ]
        assert self.get(url_for("api.post", post=colleague_page)).json["permissions"] == [
            "post:read"
        ]
        assert200(self.put(url, {"name": "Results"}))
        assert200(self.post(url_for("api.publish_post", post=page)))
        assert403(self.put(url_for("api.post", post=colleague_page), {"name": "Changed"}))
        assert403(self.post(url_for("api.publish_post", post=colleague_page)))
        assert403(self.delete(url_for("api.post", post=colleague_page)))
        assert204(self.delete(url))
        assert not any(grant.is_assignment for grant in org.reload().member(creator).grants)

    def test_site_post_creation_is_refused_before_validation(self):
        # Validating first would answer 400 on a slug taken by a site draft and 403 otherwise.
        PostFactory(kind="page", slug="elections-2027", published=None)
        self.login(UserFactory())
        response = self.post(
            url_for("api.posts"),
            {"kind": "page", "name": "Test", "body_type": "blocs", "slug": "elections-2027"},
        )
        assert403(response)

    @pytest.mark.parametrize(
        "changes",
        [
            {"slug": "elections"},
            {"kind": "news"},
            {"body_type": "html", "content": "Hello"},
        ],
    )
    def test_organization_page_constraints(self, changes):
        editor = UserFactory()
        org = OrganizationFactory(editors=[editor])
        self.login(editor)
        assert400(self.post(url_for("api.posts"), page_data(org, **changes)))
        assert201(self.post(url_for("api.posts"), page_data(org)))
        page = Post.objects.get()
        assert400(self.put(url_for("api.post", post=page), changes))

    def test_organization_pages_cannot_list_datasets_or_reuses(self):
        # These legacy fields serialize the whole object without checking that the author
        # can read it: a private dataset of another organization would be served publicly.
        editor = UserFactory()
        org = OrganizationFactory(editors=[editor])
        self.login(editor)
        for changes in [
            {"datasets": [str(DatasetFactory(private=True).id)]},
            {"reuses": [str(ReuseFactory(private=True).id)]},
        ]:
            assert400(self.post(url_for("api.posts"), page_data(org, **changes)))
            assert not Post.objects.count()
        assert201(self.post(url_for("api.posts"), page_data(org)))
        page = Post.objects.get()
        for changes in [
            {"datasets": [str(DatasetFactory(private=True).id)]},
            {"reuses": [str(ReuseFactory(private=True).id)]},
        ]:
            assert400(self.put(url_for("api.post", post=page), changes))
        page.reload()
        assert not page.datasets
        assert not page.reuses

    def test_organization_page_sections_keep_neutral_backgrounds(self):
        editor = UserFactory()
        org = OrganizationFactory(editors=[editor])
        self.login(editor)

        def blocs(color):
            return [
                {
                    "class": "SectionBloc",
                    "color": color,
                    "blocs": [{"class": "TitleBloc", "title": "Hero"}],
                }
            ]

        assert400(self.post(url_for("api.posts"), page_data(org, blocs=blocs("purple"))))
        assert not Post.objects.count()
        assert201(self.post(url_for("api.posts"), page_data(org, blocs=blocs(None))))
        page = Post.objects.get()
        assert400(self.put(url_for("api.post", post=page), {"blocs": blocs("purple")}))
        assert page.reload().blocs[0].color is None

    @pytest.mark.options(SPAM_WORDS=["casino"])
    def test_organization_pages_are_checked_for_spam(self):
        certified = OrganizationFactory(badges=[OrganizationBadge(kind=CERTIFIED)])
        self.login(AdminFactory())
        for organization in [OrganizationFactory(), certified]:
            response = self.post(
                url_for("api.posts"), page_data(organization, headline="Best casino in town")
            )
            assert201(response)
        site = self.post(
            url_for("api.posts"),
            {"kind": "page", "name": "Casino", "body_type": "blocs"},
        )
        assert201(site)
        reported = [report.subject.pk for report in Report.objects(reason=REASON_AUTO_SPAM)]
        assert reported == [Post.objects.get(organization__ne=certified, is_site=False).id]

    @pytest.mark.options(SPAM_WORDS=["casino"])
    @pytest.mark.parametrize(
        "bloc",
        [
            {"class": "MarkdownBloc", "content": "Best casino in town"},
            {
                "class": "LinksListBloc",
                "links": [{"title": "Play", "url": "https://casino.example.org"}],
            },
        ],
    )
    def test_spam_in_nested_blocs_on_update(self, bloc):
        self.login(AdminFactory())
        page = PostFactory(organization_page=True, name="Élections", headline="Results")
        accordion = {
            "class": "AccordionListBloc",
            "items": [{"title": "Results", "content": [bloc]}],
        }
        blocs = [{"class": "SectionBloc", "blocs": [accordion]}]
        assert200(self.put(url_for("api.post", post=page), {"blocs": blocs}))
        assert Report.objects.get(reason=REASON_AUTO_SPAM).subject.pk == page.id

    def test_organization_pages_can_be_reported(self):
        page = PostFactory(organization_page=True)
        response = self.post(
            url_for("api.reports"),
            {
                "subject": {"class": "Post", "id": str(page.id)},
                "message": "Ads for a casino",
                "reason": REASON_SPAM,
            },
        )
        assert201(response)
        assert Report.objects.get().subject.pk == page.id

    def test_deleting_a_reported_page_can_mail_the_organization_admins(self):
        org_admin = UserFactory(prefered_language="fr")
        page = PostFactory(
            organization_page=True,
            organization=OrganizationFactory(admins=[org_admin]),
        )
        self.login(AdminFactory())
        with capture_mails() as mails:
            assert204(self.delete(url_for("api.post", post=page, send_legal_notice=True)))

        assert [mail.recipients for mail in mails] == [[org_admin.email]]
        assert mails[0].subject == "Suppression de votre page"
        assert "Nous avons supprimé votre page." in mails[0].body

    @pytest.mark.parametrize(("kind", "label"), [("page", "page"), ("news", "article")])
    def test_site_post_deletion_notice_uses_post_kind(self, kind, label):
        post = PostFactory(kind=kind, owner=UserFactory(prefered_language="fr"))
        self.login(AdminFactory())
        with capture_mails() as mails:
            assert204(self.delete(url_for("api.post", post=post, send_legal_notice=True)))

        assert mails[0].subject == f"Suppression de votre {label}"
        assert f"Nous avons supprimé votre {label}." in mails[0].body

    def test_site_and_organization_pages_cannot_be_mixed(self):
        self.login(AdminFactory())
        org = OrganizationFactory()
        site = PostFactory(kind="page")
        assert201(self.post(url_for("api.posts"), page_data(org, is_site=True)))
        page = Post.objects.get(organization=org)
        assert not page.is_site
        for changes in [
            {"organization": None},
            {"parent": str(site.id)},
            {"organization": str(OrganizationFactory().id)},
        ]:
            assert400(self.put(url_for("api.post", post=page), changes))
        assert400(self.put(url_for("api.post", post=site), {"parent": str(page.id)}))
        assert400(self.put(url_for("api.post", post=site), {"slug": f"{org.id}-results"}))
        assert400(self.put(url_for("api.post", post=site), {"organization": str(org.id)}))
        assert site.reload().organization is None

    def test_reserved_slug_rejection_preserves_existing_redirects(self):
        self.login(AdminFactory())
        site = PostFactory(kind="page", slug="elections")
        url = url_for("api.post", post=site.id)
        assert200(self.put(url, {"slug": "results"}))
        assert400(self.put(url, {"slug": f"{OrganizationFactory().id}-results"}))
        response = self.get(url_for("api.post", post="elections"))
        assert response.status_code == 308
        assert response.location.endswith(url_for("api.post", post="results"))

    def test_site_page_cannot_derive_an_organization_slug_from_its_title(self):
        self.login(AdminFactory())
        data = {
            "kind": "page",
            "name": f"{OrganizationFactory().id} Élections",
            "body_type": "blocs",
        }
        assert400(self.post(url_for("api.posts"), data))
        assert not Post.objects.count()

    def test_editors_can_delete_but_not_update_pages_of_a_deleted_organization(self):
        editor = UserFactory()
        org = OrganizationFactory(editors=[editor])
        self.login(editor)
        assert201(self.post(url_for("api.posts"), page_data(org)))
        page = Post.objects.get()
        org.update(set__deleted=datetime.now(UTC))
        url = url_for("api.post", post=page)
        assert200(self.get(url))
        assert400(self.put(url, {"name": "Changed"}))
        assert page.reload().name == "Élections"
        assert204(self.delete(url))
        assert not Post.objects.count()

    @pytest.mark.parametrize("purge", [False, True], ids=["deleted", "purged"])
    def test_sysadmin_can_moderate_pages_after_organization_deletion(self, purge):
        org = OrganizationFactory()
        page = PostFactory(organization_page=True, organization=org)
        discussion = DiscussionFactory(subject=page)
        org.update(set__deleted=datetime.now(UTC))
        if purge:
            purge_organizations()

        self.login(AdminFactory())
        url = url_for("api.post", post=page)
        assert200(self.get(url))
        assert204(self.delete(url_for("api.discussion", id=discussion.id)))
        assert204(self.delete(url))

    def test_deleted_organization_never_promotes_a_page(self):
        org = OrganizationFactory()
        self.login(AdminFactory())
        assert201(self.post(url_for("api.posts"), page_data(org)))
        page = Post.objects.get()
        assert200(self.post(url_for("api.publish_post", post=page)))
        self.logout()
        org.update(set__deleted=datetime.now(UTC))
        url = url_for("api.post", post=page)
        assert404(self.get(url))
        assert self.get(url_for("api.posts", organization=org.id)).json["total"] == 0
        purge_organizations()
        page.reload()
        assert page.organization is None
        assert not page.is_site
        assert page.published is None
        assert page.self_web_url() is None
        assert404(self.get(url))
        assert self.get(url_for("api.posts")).json["total"] == 0
