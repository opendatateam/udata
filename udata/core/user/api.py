from datetime import UTC, datetime
from functools import wraps

from flask import request
from flask_security import logout_user
from slugify import slugify

from udata.api import API, api
from udata.api.parsers import ModelApiParser
from udata.api_fields import patch, patch_and_save
from udata.auth import acting_user, admin_permission, current_user, fresh_session_required
from udata.auth.access import Access, legal_notice_permission
from udata.auth.grant_api import parse_key_grants
from udata.auth.grants import Action, Scope
from udata.core.api_token.api import (
    apitoken_created_fields,
    managed_token_fields,
    personal_token_input,
    token_payload,
)
from udata.core.api_token.models import ApiToken, parse_future_datetime
from udata.core.discussions.actions import discussions_for
from udata.core.discussions.models import Discussion
from udata.core.followers.api import FollowAPI
from udata.core.legal.mails import add_send_legal_notice_argument, send_legal_notice_on_deletion
from udata.core.organization.api_fields import pending_invitation_fields
from udata.core.organization.tasks import notify_membership_invitation_response
from udata.core.storages.api import (
    image_parser,
    parse_uploaded_image,
    uploaded_image_fields,
)
from udata.core.user.models import Role, datastore
from udata.core.user.tasks import notify_api_token_created
from udata.models import CommunityResource, Dataset, MembershipRequest, Organization, Reuse, User
from udata.mongo.errors import FieldValidationError

from .api_fields import (
    me_fields,
    me_metrics_fields,
    user_role_fields,
    user_suggestion_fields,
)

DEFAULT_SORTING = "-created_at"


def _changes_roles(data: dict, user: User | None) -> bool:
    return "roles" in data and (data["roles"] or []) != (
        [role.name for role in user.roles] if user else []
    )


