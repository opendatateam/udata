from flask import request

from udata.auth import admin_permission, current_user_or_none


def current_user_is_admin_or_self() -> bool:
    if current_user_or_none() is None:
        return False
    return bool(request.endpoint == "api.me" or admin_permission.can())
