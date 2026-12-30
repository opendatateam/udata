import logging

from blinker import signal
from mongoengine import NULLIFY, Q, post_save
from mongoengine.fields import ReferenceField

from udata.api import api
from udata.api_fields import field, patch
from udata.auth import current_api_key, current_user_or_none
from udata.auth.access import (
    Access,
    changed_fields,
    check_content_changes,
    effective_permissions,
    reassign_permission,
    visible_query_for,
)
from udata.auth.grants import Action, Scope
from udata.core.checks import only_creation
from udata.core.organization.models import Organization
from udata.core.user.models import User
from udata.i18n import lazy_gettext as _
from udata.mongo.errors import FieldValidationError
from udata.mongo.queryset import UDataQuerySet

log = logging.getLogger(__name__)


class OwnedQuerySet(UDataQuerySet):
    def owned_by(self, *owners):
        qs = Q()
        for owner in owners:
            qs |= Q(owner=owner) | Q(organization=owner)
        return self(qs)

    def visible_by_current_user(self, visible_query: Q):
        """Return EVERYTHING visible to the user of the request. What a sysadmin sees depends
        on the credential they came with, not on the user alone."""
        return self(visible_query_for(self._document, visible_query))


def ownership_filter(owner: Organization | User) -> dict:
    """The ownership fields of `owner`, whichever kind of owner it is.

    Both fields are always set: an owner owns through one of them and, just as importantly,
    not through the other. A filter naming only one would also match documents whose other
    field points at somebody else — an inconsistent state nothing forbids, since `Owned.clean`
    only clears a field an object is moving away from.
    """
    is_organization = isinstance(owner, Organization)
    return {
        "organization": owner if is_organization else None,
        "owner": None if is_organization else owner,
    }


def check_producer_change(value, is_update, field, obj, **kwargs):
    # Both modules import Owned.
    from udata.core.dataset.models import CommunityResource
    from udata.features.transfer.models import TRANSFERABLE_SUBJECTS

    if is_update and not reassign_permission.can():
        # Older clients upload a personal file before setting its publisher by PUT.
        if (
            isinstance(obj, CommunityResource)
            and obj.organization
            and (field != "owner" or value is None)
        ):
            stored = CommunityResource.objects.only("organization", "owner").get(pk=obj.pk)
            if (
                stored.organization is None
                and stored.owner
                and stored.owner == current_user_or_none()
            ):
                Access(obj.organization, Action.CREATE_COMMUNITY).test()
                return
        if type(obj).__name__ in TRANSFERABLE_SUBJECTS:
            raise FieldValidationError(
                _("Cannot change owner after creation. Please use transfer feature."), field=field
            )
        only_creation(value, is_update=True, field=field, **kwargs)


def check_owner_is_current_user(owner, **_kwargs):
    if not owner or reassign_permission.can():
        return
    user = current_user_or_none()
    if user is None or user.id != owner.id:
        raise FieldValidationError(_("You can only set yourself as owner"), field="owner")


def check_organization_is_valid_for_current_user(
    organization, obj=None, is_creation=False, **_kwargs
):
    from udata.models import Organization

    # An explicit null clears the producer, like `check_owner_is_current_user` above:
    # there is no organization to look up, let alone to check permissions on.
    if not organization:
        return

    org = Organization.objects(id=organization.id).first()
    if org is None:
        raise FieldValidationError(_("Unknown organization"), field="organization")

    if not is_creation and isinstance(obj, Owned) and reassign_permission.can():
        return
    if isinstance(obj, Owned) and (is_creation or Scope.for_model(type(obj)) == Scope.COMMUNITY):
        create = Action.for_scope(Scope.for_model(type(obj)), "create")
        if create and Access(org, create).can():
            return
    if not org.current_user_is_member:
        raise FieldValidationError(
            _("Permission denied for this organization"), field="organization"
        )


