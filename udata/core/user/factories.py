import factory
from flask_security.utils import hash_password

from udata.auth.grants import Grant, Role, Scope
from udata.factories import ModelFactory

from .models import User


class UserFactory(ModelFactory):
    class Meta:
        model = User

    first_name = factory.Faker("first_name")
    last_name = factory.Faker("last_name")
    email = factory.Sequence(lambda n: f"user{n}@example.com")
    fs_uniquifier = factory.Faker("uuid4")
    active = True

    @classmethod
    def _adjust_kwargs(cls, **kwargs):
        if "password" in kwargs:
            # Password is stored hashed
            kwargs["password"] = hash_password(kwargs["password"])
        return kwargs


class AdminFactory(UserFactory):
    @factory.lazy_attribute
    def grants(self):
        return [Grant(scope=Scope.PLATFORM, role=Role.SYSADMIN)]
