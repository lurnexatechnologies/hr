"""End-to-end tests for expense claims and their approval chain.

They run against DynamoDB Local like the rest of the suite (see core/tests_workflows.py).
"""
import uuid

import bcrypt
from boto3.dynamodb.conditions import Key
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, Client, modify_settings

from core.dynamodb_service import UsersTable, EmployeesTable, OrganizationsTable, ReportingHierarchyTable, ExpensesTable

PASSWORD = 'Pass-word-1!'
ORG = 'T-EXP-ORG'


def _invalidate_org_cache():
    try:
        from auth_custom.middleware import invalidate_org_cache
        invalidate_org_cache()
    except Exception:
        pass


@modify_settings(MIDDLEWARE={'remove': 'auth_custom.middleware.PolicyAcknowledgmentMiddleware'})
class ExpenseWorkflowTests(TestCase):
    # Mirrors a real org: Custom plan with expenses ticked as an add-on, and the
    # default one-step chains (Employee -> Manager, Manager -> HR, HR -> Super admin)
    ORG_RECORD = {
        'OrgID': ORG, 'Name': 'Expense Test Org', 'Plan': 'custom', 'Status': 'active',
        'CustomFeatures': ['ess_portal', 'expense_management'],
        'WorkflowRules': {'expense_claim': {'Employee': ['Manager'], 'Manager': ['HR ADMIN'],
                                            'HR ADMIN': ['Super admin'], 'Super admin': []}},
    }

    def setUp(self):
        _invalidate_org_cache()
        self.created = []
        OrganizationsTable.put_item(dict(self.ORG_RECORD))
        self.created.append((OrganizationsTable, {'OrgID': ORG}))
        self.accounts = {}
        for key, emp_id, role in [
            ('sa', 'TX-SA', 'Super admin'),
            ('hr', 'TX-HR', 'HR ADMIN'),
            ('mgr', 'TX-M1', 'Manager'),
            ('emp', 'TX-E1', 'Employee'),
            ('nurse', 'TX-N1', 'ICU / Ward Nurse'),
        ]:
            self.make_account(key, emp_id, role)
        for emp in ('TX-E1', 'TX-N1'):
            ReportingHierarchyTable.put_item({'ManagerID': 'TX-M1', 'EmployeeID': emp, 'OrgID': ORG})
            self.created.append((ReportingHierarchyTable, {'ManagerID': 'TX-M1', 'EmployeeID': emp}))

    def tearDown(self):
        _invalidate_org_cache()
        for acc in self.accounts.values():
            for claim in ExpensesTable._get_table().query(KeyConditionExpression=Key('EmployeeID').eq(acc['emp_id'])).get('Items', []):
                ExpensesTable._get_table().delete_item(Key={'EmployeeID': acc['emp_id'], 'RequestID': claim['RequestID']})
        for table, key in self.created:
            try:
                table._get_table().delete_item(Key=key)
            except Exception:
                pass

    def make_account(self, key, emp_id, role):
        user_id = f'{key}-{uuid.uuid4().hex[:6]}'
        email = f'{key}-exp@t.test'
        UsersTable.put_item({'UserID': user_id, 'Email': email, 'Role': role, 'OrgID': ORG, 'EmployeeID': emp_id,
                             'IsActive': True, 'PasswordHash': bcrypt.hashpw(PASSWORD.encode(), bcrypt.gensalt()).decode()})
        EmployeesTable.put_item({'EmployeeID': emp_id, 'UserID': user_id, 'Email': email, 'OrgID': ORG,
                                 'FirstName': key.title(), 'LastName': 'Tester', 'Department': 'Eng',
                                 'OnboardingStatus': 'Approved', 'IsActive': True})
        self.created += [(UsersTable, {'UserID': user_id}), (EmployeesTable, {'EmployeeID': emp_id})]
        self.accounts[key] = {'email': email, 'user_id': user_id, 'emp_id': emp_id}

    def login(self, key):
        c = Client()
        c.post('/auth/login/', {'username': self.accounts[key]['email'], 'password': PASSWORD})
        return c

    def submit(self, key, amount='250'):
        resp = self.login(key).post('/workflows/expenses/', {
            'amount': amount, 'category': 'Transportation', 'description': 'cab to client',
            'receipt': SimpleUploadedFile('receipt.png', b'\x89PNG\r\n\x1a\n' + b'0' * 64, content_type='image/png'),
        }, follow=True)
        claims = ExpensesTable._get_table().query(
            KeyConditionExpression=Key('EmployeeID').eq(self.accounts[key]['emp_id'])).get('Items', [])
        self.assertEqual(len(claims), 1, f"claim was not saved: {[str(m) for m in resp.context['messages']] if resp.context else resp.status_code}")
        return claims[0]

    def claim(self, emp_id, req_id):
        return ExpensesTable._get_table().get_item(Key={'EmployeeID': emp_id, 'RequestID': req_id}).get('Item')

    def pending_ids(self, key):
        resp = self.login(key).get('/workflows/expenses/approvals/')
        self.assertEqual(resp.status_code, 200)
        return [e['RequestID'] for e in resp.context['pending_expenses']]

    def test_pages_open(self):
        for key in ('emp', 'nurse', 'mgr', 'hr'):
            resp = self.login(key).get('/workflows/expenses/')
            self.assertEqual(resp.status_code, 200, key)
            self.assertTemplateUsed(resp, 'workflows/expenses.html')
        for key in ('mgr', 'hr', 'sa'):
            resp = self.login(key).get('/workflows/expenses/approvals/')
            self.assertEqual(resp.status_code, 200, key)
            self.assertTemplateUsed(resp, 'workflows/expense_approvals.html')

    def test_employee_claim_is_approved_by_manager(self):
        claim = self.submit('emp')
        self.assertEqual(claim['Status'], 'Pending Manager Approval')
        self.assertEqual(claim['ApproverID'], 'TX-M1')
        self.assertIn(claim['RequestID'], self.pending_ids('mgr'))
        self.login('mgr').post(f"/workflows/expenses/approve/TX-E1/{claim['RequestID']}/", follow=True)
        self.assertEqual(self.claim('TX-E1', claim['RequestID'])['Status'], 'Approved')

    def test_custom_role_claim_is_approved_by_manager(self):
        claim = self.submit('nurse')
        self.assertEqual(claim['ApproverID'], 'TX-M1')
        self.login('mgr').post(f"/workflows/expenses/approve/TX-N1/{claim['RequestID']}/", follow=True)
        self.assertEqual(self.claim('TX-N1', claim['RequestID'])['Status'], 'Approved')

    def test_manager_claim_is_approved_by_hr(self):
        claim = self.submit('mgr')
        self.assertEqual(claim['Status'], 'Pending HR ADMIN Approval')
        self.assertIn(claim['RequestID'], self.pending_ids('hr'))
        self.login('hr').post(f"/workflows/expenses/approve/TX-M1/{claim['RequestID']}/", follow=True)
        self.assertEqual(self.claim('TX-M1', claim['RequestID'])['Status'], 'Approved')

    def test_hr_claim_is_approved_by_super_admin(self):
        claim = self.submit('hr')
        self.assertEqual(claim['Status'], 'Pending Super admin Approval')
        self.assertEqual(claim['ApproverID'], 'TX-SA')
        self.assertIn(claim['RequestID'], self.pending_ids('sa'))
        self.login('sa').post(f"/workflows/expenses/approve/TX-HR/{claim['RequestID']}/", follow=True)
        self.assertEqual(self.claim('TX-HR', claim['RequestID'])['Status'], 'Approved')

    def test_reject_and_pay(self):
        claim = self.submit('emp')
        self.login('mgr').post(f"/workflows/expenses/reject/TX-E1/{claim['RequestID']}/", follow=True)
        self.assertEqual(self.claim('TX-E1', claim['RequestID'])['Status'], 'Rejected')
        claim = self.claim('TX-E1', claim['RequestID'])
        ExpensesTable._get_table().delete_item(Key={'EmployeeID': 'TX-E1', 'RequestID': claim['RequestID']})
        claim = self.submit('emp')
        self.login('mgr').post(f"/workflows/expenses/approve/TX-E1/{claim['RequestID']}/", follow=True)
        self.login('hr').post(f"/workflows/expenses/pay/TX-E1/{claim['RequestID']}/", follow=True)
        self.assertEqual(self.claim('TX-E1', claim['RequestID']).get('PaymentStatus'), 'Paid')
