from datetime import UTC, datetime, timedelta

import pytest
from flask import url_for
from flask_security.recoverable import generate_reset_password_token
from flask_security.utils import get_message

from udata.commands.fixtures import UserFactory
from udata.core.organization.constants import CERTIFIED, PUBLIC_SERVICE
from udata.core.organization.factories import OrganizationFactory
from udata.core.organization.models import OrganizationBadge
from udata.core.user.factories import AdminFactory
from udata.i18n import lazy_gettext as _
from udata.tests.api import PytestOnlyAPITestCase, SessionCookieMixin
from udata.tests.helpers import capture_mails, security_gettext


class SecurityAPITest(PytestOnlyAPITestCase):
    @pytest.mark.options(CAPTCHETAT_BASE_URL=None)
    def test_register(self):
        # We cannot test for mail sending since they are sent with Flask
        # directly and not with our system but if the sending is working
        # we test the rendering of the mail.

        response = self.post(
            url_for("security.register"),
            {
                "first_name": "Jane",
                "last_name": "Doe",
                "accept_conditions": True,
                "email": "jane@example.org",
                "password": "Password123",
                "password_confirm": "Password123",
                "submit": True,
            },
        )
        self.assertStatus(response, 200)

    @pytest.mark.options(CAPTCHETAT_BASE_URL=None, SECURITY_RETURN_GENERIC_RESPONSES=True)
    def test_register_existing(self):
        # We cannot test for mail sending since they are sent with Flask
        # directly and not with our system but if the sending is working
        # we test the rendering of the mail.

        UserFactory(email="jane@example.org", confirmed_at=datetime.now())
        response = self.post(
            url_for("security.register"),
            {
                "first_name": "Jane",
                "last_name": "Doe",
                "accept_conditions": True,
                "email": "jane@example.org",
                "password": "Password123",
                "password_confirm": "Password123",
                "submit": True,
            },
        )
        self.assertStatus(response, 200)

    @pytest.mark.options(CAPTCHETAT_BASE_URL=None, CDATA_BASE_URL="http://cdata.test")
    def test_ask_for_reset(self):
        UserFactory(email="jane@example.org", confirmed_at=datetime.now())

        with capture_mails() as mails:
            response = self.post(
                url_for("security.forgot_password"), {"email": "jane@example.org", "submit": True}
            )

        self.assertStatus(response, 200)
        assert [mail.recipients for mail in mails] == [["jane@example.org"]]
        assert "http://cdata.test/reset/" in mails[0].body

    @pytest.mark.options(CAPTCHETAT_BASE_URL=None, CDATA_BASE_URL="http://cdata.test")
    def test_change_notice_mail(self):
        user = UserFactory(
            email="jane@example.org", password="password", confirmed_at=datetime.now()
        )
        self.login(user)

        with capture_mails() as mails:
            response = self.post(
                url_for("security.change_password"),
                {
                    "password": "password",
                    "new_password": "New_password123",
                    "new_password_confirm": "New_password123",
                    "submit": True,
                },
            )

        self.assertStatus(response, 200)
        assert [mail.recipients for mail in mails] == [["jane@example.org"]]
        # The notice points to the reset, should the change not be the account holder's.
        assert "http://cdata.test/reset" in mails[0].body

    @pytest.mark.options(CAPTCHETAT_BASE_URL=None)
    def test_change_email_confirmation(self):
        user = UserFactory(email="jane@example.org", confirmed_at=datetime.now())
        self.login(user)

        with capture_mails() as mails:
            response = self.post(
                url_for("security.change_email"),
                {
                    "new_email": "jane2@example.org",
                    "new_email_confirm": "jane2@example.org",
                    "submit": True,
                },
            )
            self.assertStatus(response, 200)

        assert len(mails) == 1
        assert len(mails[0].recipients) == 1
        assert mails[0].recipients[0] == "jane2@example.org"
        assert mails[0].subject == _("Confirm your email address")

    @pytest.mark.parametrize(
        "new_email, new_email_confirm, field, message",
        [
            (
                "jane2@example.org",
                "jane3@example.org",
                "new_email_confirm",
                _("Email does not match"),
            ),
            (
                "jane@example.org",
                "jane@example.org",
                "new_email",
                _("Your new email must be different than your previous email"),
            ),
        ],
    )
    def test_change_email_refused_says_why(self, new_email, new_email_confirm, field, message):
        self.login(UserFactory(email="jane@example.org", confirmed_at=datetime.now()))

        with capture_mails() as mails:
            response = self.post(
                url_for("security.change_email"),
                {"new_email": new_email, "new_email_confirm": new_email_confirm},
            )

        self.assert400(response)
        assert response.json["response"]["field_errors"] == {field: [message]}
        assert mails == []

    def test_change_email_form_gives_a_csrf_token(self):
        self.login(UserFactory(confirmed_at=datetime.now()))

        response = self.get(
            url_for("security.change_email"), headers={"Accept": "application/json"}
        )

        self.assert200(response)
        assert response.json["response"]["csrf_token"]

    def test_verify_with_password(self):
        user = UserFactory(password="password", confirmed_at=datetime.now())
        self.login(user)

        response = self.post(url_for("security.verify"), {"password": "password"})

        self.assert200(response)

    def test_verify_with_a_wrong_password_is_refused(self):
        user = UserFactory(password="password", confirmed_at=datetime.now())
        self.login(user)

        response = self.post(url_for("security.verify"), {"password": "wrong"})

        self.assert400(response)
        assert response.json["response"]["field_errors"]["password"] == [
            get_message("INVALID_PASSWORD")[0]
        ]

    def test_verify_without_password_is_a_form_error(self):
        # Accounts created through ProConnect or the admin API have no password.
        user = UserFactory(confirmed_at=datetime.now())
        self.login(user)

        response = self.post(url_for("security.verify"), {"password": "anything"})

        self.assert400(response)
        assert response.json["response"]["field_errors"]["password"] == [
            _("This account has no password.")
        ]

    @pytest.mark.options(CAPTCHETAT_BASE_URL=None)
    @pytest.mark.parametrize(
        "field, value",
        [
            ("first_name", "Jane http://dumdum.fr"),
            ("last_name", "Doe https://etalab.studio"),
            ("first_name", ""),
            ("first_name", 42),
            ("last_name", 42),
            ("email", "a@example.invalid"),
            ("email", 42),
            ("password", 42),
            ("accept_conditions", False),
            ("accept_conditions", None),
            ("next", 42),
        ],
    )
    def test_register_refuses_an_invalid_value(self, field, value):
        response = self.post(
            url_for("security.register"),
            {
                "first_name": "Jane",
                "last_name": "Doe",
                "accept_conditions": True,
                "email": "jane@example.org",
                "password": "Password123",
                "password_confirm": "Password123",
                "submit": True,
                field: value,
            },
        )

        self.assert400(response)
        assert field in response.json["response"]["field_errors"]

    def test_login(self):
        user = UserFactory(password="password", confirmed_at=datetime.now(UTC))

        response = self.post(
            url_for("security.login"), {"email": user.email, "password": "password"}
        )

        self.assert200(response)

    @pytest.mark.parametrize(
        "remember, is_remembered", [(True, True), (False, False), (None, False)]
    )
    def test_login_is_remembered_only_when_asked(self, remember, is_remembered):
        user = UserFactory(password="password", confirmed_at=datetime.now(UTC))

        response = self.post(
            url_for("security.login"),
            {"email": user.email, "password": "password", "remember": remember},
        )

        self.assert200(response)
        cookies = response.headers.getlist("Set-Cookie")
        assert any(c.startswith("remember_token=") for c in cookies) is is_remembered

    def test_login_without_password(self):
        user = UserFactory(password=None, confirmed_at=datetime.now(UTC))

        response = self.post(url_for("security.login"), {"email": user.email, "password": ""})

        self.assert400(response)
        assert response.json["response"]["field_errors"]["password"] == [
            security_gettext("Password not provided")
        ]

    @pytest.mark.parametrize(
        "values", [{"email": 42}, {"password": 42}, {"password": None}, {"next": 42}]
    )
    def test_login_refuses_a_non_string_value(self, values):
        user = UserFactory(password="password", confirmed_at=datetime.now(UTC))

        response = self.post(
            url_for("security.login"),
            {"email": user.email, "password": "password", **values},
        )

        self.assert400(response)

    @pytest.mark.options(CAPTCHETAT_BASE_URL=None)
    @pytest.mark.parametrize(
        "endpoint, data",
        [
            ("security.forgot_password", {"email": 42}),
            ("security.verify", {"password": 42}),
            ("security.verify", {"password": "password", "next": 42}),
            (
                "security.change_password",
                {"password": 42, "new_password": 42, "new_password_confirm": 42},
            ),
            (
                "security.change_password",
                {
                    "password": 42,
                    "new_password": "Password123",
                    "new_password_confirm": "Password123",
                },
            ),
        ],
    )
    def test_password_forms_refuse_a_non_string_value(self, endpoint, data):
        self.login(UserFactory(password="password", confirmed_at=datetime.now(UTC)))

        self.assert400(self.post(url_for(endpoint), data))

    @pytest.mark.options(
        CAPTCHETAT_BASE_URL="https://captcha.test", CAPTCHETAT_OAUTH_BASE_URL="https://oauth.test"
    )
    @pytest.mark.parametrize("captcha", [{"captcha_code": 42}, {"captcha_uuid": {"a": 1}}])
    def test_a_non_string_captcha_is_not_sent_to_captchetat(self, rmock, captcha):
        rmock.post("https://oauth.test/api/oauth/token", json={"access_token": "token"})
        validation = rmock.post("https://captcha.test/valider-captcha", text="true")

        response = self.post(
            url_for("security.forgot_password"),
            {"email": "jane@example.org", "captcha_code": "42", "captcha_uuid": "uuid", **captcha},
        )

        self.assert400(response)
        assert "captcha_code" in response.json["response"]["field_errors"]
        assert not validation.called

    def test_login_with_a_password_to_rotate(self):
        now = datetime.now(UTC)
        user = UserFactory(password="password", password_rotation_demanded=now, confirmed_at=now)

        response = self.post(
            url_for("security.login"), {"email": user.email, "password": "password"}
        )

        self.assert400(response)
        assert response.json["response"]["field_errors"]["password"] == [
            _("Password must be changed for security reasons")
        ]

    @pytest.mark.parametrize("new_email", [42, "not-an-email", "jane@example.org"])
    def test_change_email_refuses_an_invalid_email(self, new_email):
        self.login(UserFactory(email="jane@example.org", confirmed_at=datetime.now(UTC)))

        with capture_mails() as mails:
            response = self.post(
                url_for("security.change_email"),
                {"new_email": new_email, "new_email_confirm": new_email, "submit": True},
            )

        assert response.status_code < 500
        assert mails == []


