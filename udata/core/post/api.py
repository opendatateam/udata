from datetime import UTC, datetime

from feedgenerator.django.utils.feedgenerator import Atom1Feed
from flask import make_response, request
from flask_restx.inputs import boolean
from mongoengine import Q

from udata.api import API, api
from udata.api_fields import patch_and_save
from udata.auth import current_api_key, current_user_or_none
from udata.auth.access import Access, current_rights
from udata.auth.grants import Action, Scope
from udata.core.discussions.models import Discussion
from udata.core.legal.mails import add_send_legal_notice_argument, send_legal_notice_on_deletion
from udata.core.organization.models import Organization
from udata.core.owned import new_content
from udata.core.storages.api import (
    image_parser,
    replace_uploaded_image,
    uploaded_image_fields,
)
from udata.frontend.markdown import md
from udata.i18n import gettext as _

from .models import Post

DEFAULT_SORTING = "-published"

ns = api.namespace("posts", "Posts related operations")

parser = Post.__index_parser__
parser.add_argument(
    "with_drafts",
    type=boolean,
    default=False,
    location="args",
    help="Include drafts visible to the current user",
)


post_delete_parser = add_send_legal_notice_argument(api.parser())


@ns.route("/", endpoint="posts")
class PostsAPI(API):
    @api.doc("list_posts")
    @api.expect(parser)
    @api.marshal_with(Post.__page_fields__)
    def get(self):
        """List site posts, or one organization's pages with the organization filter"""
        args = parser.parse_args()

        posts = Post.apply_sort_filters(Post.objects())
        if args["organization"]:
            organization = Organization.objects.visible().filter(id=args["organization"]).first()
            if not organization:
                return Post.apply_pagination(posts.none())
            posts = posts(is_site=False)
            if args["with_drafts"]:
                posts = posts.visible_by_current_user(Q(published__ne=None))
            else:
                posts = posts.visible()
        else:
            posts = posts.site()
            if not args["with_drafts"]:
                posts = posts.visible()
            elif not Access(Scope.PLATFORM, Action.UPDATE_POST).can():
                readable = Q(published__ne=None)
                drafts = [
                    right.subject[1]
                    for right in current_rights()
                    if right.subject
                    and right.subject[0] == Scope.POST
                    and Action.UPDATE_POST in right.actions
                    and right.covers(None, right.subject)
                ]
                if drafts:
                    readable |= Q(id__in=drafts)
                author = current_user_or_none()
                if author and Access(Scope.PLATFORM, Action.CREATE_POST).can():
                    readable |= Q(owner=author)
                posts = posts(readable)

        return Post.apply_pagination(posts)

    @api.doc("create_post")
    @api.secure
    @api.expect(Post.__write_fields__)
    @api.marshal_with(Post.__read_fields__)
    @api.response(400, "Validation error")
    def post(self):
        """Create a post"""
        # Tested before validation, which would otherwise tell anyone which slugs site drafts use.
        key = current_api_key()
        if not api.json_payload().get("organization") and not (key and key.organization):
            Access(Scope.PLATFORM, Action.CREATE_POST).test()
        post = new_content(Post(), request)
        post.save()
        return post, 201


@ns.route("/recent.atom", endpoint="recent_posts_atom_feed")
class PostsAtomFeedAPI(API):
    @api.doc("recent_posts_atom_feed")
    def get(self):
        feed = Atom1Feed(
            _("Latests posts"),
            description=None,
            feed_url=request.url,
            link=request.url_root,
        )

        posts: list[Post] = Post.objects(kind="news").visible().order_by("-published").limit(15)
        for post in posts:
            feed.add_item(
                post.name,
                unique_id=post.url_for(_useId=True),
                description=post.headline,
                content=str(md(post.content)),
                author_name="data.gouv.fr",
                link=post.url_for(),
                updateddate=post.last_modified,
                pubdate=post.published,
            )
        response = make_response(feed.writeString("utf-8"))
        response.headers["Content-Type"] = "application/atom+xml"
        return response


@ns.route("/<post:post>/", endpoint="post")
@api.response(404, "Object not found")
@api.param("post", "The post ID or slug")
class PostAPI(API):
    @api.doc("get_post")
    @api.marshal_with(Post.__read_fields__)
    def get(self, post):
        """Get a given post"""
        if not post.permissions["read"].can():
            api.abort(404)
        return post

    @api.doc("update_post")
    @api.require("post", Action.UPDATE_POST)
    @api.expect(Post.__write_fields__)
    @api.marshal_with(Post.__read_fields__)
    @api.response(400, "Validation error")
    def put(self, post):
        """Update a given post"""
        return patch_and_save(post, request)

    @api.require("post", Action.DELETE_POST)
    @api.doc("delete_post")
    @api.expect(post_delete_parser)
    @api.response(204, "Object deleted")
    def delete(self, post):
        """Delete a given post"""
        args = post_delete_parser.parse_args()
        # Checked before anything is deleted: the DENY rule on `parent` only fires on
        # `post.delete()`, after the discussions would already be gone.
        if Post.objects(parent=post).count():
            api.abort(400, _("This page has sub-pages: move or delete them first"))
        send_legal_notice_on_deletion(post, args)
        Discussion.objects(subject=post).delete()
        post.delete()
        return "", 204


@ns.route("/<post:post>/publish/", endpoint="publish_post")
class PublishPostAPI(API):
    @api.require("post", Action.UPDATE_POST)
    @api.doc("publish_post")
    @api.marshal_with(Post.__read_fields__)
    def post(self, post):
        """Publish an existing post"""
        post.published = datetime.now(UTC)
        post.save()
        return post

    @api.require("post", Action.UPDATE_POST)
    @api.doc("unpublish_post")
    @api.marshal_with(Post.__read_fields__)
    def delete(self, post):
        """Unpublish an existing post"""
        post.published = None
        post.save()
        return post


@ns.route("/<post:post>/image/", endpoint="post_image")
class PostImageAPI(API):
    @api.require("post", Action.UPDATE_POST)
    @api.doc("post_image")
    @api.expect(image_parser)  # Swagger 2.0 does not support formData at path level
    @api.marshal_with(uploaded_image_fields)
    def post(self, post):
        """Upload a new image"""
        replace_uploaded_image(post)
        return post
