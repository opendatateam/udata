import re

from flask import url_for
from flask_babel import LazyString
from flask_storage.mongo import ImageField
from mongoengine import DENY, PULL
from mongoengine.errors import ValidationError
from mongoengine.fields import (
    BooleanField,
    DateTimeField,
    EmbeddedDocumentListField,
    ListField,
    ReferenceField,
    StringField,
)
from mongoengine.signals import post_save

from udata.api_fields import field, generate_fields
from udata.core.dataset.models import Dataset
from udata.core.edito_blocs.base import Bloc, check_blocs_layout, check_no_colored_sections
from udata.core.linkable import Linkable
from udata.core.owned import Owned, OwnedQuerySet
from udata.core.reuse.models import Reuse
from udata.core.spam.models import SpamMixin
from udata.core.storages import default_image_basename, images
from udata.i18n import lazy_gettext as _
from udata.mongo.datetime_fields import Datetimed
from udata.mongo.document import UDataDocument as Document
from udata.mongo.errors import FieldValidationError
from udata.mongo.slug_fields import SlugField
from udata.mongo.url_field import URLField
from udata.uris import cdata_url

from .api_fields import post_ancestor_fields, post_permissions_fields
from .constants import BODY_TYPES, IMAGE_SIZES, POST_KINDS
from .permissions import PostEditPermission, PostReadPermission

__all__ = ("Post",)


def check_site_slug(slug):
    if slug and re.match(r"^[0-9a-f]{24}-", slug):
        raise FieldValidationError(
            _("This slug prefix is reserved for organizations"), field="slug"
        )


def check_chosen_slug(slug, obj, is_update, **_kwargs):
    """Runs on the slug already normalized by `SlugField.from_input`."""
    # Left empty at creation, the slug is derived from the name
    if slug is None and not is_update:
        return
    if obj.is_organization_page:
        raise FieldValidationError(
            _("Organization page slugs are generated automatically"), field="slug"
        )
    # Cleared on update, or with nothing left once normalized, it would be saved empty:
    # `SlugField` is exempted from the `required` check.
    if not slug:
        raise FieldValidationError(_("The slug must contain letters or digits"), field="slug")
    # Checked here rather than in `clean()`: by then, `SlugField`'s pre_save would already
    # have rewritten the redirects of the previous slug.
    check_site_slug(slug)
    # Rejected rather than suffixed like a derived slug: the post would be published under
    # a URL nobody asked for.
    if Post.objects(slug=slug, id__ne=obj.id).count():
        raise FieldValidationError(_("This slug is already used by another post"), field="slug")


def check_organization_page_blocs(blocs, obj, field, **_kwargs):
    if obj.is_organization_page:
        check_no_colored_sections(blocs, field)


def bloc_fields_to_check_for_spam(blocs, path="blocs"):
    for index, bloc in enumerate(blocs):
        for name, mongo_field in bloc._fields.items():
            value = bloc._data.get(name)
            if not value:
                continue
            key = f"{path}.{index}.{name}"
            if isinstance(mongo_field, EmbeddedDocumentListField):
                yield from bloc_fields_to_check_for_spam(value, key)
            elif name in ("title", "subtitle", "content", "description", "alt", "url", "image"):
                yield key, value


class PostQuerySet(OwnedQuerySet):
    def site(self):
        # Posts created before organization pages have no flag in MongoDB.
        return self(is_site__ne=False)

    def visible(self):
        return self(published__ne=None)


