import time

import bcrypt
from boto3.dynamodb.conditions import Key
from django.test import TestCase, Client, modify_settings

from core.dynamodb_service import UsersTable, PasswordResetTokensTable
from core.utils import generate_temp_password, get_local_now

PLATFORM_EMAIL = 'lurnexasolution@gmail.com'
STRONG_RULE = r'^(?=.*[a-z])(?=.*[A-Z])(?=.*\d)(?=.*[@$!%*#?&])[A-Za-z\d@$!%*#?&]{8,}$'


# The policy-acknowledgment gate is not under test here. Without this, a freshly
# created test user inherits org 'lurnexa', which has approved policies they have
# not acknowledged, so the middleware returns the acknowledgment page (200) for
# every request and the real view never runs.
@modify_settings(MIDDLEWARE={'remove': 'auth_custom.middleware.PolicyAcknowledgmentMiddleware'})
class AuthSecurityTests(TestCase):
    """Regression tests for the login backdoor, session revocation and CSRF-safe actions."""

    def setUp(self):
        self.client = Client()
        self.created = []
        self.restore = []

    def tearDown(self):
        for table, key in self.created:
            try:
                table.delete_item(key)
            except Exception:
                pass
        for table, key, item in getattr(self, 'restore', []):
            try:
                table.put_item(item=item)
            except Exception:
                pass

    def make_user(self, user_id, email, password, role='Employee', emp_id=None):
        UsersTable.put_item({
            'UserID': user_id,
            'Email': email,
            'Role': role,
            'PasswordHash': bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode(),
            'EmployeeID': emp_id or f'EMP-{user_id}',
            'IsActive': True,
        })
        self.created.append((UsersTable, {'UserID': user_id}))

    def is_logged_in(self, client):
        # The login page bounces authenticated users to their dashboard
        return client.get('/auth/login/').status_code == 302

    def login(self, client, username, password, **extra):
        return client.post('/auth/login/', {'username': username, 'password': password}, **extra)

    def clear_platform_account(self):
        """A dev database seeded by init_demo_users already holds this account with
        the well-known password, so the assertions below would report a backdoor
        that is really just demo data. Remove it for the test and put it back in
        tearDown."""
        try:
            rows = UsersTable.query(IndexName='EmailIndex',
                                    KeyConditionExpression=Key('Email').eq(PLATFORM_EMAIL))
        except Exception:
            return
        for row in rows or []:
            uid = row.get('UserID')
            if not uid:
                continue
            self.restore.append((UsersTable, {'UserID': uid}, dict(row)))
            try:
                UsersTable.delete_item({'UserID': uid})
            except Exception:
                pass

    def test_platform_admin_default_password_is_not_a_backdoor(self):
        self.clear_platform_account()
        self.login(self.client, PLATFORM_EMAIL, 'Password@123')
        self.assertFalse(self.is_logged_in(self.client))
        # ...and the login attempt must not create the account
        self.assertEqual(UsersTable.query(IndexName='EmailIndex', KeyConditionExpression=Key('Email').eq(PLATFORM_EMAIL)), [])

    def test_platform_admin_password_is_not_reset_by_login(self):
        self.clear_platform_account()
        self.make_user('plat-test', PLATFORM_EMAIL, 'Real-Secret-99!', role='Platform Admin', emp_id='LXP-PLAT-001')
        before = UsersTable.get_item({'UserID': 'plat-test'})['PasswordHash']

        self.login(self.client, PLATFORM_EMAIL, 'Password@123')
        self.assertFalse(self.is_logged_in(self.client))
        self.assertEqual(UsersTable.get_item({'UserID': 'plat-test'})['PasswordHash'], before)

        self.login(self.client, PLATFORM_EMAIL, 'Real-Secret-99!')
        self.assertTrue(self.is_logged_in(self.client))

    def test_logout_revokes_a_copied_session_cookie(self):
        self.make_user('logout-test', 'logout-test@example.com', 'Pass-word-1!')
        self.login(self.client, 'logout-test@example.com', 'Pass-word-1!')
        self.assertTrue(self.is_logged_in(self.client))
        stolen = self.client.cookies['sessionid'].value

        self.client.get('/auth/logout/')

        thief = Client()
        thief.cookies['sessionid'] = stolen
        self.assertFalse(self.is_logged_in(thief))

    def test_logout_revokes_mobile_session_despite_auto_heal(self):
        self.make_user('mobile-test', 'mobile-test@example.com', 'Pass-word-1!')
        mobile = {'HTTP_X_MOBILE_APP': '1'}
        self.login(self.client, 'mobile-test@example.com', 'Pass-word-1!', **mobile)
        stolen = self.client.cookies['sessionid'].value

        self.client.get('/auth/logout/', **mobile)

        thief = Client(**mobile)
        thief.cookies['sessionid'] = stolen
        self.assertFalse(self.is_logged_in(thief))

    def age_session(self, client, seconds):
        """Pretend the user's last activity was `seconds` ago (signed-cookie sessions)."""
        from importlib import import_module
        from django.conf import settings
        store = import_module(settings.SESSION_ENGINE).SessionStore(session_key=client.cookies['sessionid'].value)
        store['last_activity'] = time.time() - seconds
        store.save()
        client.cookies['sessionid'] = store.session_key

    def test_mobile_app_stays_logged_in_after_long_idle(self):
        self.make_user('mobile-idle', 'mobile-idle@example.com', 'Pass-word-1!')
        mobile = {'HTTP_X_MOBILE_APP': '1'}
        self.client.defaults.update(mobile)
        self.login(self.client, 'mobile-idle@example.com', 'Pass-word-1!')
        self.assertGreater(self.client.cookies['sessionid']['max-age'], 10 * 365 * 24 * 3600)

        self.age_session(self.client, 30 * 24 * 3600)  # app unused for a month
        self.assertTrue(self.is_logged_in(self.client))

    def test_session_not_detected_as_app_at_login_is_upgraded(self):
        self.make_user('mobile-late', 'mobile-late@example.com', 'Pass-word-1!')
        self.login(self.client, 'mobile-late@example.com', 'Pass-word-1!')  # looks like a browser
        self.assertEqual(self.client.cookies['sessionid']['max-age'], 1209600)

        # base.html sets this cookie once the page detects it is running inside the app
        self.client.cookies['kyro_mobile_app'] = 'true'
        self.age_session(self.client, 2 * 3600)  # longer than the 1-hour web idle timeout
        self.assertTrue(self.is_logged_in(self.client))
        self.assertGreater(self.client.cookies['sessionid']['max-age'], 10 * 365 * 24 * 3600)

    def test_website_still_times_out_after_an_hour_idle(self):
        self.make_user('web-idle', 'web-idle@example.com', 'Pass-word-1!')
        self.login(self.client, 'web-idle@example.com', 'Pass-word-1!')
        self.age_session(self.client, 2 * 3600)
        self.client.get('/core/employee_dashboard/')  # a normal page triggers the idle check
        self.assertFalse(self.is_logged_in(self.client))

    def test_password_reset_signs_out_existing_sessions(self):
        email = 'reset-test@example.com'
        self.make_user('reset-test', email, 'Pass-word-1!')
        self.login(self.client, email, 'Pass-word-1!')
        self.assertTrue(self.is_logged_in(self.client))

        PasswordResetTokensTable.put_item({'Token': 'reset-tok', 'Email': email, 'Expiry': (get_local_now().replace(year=get_local_now().year + 1)).isoformat()})
        self.created.append((PasswordResetTokensTable, {'Token': 'reset-tok'}))
        time.sleep(1)  # the invalidation cutoff has one-second resolution
        Client().post('/auth/reset-password/reset-tok/', {'password': 'NewPass2!x', 'confirm_password': 'NewPass2!x'})

        self.assertFalse(self.is_logged_in(self.client))

    def test_state_changing_actions_reject_get(self):
        self.make_user('get-test', 'get-test@example.com', 'Pass-word-1!', role='HR ADMIN')
        self.login(self.client, 'get-test@example.com', 'Pass-word-1!')
        for url in [
            '/leave/approve/EMP1/2026-01-01/',
            '/leave/reject/EMP1/2026-01-01/',
            '/leave/holidays/delete/H1/',
            '/workflows/expenses/approve/EMP1/R1/',
            '/workflows/expenses/reject/EMP1/R1/',
            '/workflows/expenses/pay/EMP1/R1/',
            '/workflows/resignation/process/EMP1/approve/',
            '/workflows/resignation/delete/EMP1/',
            '/workflows/terminations/EMP1/revoke/',
            '/workflows/wfh/approve/EMP1/R1/',
            '/workflows/wfh/reject/EMP1/R1/',
            '/employees/toggle-active/EMP1/',
            '/employees/move-to-ex/EMP1/',
            '/core/notifications/delete/2026-01-01T00:00:00/',
        ]:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 405)

    def test_generated_temp_passwords_are_strong_and_unique(self):
        passwords = {generate_temp_password() for _ in range(50)}
        self.assertEqual(len(passwords), 50)
        for pw in passwords:
            self.assertRegex(pw, STRONG_RULE)
