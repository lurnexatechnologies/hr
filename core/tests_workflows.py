"""Regression tests for approval permissions, payroll access and device APIs.

Each test here corresponds to a bug found during end-to-end testing of the full
organization lifecycle (create org -> staff -> attendance/leave/expenses -> payroll).
"""
import datetime
import json
import uuid
from decimal import Decimal

import bcrypt
from boto3.dynamodb.conditions import Key
from django.test import TestCase, Client, modify_settings

from core.dynamodb_service import (UsersTable, EmployeesTable, OrganizationsTable, ReportingHierarchyTable,
                                   LeaveRequestsTable, ExpensesTable, PayslipsTable, AttendanceTable, SettingsTable)

PASSWORD = 'Pass-word-1!'
ORG = 'T-ORG'


def next_weekday(days_ahead):
    d = datetime.date.today() + datetime.timedelta(days=days_ahead)
    while d.weekday() >= 5:
        d += datetime.timedelta(days=1)
    return d


# The policy-acknowledgment gate is not under test here. Without this, a freshly
# created test user inherits org 'lurnexa', which has approved policies they have
# not acknowledged, so the middleware returns the acknowledgment page (200) for
# every request and the real view never runs.
@modify_settings(MIDDLEWARE={'remove': 'auth_custom.middleware.PolicyAcknowledgmentMiddleware'})
def _invalidate_org_cache():
    try:
        from auth_custom.middleware import invalidate_org_cache
        invalidate_org_cache()
    except Exception:
        pass


