from datetime import UTC, datetime

from feedgenerator.django.utils.feedgenerator import Atom1Feed
from flask import make_response, request
from flask_restx.inputs import boolean

from udata.api import API, api
from udata.api_fields import patch, patch_and_save
from udata.auth import admin_permission, current_user
from udata.core.discussions.models import Discussion
from udata.core.organization.assignment import Assignment
from udata.core.organization.models import Organization
from udata.core.storages.api import (
    image_parser,
    parse_uploaded_image,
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


@ns.route("/", endpoint="posts")
class PostsAPI(API):
    @api.doc("list_posts")
    @api.expect(parser)
    @api.marshal_with(Post.__page_fields__)
    def get(self):
        """List editorial posts, or one organization's pages with the organization filter"""
        args = parser.parse_args()

        posts = Post.apply_sort_filters(Post.objects())
        if args["organization"]:
            organization = Organization.objects.visible().filter(id=args["organization"]).first()
            if not organization:
                return Post.apply_pagination(posts.none())
            posts = posts(is_editorial=False)
            can_read_drafts = organization.permissions["private"]
        else:
            posts = posts.editorial()
            can_read_drafts = admin_permission

        if not (args["with_drafts"] and can_read_drafts.can()):
            posts = posts.visible()

        return Post.apply_pagination(posts)

    @api.doc("create_post")
    @api.secure
    @api.expect(Post.__write_fields__)
    @api.marshal_with(Post.__read_fields__)
    @api.response(400, "Validation error")
    def post(self):
        """Create a post"""
        # Tested before validation, which would otherwise tell anyone which slugs site drafts use.
        if not api.json_payload().get("organization"):
            admin_permission.test()
        # Any member creates a page for their organization: the `organization` field checks
        # the membership, and a partial editor is then assigned the page.
        post = patch(Post(), request)

        if not post.organization:
            post.owner = current_user()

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
    @api.secure
    @api.expect(Post.__write_fields__)
    @api.marshal_with(Post.__read_fields__)
    @api.response(400, "Validation error")
    def put(self, post):
        """Update a given post"""
        post.permissions["edit"].test()
        post = patch_and_save(post, request)
        return post

    @api.secure
    @api.doc("delete_post")
    @api.response(204, "Object deleted")
    def delete(self, post):
        """Delete a given post"""
        post.permissions["edit"].test()
        # Checked before anything is deleted: the DENY rule on `parent` only fires on
        # `post.delete()`, after the discussions would already be gone.
        if Post.objects(parent=post).count():
            api.abort(400, _("This page has sub-pages: move or delete them first"))
        Discussion.objects(subject=post).delete()
        Assignment.objects(subject=post).delete()
        post.delete()
        return "", 204


@ns.route("/<post:post>/publish/", endpoint="publish_post")
class PublishPostAPI(API):
    @api.secure
    @api.doc("publish_post")
    @api.marshal_with(Post.__read_fields__)
    def post(self, post):
        """Publish an existing post"""
        post.permissions["edit"].test()
        post.published = datetime.now(UTC)
        post.save()
        return post

    @api.secure
    @api.doc("unpublish_post")
    @api.marshal_with(Post.__read_fields__)
    def delete(self, post):
        """Unpublish an existing post"""
        post.permissions["edit"].test()
        post.published = None
        post.save()
        return post


@ns.route("/<post:post>/image/", endpoint="post_image")
class PostImageAPI(API):
    @api.secure
    @api.doc("post_image")
    @api.expect(image_parser)  # Swagger 2.0 does not support formData at path level
    @api.marshal_with(uploaded_image_fields)
    def post(self, post):
        """Upload a new image"""
        post.permissions["edit"].test()
        parse_uploaded_image(post.image)
        post.save()
        return post

    @api.secure(admin_permission)
    @api.doc("resize_post_image")
    @api.expect(image_parser)  # Swagger 2.0 does not support formData at path level
    @api.marshal_with(uploaded_image_fields)
    def put(self, post):
        """Set the image BBox"""
        parse_uploaded_image(post.image)
        return post