@pytest.mark.options(
    CAPTCHETAT_BASE_URL=None,
    SESSION_COOKIE_SECURE=False,
    SESSION_COOKIE_DOMAIN=None,
    SECURITY_FRESHNESS=timedelta(hours=24),
)
class ChangeEmailFreshnessTest(SessionCookieMixin, PytestOnlyAPITestCase):
    def change_email(self, new_email: str):
        return self.post(
            url_for("security.change_email"),
            {"new_email": new_email, "new_email_confirm": new_email, "submit": True},
        )

    def test_change_email_requires_a_fresh_session(self):
        self.sign_in_with_password(signed_in_ago=timedelta(days=2))

        with capture_mails() as mails:
            response = self.change_email("jane2@example.org")

        self.assert401(response)
        assert response.json["response"]["reauth_required"]
        assert mails == []

    def test_change_email_form_requires_a_fresh_session(self):
        # cdata loads the form to know whether to send the user to /verify first.
        self.sign_in_with_password(signed_in_ago=timedelta(days=2))

        response = self.get(
            url_for("security.change_email"), headers={"Accept": "application/json"}
        )

        self.assert401(response)
        assert response.json["response"]["reauth_required"]

    def test_change_email_after_reauthentication(self):
        self.sign_in_with_password(signed_in_ago=timedelta(days=2))
        self.assert200(self.post(url_for("security.verify"), {"password": "password"}))

        with capture_mails() as mails:
            self.assert200(self.change_email("jane2@example.org"))

        assert [mail.recipients for mail in mails] == [["jane2@example.org"]]