@generate_fields(
    searchable=True,
    additional_sorts=[
        {"key": "created_at", "value": "created_at"},
        {"key": "modified", "value": "last_modified"},
    ],
    default_sort="-published",
    page_mask_exclude=["blocs"],
)
class Post(Datetimed, Linkable, Owned, SpamMixin, Document[PostQuerySet]):
    name = field(
        StringField(max_length=255, required=True),
        sortable=True,
        show_as_ref=True,
    )
    slug = field(
        # No `update`: a renamed post keeps its URL, which only changes when the slug is set
        SlugField(max_length=255, required=True, populate_from="slug_source", follow=True),
        checks=[check_chosen_slug],
    )
    headline = field(
        StringField(),
        sortable=True,
    )
    content = field(
        StringField(),
        markdown=True,
    )
    blocs = field(
        EmbeddedDocumentListField(Bloc),
        generic=True,
        checks=[check_blocs_layout, check_organization_page_blocs],
    )
    image_url = field(
        StringField(),
    )
    image = field(
        ImageField(fs=images, basename=default_image_basename, thumbnails=IMAGE_SIZES),
        readonly=True,
        thumbnail_info={"size": 100},
    )

    credit_to = field(
        StringField(),
        description="An optional credit line (associated to the image)",
    )
    credit_url = field(
        URLField(),
        description="An optional link associated to the credits",
    )

    tags = field(
        ListField(StringField()),
        filterable={"key": "tag"},
        description="Some keywords to help in search",
    )
    datasets = field(
        ListField(
            field(
                ReferenceField("Dataset", reverse_delete_rule=PULL),
                nested_fields=Dataset.__read_fields__,
            )
        ),
        description="The post datasets",
    )
    reuses = field(
        ListField(ReferenceField(Reuse, reverse_delete_rule=PULL)),
        description="The post reuses",
    )

    is_site = field(
        BooleanField(default=True, required=True),
        readonly=True,
        description="Site post (news or page) rather than an organization page",
    )
    published = field(
        DateTimeField(),
        readonly=True,
        sortable=True,
        description="The post publication date",
    )

    body_type = field(
        StringField(choices=list(BODY_TYPES), default="markdown", required=False),
    )

    kind = field(
        StringField(choices=list(POST_KINDS), default="news", required=False),
        filterable={},
        description="Post kind (news or page)",
    )

    sidemenu = field(
        BooleanField(default=False),
        description="Display a side menu linking to the headings of the post",
    )

    parent = field(
        # DENY: otherwise sub-pages would keep a dangling reference and every read of them
        # would fail. The API checks it first, this covers the deletions made elsewhere.
        ReferenceField("self", reverse_delete_rule=DENY),
        nested_fields=post_ancestor_fields,
        allow_null=True,
        description="The parent page, only for pages",
    )

    meta = {
        "ordering": ["-created_at"],
        "indexes": [
            "-created_at",
            "-published",
            "parent",
            {
                "fields": ["$name", "$headline", "$content"],
                "default_language": "french",
                "weights": {"name": 10, "headline": 5, "content": 4},
            },
        ],
        "queryset_class": PostQuerySet,
    }

    @property
    def verbose_name(self) -> LazyString:
        return _("page") if self.kind == "page" else _("post")

    @property
    def slug_source(self):
        if self.organization:
            # Cut to leave room for the prefix, otherwise `slugify` drops a long last word
            # whole. A title without letters or digits would leave the prefix alone.
            # The slug is populated before validation, so a missing name reaches it.
            name_slug = (Post.slug.slugify(self.name) or "")[: Post.slug.max_length - 25] or "page"
            return f"{self.organization.id}-{name_slug}"
        if self._created:
            check_site_slug(Post.slug.slugify(self.name))
        return self.name

    @property
    def is_organization_page(self) -> bool:
        # Input checks run before clean() sets is_site. After a purge only the flag remains.
        return not self.is_site or (self._created and self.organization is not None)

    @property
    def has_active_organization(self):
        return self.organization is not None and not self.organization.deleted

    @property
    def is_visible(self):
        return self.published is not None and (self.is_site or self.has_active_organization)

    @property
    @field(
        nested_fields=post_permissions_fields,
        description="What the current user may do with the post",
    )
    def permissions(self):
        edit = PostEditPermission(self)
        return {"read": PostReadPermission(self), "edit": edit, "delete": edit}

    def fields_to_check_for_spam(self):
        fields = {"name": self.name, "headline": self.headline}
        fields.update(bloc_fields_to_check_for_spam(self.blocs))
        return fields

    def spam_is_whitelisted(self) -> bool:
        # Site posts are written by sysadmins.
        return self.is_site or bool(self.organization and self.organization.certified)

    @property
    @field(
        nested_fields=post_ancestor_fields,
        as_list=True,
        description="The ancestor pages, from the root page to the parent",
    )
    def ancestors(self) -> list["Post"]:
        ancestors = []
        seen = set()
        ancestor = self.parent
        # Stops on an id already met: `clean()` rejects cycles, but two concurrent updates
        # (A under B, B under A) each pass it against the other's previous parent. Without
        # this, every read of these posts would loop forever.
        while ancestor and ancestor.id not in seen:
            seen.add(ancestor.id)
            ancestors.insert(0, ancestor)
            ancestor = ancestor.parent
        return ancestors

    @property
    def path(self) -> str:
        return "/".join(post.slug for post in [*self.ancestors, self])

    def validate(self, clean=True):
        # An owner is a producer, with every right on what they own. A site post belongs to
        # the platform and an organization page to its organization: neither has one.
        # Raised here rather than in `clean()`, whose errors are not attached to a field, and
        # before `Owned` handles the owner: it would clear or blame the organization of a page.
        if self.owner:
            raise FieldValidationError(_("This content cannot have an owner"), field="owner")
        super().validate(clean=clean)

    def clean(self):
        super().clean()
        if self._created:
            # Keep the original scope even after Owned's NULLIFY on organization purge.
            self.is_site = self.organization is None

        if self.is_site and self.organization:
            raise ValidationError(
                "A site post cannot belong to an organization", field_name="organization"
            )
        if not self.is_site:
            if not self.has_active_organization:
                raise ValidationError(
                    "An active organization is required", field_name="organization"
                )
            if self.kind != "page":
                raise ValidationError("Organizations can only publish pages", field_name="kind")
            if self.body_type != "blocs" or self.content:
                raise ValidationError("Organization pages use blocks only", field_name="body_type")
            # Serialized in full without checking that the author can read them: a private
            # dataset of another organization would be served publicly.
            if self.datasets or self.reuses:
                raise ValidationError(
                    "Organization pages reference datasets and reuses through blocks",
                    field_name="datasets",
                )
            if self.published and not self.headline:
                raise ValidationError("A published page needs a headline", field_name="headline")
            if not self.slug or not self.slug.startswith(f"{self.organization.id}-"):
                raise ValidationError("Invalid organization page slug", field_name="slug")

        if self.body_type != "blocs" and not self.content:
            raise ValidationError("content is required when body_type is 'markdown' or 'html'")

        if self.parent:
            if not self.is_site or not self.parent.is_site:
                raise ValidationError("Only site pages can have sub-pages", field_name="parent")
            if self.kind != "page" or self.parent.kind != "page":
                raise ValidationError(
                    "Only a page can have a parent, and its parent must be a page",
                    field_name="parent",
                )
            if any(ancestor.id == self.id for ancestor in self.ancestors):
                raise ValidationError("A page cannot be its own ancestor", field_name="parent")
            # A published page exposes its ancestors (name, slug in its path): a draft
            # parent would leak through it.
            if self.published and not self.parent.published:
                raise ValidationError(
                    "A published page cannot be under an unpublished page", field_name="parent"
                )

        if self.id:
            children = Post.objects(parent=self.id)
            if self.kind != "page" and children.count():
                raise ValidationError("A page with sub-pages must stay a page", field_name="kind")
            if not self.published and children.visible().count():
                raise ValidationError(
                    "A page with published sub-pages cannot be unpublished", field_name="published"
                )

    def __str__(self):
        return self.name or ""

    def self_web_url(self, **kwargs):
        if not self.is_site:
            if not self.has_active_organization:
                return None
            slug = self.slug.removeprefix(f"{self.organization.id}-")
            return cdata_url(f"/organizations/{self.organization.slug}/pages/{slug}", **kwargs)
        if self.kind == "page":
            return cdata_url(f"/pages/{self.path}", **kwargs)
        return cdata_url(f"/posts/{self._link_id(**kwargs)}", **kwargs)

    def self_api_url(self, **kwargs):
        return url_for(
            "api.post", post=self._link_id(**kwargs), **self._self_api_url_kwargs(**kwargs)
        )

    @field(description="The API URI for this post")
    def uri(self):
        return self.self_api_url()

    @field(description="The post web page URL")
    def page(self):
        return self.self_web_url()

    def count_discussions(self):
        # There are no metrics on Post to store discussions count
        pass


post_save.connect(SpamMixin.post_save, sender=Post)
