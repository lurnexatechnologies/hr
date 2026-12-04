"""End-to-end tests for the employer-initiated termination workflow.

They run against DynamoDB Local like the rest of the suite (see core/tests_workflows.py).
"""
import datetime
import uuid

import bcrypt
from boto3.dynamodb.conditions import Attr, Key
from django.core.files.storage import default_storage
from django.test import TestCase, Client, modify_settings

from core.dynamodb_service import (UsersTable, EmployeesTable, OrganizationsTable, ReportingHierarchyTable,
                                   ResignationsTable, LeaveRequestsTable, EmployeeLettersTable, NotificationsTable)

PASSWORD = 'Pass-word-1!'
ORG = 'T-TERM-ORG'


def days_from_today(n):
    return (datetime.date.today() + datetime.timedelta(days=n)).isoformat()


def _invalidate_org_cache():
    try:
        from auth_custom.middleware import invalidate_org_cache
        invalidate_org_cache()
    except Exception:
        pass


@modify_settings(MIDDLEWARE={'remove': 'auth_custom.middleware.PolicyAcknowledgmentMiddleware'})
class TerminationWorkflowTests(TestCase):
    def setUp(self):
        _invalidate_org_cache()
        self.created = []
        OrganizationsTable.put_item({'OrgID': ORG, 'Name': 'Termination Test Org', 'Plan': 'professional', 'Status': 'active'})
        self.created.append((OrganizationsTable, {'OrgID': ORG}))
        self.accounts = {}
        for key, emp_id, role in [
            ('sa', 'TT-SA', 'Super admin'),
            ('hr', 'TT-HR', 'HR ADMIN'),
            ('hr2', 'TT-HR2', 'HR ADMIN'),
            ('mgr', 'TT-M1', 'Manager'),
            ('mgr2', 'TT-M2', 'Manager'),
            ('emp', 'TT-E1', 'Employee'),
        ]:
            self.make_account(key, emp_id, role)
        self.link('TT-M1', 'TT-E1')

    def tearDown(self):
        _invalidate_org_cache()
        emp_ids = [a['emp_id'] for a in self.accounts.values()]
        for emp_id in emp_ids:
            for letter in EmployeeLettersTable._get_table().query(KeyConditionExpression=Key('EmployeeID').eq(emp_id)).get('Items', []):
                try:
                    default_storage.delete(letter['FilePath'])
                except Exception:
                    pass
                EmployeeLettersTable._get_table().delete_item(Key={'EmployeeID': emp_id, 'LetterID': letter['LetterID']})
            for n in NotificationsTable._get_table().query(KeyConditionExpression=Key('EmployeeID').eq(emp_id)).get('Items', []):
                NotificationsTable._get_table().delete_item(Key={'EmployeeID': emp_id, 'Timestamp': n['Timestamp']})
            for leave in LeaveRequestsTable._get_table().query(KeyConditionExpression=Key('EmployeeID').eq(emp_id)).get('Items', []):
                LeaveRequestsTable._get_table().delete_item(Key={'EmployeeID': emp_id, 'LeaveDate': leave['LeaveDate']})
            ResignationsTable._get_table().delete_item(Key={'EmployeeID': emp_id})
        hierarchy = ReportingHierarchyTable._get_table()
        for link in hierarchy.scan(FilterExpression=Attr('EmployeeID').is_in(emp_ids) | Attr('ManagerID').is_in(emp_ids)).get('Items', []):
            hierarchy.delete_item(Key={'ManagerID': link['ManagerID'], 'EmployeeID': link['EmployeeID']})
        for table, key in self.created:
            try:
                table._get_table().delete_item(Key=key)
            except Exception:
                pass

    # --- helpers ---
    def make_account(self, key, emp_id, role):
        user_id = f'tt-{key}-{uuid.uuid4().hex[:6]}'
        email = f'{key}@term.test'
        UsersTable.put_item({'UserID': user_id, 'Email': email, 'Role': role, 'OrgID': ORG, 'EmployeeID': emp_id,
                             'IsActive': True, 'PasswordHash': bcrypt.hashpw(PASSWORD.encode(), bcrypt.gensalt()).decode()})
        EmployeesTable.put_item({'EmployeeID': emp_id, 'UserID': user_id, 'Email': email, 'OrgID': ORG,
                                 'FirstName': key.title(), 'LastName': 'Tester', 'Department': 'Eng',
                                 'Designation': role, 'JoinedDate': days_from_today(-400),
                                 'OnboardingStatus': 'Approved', 'IsActive': True, 'EmploymentType': 'Permanent'})
        self.created += [(UsersTable, {'UserID': user_id}), (EmployeesTable, {'EmployeeID': emp_id})]
        self.accounts[key] = {'email': email, 'user_id': user_id, 'emp_id': emp_id}

    def link(self, manager_id, emp_id):
        ReportingHierarchyTable.put_item({'ManagerID': manager_id, 'EmployeeID': emp_id, 'Department': 'Eng', 'OrgID': ORG})

    def login(self, key):
        c = Client()
        c.post('/auth/login/', {'username': self.accounts[key]['email'], 'password': PASSWORD})
        return c

    def terminate(self, actor, emp_id, client=None, **overrides):
        data = {'termination_type': 'Misconduct', 'grounds': 'Repeated breaches of the code of conduct.',
                'lwd': days_from_today(14), 'notice_handling': 'Notice Period Served',
                'eligible_for_rehire': 'no', 'confirm': 'on'}
        data.update(overrides)
        return (client or self.login(actor)).post(f'/workflows/terminations/{emp_id}/terminate/', data)

    def employee(self, emp_id):
        return EmployeesTable.get_item_unscoped({'EmployeeID': emp_id})

    def user(self, key):
        return UsersTable.get_item_unscoped({'UserID': self.accounts[key]['user_id']})

    def exit_record(self, emp_id):
        return ResignationsTable.get_item_unscoped({'EmployeeID': emp_id})

    # --- terminating ---
    def test_termination_with_notice_keeps_access_until_lwd(self):
        lwd = days_from_today(14)
        self.terminate('hr', 'TT-E1', lwd=lwd)

        record = self.exit_record('TT-E1')
        self.assertEqual(record.get('ExitType'), 'Termination')
        self.assertEqual(record.get('Status'), 'Terminated')
        self.assertEqual(record.get('LastWorkingDay'), lwd)
        self.assertEqual(record.get('ProcessedBy'), 'TT-HR')
        emp = self.employee('TT-E1')
        self.assertEqual(emp.get('OnboardingStatus'), 'Terminated')
        self.assertEqual(emp.get('LastWorkingDate'), lwd)
        self.assertTrue(self.user('emp').get('IsActive'), "access continues through the notice period")

        letters = EmployeeLettersTable._get_table().query(KeyConditionExpression=Key('EmployeeID').eq('TT-E1'))['Items']
        self.assertEqual([l['LetterType'] for l in letters], ['Termination Letter'])
        notes = NotificationsTable._get_table().query(KeyConditionExpression=Key('EmployeeID').eq('TT-E1'))['Items']
        self.assertIn('Employment Terminated', [n.get('Title') for n in notes])

        # The employee still gets in, sees the notice, and cannot file a resignation on top of it
        emp_client = self.login('emp')
        page = emp_client.get('/workflows/resignation/')
        self.assertContains(page, 'Employment Terminated')
        self.assertContains(page, 'Repeated breaches of the code of conduct.')
        emp_client.post('/workflows/resignation/', {'reason': 'Other', 'lwd': days_from_today(30), 'comments': 'x'})
        self.assertEqual(self.exit_record('TT-E1').get('Status'), 'Terminated')

    def test_internal_notes_are_not_shown_to_the_employee(self):
        self.terminate('hr', 'TT-E1', internal_notes='Legal reviewed: settlement offer pending')
        self.assertEqual(self.exit_record('TT-E1').get('InternalNotes'), 'Legal reviewed: settlement offer pending')
        self.assertNotContains(self.login('emp').get('/workflows/resignation/'), 'settlement offer pending')

    def test_immediate_revocation_blocks_login(self):
        self.terminate('hr', 'TT-E1', revoke_access_now='on')
        self.assertFalse(self.user('emp').get('IsActive'))
        self.assertFalse(self.employee('TT-E1').get('IsActive'))
        self.assertEqual(self.exit_record('TT-E1').get('AccessRevokedImmediately'), True)
        response = self.login('emp').get('/workflows/resignation/')
        self.assertEqual(response.status_code, 302)
        self.assertIn('login', response.url)

    def test_past_lwd_moves_employee_to_ex_directory(self):
        self.terminate('hr', 'TT-E1', lwd=days_from_today(-3), termination_type='Absconding / Job Abandonment')
        self.assertFalse(self.user('emp').get('IsActive'), "a past LWD revokes access at once")

        hr = self.login('hr')
        active = hr.get('/employees/')
        self.assertNotIn('TT-E1', [e['EmployeeID'] for e in active.context['employees']])
        ex = hr.get('/employees/ex-employees/')
        ex_rows = {e['EmployeeID']: e for e in ex.context['employees']}
        self.assertIn('TT-E1', ex_rows)
        self.assertEqual(ex_rows['TT-E1'].get('ExitLabel'), 'Terminated')

    def test_terminating_a_manager_reassigns_their_reports(self):
        self.terminate('hr', 'TT-M1', reassign_to='TT-M2')
        self.assertIsNotNone(ReportingHierarchyTable.get_item_unscoped({'ManagerID': 'TT-M2', 'EmployeeID': 'TT-E1'}))
        self.assertIsNone(ReportingHierarchyTable.get_item_unscoped({'ManagerID': 'TT-M1', 'EmployeeID': 'TT-E1'}))

    def test_pending_leave_after_lwd_is_closed(self):
        lwd = days_from_today(10)
        before, after = days_from_today(5), days_from_today(20)
        for day in (before, after):
            LeaveRequestsTable.put_item({'EmployeeID': 'TT-E1', 'LeaveDate': day, 'OrgID': ORG, 'Status': 'Pending Manager Approval',
                                         'Type': 'Casual Leave (CL)', 'DaysCount': '1'})
        self.terminate('hr', 'TT-E1', lwd=lwd)
        self.assertEqual(LeaveRequestsTable.get_item_unscoped({'EmployeeID': 'TT-E1', 'LeaveDate': after}).get('Status'), 'Rejected')
        self.assertEqual(LeaveRequestsTable.get_item_unscoped({'EmployeeID': 'TT-E1', 'LeaveDate': before}).get('Status'), 'Pending Manager Approval')

    def test_form_requires_confirmation_and_grounds(self):
        self.terminate('hr', 'TT-E1', confirm='')
        self.terminate('hr', 'TT-E1', grounds='   ')
        self.assertIsNone(self.exit_record('TT-E1'))
        self.assertEqual(self.employee('TT-E1').get('OnboardingStatus'), 'Approved')

    def test_lwd_cannot_precede_joining_date(self):
        self.terminate('hr', 'TT-E1', lwd=days_from_today(-500))
        self.assertIsNone(self.exit_record('TT-E1'))

    # --- who may terminate whom ---
    def test_hr_cannot_terminate_another_hr_admin_but_super_admin_can(self):
        self.terminate('hr', 'TT-HR2')
        self.assertIsNone(self.exit_record('TT-HR2'))
        self.terminate('sa', 'TT-HR2')
        self.assertEqual(self.exit_record('TT-HR2').get('Status'), 'Terminated')

    def test_hr_cannot_terminate_themselves_or_a_super_admin(self):
        self.terminate('hr', 'TT-HR')
        self.terminate('hr', 'TT-SA')
        self.assertIsNone(self.exit_record('TT-HR'))
        self.assertIsNone(self.exit_record('TT-SA'))

    def test_managers_and_employees_cannot_terminate(self):
        for actor in ('mgr', 'emp'):
            response = self.terminate(actor, 'TT-M2')
            self.assertEqual(response.status_code, 302)
            self.assertNotIn('/workflows/terminations/', response.url)
        self.assertIsNone(self.exit_record('TT-M2'))

    def test_cannot_terminate_twice(self):
        self.terminate('hr', 'TT-E1', lwd=days_from_today(14))
        self.terminate('hr', 'TT-E1', lwd=days_from_today(2), termination_type='Other')
        self.assertEqual(self.exit_record('TT-E1').get('TerminationType'), 'Misconduct')

    # --- revoking ---
    def test_revoke_reinstates_the_employee(self):
        hr = self.login('hr')
        self.terminate('hr', 'TT-E1', client=hr, revoke_access_now='on')
        hr.post('/workflows/terminations/TT-E1/revoke/')

        self.assertEqual(self.exit_record('TT-E1').get('Status'), 'Termination Revoked')
        emp = self.employee('TT-E1')
        self.assertEqual(emp.get('OnboardingStatus'), 'Approved')
        self.assertIsNone(emp.get('LastWorkingDate'))
        self.assertNotIn('ExitType', emp)
        self.assertTrue(self.user('emp').get('IsActive'))
        self.assertContains(self.login('emp').get('/workflows/resignation/'), 'Notice of Resignation')

    def test_revoke_restores_the_resignation_it_replaced(self):
        resignation_lwd = days_from_today(40)
        ResignationsTable.put_item({'EmployeeID': 'TT-E1', 'OrgID': ORG, 'Status': 'Accepted Resignation',
                                    'Reason': 'Relocation', 'LastWorkingDay': resignation_lwd, 'SubmittedOn': days_from_today(-5)})
        EmployeesTable._get_table().update_item(
            Key={'EmployeeID': 'TT-E1'}, UpdateExpression="SET OnboardingStatus = :s, LastWorkingDate = :l",
            ExpressionAttributeValues={':s': 'Accepted Resignation', ':l': resignation_lwd})

        hr = self.login('hr')
        self.terminate('hr', 'TT-E1', client=hr, lwd=days_from_today(7))
        self.assertEqual(self.exit_record('TT-E1').get('SupersededResignation', {}).get('Reason'), 'Relocation')
        hr.post('/workflows/terminations/TT-E1/revoke/')

        record = self.exit_record('TT-E1')
        self.assertEqual(record.get('Status'), 'Accepted Resignation')
        self.assertEqual(record.get('LastWorkingDay'), resignation_lwd)
        self.assertEqual(record.get('RevokedTermination', {}).get('TerminationType'), 'Misconduct')
        emp = self.employee('TT-E1')
        self.assertEqual(emp.get('OnboardingStatus'), 'Accepted Resignation')
        self.assertEqual(emp.get('LastWorkingDate'), resignation_lwd)

    def test_reactivating_from_the_directory_closes_the_termination(self):
        hr = self.login('hr')
        self.terminate('hr', 'TT-E1', client=hr, revoke_access_now='on')
        hr.post('/employees/toggle-active/TT-E1/')
        self.assertEqual(self.exit_record('TT-E1').get('Status'), 'Termination Revoked')
        self.assertEqual(self.employee('TT-E1').get('OnboardingStatus'), 'Approved')

    # --- interaction with resignations ---
    def test_resignation_review_cannot_overwrite_a_termination(self):
        hr = self.login('hr')
        self.terminate('hr', 'TT-E1', client=hr)
        hr.post('/workflows/resignation/process/TT-E1/approve/')
        self.assertEqual(self.exit_record('TT-E1').get('Status'), 'Terminated')

        approvals = hr.get('/workflows/resignation/approvals/')
        listed = [r['EmployeeID'] for r in approvals.context['processed_resignations']]
        listed += [r['EmployeeID'] for r in approvals.context['pending_resignations']]
        self.assertNotIn('TT-E1', listed)

    def test_register_lists_terminations(self):
        hr = self.login('hr')
        self.terminate('hr', 'TT-E1', client=hr)
        page = hr.get('/workflows/terminations/')
        rows = list(page.context['terminations'])
        self.assertEqual([r['EmployeeID'] for r in rows], ['TT-E1'])
        self.assertEqual(rows[0]['Phase'], 'Serving Notice')
        self.assertNotIn('TT-E1', [e['EmployeeID'] for e in page.context['eligible_employees']])
        self.assertEqual(hr.get('/workflows/terminations/TT-E1/letter/').status_code, 200)

    def test_final_settlement_is_due_two_working_days_after_exit_and_can_be_paid(self):
        hr = self.login('hr')
        self.terminate('hr', 'TT-E1', client=hr, notice_handling='Pay in Lieu of Notice')
        session = hr.session
        session['payroll_authenticated'] = True
        session.save()
        # Signed-cookie sessions live in the cookie itself, so hand the client the re-signed one
        from django.conf import settings
        hr.cookies[settings.SESSION_COOKIE_NAME] = session.session_key

        listing = hr.get('/payroll/settlements/')
        self.assertEqual(listing.status_code, 200)
        row = next(r for r in listing.context['settlements'] if r['EmployeeID'] == 'TT-E1')
        self.assertEqual(row['Status'], 'Not started')
        self.assertGreater(row['DueDate'], row['LastWorkingDay'])

        detail = hr.get('/payroll/settlements/TT-E1/')
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.context['inputs']['notice_pay_days'], 30)

        hr.post('/payroll/settlements/TT-E1/', {'action': 'mark_paid', 'days_payable': '10', 'leave_days': '0',
                                                'notice_pay_days': '30', 'notice_recovery_days': '0',
                                                'other_earnings': '0', 'other_deductions': '0',
                                                'paid_on': days_from_today(0), 'payment_reference': 'UTR123'})
        settlement = self.exit_record('TT-E1').get('Settlement')
        self.assertEqual(settlement.get('Status'), 'Paid')
        self.assertEqual(settlement.get('PaymentReference'), 'UTR123')
        notes = NotificationsTable._get_table().query(KeyConditionExpression=Key('EmployeeID').eq('TT-E1'))['Items']
        self.assertIn('Full and Final Settlement Paid', [n.get('Title') for n in notes])

        # A paid settlement is locked, and the leaver drops out of the monthly payroll run
        hr.post('/payroll/settlements/TT-E1/', {'action': 'save', 'days_payable': '99'})
        self.assertEqual(self.exit_record('TT-E1')['Settlement']['Status'], 'Paid')
        self.assertEqual(hr.get('/payroll/arrears/').status_code, 200)
        run = hr.get('/payroll/manage/')
        self.assertNotIn('TT-E1', [item['employee']['EmployeeID'] for item in run.context['payroll_data'].paginator.object_list])