class TwoFactorSecurityAPITest(PytestOnlyAPITestCase):
    """Test 2FA requirement enforcement."""

    def test_2fa_routes_requires_authentication(self):
        """Test that 2FA setup, validation and rescue require user to be logged in."""
        response = self.get(url_for("security.two_factor_setup"))
        assert response.status_code == 302
        assert response.location == url_for("security.login")

        response = self.get(url_for("security.two_factor_rescue"))
        assert response.status_code == 302
        assert response.location == url_for("security.login")

        response = self.get(url_for("security.two_factor_token_validation"))
        assert response.status_code == 302
        assert response.location == url_for("security.login")

    @pytest.mark.options(SECURITY_TWO_FACTOR_REQUIRED=False)
    def test_2fa_disabled_by_default(self):
        today = datetime.now(UTC)
        user = UserFactory(password="password123", confirmed_at=today)

        # Should be able to login without 2FA
        response = self.post(
            url_for("security.login"), {"email": user.email, "password": "password123"}
        )
        self.assertStatus(response, 200)
        assert response.json["response"]["tf_required"] is False
        assert "tf_state" not in response.json["response"]

        # Should be None by default (2FA not set up)
        assert user.tf_primary_method is None
        assert user.tf_totp_secret is None

    @pytest.mark.options(SECURITY_TWO_FACTOR_REQUIRED=True)
    def test_2fa_required_by_default(self):
        today = datetime.now(UTC)
        user = UserFactory(password="password123", confirmed_at=today)

        # Should require 2FA setup
        response = self.post(
            url_for("security.login"), {"email": user.email, "password": "password123"}
        )
        self.assertStatus(response, 200)
        assert response.json["response"]["tf_required"] is True
        assert response.json["response"]["tf_state"] == "setup_from_login"

    def test_user_with_2fa_fields_need_to_validate_token(self):
        today = datetime.now(UTC)
        user = UserFactory(
            password="password123",
            confirmed_at=today,
            tf_primary_method="authenticator",
            tf_totp_secret="test_secret",
        )

        # Should require 2FA token validation
        response = self.post(
            url_for("security.login"), {"email": user.email, "password": "password123"}
        )
        assert response.json["response"]["tf_required"] is True
        assert response.json["response"]["tf_state"] == "ready"
        assert response.json["response"]["tf_primary_method"] == "authenticator"

    @pytest.mark.options(CAPTCHETAT_BASE_URL=None, SECURITY_RETURN_GENERIC_RESPONSES=True)
    def test_reset_password(self):
        user = UserFactory(email="jane@example.org", confirmed_at=datetime.now())
        token = generate_reset_password_token(user)

        response = self.post(
            url_for("security.reset_password", token=token),
            {
                "password": "Password123",
                "password_confirm": "Password123",
                "submit": True,
            },
        )
        self.assertStatus(response, 200)

    @pytest.mark.options(
        SECURITY_TWO_FACTOR_REQUIRED=False, SECURITY_TWO_FACTOR_REQUIRED_FOR_ADMIN=True
    )
    def test_sysadmin_requires_2fa_even_when_globally_disabled(self):
        today = datetime.now(UTC)
        admin = AdminFactory(password="password123", confirmed_at=today)

        # Sysadmin should require 2FA even when globally disabled
        response = self.post(
            url_for("security.login"), {"email": admin.email, "password": "password123"}
        )
        self.assertStatus(response, 200)
        assert response.json["response"]["tf_required"] is True
        assert response.json["response"]["tf_state"] == "setup_from_login"

    @pytest.mark.options(
        SECURITY_TWO_FACTOR_REQUIRED=False, SECURITY_TWO_FACTOR_REQUIRED_FOR_ADMIN=True
    )
    def test_regular_user_no_2fa_when_globally_disabled(self):
        today = datetime.now(UTC)
        user = UserFactory(password="password123", confirmed_at=today)

        # Regular user should not require 2FA when globally disabled
        response = self.post(
            url_for("security.login"), {"email": user.email, "password": "password123"}
        )
        self.assertStatus(response, 200)
        assert response.json["response"]["tf_required"] is False
        assert "tf_state" not in response.json["response"]

    @pytest.mark.options(SECURITY_TWO_FACTOR_REQUIRED_FOR_CERTIFIED_ORGS=True)
    def test_certified_org_member_requires_2fa(self):
        user = UserFactory(password="password123", confirmed_at=datetime.now(UTC))
        OrganizationFactory(
            editors=[user],
            badges=[OrganizationBadge(kind=PUBLIC_SERVICE), OrganizationBadge(kind=CERTIFIED)],
        )

        response = self.post(
            url_for("security.login"), {"email": user.email, "password": "password123"}
        )
        self.assertStatus(response, 200)
        assert response.json["response"]["tf_required"] is True
        assert response.json["response"]["tf_state"] == "setup_from_login"

    @pytest.mark.options(SECURITY_TWO_FACTOR_REQUIRED_FOR_CERTIFIED_ORGS=True)
    def test_non_certified_org_member_no_2fa(self):
        user = UserFactory(password="password123", confirmed_at=datetime.now(UTC))
        OrganizationFactory(editors=[user], badges=[OrganizationBadge(kind=PUBLIC_SERVICE)])

        response = self.post(
            url_for("security.login"), {"email": user.email, "password": "password123"}
        )
        self.assertStatus(response, 200)
        assert response.json["response"]["tf_required"] is False

    @pytest.mark.options(SECURITY_TWO_FACTOR_REQUIRED_FOR_CERTIFIED_ORGS=True)
    def test_deleted_certified_org_member_no_2fa(self):
        user = UserFactory(password="password123", confirmed_at=datetime.now(UTC))
        OrganizationFactory(
            editors=[user],
            badges=[OrganizationBadge(kind=CERTIFIED)],
            deleted=datetime.now(UTC),
        )

        response = self.post(
            url_for("security.login"), {"email": user.email, "password": "password123"}
        )
        self.assertStatus(response, 200)
        assert response.json["response"]["tf_required"] is False

    @pytest.mark.options(SECURITY_TWO_FACTOR_REQUIRED_FOR_CERTIFIED_ORGS=False)
    def test_certified_org_member_no_2fa_when_disabled(self):
        user = UserFactory(password="password123", confirmed_at=datetime.now(UTC))
        OrganizationFactory(editors=[user], badges=[OrganizationBadge(kind=CERTIFIED)])

        response = self.post(
            url_for("security.login"), {"email": user.email, "password": "password123"}
        )
        self.assertStatus(response, 200)
        assert response.json["response"]["tf_required"] is False

    @pytest.mark.options(
        SECURITY_TWO_FACTOR_REQUIRED=False, SECURITY_TWO_FACTOR_REQUIRED_FOR_ADMIN=False
    )
    def test_user_with_existing_2fa_needs_validation(self):
        today = datetime.now(UTC)
        user = UserFactory(
            password="password123",
            confirmed_at=today,
            tf_primary_method="authenticator",
            tf_totp_secret="test_secret",
        )

        # Should require 2FA token validation
        response = self.post(
            url_for("security.login"), {"email": user.email, "password": "password123"}
        )
        assert response.json["response"]["tf_required"] is True
        assert response.json["response"]["tf_state"] == "ready"
        assert response.json["response"]["tf_primary_method"] == "authenticator"
