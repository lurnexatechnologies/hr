"""Multi-tenant isolation regression tests (two organizations sharing the same tables)."""
import bcrypt
from django.test import TestCase, Client, modify_settings

from core.dynamodb_service import UsersTable, EmployeesTable, OrganizationsTable
from core.utils import email_in_use

PASSWORD = 'Pass-word-1!'


# The policy-acknowledgment gate is not under test here. Without this, a freshly
# created test user inherits org 'lurnexa', which has approved policies they have
# not acknowledged, so the middleware returns the acknowledgment page (200) for
# every request and the real view never runs.
@modify_settings(MIDDLEWARE={'remove': 'auth_custom.middleware.PolicyAcknowledgmentMiddleware'})
class MultiTenantTests(TestCase):
    def setUp(self):
        self.created = []
        for org_id in ('ORG-A', 'ORG-B'):
            OrganizationsTable.put_item({'OrgID': org_id, 'Name': f'Company {org_id}', 'Plan': 'professional'})
            self.created.append((OrganizationsTable, {'OrgID': org_id}))
        self.make_account('hr-a', 'hr@a.example', 'ORG-A', 'A-HR-1', role='HR ADMIN')
        self.make_account('hr-b', 'hr@b.example', 'ORG-B', 'B-HR-1', role='HR ADMIN')
        # Org A's employee whose ID org B will try to reuse
        EmployeesTable.put_item({'EmployeeID': 'EMP001', 'OrgID': 'ORG-A', 'FirstName': 'Asha', 'Email': 'asha@a.example'})
        self.created.append((EmployeesTable, {'EmployeeID': 'EMP001'}))

    def tearDown(self):
        for table, key in self.created:
            try:
                table._get_table().delete_item(Key=key)
            except Exception:
                pass

    def make_account(self, user_id, email, org_id, emp_id, role='Employee', password=PASSWORD):
        UsersTable.put_item({
            'UserID': user_id, 'Email': email, 'Role': role, 'OrgID': org_id, 'EmployeeID': emp_id,
            'IsActive': True, 'PasswordHash': bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode(),
        })
        EmployeesTable.put_item({'EmployeeID': emp_id, 'UserID': user_id, 'Email': email, 'OrgID': org_id,
                                 'FirstName': user_id, 'OnboardingStatus': 'Approved', 'IsActive': True})
        self.created += [(UsersTable, {'UserID': user_id}), (EmployeesTable, {'EmployeeID': emp_id})]

    def client_for(self, username, password=PASSWORD):
        c = Client()
        c.post('/auth/login/', {'username': username, 'password': password})
        return c

    def test_other_org_cannot_reuse_an_employee_id(self):
        hr_b = self.client_for('hr@b.example')
        resp = hr_b.post('/employees/add/', {
            'first_name': 'Bob', 'last_name': 'B', 'email': 'bob@b.example', 'employee_id': 'EMP001',
            'aadhar_number': '123412341234', 'role': 'Employee',
        }, follow=True)
        self.assertIn('already exists', ' '.join(m.message for m in resp.context['messages']))
        original = EmployeesTable.get_item_unscoped({'EmployeeID': 'EMP001'})
        self.assertEqual((original['OrgID'], original['FirstName']), ('ORG-A', 'Asha'))

    def test_writes_cannot_overwrite_another_orgs_record(self):
        from botocore.exceptions import ClientError
        from core.middleware import _thread_locals
        hr_b = self.client_for('hr@b.example')
        request = hr_b.get('/auth/login/').wsgi_request  # a request authenticated as org B's HR
        _thread_locals.request = request
        try:
            with self.assertRaises(ClientError):
                EmployeesTable.put_item({'EmployeeID': 'EMP001', 'FirstName': 'Hijack'})
        finally:
            del _thread_locals.request
        self.assertEqual(EmployeesTable.get_item_unscoped({'EmployeeID': 'EMP001'})['FirstName'], 'Asha')

    def test_user_without_org_is_not_attached_to_a_random_org(self):
        self.make_account('no-org', 'noorg@example.com', None, 'NOORG-1')
        UsersTable._get_table().update_item(Key={'UserID': 'no-org'}, UpdateExpression='REMOVE OrgID')
        EmployeesTable._get_table().update_item(Key={'EmployeeID': 'NOORG-1'}, UpdateExpression='REMOVE OrgID')
        self.client_for('noorg@example.com').get('/core/employee_dashboard/')
        self.assertIsNone(UsersTable.get_item({'UserID': 'no-org'}).get('OrgID'))

    def test_unknown_org_does_not_borrow_another_orgs_context(self):
        self.make_account('ghost', 'ghost@example.com', 'ORG-GHOST', 'GHOST-1')
        request = self.client_for('ghost@example.com').get('/auth/login/').wsgi_request
        self.assertEqual(request.user.org_id, 'ORG-GHOST')
        self.assertFalse(request.user.org)

    def test_login_picks_the_account_whose_password_matches(self):
        # Legacy duplicate: same email in both orgs with different passwords
        self.make_account('dup-a', 'dup@example.com', 'ORG-A', 'A-DUP', password='Alpha-pass-1!')
        self.make_account('dup-b', 'dup@example.com', 'ORG-B', 'B-DUP', password='Bravo-pass-1!')
        for password, org in (('Alpha-pass-1!', 'ORG-A'), ('Bravo-pass-1!', 'ORG-B')):
            request = self.client_for('dup@example.com', password).get('/auth/login/').wsgi_request
            with self.subTest(org=org):
                self.assertEqual(getattr(request.user, 'org_id', None), org)

    def test_email_uniqueness_is_global_and_case_insensitive(self):
        self.assertTrue(email_in_use('HR@A.example'))
        self.assertTrue(email_in_use('hr@b.example'))
        self.assertFalse(email_in_use('nobody@example.com'))
