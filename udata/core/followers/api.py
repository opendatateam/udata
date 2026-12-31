from datetime import UTC, datetime

from udata.api import API, api
from udata.auth import current_user
from udata.auth.grants import Action
from udata.models import Follow
from udata.utils import id_or_404

NOTE = "Returns the number of followers left after the operation"


class FollowAPI(API):
    """
    Base Follow Model API.
    """

    model = None

    @api.expect(Follow.__index_parser__)
    @api.marshal_with(Follow.__page_fields__)
    def get(self, id):
        """List all followers for a given object"""
        # Parsed up front so that an out of range page answers 400 before the followed
        # object is looked up.
        Follow.__index_parser__.parse_args()

        model = None
        if hasattr(self.model, "slug"):
            model = self.model.objects(slug=id).first()
        model = model or self.model.objects.only("id").get_or_404(id=id_or_404(id))

        return Follow.apply_pagination(Follow.apply_sort_filters(Follow.objects.followers(model)))

    @api.require(current_user, Action.MANAGE_FOLLOWS)
    @api.doc(description=NOTE)
    def post(self, id):
        """Follow an object given its ID"""
        model = self.model.objects.get_or_404(id=id_or_404(id))
        _follow, created = Follow.objects.get_or_create(
            follower=current_user().id, following=model, until=None
        )
        count = Follow.objects.followers(model).count()
        return {"followers": count}, 201 if created else 200

    @api.require(current_user, Action.MANAGE_FOLLOWS)
    @api.doc(description=NOTE)
    def delete(self, id):
        """Unfollow an object given its ID"""
        model = self.model.objects.only("id").get_or_404(id=id_or_404(id))
        follow = Follow.objects.get_or_404(follower=current_user().id, following=model, until=None)
        follow.until = datetime.now(UTC)
        follow.save()
        count = Follow.objects.followers(model).count()
        return {"followers": count}, 200
