from concurrent.futures import ThreadPoolExecutor

import pytest
from werkzeug.exceptions import Unauthorized

from udata.auth import current_user, current_user_or_none
from udata.tests.api import APITestCase


class CurrentUserTest(APITestCase):
    def test_signed_in_user(self):
        user = self.login()
        assert current_user() == user
        assert current_user_or_none() == user

    def test_anonymous(self):
        assert current_user_or_none() is None
        with pytest.raises(Unauthorized):
            current_user()

    def test_outside_a_request(self):
        # Like a task or a command: flask-login gives None there, not an anonymous user. A
        # thread starts without the request the test runs in, and gets the app context a
        # Celery task runs in.
        def in_app_context():
            with self.app.app_context():
                return current_user_or_none()

        with ThreadPoolExecutor(max_workers=1) as executor:
            assert executor.submit(in_app_context).result() is None