def _fresh_session_for_role_changes(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        if _changes_roles(api.json_payload(), kwargs.get("user")):
            admin_permission.test()
            return fresh_session_required(func)(*args, **kwargs)
        return func(*args, **kwargs)

    return wrapper


def _apply_roles_and_status(user: User, data: dict) -> None:
    """The API sends role names, but patch() resolves references by ObjectId.

    Keep roles read-only on /me and allow full updates to echo unchanged values.
    """
    if _changes_roles(data, user):
        roles = []
        for name in data["roles"] or []:
            role = datastore.find_role(name)
            if role is None:
                raise FieldValidationError(field="roles", message=f"The role {name} does not exist")
            roles.append(role)
        user.roles = roles
    if "active" in data and data["active"] is not user.active:
        Access(Scope.PLATFORM, Action.CHANGE_STATUS).test()
        # No `bool()` coercion: it would turn the string "false" into True and silently
        # keep the account enabled. Let mongoengine reject non-booleans with a 400.
        user.active = data["active"]


class UserApiParser(ModelApiParser):
    sorts = {
        "last_name": "last_name",
        "first_name": "first_name",
        "datasets": "metrics.datasets",
        "reuses": "metrics.reuses",
        "followers": "metrics.followers",
        "views": "metrics.views",
        "created": "created_at",
    }


ns = api.namespace("users", "User related operations")
me = api.namespace("me", "Connected user related operations")

user_parser = UserApiParser()

filter_parser = api.parser()
filter_parser.add_argument(
    "q", type=str, help="The string to filter items", location="args", required=False
)


@me.route("/", endpoint="me")
class MeAPI(API):
    @api.secure
    @api.doc("get_me")
    @api.marshal_with(me_fields)
    def get(self):
        """Fetch the current user (me) identity"""
        return current_user()

    @api.secure
    @api.doc("update_me")
    @api.expect(User.__write_fields__)
    @api.marshal_with(me_fields)
    @api.response(400, "Validation error")
    def put(self, **kwargs):
        """Update my profile"""
        user = current_user()
        return patch_and_save(user, request)

    @api.secure
    @api.doc("delete_me")
    @api.response(204, "Object deleted")
    def delete(self, **kwargs):
        """Delete my profile"""
        user = current_user()
        user.mark_as_deleted()
        logout_user()
        return "", 204


@me.route("/avatar/", endpoint="my_avatar")
class AvatarAPI(API):
    @api.secure
    @api.doc("my_avatar")
    @api.expect(image_parser)
    @api.marshal_with(uploaded_image_fields)
    def post(self):
        """Upload a new avatar"""
        user = current_user()
        parse_uploaded_image(user.avatar)
        user.save()
        return {"image": user.avatar}


@me.route("/reuses/", endpoint="my_reuses")
class MyReusesAPI(API):
    @api.secure
    @api.doc("my_reuses")
    @api.marshal_list_with(Reuse.__read_fields__)
    def get(self):
        """List all my reuses (including private ones)"""
        return list(Reuse.objects.owned_by(current_user().id))


@me.route("/datasets/", endpoint="my_datasets")
class MyDatasetsAPI(API):
    @api.secure
    @api.doc("my_datasets")
    @api.marshal_list_with(Dataset.__read_fields__)
    def get(self):
        """List all my datasets (including private ones)"""
        return list(Dataset.objects.owned_by(current_user().id))


@me.route("/metrics/", endpoint="my_metrics")
class MyMetricsAPI(API):
    @api.secure
    @api.doc("my_metrics")
    @api.marshal_list_with(me_metrics_fields)
    def get(self):
        """Fetch the current user (me) metrics"""
        return current_user()


@me.route("/org_datasets/", endpoint="my_org_datasets")
class MyOrgDatasetsAPI(API):
    @api.secure
    @api.doc("my_org_datasets")
    @api.expect(filter_parser)
    @api.marshal_list_with(Dataset.__read_fields__)
    def get(self):
        """List all datasets related to me and my organizations."""
        q = filter_parser.parse_args().get("q")
        user = current_user()
        owners = list(user.organizations) + [user.id]
        datasets = Dataset.objects.owned_by(*owners).order_by("-last_modified")
        if q:
            datasets = datasets.filter(title__icontains=q)
        return list(datasets)


@me.route("/org_community_resources/", endpoint="my_org_community_resources")
class MyOrgCommunityResourcesAPI(API):
    @api.secure
    @api.doc("my_org_community_resources")
    @api.expect(filter_parser)
    @api.marshal_list_with(CommunityResource.__read_fields__)
    def get(self):
        """List all community resources related to me and my organizations."""
        q = filter_parser.parse_args().get("q")
        user = current_user()
        owners = list(user.organizations) + [user.id]
        community_resources = CommunityResource.objects.owned_by(*owners).order_by("-last_modified")
        if q:
            community_resources = community_resources.filter(title__icontains=q)
        return list(community_resources)


@me.route("/org_reuses/", endpoint="my_org_reuses")
class MyOrgReusesAPI(API):
    @api.secure
    @api.doc("my_org_reuses")
    @api.expect(filter_parser)
    @api.marshal_list_with(Reuse.__read_fields__)
    def get(self):
        """List all reuses related to me and my organizations."""
        q = filter_parser.parse_args().get("q")
        user = current_user()
        owners = list(user.organizations) + [user.id]
        reuses = Reuse.objects.owned_by(*owners).order_by("-last_modified")
        if q:
            reuses = reuses.filter(title__icontains=q)
        return list(reuses)


@me.route("/org_discussions/", endpoint="my_org_discussions")
class MyOrgDiscussionsAPI(API):
    @api.secure
    @api.doc("my_org_discussions")
    @api.expect(filter_parser)
    @api.marshal_list_with(Discussion.__read_fields__)
    def get(self):
        """List all discussions related to my organizations."""
        q = filter_parser.parse_args().get("q")
        discussions = discussions_for(current_user())
        discussions = discussions.order_by("-created")
        if q:
            decoded = q
            discussions = discussions.filter(title__icontains=decoded)
        return list(discussions)


@me.route("/fresh/", endpoint="my_session_freshness")
class SessionFreshnessAPI(API):
    @api.secure
    @fresh_session_required
    @api.doc("check_session_freshness")
    @api.response(204, "The session is fresh")
    @api.response(401, "The session must be reauthenticated")
    def get(self):
        """Check that the session may perform a sensitive operation, before asking for it.

        A form can then send the user to reauthenticate before they fill it in."""
        return "", 204


@me.route("/api_tokens/", endpoint="my_api_tokens")
class ApiTokenListAPI(API):
    @api.secure
    @api.doc("list_api_tokens")
    @api.marshal_list_with(managed_token_fields)
    def get(self):
        """List all my active API tokens"""
        return list(ApiToken.objects(user=current_user().id, revoked_at=None))

    @api.secure
    # A key outlives the session that creates it: whoever got hold of one would keep the
    # account once it is closed. A key, never fresh, can't create another one either.
    @fresh_session_required
    @api.doc("create_api_token")
    @api.expect(personal_token_input)
    @api.marshal_with(apitoken_created_fields, code=201)
    @api.response(401, "The session must be reauthenticated")
    @api.response(403, "Only a sysadmin can create a token with the sysadmin scope")
    def post(self):
        """Create a new API token. The plaintext token is returned only once."""
        data = token_payload(personal_token_input)
        scopes = data.get("scopes") or []
        ApiToken.scopes.validate(scopes)
        # The scope would hand the token the sysadmin rights on a later promotion of its
        # owner, rights nobody granted it then.
        if "sysadmin" in scopes and not admin_permission.can():
            api.abort(403, "Only a sysadmin can create a token with the sysadmin scope")
        user = current_user()
        expires_at = parse_future_datetime(data["expires_at"]) if data.get("expires_at") else None
        token, plaintext = ApiToken.generate(
            user,
            name=data.get("name"),
            expires_at=expires_at,
            scopes=scopes,
            grants=parse_key_grants(data, owner_type="user") if "grants" in data else None,
        )
        token._plaintext = plaintext
        # Queued: should SMTP fail, the plaintext, returned only once, would be lost.
        notify_api_token_created.delay(str(token.id))
        return token, 201


@me.route("/api_tokens/<api_token:api_token>/", endpoint="my_api_token")
class ApiTokenAPI(API):
    @api.secure
    @fresh_session_required
    @api.doc("revoke_api_token")
    @api.response(204, "Token revoked")
    @api.response(404, "Token not found")
    @api.response(410, "Token already revoked")
    def delete(self, api_token):
        """Revoke an API token"""
        if api_token.user != current_user():
            api.abort(404, "Token not found")
        if api_token.revoked_at is not None:
            api.abort(410, "Token already revoked")
        api_token.revoke()
        return "", 204


@me.route("/org_invitations/", endpoint="my_org_invitations")
class MyOrgInvitationsAPI(API):
    @api.secure
    @api.doc("list_org_invitations")
    @api.marshal_list_with(pending_invitation_fields)
    def get(self):
        """List pending organization invitations for current user."""
        user = current_user()
        invitations = []

        for org in Organization.objects(
            requests__kind="invitation", requests__user=user, requests__status="pending"
        ):
            for req in org.requests:
                if req.kind == "invitation" and req.user == user and req.status == "pending":
                    invitations.append(
                        {
                            "id": str(req.id),
                            "organization": org,
                            "role": req.role,
                            "comment": req.comment,
                            "created": req.created,
                            "assignments": req.assignments or [],
                        }
                    )

        return invitations


@me.route("/org_invitations/<uuid:id>/accept/", endpoint="accept_org_invitation")
class AcceptOrgInvitationAPI(API):
    @api.secure
    @fresh_session_required
    @api.doc("accept_org_invitation")
    @api.response(200, "Invitation accepted")
    @api.response(400, "Invitation is not pending")
    @api.response(404, "Invitation not found")
    def post(self, id):
        """Accept an organization invitation."""
        user = current_user()

        for org in Organization.objects(requests__id=id):
            for req in org.requests:
                if req.id == id and req.kind == "invitation" and req.user == user:
                    if req.status != "pending":
                        api.abort(400, "Invitation is not pending")
                    org.accept_membership_request(req, handled_by=user)

                    notify_membership_invitation_response.delay(str(org.id), str(req.id))

                    return {"message": "Invitation accepted"}, 200

        api.abort(404, "Invitation not found")


@me.route("/org_invitations/<uuid:id>/refuse/", endpoint="refuse_org_invitation")
class RefuseOrgInvitationAPI(API):
    @api.secure
    @api.doc("refuse_org_invitation")
    @api.response(200, "Invitation refused")
    @api.response(400, "Invitation is not pending")
    @api.response(404, "Invitation not found")
    def post(self, id):
        """Refuse an organization invitation."""
        user = current_user()

        for org in Organization.objects(requests__id=id):
            for req in org.requests:
                if req.id == id and req.kind == "invitation" and req.user == user:
                    if req.status != "pending":
                        api.abort(400, "Invitation is not pending")

                    req.status = "refused"
                    req.handled_by = user
                    req.handled_on = datetime.now(UTC)
                    org.save()
                    MembershipRequest.after_handle.send(req, org=org)
                    notify_membership_invitation_response.delay(str(org.id), str(req.id))

                    return {"message": "Invitation refused"}, 200

        api.abort(404, "Invitation not found")


@ns.route("/", endpoint="users")
class UserListAPI(API):
    model = User

    @api.require(None, Action.LIST_USERS)
    @api.doc("list_users")
    @api.expect(user_parser.parser)
    @api.marshal_with(User.__page_fields__)
    def get(self):
        """List all users"""
        args = user_parser.parse()
        users = User.objects(deleted=None)
        if args["q"] and not Access(Scope.PLATFORM, Action.READ_EMAIL).can():
            # The full-text index includes email. Restrict delegates to public names.
            query = slugify(args["q"], separator="-", to_lower=True)
            if not query:
                users = users.none()
            else:
                for word in query.split("-"):
                    users = users.filter(slug__icontains=word)
        elif args["q"]:
            search_users = users.search_text(args["q"])
            if args["sort"]:
                return search_users.order_by(args["sort"]).paginate(args["page"], args["page_size"])
            else:
                return search_users.order_by("$text_score").paginate(
                    args["page"], args["page_size"]
                )
        if args["sort"]:
            return users.order_by(args["sort"]).paginate(args["page"], args["page_size"])
        return users.order_by(DEFAULT_SORTING).paginate(args["page"], args["page_size"])

    @api.require(None, Action.CREATE_USER)
    @_fresh_session_for_role_changes
    @api.doc("create_user")
    @api.expect(User.__write_fields__)
    @api.marshal_with(User.__read_fields__, code=201)
    @api.response(400, "Validation error")
    def post(self):
        """Create a new user"""
        data = api.json_payload()
        user = patch(User(), data)
        _apply_roles_and_status(user, data)
        user.save()
        return user, 201


@ns.route("/<user:user>/avatar/", endpoint="user_avatar")
class UserAvatarAPI(API):
    @api.require(None, Action.UPDATE_USER)
    @api.doc("user_avatar")
    @api.expect(image_parser)
    @api.marshal_with(uploaded_image_fields)
    def post(self, user):
        """Upload a new avatar for a given user"""
        if user.sysadmin:
            admin_permission.test()
        parse_uploaded_image(user.avatar)
        user.save()
        return {"image": user.avatar}


delete_parser = add_send_legal_notice_argument(api.parser())
delete_parser.add_argument(
    "no_mail",
    type=bool,
    help=(
        "Do not send the simple deletion notification email. "
        "Note: automatically set to True when send_legal_notice=True to avoid sending duplicate emails."
    ),
    location="args",
    default=False,
)
delete_parser.add_argument(
    "delete_comments",
    type=bool,
    help="Delete comments posted by the user upon user deletion",
    location="args",
    default=False,
)


@ns.route("/<user:user>/", endpoint="user")
@api.response(404, "User not found")
@api.response(410, "User is not active or has been deleted")
class UserAPI(API):
    @api.doc("get_user")
    @api.marshal_with(User.__read_fields__)
    def get(self, user):
        """Get a user given its identifier"""
        if not Access(Scope.PLATFORM, Action.LIST_USERS).can():
            if not user.active:
                api.abort(410, "User is not active")
            if user.deleted:
                api.abort(410, "User has been deleted")
        return user

    @api.require(None, Action.UPDATE_USER)
    @_fresh_session_for_role_changes
    @api.doc("update_user")
    @api.expect(User.__write_fields__)
    @api.marshal_with(User.__read_fields__)
    @api.response(400, "Validation error")
    def put(self, user):
        """Update a user given its identifier"""
        if user.sysadmin:
            admin_permission.test()
        data = api.json_payload().copy()
        if not admin_permission.can():
            # A delegate receives null placeholders for private preferences on GET.
            for name in ("mail_cadence", "notifications_paused"):
                if data.pop(name, None) is not None:
                    api.abort(403, f"Cannot change another user's {name}")
            # Refused whatever its value, or the answer would confirm a guessed address.
            if not Access(Scope.PLATFORM, Action.READ_EMAIL).can() and data.pop("email", None):
                api.abort(403, "Cannot change another user's email")
        user = patch(user, data)
        _apply_roles_and_status(user, data)
        user.save()
        return user

    @api.require(None, Action.DELETE_USER)
    @api.doc("delete_user")
    @api.expect(delete_parser)
    @api.response(204, "Object deleted")
    @api.response(403, "When trying to delete yourself")
    def delete(self, user):
        """Delete a user given its identifier"""
        if user.sysadmin:
            admin_permission.test()
        args = delete_parser.parse_args()
        if args["delete_comments"] or args["no_mail"]:
            admin_permission.test()
        if args["send_legal_notice"]:
            legal_notice_permission.test()
        if user.deleted:
            api.abort(410, "User has already been deleted")
        if user == acting_user():
            api.abort(
                403, "You cannot delete yourself with this API. " + 'Use the "me" API instead.'
            )
        send_legal_notice_on_deletion(user, args)

        # Skip simple notification if legal notice is sent (to avoid duplicate emails)
        skip_notification = args["no_mail"] or args["send_legal_notice"]
        user.mark_as_deleted(notify=not skip_notification, delete_comments=args["delete_comments"])
        return "", 204


@ns.route("/<user:user>/rotate_password/", endpoint="rotate_user_password")
@api.response(404, "User not found")
class UserRotatePasswordAPI(API):
    @api.require(None, Action.ROTATE_PASSWORD)
    @api.doc("rotate_user_password")
    @api.response(204, "Password rotation requested")
    def post(self, user):
        """Force a password rotation on the user's next login and reset their current sessions."""
        if user.sysadmin:
            admin_permission.test()
        user.request_password_rotation()
        return "", 204


# These imports are not at the top of the file to avoid circular imports
from udata.models import ContactPoint  # noqa

contact_point_parser = ContactPoint.__index_parser__


@ns.route("/<user:user>/contacts/", endpoint="user_contact_points")
class OrgContactAPI(API):
    @api.doc("get_user_contact_point")
    @api.expect(contact_point_parser)
    @api.marshal_with(ContactPoint.__page_fields__)
    def get(self, user):
        """List all user contact points"""
        args = contact_point_parser.parse_args()
        contact_points = ContactPoint.objects.owned_by(user)
        return contact_points.paginate(args["page"], args["page_size"])


@ns.route("/<id>/followers/", endpoint="user_followers")
@ns.doc(
    get={"id": "list_user_followers"}, post={"id": "follow_user"}, delete={"id": "unfollow_user"}
)
class FollowUserAPI(FollowAPI):
    model = User

    @api.secure
    @api.doc(notes="You can't follow yourself.")
    @api.response(403, "When trying to follow yourself")
    def post(self, id):
        """Follow a user given its ID"""
        if id == str(current_user().id):
            api.abort(403, "You can't follow yourself")
        return super().post(id)


suggest_parser = api.parser()
suggest_parser.add_argument(
    "q", help="The string to autocomplete/suggest", location="args", required=True
)


def suggest_size(value: str) -> int | None:
    """Parse an integer that must be between 1 and 20."""
    help_message = "The size must be an integer between 1 and 20."
    try:
        parsed = int(value)
    except ValueError:
        raise ValueError(help_message)

    if parsed < 1 or parsed > 20:
        raise ValueError(help_message)
    return parsed


suggest_parser.add_argument(
    "size",
    type=suggest_size,
    help="The amount of suggestion to fetch (between 1 and 20)",
    location="args",
    default=10,
)


@ns.route("/suggest/", endpoint="suggest_users")
class SuggestUsersAPI(API):
    @api.doc("suggest_users")
    @api.expect(suggest_parser)
    @api.marshal_list_with(user_suggestion_fields)
    def get(self):
        """Suggest users"""
        args = suggest_parser.parse_args()
        users = User.objects(
            deleted=None, slug__icontains=slugify(args["q"], separator="-", to_lower=True)
        )
        return list(users.order_by(DEFAULT_SORTING).limit(args["size"]))


@ns.route("/roles/", endpoint="user_roles")
class UserRolesAPI(API):
    @api.doc("user_roles")
    @api.marshal_list_with(user_role_fields)
    def get(self):
        """List all possible user roles"""
        return [{"name": role.name} for role in Role.objects()]