def new_content(obj, data):
    """Populate a new object and authorize creation for its resolved producer."""
    patch(obj, data)
    if not obj.owner and not obj.organization:
        key = current_api_key()
        if key and key.organization:
            obj.organization = key.organization
        else:
            obj.owner = current_user_or_none()
    if not obj.owner and not obj.organization:
        api.abort(403, f"Creating a {Scope.of(obj)} requires a user or organization as producer")
    Access(obj, Action(f"{Scope.of(obj)}:create")).test()
    return obj


def patch_content(obj, data):
    """Apply a patch and authorize each effective change before the caller saves it."""
    scope = Scope.of(obj)
    verbs = ("update", "change_visibility", "archive", "restore", "delete")
    actions = [action for verb in verbs if (action := Action.for_scope(scope, verb))]
    if not any(Access(obj, action).can() for action in actions):
        api.abort(403, f"Requires one of {', '.join(actions)}")
    # Compare persisted values: patch() may replace a document with its DBRef
    # or rebuild an identical embedded document from the submitted JSON.
    before = obj.to_mongo()
    patch(obj, data)
    check_content_changes(obj, changed_fields(before, obj.to_mongo()))


class Owned:
    """
    A mixin to factorize owning behavior between users and organizations.
    """

    @property
    @field(description="Actions the current credential may perform on this object")
    def permissions(self) -> list[str]:
        return effective_permissions(self)

    owner = field(
        ReferenceField(User, reverse_delete_rule=NULLIFY),
        description="Individual producer when no organization is set. Changing producer requires transfer or reassignment rights.",
        checks=[check_owner_is_current_user, check_producer_change],
        allow_null=True,
        filterable={},
    )
    organization = field(
        ReferenceField(Organization, reverse_delete_rule=NULLIFY),
        description="Organization publishing this object. Creation requires permission to publish for it.",
        checks=[check_organization_is_valid_for_current_user, check_producer_change],
        allow_null=True,
        filterable={},
    )

    on_owner_change = signal("Owned.on_owner_change")

    meta = {
        "indexes": [
            "owner",
            "organization",
        ],
        "queryset_class": OwnedQuerySet,
    }

    def validate(self, clean=True):
        super().validate(clean=clean)
        # After `clean`, which clears the field the object moves away from: what remains set
        # on both is a creation, where no field counts as changed. Permissions would read the
        # organization and listings the owner, each granting a different one.
        if self.owner and self.organization:
            raise FieldValidationError(
                _("An object belongs either to a user or to an organization, not both"),
                field="organization",
            )

    def clean(self):
        """
        Verify owner consistency and fetch original owner before the new one erase it.
        """

        changed_fields = self._get_changed_fields()
        if "organization" not in changed_fields and "owner" not in changed_fields:
            return
        # Setting one field moves the object away from the other one. A caller may set both.
        if "owner" not in changed_fields:
            self.owner = None
        elif "organization" not in changed_fields:
            self.organization = None
        original = self.__class__.objects.only("owner", "organization").get(pk=self.pk)
        previous = original.organization or original.owner
        # A save nested in a `post_save` receiver sees the same changed fields with the new
        # owner already in base: it must keep the previous owner found by the outer save.
        if previous != (self.organization or self.owner):
            self._previous_owner = previous


def owned_post_save(sender, document, **kwargs):
    """
    Owned mongoengine.post_save signal handler
    Dispatch the `Owned.on_owner_change` signal
    once the document has been saved including the previous owner.

    The signal handler should have the following signature:
    ``def handler(document, previous)``
    """
    if isinstance(document, Owned) and hasattr(document, "_previous_owner"):
        # Consumed before sending: the instance outlives this save, and a later save of it
        # (or one nested in a receiver) would otherwise report the same change again.
        previous = document._previous_owner
        del document._previous_owner
        Owned.on_owner_change.send(document, previous=previous)


post_save.connect(owned_post_save)
