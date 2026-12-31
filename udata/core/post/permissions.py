from flask_principal import Permission as BasePermission
from flask_principal import RoleNeed

from udata.auth import Permission
from udata.core.dataset.permissions import OwnablePermission


# A function named like a class: it keeps the constructor API of the other permissions while
# returning a different permission for the pages of a deleted organization.
def PostEditPermission(post):
    # The pages of a deleted organization are frozen until it is restored or purged.
    if post.organization and post.organization.deleted:
        return Permission()
    # A site post has no producer, like a page whose organization was purged: nobody but
    # the sysadmins holds a right on it.
    return OwnablePermission(post)


class PostReadPermission(BasePermission):
    """Published posts are public. Members can also read their organization's drafts.

    We inherit from BasePermission instead of udata's Permission because
    Permission automatically adds RoleNeed("admin") to all needs. This means
    a permission with no needs would only allow admins. With BasePermission,
    an empty needs set allows everyone (Flask-Principal returns True when
    self.needs is empty).
    """

    def __init__(self, post):
        if post.is_visible:
            super().__init__()
        elif post.is_organization_page and post.has_active_organization:
            super().__init__(*post.organization.permissions["private"].needs)
        else:
            super().__init__(RoleNeed("admin"))
