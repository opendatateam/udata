import logging
from datetime import UTC, datetime

import click
from flask import current_app
from flask_security.forms import RegisterForm
from flask_security.utils import hash_password
from werkzeug.datastructures import MultiDict

from udata.auth.grants import Grant, Role, Scope
from udata.commands import cli, exit_with_error, success
from udata.models import User, datastore

log = logging.getLogger(__name__)


@cli.group("user")
def grp():
    """User related operations"""


@grp.command()
@click.option("--first-name")
@click.option("--last-name")
@click.option("--email")
@click.option("--password")
@click.option("--admin", is_flag=True)
def create(first_name, last_name, email, password, admin):
    """Create a new user"""
    data = {
        "first_name": first_name or click.prompt("First name"),
        "last_name": last_name or click.prompt("Last name"),
        "email": email or click.prompt("Email"),
        "password": password or click.prompt("Password", hide_input=True),
        "password_confirm": password or click.prompt("Confirm Password", hide_input=True),
    }
    # Until https://github.com/mattupstate/flask-security/issues/672 is fixed
    with current_app.test_request_context():
        form = RegisterForm(MultiDict(data), meta={"csrf": False})
    if form.validate():
        data["password"] = hash_password(data["password"])
        del data["password_confirm"]
        data["confirmed_at"] = datetime.now(UTC)
        if admin:
            data["grants"] = [Grant(scope=Scope.PLATFORM, role=Role.SYSADMIN)]
        user = datastore.create_user(**data)
        success(f"User(id={user.id} email={user.email}) created")
        return user
    errors = "\n".join("\n".join([str(m) for m in e]) for e in form.errors.values())
    exit_with_error("Error creating user", errors)


@grp.command()
def activate():
    """Activate an existing user (validate their email confirmation)"""
    email = click.prompt("Email")
    user = User.objects(email=email).first()
    if not user:
        exit_with_error("Invalid user")
    if user.confirmed_at is not None:
        exit_with_error("User email address already confirmed")
        return
    user.confirmed_at = datetime.now(UTC)
    user.save()
    success("User activated successfully")


@grp.command()
def delete():
    """Delete an existing user"""
    email = click.prompt("Email")
    user: User = User.objects(email=email).first()
    if not user:
        exit_with_error("Invalid user")
    user.mark_as_deleted()
    success("User marked as deleted successfully")


@grp.command()
@click.argument("email")
def set_admin(email):
    """Grant the platform sysadmin role."""
    user: User = datastore.find_user(email=email)
    if not user:
        exit_with_error(f"User {email} does not exist")
    log.info("Granting sysadmin to user %s (%s)", user.fullname, user.email)
    User.objects(id=user.id, grants__role__ne=Role.SYSADMIN).update_one(
        push__grants=Grant(scope=Scope.PLATFORM, role=Role.SYSADMIN)
    )
    success(f"User {user.fullname} ({user.email}) is now a sysadmin")


@grp.command()
@click.argument("email")
def password(email):
    user: User = datastore.find_user(email=email)
    if not user:
        exit_with_error(f"User {email} does not exist")
    password = click.prompt("Enter new password", hide_input=True)
    user.password = hash_password(password)
    user.save()
    success(msg=f"New password set for user {email}")


@grp.command()
@click.argument("email")
def rotate_password(email):
    """
    Ask user for password rotation on next login and reset any current session
    """
    user: User = datastore.find_user(email=email)
    if not user:
        exit_with_error(f"User {email} does not exist")
    user.request_password_rotation()
    success(f"Password rotated for user {email}. Last login at: {user.current_login_at or 'never'}")


@grp.command()
@click.argument("email")
def unset_two_factor(email):
    user: User = datastore.find_user(email=email)
    if not user:
        exit_with_error(f"User {email} does not exist")
    user.tf_primary_method = None
    user.tf_totp_secret = None
    user.save()
    success(f"2FA has been unset for user {email}")


@grp.command()
@click.argument("email")
def unset_proconnect(email):
    """
    Forget the ProConnect identity trusted as the user's, for an agent whose identity changed
    (another identity provider): the next ProConnect login is trusted as for an account that
    never signed in with ProConnect.
    """
    user: User = datastore.find_user(email=email)
    if not user:
        exit_with_error(f"User {email} does not exist")
    user.proconnect = None
    user.save()
    success(f"ProConnect identity has been unset for user {email}")