class WorkflowSecurityTests(TestCase):
    def setUp(self):
        self.created = []
        # The org is rewritten fresh below, but auth_custom.middleware memoises orgs,
        # so without dropping that cache a test inherits the previous one's org -
        # notably PayrollManagerUserID, set by the designated-manager test and never
        # cleared. That made the vault-lockout test pass or fail depending on cache
        # timing rather than on the behaviour it asserts.
        _invalidate_org_cache()
        OrganizationsTable.put_item({
            'OrgID': ORG, 'Name': 'Test Org', 'Plan': 'professional', 'Status': 'active',
            'LeavePolicies': {'Permanent': {'SL_Limit': 12, 'CL_Limit': 12, 'PL_Limit': 12,
                                            'AllowedTypes': ['Casual Leave (CL)', 'Sick Leave (SL)', 'Unpaid Leave']}},
        })
        self.created.append((OrganizationsTable, {'OrgID': ORG}))
        self.accounts = {}
        for key, email, emp_id, role in [
            ('hr', 'hr@t.test', 'T-HR', 'HR ADMIN'),
            ('mgr', 'mgr@t.test', 'T-M1', 'Manager'),
            ('other_mgr', 'mgr2@t.test', 'T-M2', 'Manager'),
            ('emp', 'emp@t.test', 'T-E1', 'Employee'),
        ]:
            self.make_account(key, email, emp_id, role)
        ReportingHierarchyTable.put_item({'ManagerID': 'T-M1', 'EmployeeID': 'T-E1', 'Department': 'Eng', 'OrgID': ORG})
        self.created.append((ReportingHierarchyTable, {'ManagerID': 'T-M1', 'EmployeeID': 'T-E1'}))

    def tearDown(self):
        _invalidate_org_cache()
        for table, key in self.created:
            try:
                table._get_table().delete_item(Key=key)
            except Exception:
                pass

    def make_account(self, key, email, emp_id, role):
        user_id = f'{key}-{uuid.uuid4().hex[:6]}'
        UsersTable.put_item({'UserID': user_id, 'Email': email, 'Role': role, 'OrgID': ORG, 'EmployeeID': emp_id,
                             'IsActive': True, 'PasswordHash': bcrypt.hashpw(PASSWORD.encode(), bcrypt.gensalt()).decode()})
        EmployeesTable.put_item({'EmployeeID': emp_id, 'UserID': user_id, 'Email': email, 'OrgID': ORG,
                                 'FirstName': key.title(), 'LastName': 'Tester', 'Department': 'Eng',
                                 'OnboardingStatus': 'Approved', 'IsActive': True, 'EmploymentType': 'Permanent',
                                 'SalaryPA': '600000', 'Balance_CL': '12', 'Balance_SL': '12', 'Balance_PL': '12'})
        self.created += [(UsersTable, {'UserID': user_id}), (EmployeesTable, {'EmployeeID': emp_id})]
        self.accounts[key] = {'email': email, 'user_id': user_id, 'emp_id': emp_id}
        return user_id

    def login(self, key):
        c = Client()
        c.post('/auth/login/', {'username': self.accounts[key]['email'], 'password': PASSWORD})
        return c

    def apply_leave(self, day, leave_type='Casual Leave (CL)', reason='test'):
        self.created.append((LeaveRequestsTable, {'EmployeeID': 'T-E1', 'LeaveDate': day.isoformat()}))
        return self.login('emp').post('/leave/apply/', {'leave_type': leave_type, 'start_date': day.isoformat(),
                                                        'end_date': day.isoformat(), 'reason': reason}, follow=True)

    # --- leave ---
    def test_leave_cannot_start_in_the_past(self):
        past = datetime.date.today() - datetime.timedelta(days=7)
        while past.weekday() >= 5:
            past -= datetime.timedelta(days=1)
        self.apply_leave(past)
        self.assertIsNone(LeaveRequestsTable.get_item_unscoped({'EmployeeID': 'T-E1', 'LeaveDate': past.isoformat()}))

    def test_half_day_leave_without_end_date(self):
        day = next_weekday(4)
        self.created.append((LeaveRequestsTable, {'EmployeeID': 'T-E1', 'LeaveDate': day.isoformat()}))
        self.login('emp').post('/leave/apply/', {'leave_type': 'Casual Leave (CL)', 'start_date': day.isoformat(),
                                                 'reason': 'half', 'is_half_day': 'true', 'half_day_session': 'First Half'}, follow=True)
        record = LeaveRequestsTable.get_item_unscoped({'EmployeeID': 'T-E1', 'LeaveDate': day.isoformat()})
        self.assertIsNotNone(record, "a half day should not need an end date")
        self.assertEqual(float(record.get('DaysCount')), 0.5)

    def test_unrelated_manager_cannot_approve_leave(self):
        day = next_weekday(6)
        self.apply_leave(day)
        self.login('other_mgr').post(f'/leave/approve/T-E1/{day.isoformat()}/', follow=True)
        self.assertNotEqual(LeaveRequestsTable.get_item_unscoped({'EmployeeID': 'T-E1', 'LeaveDate': day.isoformat()}).get('Status'), 'Approved')
        self.login('mgr').post(f'/leave/approve/T-E1/{day.isoformat()}/', follow=True)
        self.assertEqual(LeaveRequestsTable.get_item_unscoped({'EmployeeID': 'T-E1', 'LeaveDate': day.isoformat()}).get('Status'), 'Approved')

    def test_unrelated_manager_cannot_reject_leave(self):
        day = next_weekday(8)
        self.apply_leave(day)
        self.login('other_mgr').post(f'/leave/reject/T-E1/{day.isoformat()}/', follow=True)
        self.assertNotEqual(LeaveRequestsTable.get_item_unscoped({'EmployeeID': 'T-E1', 'LeaveDate': day.isoformat()}).get('Status'), 'Rejected')

    def test_manager_cannot_approve_both_steps_of_a_two_step_chain(self):
        OrganizationsTable.update_item(Key={'OrgID': ORG}, UpdateExpression='SET WorkflowRules = :w',
                                       ExpressionAttributeValues={':w': {'leave_request': {'Employee': ['Manager', 'HR ADMIN']}}})
        day = next_weekday(10)
        self.apply_leave(day, reason='chain')
        mgr = self.login('mgr')
        mgr.post(f'/leave/approve/T-E1/{day.isoformat()}/', follow=True)
        after_first = LeaveRequestsTable.get_item_unscoped({'EmployeeID': 'T-E1', 'LeaveDate': day.isoformat()})
        self.assertNotEqual(after_first.get('Status'), 'Approved', 'step 1 must not finalise a 2-step chain')
        mgr.post(f'/leave/approve/T-E1/{day.isoformat()}/', follow=True)
        self.assertNotEqual(LeaveRequestsTable.get_item_unscoped({'EmployeeID': 'T-E1', 'LeaveDate': day.isoformat()}).get('Status'),
                            'Approved', 'the manager must not be able to approve the HR step as well')
        self.login('hr').post(f'/leave/approve/T-E1/{day.isoformat()}/', follow=True)
        self.assertEqual(LeaveRequestsTable.get_item_unscoped({'EmployeeID': 'T-E1', 'LeaveDate': day.isoformat()}).get('Status'), 'Approved')

    # --- expenses ---
    def test_expense_amount_must_be_positive(self):
        self.login('emp').post('/workflows/expenses/', {'amount': '-50', 'category': 'Travel', 'description': 'bad'}, follow=True)
        self.login('emp').post('/workflows/expenses/', {'amount': 'abc', 'category': 'Travel', 'description': 'bad2'}, follow=True)
        claims = ExpensesTable.query(KeyConditionExpression=Key('EmployeeID').eq('T-E1'))
        for c in claims:
            self.created.append((ExpensesTable, {'EmployeeID': 'T-E1', 'RequestID': c['RequestID']}))
        self.assertEqual([c for c in claims if c.get('Description') in ('bad', 'bad2')], [])

    def test_unrelated_manager_cannot_approve_expense(self):
        self.login('emp').post('/workflows/expenses/', {'amount': '100', 'category': 'Travel', 'description': 'cab'}, follow=True)
        claim = ExpensesTable.query(KeyConditionExpression=Key('EmployeeID').eq('T-E1'))[0]
        self.created.append((ExpensesTable, {'EmployeeID': 'T-E1', 'RequestID': claim['RequestID']}))
        self.login('other_mgr').post(f"/workflows/expenses/approve/T-E1/{claim['RequestID']}/", follow=True)
        self.assertNotEqual(ExpensesTable.get_item_unscoped({'EmployeeID': 'T-E1', 'RequestID': claim['RequestID']}).get('Status'), 'Approved')

    # --- settings ---
    def test_saving_settings_does_not_wipe_the_last_name(self):
        emp = self.login('emp')
        emp.post('/core/settings/', {'first_name': 'Emp', 'current_password': PASSWORD,
                                     'new_password': 'Newpass1!', 'confirm_password': 'Newpass1!'}, follow=True)
        record = EmployeesTable.get_item_unscoped({'EmployeeID': 'T-E1'})
        self.assertEqual(record.get('LastName'), 'Tester', 'the settings form has no last-name field; it must not be erased')
        self.assertEqual(Client().post('/auth/login/', {'username': 'emp@t.test', 'password': 'Newpass1!'}).status_code, 302)

    # --- payroll ---
    def _payslip(self, month_year, **extra):
        item = {'EmployeeID': 'T-E1', 'MonthYear': month_year, 'OrgID': ORG, 'NetPay': '1000', 'GrossSalary': '1200',
                'Basic': '600', 'HRA': '400', 'SpecialAllowance': '200', 'TotalDeductions': '200'}
        item.update(extra)
        PayslipsTable.put_item(item)
        self.created.append((PayslipsTable, {'EmployeeID': 'T-E1', 'MonthYear': month_year}))

    def test_scheduled_payslip_is_not_downloadable_before_release(self):
        my = 'jan_2099'
        self._payslip(my, ReleaseStatus='Scheduled', ScheduledReleaseDate=(datetime.date.today() + datetime.timedelta(days=5)).isoformat())
        self.assertEqual(self.login('emp').get(f'/payroll/download/{my}/').status_code, 404)
        self._payslip(my, ReleaseStatus='Released')
        self.assertEqual(self.login('emp').get(f'/payroll/download/{my}/').status_code, 200)

    def test_only_the_designated_payroll_manager_reaches_the_vault(self):
        # No designated manager yet: admins may use payroll (legacy behaviour)
        hr = self.login('hr')
        hr.post('/payroll/login/', {'payroll_username': 'hr@t.test', 'payroll_password': PASSWORD}, follow=True)
        self.assertEqual(hr.get('/payroll/manage/').status_code, 200)

        # Once someone is designated, other admins are locked out
        OrganizationsTable.update_item(Key={'OrgID': ORG}, UpdateExpression='SET PayrollManagerUserID = :u',
                                       ExpressionAttributeValues={':u': 'somebody-else'})
        from auth_custom.middleware import invalidate_org_cache
        invalidate_org_cache()
        hr2 = self.login('hr')
        hr2.post('/payroll/login/', {'payroll_username': 'hr@t.test', 'payroll_password': PASSWORD}, follow=True)
        self.assertNotEqual(hr2.get('/payroll/manage/').status_code, 200)

    def test_designated_non_hr_payroll_manager_can_unlock_the_vault(self):
        OrganizationsTable.update_item(Key={'OrgID': ORG}, UpdateExpression='SET PayrollManagerUserID = :u',
                                       ExpressionAttributeValues={':u': self.accounts['mgr']['user_id']})
        from auth_custom.middleware import invalidate_org_cache
        invalidate_org_cache()
        for username in ('mgr@t.test', 'T-M1'):
            mgr = self.login('mgr')
            r = mgr.post('/payroll/login/', {'payroll_username': username, 'payroll_password': PASSWORD}, follow=True)
            self.assertEqual(mgr.get('/payroll/manage/').status_code, 200,
                             f'vault login with {username!r} failed: {[str(m) for m in r.context["messages"]] if r.context else r.status_code}')

    def test_designated_super_admin_can_unlock_the_vault(self):
        self.make_account('sa', 'sa@t.test', 'T-SA', 'Super admin')
        OrganizationsTable.update_item(Key={'OrgID': ORG}, UpdateExpression='SET PayrollManagerUserID = :u',
                                       ExpressionAttributeValues={':u': self.accounts['sa']['user_id']})
        from auth_custom.middleware import invalidate_org_cache
        invalidate_org_cache()
        for username in ('sa@t.test', 'T-SA'):
            sa = self.login('sa')
            r = sa.post('/payroll/login/', {'payroll_username': username, 'payroll_password': PASSWORD}, follow=True)
            page = sa.get('/payroll/manage/', follow=True)
            self.assertEqual(page.redirect_chain, [],
                             f'vault login with {username!r}: chain={r.redirect_chain} '
                             f'messages={[str(m) for m in r.context["messages"]] if r.context else None} '
                             f'then manage -> {page.redirect_chain}')

    def test_super_admin_resets_forgotten_vault_credentials(self):
        from django.contrib.auth.hashers import make_password
        sa_id = self.make_account('sa', 'sa@t.test', 'T-SA', 'Super admin')
        # Separate vault credentials set long ago, then forgotten, plus an active lockout
        UsersTable.update_item(Key={'UserID': sa_id},
                               UpdateExpression='SET PayrollVaultUsername = :u, PayrollVaultPasswordHash = :p, PayrollLockoutUntil = :l',
                               ExpressionAttributeValues={':u': 'old-vault', ':p': make_password('forgotten'),
                                                          ':l': int(datetime.datetime.now().timestamp()) + 600})
        OrganizationsTable.update_item(Key={'OrgID': ORG}, UpdateExpression='SET PayrollManagerUserID = :u',
                                       ExpressionAttributeValues={':u': sa_id})
        from auth_custom.middleware import invalidate_org_cache
        invalidate_org_cache()
        sa = self.login('sa')
        sa.post('/payroll/login/', {'payroll_username': 'sa@t.test', 'payroll_password': PASSWORD}, follow=True)
        self.assertNotEqual(sa.get('/payroll/manage/').status_code, 200, 'login credentials must not bypass vault credentials')

        sa.post('/core/org-settings/', {'action': 'reset_payroll_vault'})
        sa.post('/payroll/login/', {'payroll_username': 'sa@t.test', 'payroll_password': PASSWORD}, follow=True)
        self.assertEqual(sa.get('/payroll/manage/').status_code, 200)

    def test_handing_payroll_to_someone_resets_their_vault_credentials(self):
        from django.contrib.auth.hashers import make_password
        sa_id = self.make_account('sa', 'sa@t.test', 'T-SA', 'Super admin')
        mgr_id = self.accounts['mgr']['user_id']
        UsersTable.update_item(Key={'UserID': mgr_id},
                               UpdateExpression='SET PayrollVaultUsername = :u, PayrollVaultPasswordHash = :p',
                               ExpressionAttributeValues={':u': 'old-vault', ':p': make_password('forgotten')})
        self.login('sa').post('/core/org-settings/', {'action': 'update_payroll_manager', 'payroll_manager_user_id': mgr_id})
        self.assertEqual(OrganizationsTable.get_item_unscoped({'OrgID': ORG}).get('PayrollManagerUserID'), mgr_id)
        mgr = self.login('mgr')
        mgr.post('/payroll/login/', {'payroll_username': 'T-M1', 'payroll_password': PASSWORD}, follow=True)
        self.assertEqual(mgr.get('/payroll/manage/').status_code, 200)

    def test_payroll_for_an_earlier_month(self):
        from core.dynamodb_service import PayrollApprovalsTable
        from core.utils import get_local_date
        today = get_local_date()
        prev = (today.replace(day=1) - datetime.timedelta(days=1))
        prev_key = prev.strftime('%b_%Y').lower()
        cur_key = today.strftime('%b_%Y').lower()
        # Make today not the generation day, so only the earlier month may be run
        old_setting = SettingsTable.get_item({'SettingKey': 'Payroll_Generation_Date'})
        SettingsTable.put_item({'SettingKey': 'Payroll_Generation_Date', 'Value': str(1 if today.day != 1 else 2)})
        self.created.append((PayslipsTable, {'EmployeeID': 'T-E1', 'MonthYear': prev_key}))
        self.created.append((PayslipsTable, {'EmployeeID': 'T-E1', 'MonthYear': cur_key}))
        # Raised from 4.8L to today's 6L at the start of this month, so last month is paid on 4.8L
        EmployeesTable.update_item(Key={'EmployeeID': 'T-E1'}, UpdateExpression='SET SalaryRevisions = :r',
                                   ExpressionAttributeValues={':r': [{'EffectiveDate': today.replace(day=1).isoformat(),
                                                                      'PreviousSalaryPA': '480000', 'SalaryPA': '600000'}]})

        def batches(month_key):
            return [r for r in PayrollApprovalsTable._get_table().scan().get('Items', [])
                    if r.get('MonthYear') == month_key and any(b.get('EmployeeID') == 'T-E1' for b in r.get('BatchData') or [])]

        try:
            hr = self.login('hr')
            hr.post('/payroll/login/', {'payroll_username': 'hr@t.test', 'payroll_password': PASSWORD})
            page = hr.get(f'/payroll/manage/?month={prev_key}')
            self.assertEqual(page.status_code, 200)
            self.assertTrue(page.context['is_past_month'])
            row = next(d for d in page.context['payroll_data'] if d['employee']['EmployeeID'] == 'T-E1')
            self.assertEqual(row['month_salary'], 480000)
            self.assertEqual(row['preview']['GrossSalary'], Decimal('40000.00'))

            # Current month: still only on the generation date
            hr.post('/payroll/manage/', {'payroll_month': cur_key, 'selected_employees': ['T-E1']})
            self.assertEqual(batches(cur_key), [])
            self.assertIsNone(PayslipsTable.get_item_unscoped({'EmployeeID': 'T-E1', 'MonthYear': cur_key}))

            # Earlier month: allowed today, dated that month and flagged as backdated
            hr.post('/payroll/manage/', {'payroll_month': prev_key, 'selected_employees': ['T-E1']})
            submitted = batches(prev_key)
            published = PayslipsTable.get_item_unscoped({'EmployeeID': 'T-E1', 'MonthYear': prev_key})
            for r in submitted:
                self.created.append((PayrollApprovalsTable, {'RequestID': r['RequestID']}))
            self.assertTrue(submitted or published, 'the earlier month should be submitted for approval or published')
            if submitted:
                payslip_data = submitted[0]['BatchData'][0]['PayslipData']
                self.assertTrue(payslip_data.get('Backdated'))
                self.assertEqual(Decimal(payslip_data['NewSalaryPA']), Decimal('480000'))
                # Approving publishes it on 4.8L without rolling today's salary back
                sa = self.login('sa') if 'sa' in self.accounts else None
                if sa is None:
                    self.make_account('sa', 'sa@t.test', 'T-SA', 'Super admin')
                    sa = self.login('sa')
                for _ in range(3):
                    sa.post(f"/payroll/approvals/process/{submitted[0]['RequestID']}/", {'action': 'approve'})
                    if PayslipsTable.get_item_unscoped({'EmployeeID': 'T-E1', 'MonthYear': prev_key}):
                        break
                published = PayslipsTable.get_item_unscoped({'EmployeeID': 'T-E1', 'MonthYear': prev_key})
                self.assertIsNotNone(published)
            self.assertTrue(published.get('Backdated'))
            self.assertEqual(Decimal(str(published['NewSalaryPA'])), Decimal('480000'))
            self.assertEqual(str(EmployeesTable.get_item_unscoped({'EmployeeID': 'T-E1'})['SalaryPA']), '600000')

            # Running it again is refused: it's awaiting approval or already generated
            hr.post('/payroll/manage/', {'payroll_month': prev_key, 'selected_employees': ['T-E1']})
            self.assertEqual(len(batches(prev_key)), len(submitted))
        finally:
            if old_setting:
                SettingsTable.put_item(old_setting)
            else:
                SettingsTable._get_table().delete_item(Key={'SettingKey': 'Payroll_Generation_Date'})

    def test_vault_lockout_survives_a_replayed_session_cookie(self):
        hr = self.login('hr')
        cookie = hr.cookies['sessionid'].value
        for _ in range(5):
            hr.post('/payroll/login/', {'payroll_username': 'hr@t.test', 'payroll_password': 'wrong'}, follow=True)
        hr.cookies['sessionid'] = cookie  # replay the pre-lockout cookie
        hr.post('/payroll/login/', {'payroll_username': 'hr@t.test', 'payroll_password': PASSWORD}, follow=True)
        self.assertNotEqual(hr.get('/payroll/manage/').status_code, 200, 'lockout must not be resettable from the client')

    # --- device APIs ---
    def test_pos_punch_requires_the_org_api_key(self):
        today = datetime.date.today().isoformat()
        self.created.append((AttendanceTable, {'EmployeeID': 'T-E1', 'RecordDate': today}))
        anon = Client()
        r = anon.post('/attendance/api/pos-punch/', json.dumps({'cashier_employee_id': 'T-E1'}), content_type='application/json')
        self.assertEqual(r.status_code, 401)
        self.assertIsNone(AttendanceTable.get_item_unscoped({'EmployeeID': 'T-E1', 'RecordDate': today}))

        OrganizationsTable.update_item(Key={'OrgID': ORG}, UpdateExpression='SET BiometricAPIKey = :k, BiometricEnabled = :e',
                                       ExpressionAttributeValues={':k': 'org-key-123', ':e': True})
        r = anon.post('/attendance/api/pos-punch/', json.dumps({'cashier_employee_id': 'T-E1'}),
                      content_type='application/json', HTTP_X_API_KEY='org-key-123')
        self.assertEqual(r.status_code, 200)
        self.assertIsNotNone(AttendanceTable.get_item_unscoped({'EmployeeID': 'T-E1', 'RecordDate': today}))

    def test_biometric_push_rejects_serial_only_when_a_key_is_configured(self):
        today = datetime.date.today().isoformat()
        self.created.append((AttendanceTable, {'EmployeeID': 'T-E1', 'RecordDate': today}))
        OrganizationsTable.update_item(Key={'OrgID': ORG},
                                       UpdateExpression='SET BiometricAPIKey = :k, BiometricDeviceID = :d, BiometricEnabled = :e',
                                       ExpressionAttributeValues={':k': 'org-key-123', ':d': 'SN-1', ':e': True})
        anon = Client()
        payload = json.dumps({'employee_id': 'T-E1', 'punch_type': 'IN'})
        self.assertEqual(anon.post('/attendance/api/biometric/push/', payload, content_type='application/json',
                                   HTTP_X_DEVICE_ID='SN-1').status_code, 401)
        self.assertEqual(anon.post('/attendance/api/biometric/push/', payload, content_type='application/json',
                                   HTTP_X_API_KEY='nope').status_code, 401)
        r = anon.post('/attendance/api/biometric/push/', payload, content_type='application/json', HTTP_X_API_KEY='org-key-123')
        self.assertEqual(r.status_code, 200)
        record = AttendanceTable.get_item_unscoped({'EmployeeID': 'T-E1', 'RecordDate': today})
        self.assertEqual(record.get('OrgID'), ORG, 'device punches must be tagged with the organization')

    # --- misc ---
    def test_missing_notification_redirects_instead_of_crashing(self):
        r = self.login('emp').get('/core/notifications/detail/2099-01-01T00:00:00/', follow=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn('core/notifications.html', [t.name for t in r.templates])

    def test_onboarding_link_rejects_an_email_that_already_exists(self):
        r = self.login('hr').post('/employees/generate-link/', {'target_email': 'emp@t.test', 'role': 'Employee',
                                                                'department': 'Eng', 'designation': 'Eng',
                                                                'joining_date': datetime.date.today().isoformat()}, follow=True)
        self.assertTrue(any('already exists' in m.message for m in r.context['messages']))

    def test_office_timings_are_per_organization(self):
        self.login('hr').post('/attendance/update_timings/', {'start_time': '08:00', 'end_time': '17:00',
                                                              'night_start_time': '22:00', 'night_end_time': '06:00'}, follow=True)
        self.assertEqual((SettingsTable.get_item({'SettingKey': 'office_timings'}, org_id=ORG) or {}).get('StartTime'), '08:00')
        self.assertIsNone(SettingsTable.get_item({'SettingKey': 'office_timings'}, org_id='SOME-OTHER-ORG'))
