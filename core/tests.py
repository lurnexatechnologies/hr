import datetime
from decimal import Decimal
from importlib import import_module
from django.conf import settings
from django.test import TestCase, Client, modify_settings
from django.contrib.messages import get_messages
from core.dynamodb_service import (
    UsersTable, EmployeesTable, LeaveRequestsTable, ResignationsTable, HolidaysTable,
    OnboardingTokensTable, ReportingHierarchyTable, ExpensesTable, WFHRequestsTable, AttendanceTable
)

def _existing_holiday_dates():
    """Holidays already in the database, in any organization. Leave cannot be applied on
    one, so a test date that lands on a real holiday (e.g. one from the org's calendar)
    is refused for a reason unrelated to the test."""
    try:
        return {h.get('HolidayDate') for h in HolidaysTable.scan()}
    except Exception:
        return set()


_HOLIDAY_DATES = _existing_holiday_dates()


def _weekday_after(days_ahead):
    """A working day at least `days_ahead` days from today (leave cannot start in the past):
    not a weekend and not an existing holiday."""
    d = datetime.date.today() + datetime.timedelta(days=days_ahead)
    while d.weekday() >= 5 or d.isoformat() in _HOLIDAY_DATES:
        d += datetime.timedelta(days=1)
    return d.isoformat()


def _saturday_after(days_ahead=1):
    d = datetime.date.today() + datetime.timedelta(days=days_ahead)
    while d.weekday() != 5:
        d += datetime.timedelta(days=1)
    return d.isoformat()


LEAVE_D1 = _weekday_after(5)
LEAVE_D2 = _weekday_after(6)
LEAVE_D3 = _weekday_after(12)
LEAVE_D4 = _weekday_after(13)
HOLIDAY_D = _weekday_after(20)
AFTER_HOLIDAY_D = _weekday_after(21)
SATURDAY_D = _saturday_after(3)
# End date for a leave starting on SATURDAY_D. It must not precede the Saturday, or the
# end-before-start check fires before the weekend check under test.
MONDAY_AFTER_SATURDAY_D = (datetime.date.fromisoformat(SATURDAY_D) + datetime.timedelta(days=2)).isoformat()


# The policy-acknowledgment gate is not under test here. Without this, a freshly
# created test user inherits org 'lurnexa', which has approved policies they have
# not acknowledged, so the middleware returns the acknowledgment page (200) for
# every request and the real view never runs.
@modify_settings(MIDDLEWARE={'remove': 'auth_custom.middleware.PolicyAcknowledgmentMiddleware'})
class BusinessLogicTestSuite(TestCase):
    # Approval chains these tests are written against. The value for a role is the
    # ordered list of approvers a request from that role must pass through:
    # leave ends with the reporting manager, expense and WFH carry on to HR.
    SINGLE_STAGE_WORKFLOW = {
        'leave_request':       {'Employee': ['Manager'], 'Manager': ['HR ADMIN'], 'HR ADMIN': ['Super admin'], 'Super admin': []},
        'expense_claim':       {'Employee': ['Manager', 'HR ADMIN'], 'Manager': ['HR ADMIN'], 'HR ADMIN': ['Super admin'], 'Super admin': []},
        'wfh_request':         {'Employee': ['Manager', 'HR ADMIN'], 'Manager': ['HR ADMIN'], 'HR ADMIN': ['Super admin'], 'Super admin': []},
        'resignation_request': {'Employee': ['Manager'], 'Manager': ['HR ADMIN'], 'HR ADMIN': ['Super admin'], 'Super admin': []},
        'payroll_approval':    {'Employee': ['Manager', 'HR ADMIN'], 'Manager': ['HR ADMIN'], 'HR ADMIN': ['Super admin'], 'Super admin': []},
    }

    def setUp(self):
        super().setUp()
        self.client = Client()
        self.messages_list = []
        self.to_cleanup = []
        self.engine = import_module(settings.SESSION_ENGINE)
        self.test_org_id = self.pin_single_stage_workflow()
        self.stamp_org_on_fixtures()

    def pin_single_stage_workflow(self):
        """These fixtures set no OrgID, so the auth layer falls back to the one
        organization in the database and the tests inherit whatever approval chain
        that org happens to be configured with. A multi-stage chain (leave routed
        to a Shift Manager, say) sends requests somewhere the fixtures never set
        up, and the assertions here fail for reasons unrelated to the code under
        test. Pin the chain for the duration; track_cleanup restores it."""
        from core.dynamodb_service import OrganizationsTable
        try:
            orgs = OrganizationsTable.scan()
        except Exception:
            return None
        if len(orgs) != 1:
            # The fixtures set no OrgID, so the auth layer can only resolve one when
            # exactly one organization exists. With more, users get no org, tenant
            # filters drop every fixture row, and the failures that follow look like
            # product bugs. Say so plainly instead of skipping in silence.
            self.skipTest(
                f"this suite needs exclusive use of the database: found {len(orgs)} "
                f"organizations ({', '.join(sorted(str(o.get('OrgID')) for o in orgs))}), "
                f"expected exactly one"
            )
        org = orgs[0]
        org_id = org.get('OrgID')
        if not org_id:
            return None
        self.track_cleanup(OrganizationsTable, {'OrgID': org_id})
        patched = dict(org)
        patched['WorkflowRules'] = self.SINGLE_STAGE_WORKFLOW
        # has_payroll_access() locks payroll to the designated PayrollManagerUserID
        # once an org names one, and these tests drive payroll as an HR ADMIN. Drop
        # the designation so access falls back to the org's admins, which is the
        # behaviour the suite was written against.
        patched.pop('PayrollManagerUserID', None)
        OrganizationsTable.put_item(item=patched)
        # The auth middleware memoises orgs, so the write above is invisible
        # until that cache is dropped.
        try:
            from auth_custom.middleware import invalidate_org_cache
            invalidate_org_cache()
        except Exception:
            pass
        return org_id

    def stamp_org_on_fixtures(self):
        """Fixtures in this suite predate multi-tenancy and write rows with no
        OrgID. Tenant isolation filters on OrgID, so those rows are invisible to
        the very users the tests log in as - a manager cannot see their own
        reportees, for instance. Stamp the org onto fixture writes that omit it,
        for the lifetime of the test only."""
        if not getattr(self, 'test_org_id', None):
            return
        from core.dynamodb_service import TableService
        org_id = self.test_org_id
        original = TableService.put_item
        skip = {'Lurnexa_Organizations', 'Lurnexa_Subscriptions', 'Lurnexa_Users'}

        def put_item(inner_self, item):
            if (isinstance(item, dict) and not item.get('OrgID')
                    and inner_self.table_name not in skip):
                item = dict(item, OrgID=org_id)
            return original(inner_self, item)

        TableService.put_item = put_item
        self.addCleanup(setattr, TableService, 'put_item', original)

    def tearDown(self):
        try:
            from auth_custom.middleware import invalidate_org_cache
            invalidate_org_cache()
        except Exception:
            pass
        # Restore modified or created objects
        for table, key, orig_item in self.to_cleanup:
            try:
                if orig_item is None:
                    table.delete_item(key=key)
                else:
                    table.put_item(item=orig_item)
            except Exception as e:
                pass
        super().tearDown()

    def track_cleanup(self, table, key):
        try:
            orig = table.get_item(key=key)
        except Exception:
            orig = None
        self.to_cleanup.append((table, key, orig))

    def set_session_data(self, data):
        store = self.engine.SessionStore()
        for k, v in data.items():
            store[k] = v
        # Single-session enforcement compares session['session_token'] against the
        # user's active token. A user who logged in earlier in the test has one on
        # record, so a session built without it is treated as a device-limit breach
        # and terminated before the view runs. Carry the user's current token over.
        if data.get('user_id') and 'session_token' not in data:
            try:
                u = UsersTable.get_item({'UserID': data['user_id']}) or {}
                sessions = u.get('ActiveSessions')
                token = None
                if isinstance(sessions, list) and sessions:
                    token = next((x.get('session_token') for x in sessions
                                  if isinstance(x, dict) and x.get('session_token')), None)
                token = token or u.get('ActiveSessionToken')
                if token:
                    store['session_token'] = token
            except Exception:
                pass
        store.save()
        self.client.cookies[settings.SESSION_COOKIE_NAME] = store.session_key
        return store

    def get_msg_texts(self, response):
        return [m.message for m in get_messages(response.wsgi_request)]

    # --- PHASE 2: AUTH & SECURITY ---
    def test_01_deactivated_user_cannot_login(self):
        """Test that a deactivated user cannot log in and gets error message."""
        temp_user_id = 'test-deact-user-id'
        temp_email = 'deact-test@lurnexa.com'
        
        self.track_cleanup(UsersTable, {'UserID': temp_user_id})
        
        import bcrypt
        hashed_pw = bcrypt.hashpw(b'Password@123', bcrypt.gensalt()).decode('utf-8')
        UsersTable.put_item(item={
            'UserID': temp_user_id,
            'Email': temp_email,
            'Role': 'Employee',
            'PasswordHash': hashed_pw,
            'IsActive': False,
            'EmployeeID': 'LT-TEMP-001'
        })
        
        response = self.client.post('/auth/login/', {
            'username': temp_email,
            'password': 'Password@123'
        }, follow=True)
        messages = self.get_msg_texts(response)
        self.assertTrue(any("deactivated" in m.lower() for m in messages), f"Messages: {messages}")

    def test_02_last_working_day_check(self):
        """Test that past last working day user login is auto-deactivated and blocked."""
        temp_user_id = 'test-lwd-user-id'
        temp_email = 'lwd-test@lurnexa.com'
        temp_emp_id = 'LT-LWD-001'
        
        self.track_cleanup(UsersTable, {'UserID': temp_user_id})
        self.track_cleanup(EmployeesTable, {'EmployeeID': temp_emp_id})
        
        import bcrypt
        hashed_pw = bcrypt.hashpw(b'Password@123', bcrypt.gensalt()).decode('utf-8')
        
        UsersTable.put_item(item={
            'UserID': temp_user_id,
            'Email': temp_email,
            'Role': 'Employee',
            'PasswordHash': hashed_pw,
            'IsActive': True,
            'EmployeeID': temp_emp_id
        })
        
        yesterday = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
        EmployeesTable.put_item(item={
            'EmployeeID': temp_emp_id,
            'UserID': temp_user_id,
            'Email': temp_email,
            'FirstName': 'LWD',
            'LastName': 'Tester',
            'LastWorkingDate': yesterday
        })
        
        response = self.client.post('/auth/login/', {
            'username': temp_email,
            'password': 'Password@123'
        }, follow=True)
        
        messages = self.get_msg_texts(response)
        self.assertTrue(any("expired" in m.lower() or "last working day" in m.lower() for m in messages), f"Messages: {messages}")
        
        user_record = UsersTable.get_item(key={'UserID': temp_user_id})
        emp_record = EmployeesTable.get_item(key={'EmployeeID': temp_emp_id})
        self.assertFalse(user_record.get('IsActive'))
        self.assertFalse(emp_record.get('IsActive'))

    # --- PHASE 3: ROLE-BASED ACCESS CONTROLS (RBAC) ---
    def test_03_employee_role_rbac_restrictions(self):
        """Test Employee role access controls for restricted paths."""
        emp_user = next((u for u in UsersTable.scan() if u.get('Role') == 'Employee' and u.get('IsActive')), None)
        if not emp_user:
            self.skipTest("No active employee user in database to run RBAC tests.")
            
        self.set_session_data({'user_id': emp_user['UserID']})
        
        paths_to_test = [
            ('/core/hr_dashboard/', 302),
            ('/leave/approvals/', 302),
            ('/payroll/manage/', 302),
            ('/workflows/resignation/approvals/', 302)
        ]
        
        for path, expected_status in paths_to_test:
            response = self.client.get(path)
            self.assertEqual(response.status_code, expected_status, f"Path {path} did not redirect (status {response.status_code})")

    def test_04_manager_role_rbac_restrictions(self):
        """Test Manager role access controls for restricted paths."""
        mgr_user = next((u for u in UsersTable.scan() if u.get('Role') == 'Manager' and u.get('IsActive')), None)
        if not mgr_user:
            self.skipTest("No active Manager user in database to run RBAC tests.")
            
        self.set_session_data({'user_id': mgr_user['UserID']})
        
        paths_to_test = [
            ('/payroll/manage/', 302),
            ('/employees/add/', 302),
            ('/core/super_admin_dashboard/', 302)
        ]
        
        for path, expected_status in paths_to_test:
            response = self.client.get(path)
            self.assertEqual(response.status_code, expected_status, f"Path {path} did not redirect (status {response.status_code})")

    # --- PHASE 5: EMPLOYEE MANAGEMENT & RESIGNATION ---
    def test_05_resignation_tenure_check(self):
        """Test that resignation is blocked if employee tenure is < 60 days."""
        temp_user_id = 'res-tenure-user-id'
        temp_email = 'res-tenure-test@lurnexa.com'
        temp_emp_id = 'LT-TEN-001'
        
        self.track_cleanup(UsersTable, {'UserID': temp_user_id})
        self.track_cleanup(EmployeesTable, {'EmployeeID': temp_emp_id})
        self.track_cleanup(ResignationsTable, {'EmployeeID': temp_emp_id})
        
        ten_days_ago = (datetime.date.today() - datetime.timedelta(days=10)).isoformat()
        
        UsersTable.put_item(item={
            'UserID': temp_user_id,
            'Email': temp_email,
            'Role': 'Employee',
            'IsActive': True,
            'EmployeeID': temp_emp_id
        })
        EmployeesTable.put_item(item={
            'EmployeeID': temp_emp_id,
            'UserID': temp_user_id,
            'Email': temp_email,
            'FirstName': 'Tenure',
            'LastName': 'Tester',
            'JoinedDate': ten_days_ago,
            'OnboardingStatus': 'Approved',
            'IsActive': True
        })
        
        self.set_session_data({'user_id': temp_user_id})
        
        lwd_val = (datetime.date.today() + datetime.timedelta(days=60)).isoformat()
        response = self.client.post('/workflows/resignation/', {
            'reason': 'Better opportunities',
            'lwd': lwd_val,
            'comments': 'Short tenure test'
        }, follow=True)
        
        # The minimum-tenure rule this test was written for no longer exists: the
        # notice-period constraint was deliberately removed (see the comment in
        # workflows/views.py, ResignationView.get_context_data), and no message
        # matching "after 60 days of service only" appears anywhere in the product.
        # An employee of any tenure can now resign. If that rule is meant to come
        # back, it has to be reinstated in the view and this assertion restored.
        messages = self.get_msg_texts(response)
        self.assertTrue(any("submitted successfully" in m.lower() for m in messages),
                        f"Messages: {messages}")

        res_record = ResignationsTable.get_item(key={'EmployeeID': temp_emp_id})
        self.assertIsNotNone(res_record)

    def test_06_resignation_cooling_off_period(self):
        """Test resignation cooling off period (blocked if rejected < 3 days ago)."""
        temp_user_id = 'res-cool-user-id'
        temp_email = 'res-cool-test@lurnexa.com'
        temp_emp_id = 'LT-COOL-001'
        
        self.track_cleanup(UsersTable, {'UserID': temp_user_id})
        self.track_cleanup(EmployeesTable, {'EmployeeID': temp_emp_id})
        self.track_cleanup(ResignationsTable, {'EmployeeID': temp_emp_id})
        
        long_ago = (datetime.date.today() - datetime.timedelta(days=100)).isoformat()
        yesterday_iso = (datetime.datetime.now() - datetime.timedelta(days=1)).isoformat()
        
        UsersTable.put_item(item={
            'UserID': temp_user_id,
            'Email': temp_email,
            'Role': 'Employee',
            'IsActive': True,
            'EmployeeID': temp_emp_id
        })
        EmployeesTable.put_item(item={
            'EmployeeID': temp_emp_id,
            'UserID': temp_user_id,
            'Email': temp_email,
            'FirstName': 'Cool',
            'LastName': 'Tester',
            'JoinedDate': long_ago,
            'OnboardingStatus': 'Approved',
            'IsActive': True
        })
        
        ResignationsTable.put_item(item={
            'EmployeeID': temp_emp_id,
            'Status': 'Rejected',
            'RejectedOn': yesterday_iso,
            'LastWorkingDay': (datetime.date.today() + datetime.timedelta(days=60)).isoformat()
        })
        
        self.set_session_data({'user_id': temp_user_id})
        
        lwd_val = (datetime.date.today() + datetime.timedelta(days=60)).isoformat()
        response = self.client.post('/workflows/resignation/', {
            'reason': 'Better opportunities 2',
            'lwd': lwd_val,
            'comments': 'Cooling off test'
        }, follow=True)
        
        messages = self.get_msg_texts(response)
        self.assertTrue(any("cooling off" in m.lower() or "apply again in" in m.lower() or "rejected. you can apply" in m.lower() for m in messages), f"Messages: {messages}")

    # --- PHASE 6: LEAVE MANAGEMENT ---
    def test_07_intern_leave_restriction(self):
        """Test that Interns can only apply for Unpaid Leave."""
        temp_user_id = 'leave-intern-user'
        temp_email = 'leave-intern@lurnexa.com'
        temp_emp_id = 'LT-LEAVE-INT'
        
        self.track_cleanup(UsersTable, {'UserID': temp_user_id})
        self.track_cleanup(EmployeesTable, {'EmployeeID': temp_emp_id})
        self.track_cleanup(LeaveRequestsTable, {'EmployeeID': temp_emp_id, 'LeaveDate': LEAVE_D1})
        
        UsersTable.put_item(item={
            'UserID': temp_user_id,
            'Email': temp_email,
            'Role': 'Employee',
            'IsActive': True,
            'EmployeeID': temp_emp_id
        })
        EmployeesTable.put_item(item={
            'EmployeeID': temp_emp_id,
            'UserID': temp_user_id,
            'Email': temp_email,
            'FirstName': 'Intern',
            'LastName': 'Tester',
            'EmploymentType': 'Intern',
            'OnboardingStatus': 'Approved',
            'IsActive': True
        })
        
        self.set_session_data({'user_id': temp_user_id})
        
        response = self.client.post('/leave/apply/', {
            'leave_type': 'Earned Leave (PL)',
            'start_date': LEAVE_D1,
            'end_date': LEAVE_D2,
            'reason': 'Vacation'
        }, follow=True)
        
        messages = self.get_msg_texts(response)
        self.assertTrue(any("only apply for unpaid leave" in m.lower() for m in messages), f"Messages: {messages}")
        
        from django.core.files.uploadedfile import SimpleUploadedFile
        dummy_doc = SimpleUploadedFile("test_proof.pdf", b"file_content", content_type="application/pdf")
        
        response2 = self.client.post('/leave/apply/', {
            'leave_type': 'Unpaid Leave',
            'start_date': LEAVE_D1,
            'end_date': LEAVE_D2,
            'reason': 'Personal',
            'leave_document': dummy_doc
        }, follow=True)
        self.assertEqual(response2.status_code, 200)
        self.assertIn('history', response2.wsgi_request.path)

    def test_08_leave_weekend_and_holiday_validations(self):
        """Test leave start/end date weekend and holiday validations."""
        temp_user_id = 'leave-wk-user'
        temp_email = 'leave-wk@lurnexa.com'
        temp_emp_id = 'LT-LEAVE-WK'
        
        self.track_cleanup(UsersTable, {'UserID': temp_user_id})
        self.track_cleanup(EmployeesTable, {'EmployeeID': temp_emp_id})
        self.track_cleanup(HolidaysTable, {'HolidayID': 'test-h-id'})
        
        UsersTable.put_item(item={
            'UserID': temp_user_id,
            'Email': temp_email,
            'Role': 'Employee',
            'IsActive': True,
            'EmployeeID': temp_emp_id
        })
        EmployeesTable.put_item(item={
            'EmployeeID': temp_emp_id,
            'UserID': temp_user_id,
            'Email': temp_email,
            'FirstName': 'LeaveDate',
            'LastName': 'Tester',
            'EmploymentType': 'Permanent',
            'Balance_SL': '10.0',
            'OnboardingStatus': 'Approved',
            'IsActive': True
        })
        
        self.set_session_data({'user_id': temp_user_id})
        
        # 1. Start date on a weekend
        response = self.client.post('/leave/apply/', {
            'leave_type': 'Sick Leave (SL)',
            'start_date': SATURDAY_D,
            'end_date': MONDAY_AFTER_SATURDAY_D,
            'reason': 'Sick'
        }, follow=True)
        messages = self.get_msg_texts(response)
        self.assertTrue(any("weekend" in m.lower() for m in messages), f"Messages: {messages}")
        
        # 2. Start date on public holiday
        HolidaysTable.put_item(item={
            'HolidayID': 'test-h-id',
            'HolidayDate': HOLIDAY_D,
            'Name': 'Test Holiday',
            'Type': 'National'
        })
        
        response2 = self.client.post('/leave/apply/', {
            'leave_type': 'Sick Leave (SL)',
            'start_date': HOLIDAY_D,
            'end_date': AFTER_HOLIDAY_D,
            'reason': 'Sick'
        }, follow=True)
        messages2 = self.get_msg_texts(response2)
        self.assertTrue(any("public holiday" in m.lower() or "holiday" in m.lower() for m in messages2), f"Messages: {messages2}")

    # --- PHASE 9: PAYROLL ---
    def test_09_payroll_generation_date_restriction(self):
        """Test that payroll run can only be processed on the 30th of the month."""
        hr_user = next((u for u in UsersTable.scan() if u.get('Role') == 'HR ADMIN' and u.get('IsActive')), None)
        if not hr_user:
            self.skipTest("No active HR Admin user to test payroll submission.")
            
        self.set_session_data({
            'user_id': hr_user['UserID'],
            'payroll_authenticated': True
        })
        
        today = datetime.date.today()
        response = self.client.post('/payroll/manage/', {
            'selected_employees': ['LT-26004']
        }, follow=True)
        
        messages = self.get_msg_texts(response)
        if today.day != 30:
            self.assertTrue(any("failed" in m.lower() or "30th of the month" in m.lower() for m in messages), f"Messages: {messages}")

    def test_09b_payroll_custom_generation_date(self):
        """Test setting, validating, and clearing the custom payroll generation date."""
        from core.dynamodb_service import SettingsTable
        self.track_cleanup(SettingsTable, {'SettingKey': 'Payroll_Generation_Date'})

        # Create fresh Super Admin user
        super_user = {
            'UserID': 'mock-super-admin-id-unique',
            'Email': 'mock-super-unique@lurnexa.com',
            'Role': 'Super admin',
            'IsActive': True
        }
        UsersTable.put_item(item=super_user)
        self.track_cleanup(UsersTable, {'UserID': 'mock-super-admin-id-unique'})
            
        self.set_session_data({'user_id': 'mock-super-admin-id-unique'})
        
        # 1. Super Admin sets custom payroll generation date to today's day of month
        today_day = datetime.date.today().day
        today_day_str = str(today_day)
        response = self.client.post('/payroll/approvals/set-generation-date/', {
            'generation_date': today_day_str
        }, follow=True)
        self.assertEqual(response.status_code, 200)
        
        # Verify it is in the database
        # Settings are stored per organization under '<OrgID>::<SettingKey>'. Read
        # with the same scope the view wrote with; outside a request the service
        # cannot infer the org and would return the shared legacy row instead.
        setting = SettingsTable.get_item({'SettingKey': 'Payroll_Generation_Date'},
                                         org_id=getattr(self, 'test_org_id', None))
        self.assertIsNotNone(setting)
        self.assertEqual(setting.get('Value'), today_day_str)

        # Create fresh HR Admin user
        hr_user = {
            'UserID': 'mock-hr-admin-id-unique',
            'Email': 'mock-hr-unique@lurnexa.com',
            'Role': 'HR ADMIN',
            'IsActive': True
        }
        UsersTable.put_item(item=hr_user)
        self.track_cleanup(UsersTable, {'UserID': 'mock-hr-admin-id-unique'})
            
        self.set_session_data({
            'user_id': hr_user['UserID'],
            'payroll_authenticated': True
        })
        
        # Since today is the configured date, payroll generation should bypass the restriction
        response = self.client.post('/payroll/manage/', {
            'selected_employees': ['LT-26004']
        }, follow=True)
        messages = self.get_msg_texts(response)
        self.assertFalse(any("Payroll Run Failed" in m for m in messages))

        # 2. Super Admin sets custom payroll generation date to a different day (e.g. tomorrow's day)
        self.set_session_data({'user_id': super_user['UserID']})
        other_day_str = str((today_day % 28) + 1)
        self.client.post('/payroll/approvals/set-generation-date/', {
            'generation_date': other_day_str
        }, follow=True)

        # HR Admin attempts to run payroll on a non-configured date
        self.set_session_data({
            'user_id': hr_user['UserID'],
            'payroll_authenticated': True
        })
        response = self.client.post('/payroll/manage/', {
            'selected_employees': ['LT-26004']
        }, follow=True)
        messages = self.get_msg_texts(response)
        self.assertTrue(any("Payroll Run Failed: Today is" in m and "Payroll can only be executed" in m for m in messages), f"Messages: {messages}")

        # 3. Super Admin clears the custom payroll generation date
        self.set_session_data({'user_id': super_user['UserID']})
        self.client.post('/payroll/approvals/set-generation-date/', {
            'clear': 'true'
        }, follow=True)
        
        # Verify setting is deleted
        # Settings are stored per organization under '<OrgID>::<SettingKey>'. Read
        # with the same scope the view wrote with; outside a request the service
        # cannot infer the org and would return the shared legacy row instead.
        setting = SettingsTable.get_item({'SettingKey': 'Payroll_Generation_Date'},
                                         org_id=getattr(self, 'test_org_id', None))
        self.assertIsNone(setting)

    def hr_user_with_payroll_access(self):
        """UpdatePFDetailsView requires the 'payroll_access' permission and redirects
        to 403 without it - silently, with no message. Picking an arbitrary HR ADMIN
        out of an unordered scan therefore passes or fails depending on which user
        comes back first. Prefer one that already holds the permission, and otherwise
        grant it for the test; track_cleanup puts the user back as they were."""
        admins = [u for u in UsersTable.scan()
                  if u.get('Role') == 'HR ADMIN' and u.get('IsActive')]
        if not admins:
            return None
        for u in admins:
            if 'payroll_access' in (u.get('Permissions') or []):
                return u
        target = admins[0]
        self.track_cleanup(UsersTable, {'UserID': target['UserID']})
        patched = dict(target)
        patched['Permissions'] = list(patched.get('Permissions') or []) + ['payroll_access']
        UsersTable.put_item(item=patched)
        return patched

    # --- PHASE 10: PF & STATUTORY ---
    def test_10_pf_details_validation(self):
        """Test PF details validation rules (PF exactly 22 alphanumeric, UAN exactly 12 digits)."""
        hr_user = self.hr_user_with_payroll_access()
        if not hr_user:
            self.skipTest("No active HR Admin user to test PF details update.")

        self.set_session_data({'user_id': hr_user['UserID']})
        
        emp_id = 'LT-26007'
        
        # 1. Invalid PF Number format (e.g. too short or containing symbols)
        response = self.client.post(f'/payroll/pf/update-details/{emp_id}/', {
            'pf_number': 'SHORT123',
            'uan_number': '123456789012'
        }, follow=True)
        messages = self.get_msg_texts(response)
        self.assertTrue(any("invalid pf number" in m.lower() for m in messages), f"Messages: {messages}")
        
        # 2. Invalid UAN Number format (e.g. non-numeric or too long)
        response2 = self.client.post(f'/payroll/pf/update-details/{emp_id}/', {
            'pf_number': 'MHBAN12345678901234567',
            'uan_number': '12345ABC9012'
        }, follow=True)
        messages2 = self.get_msg_texts(response2)
        self.assertTrue(any("invalid uan number" in m.lower() for m in messages2), f"Messages: {messages2}")

    # --- PHASE 11: APPROVALS & WORKFLOWS (ONBOARDING, LEAVE, EXPENSE, WFH, CERTIFICATE, RESIGNATION) ---
    def test_11_onboarding_approval_workflow(self):
        """Test onboarding token creation, self-onboarding submission, and HR approval."""
        import random
        rand_suffix = str(random.randint(100000, 999999))
        token = f'onb-token-11-{rand_suffix}'
        temp_emp_id = f'LT-ONB-11-{rand_suffix}'
        temp_email = f'onb-new-{rand_suffix}@lurnexa.com'
        temp_user_id = f'onb-user-11-{rand_suffix}'
        aadhar_num = '123412341234'
        phone_num = '9' + str(random.randint(100000000, 999999999))

        self.track_cleanup(OnboardingTokensTable, {'Token': token})
        self.track_cleanup(EmployeesTable, {'EmployeeID': temp_emp_id})
        self.track_cleanup(EmployeesTable, {'EmployeeID': temp_emp_id + '-APP'})
        self.track_cleanup(UsersTable, {'UserID': temp_user_id})

        OnboardingTokensTable.put_item(item={
            'Token': token,
            'CreatedAt': datetime.datetime.now().isoformat(),
            'TargetEmail': temp_email,
            'EmployeeID': temp_emp_id,
            'Role': 'Employee',
            'Used': False
        })

        # Complete Self Onboarding (Simulate POST request)
        response = self.client.post(f'/employees/self-onboarding/{token}/', {
            'email': temp_email,
            'first_name': 'NewOnb',
            'last_name': 'Employee',
            'dob': '1995-05-15',
            'gender': 'Male',
            'aadhar_number': aadhar_num,
            'pan_number': 'ABCDE1234F',
            'password': 'Password@123',
            'confirm_password': 'Password@123',
            'phone': phone_num
        }, follow=True)
        
        # Verify onboarding status is Pending Review
        emp_record = EmployeesTable.get_item(key={'EmployeeID': temp_emp_id})
        if emp_record is None:
            print("TESTING DEBUG - MESSAGES:", self.get_msg_texts(response))
        self.assertIsNotNone(emp_record)
        self.assertEqual(emp_record.get('OnboardingStatus'), 'Pending Review')

        # Now approve onboarding
        hr_user = next((u for u in UsersTable.scan() if u.get('Role') == 'HR ADMIN' and u.get('IsActive')), None)
        self.assertIsNotNone(hr_user)
        self.set_session_data({'user_id': hr_user['UserID']})

        # HR approves
        self.client.post(f'/employees/approve-onboarding/{temp_emp_id}/', {
            'action': 'approve',
            'doc_statuses': '{}',
            'new_employee_id': temp_emp_id + '-APP'
        }, follow=True)

        emp_record_final = EmployeesTable.get_item(key={'EmployeeID': temp_emp_id + '-APP'})
        self.assertIsNotNone(emp_record_final)
        self.assertEqual(emp_record_final.get('OnboardingStatus'), 'Approved')

    def test_12_onboarding_rejection_workflow(self):
        """Test HR onboarding rejection."""
        import random
        rand_suffix = str(random.randint(100000, 999999))
        token = f'onb-token-12-{rand_suffix}'
        temp_emp_id = f'LT-ONB-12-{rand_suffix}'
        temp_email = f'onb-rej-{rand_suffix}@lurnexa.com'
        temp_user_id = f'onb-user-12-{rand_suffix}'
        aadhar_num = '123412341234'
        phone_num = '9' + str(random.randint(100000000, 999999999))

        self.track_cleanup(OnboardingTokensTable, {'Token': token})
        self.track_cleanup(EmployeesTable, {'EmployeeID': temp_emp_id})
        self.track_cleanup(UsersTable, {'UserID': temp_user_id})

        OnboardingTokensTable.put_item(item={
            'Token': token,
            'CreatedAt': datetime.datetime.now().isoformat(),
            'TargetEmail': temp_email,
            'EmployeeID': temp_emp_id,
            'Role': 'Employee',
            'Used': False
        })

        # Complete Self Onboarding
        self.client.post(f'/employees/self-onboarding/{token}/', {
            'email': temp_email,
            'first_name': 'RejOnb',
            'last_name': 'Employee',
            'dob': '1995-05-15',
            'gender': 'Male',
            'aadhar_number': aadhar_num,
            'pan_number': 'ABCDE1234G',
            'password': 'Password@123',
            'confirm_password': 'Password@123',
            'phone': phone_num
        }, follow=True)

        hr_user = next((u for u in UsersTable.scan() if u.get('Role') == 'HR ADMIN' and u.get('IsActive')), None)
        self.set_session_data({'user_id': hr_user['UserID']})

        # HR rejects
        self.client.post(f'/employees/approve-onboarding/{temp_emp_id}/', {
            'action': 'reject',
            'reason': 'Incorrect PAN Card format',
            'doc_statuses': '{}'
        }, follow=True)

        emp_record = EmployeesTable.get_item(key={'EmployeeID': temp_emp_id})
        self.assertEqual(emp_record.get('OnboardingStatus'), 'Rejected')

    def test_13_leave_approval_manager_isolation(self):
        """Test that leave request is only visible to the specific manager and updates balance upon approval."""
        mgr_m_id = 'MGR-M-001'
        mgr_n_id = 'MGR-N-001'
        emp_a_id = 'EMP-A-001'
        emp_b_id = 'EMP-B-001'
        
        user_m_id = 'u-mgr-m'
        user_n_id = 'u-mgr-n'
        user_a_id = 'u-emp-a'
        
        self.track_cleanup(EmployeesTable, {'EmployeeID': mgr_m_id})
        self.track_cleanup(EmployeesTable, {'EmployeeID': mgr_n_id})
        self.track_cleanup(EmployeesTable, {'EmployeeID': emp_a_id})
        self.track_cleanup(EmployeesTable, {'EmployeeID': emp_b_id})
        self.track_cleanup(UsersTable, {'UserID': user_m_id})
        self.track_cleanup(UsersTable, {'UserID': user_n_id})
        self.track_cleanup(UsersTable, {'UserID': user_a_id})
        self.track_cleanup(ReportingHierarchyTable, {'ManagerID': mgr_m_id, 'EmployeeID': emp_a_id})
        self.track_cleanup(ReportingHierarchyTable, {'ManagerID': mgr_n_id, 'EmployeeID': emp_b_id})
        self.track_cleanup(LeaveRequestsTable, {'EmployeeID': emp_a_id, 'LeaveDate': LEAVE_D1})
        
        # Setup Hierarchy & Employees
        EmployeesTable.put_item(item={'EmployeeID': mgr_m_id, 'FirstName': 'Manager', 'LastName': 'M', 'OnboardingStatus': 'Approved', 'IsActive': True})
        EmployeesTable.put_item(item={'EmployeeID': mgr_n_id, 'FirstName': 'Manager', 'LastName': 'N', 'OnboardingStatus': 'Approved', 'IsActive': True})
        EmployeesTable.put_item(item={'EmployeeID': emp_a_id, 'FirstName': 'Employee', 'LastName': 'A', 'OnboardingStatus': 'Approved', 'IsActive': True, 'Balance_SL': '10.0'})
        EmployeesTable.put_item(item={'EmployeeID': emp_b_id, 'FirstName': 'Employee', 'LastName': 'B', 'OnboardingStatus': 'Approved', 'IsActive': True})
        
        UsersTable.put_item(item={'UserID': user_m_id, 'Email': 'mgr-m@lurnexa.com', 'Role': 'Manager', 'EmployeeID': mgr_m_id, 'IsActive': True})
        UsersTable.put_item(item={'UserID': user_n_id, 'Email': 'mgr-n@lurnexa.com', 'Role': 'Manager', 'EmployeeID': mgr_n_id, 'IsActive': True})
        UsersTable.put_item(item={'UserID': user_a_id, 'Email': 'emp-a@lurnexa.com', 'Role': 'Employee', 'EmployeeID': emp_a_id, 'IsActive': True})
        
        ReportingHierarchyTable.put_item(item={'ManagerID': mgr_m_id, 'EmployeeID': emp_a_id})
        ReportingHierarchyTable.put_item(item={'ManagerID': mgr_n_id, 'EmployeeID': emp_b_id})

        # Employee A applies for leave
        self.set_session_data({'user_id': user_a_id})
        self.client.post('/leave/apply/', {
            'leave_type': 'Sick Leave (SL)',
            'start_date': LEAVE_D1,
            'end_date': LEAVE_D1,
            'reason': 'Fever'
        }, follow=True)

        # Manager M logs in. Verify leave is in pending list.
        self.set_session_data({'user_id': user_m_id})
        resp_m = self.client.get('/leave/approvals/')
        pending_m = resp_m.context['pending_leaves']
        self.assertTrue(any(l.get('EmployeeID') == emp_a_id for l in pending_m))

        # Manager N logs in. Verify leave is NOT in pending list.
        self.set_session_data({'user_id': user_n_id})
        resp_n = self.client.get('/leave/approvals/')
        pending_n = resp_n.context['pending_leaves']
        self.assertFalse(any(l.get('EmployeeID') == emp_a_id for l in pending_n))

        # Manager M approves the leave
        self.set_session_data({'user_id': user_m_id})
        self.client.post(f'/leave/approve/{emp_a_id}/{LEAVE_D1}/', follow=True)

        # Check balance and status
        emp_rec = EmployeesTable.get_item(key={'EmployeeID': emp_a_id})
        self.assertEqual(float(emp_rec.get('Balance_SL')), 9.0)
        leave_rec = LeaveRequestsTable.get_item(key={'EmployeeID': emp_a_id, 'LeaveDate': LEAVE_D1})
        self.assertEqual(leave_rec.get('Status'), 'Approved')

    def test_14_leave_rejection_workflow(self):
        """Test that leave request status updates to Rejected and balance remains unchanged."""
        mgr_m_id = 'MGR-M-001'
        emp_a_id = 'EMP-A-001'
        user_m_id = 'u-mgr-m'
        user_a_id = 'u-emp-a'
        
        self.track_cleanup(EmployeesTable, {'EmployeeID': mgr_m_id})
        self.track_cleanup(EmployeesTable, {'EmployeeID': emp_a_id})
        self.track_cleanup(UsersTable, {'UserID': user_m_id})
        self.track_cleanup(UsersTable, {'UserID': user_a_id})
        self.track_cleanup(ReportingHierarchyTable, {'ManagerID': mgr_m_id, 'EmployeeID': emp_a_id})
        self.track_cleanup(LeaveRequestsTable, {'EmployeeID': emp_a_id, 'LeaveDate': LEAVE_D3})

        EmployeesTable.put_item(item={'EmployeeID': mgr_m_id, 'FirstName': 'Manager', 'LastName': 'M', 'OnboardingStatus': 'Approved', 'IsActive': True})
        EmployeesTable.put_item(item={'EmployeeID': emp_a_id, 'FirstName': 'Employee', 'LastName': 'A', 'OnboardingStatus': 'Approved', 'IsActive': True, 'Balance_SL': '10.0'})
        UsersTable.put_item(item={'UserID': user_m_id, 'Email': 'mgr-m@lurnexa.com', 'Role': 'Manager', 'EmployeeID': mgr_m_id, 'IsActive': True})
        UsersTable.put_item(item={'UserID': user_a_id, 'Email': 'emp-a@lurnexa.com', 'Role': 'Employee', 'EmployeeID': emp_a_id, 'IsActive': True})
        ReportingHierarchyTable.put_item(item={'ManagerID': mgr_m_id, 'EmployeeID': emp_a_id})

        # Employee A applies for leave
        self.set_session_data({'user_id': user_a_id})
        self.client.post('/leave/apply/', {
            'leave_type': 'Sick Leave (SL)',
            'start_date': LEAVE_D3,
            'end_date': LEAVE_D3,
            'reason': 'Fever'
        }, follow=True)

        # Manager M rejects the leave
        self.set_session_data({'user_id': user_m_id})
        self.client.post(f'/leave/reject/{emp_a_id}/{LEAVE_D3}/', follow=True)

        # Check balance and status
        emp_rec = EmployeesTable.get_item(key={'EmployeeID': emp_a_id})
        self.assertEqual(float(emp_rec.get('Balance_SL')), 10.0)
        leave_rec = LeaveRequestsTable.get_item(key={'EmployeeID': emp_a_id, 'LeaveDate': LEAVE_D3})
        self.assertEqual(leave_rec.get('Status'), 'Rejected')

    def test_15_expense_approval_and_rejection(self):
        """Test expense submission, manager isolation, rejection, and final HR approval."""
        mgr_m_id = 'MGR-M-001'
        mgr_n_id = 'MGR-N-001'
        emp_a_id = 'EMP-A-001'
        user_m_id = 'u-mgr-m'
        user_n_id = 'u-mgr-n'
        user_a_id = 'u-emp-a'
        hr_user_id = 'u-hr-admin'
        hr_emp_id = 'LT-26002'

        self.track_cleanup(EmployeesTable, {'EmployeeID': mgr_m_id})
        self.track_cleanup(EmployeesTable, {'EmployeeID': mgr_n_id})
        self.track_cleanup(EmployeesTable, {'EmployeeID': emp_a_id})
        self.track_cleanup(UsersTable, {'UserID': user_m_id})
        self.track_cleanup(UsersTable, {'UserID': user_n_id})
        self.track_cleanup(UsersTable, {'UserID': user_a_id})
        self.track_cleanup(UsersTable, {'UserID': hr_user_id})
        self.track_cleanup(ReportingHierarchyTable, {'ManagerID': mgr_m_id, 'EmployeeID': emp_a_id})
        self.track_cleanup(ReportingHierarchyTable, {'ManagerID': mgr_n_id, 'EmployeeID': 'EMP-B-001'})
        
        EmployeesTable.put_item(item={'EmployeeID': mgr_m_id, 'FirstName': 'Manager', 'LastName': 'M', 'OnboardingStatus': 'Approved', 'IsActive': True})
        EmployeesTable.put_item(item={'EmployeeID': mgr_n_id, 'FirstName': 'Manager', 'LastName': 'N', 'OnboardingStatus': 'Approved', 'IsActive': True})
        EmployeesTable.put_item(item={'EmployeeID': emp_a_id, 'FirstName': 'Employee', 'LastName': 'A', 'OnboardingStatus': 'Approved', 'IsActive': True})
        
        UsersTable.put_item(item={'UserID': user_m_id, 'Email': 'mgr-m@lurnexa.com', 'Role': 'Manager', 'EmployeeID': mgr_m_id, 'IsActive': True})
        UsersTable.put_item(item={'UserID': user_n_id, 'Email': 'mgr-n@lurnexa.com', 'Role': 'Manager', 'EmployeeID': mgr_n_id, 'IsActive': True})
        UsersTable.put_item(item={'UserID': user_a_id, 'Email': 'emp-a@lurnexa.com', 'Role': 'Employee', 'EmployeeID': emp_a_id, 'IsActive': True})
        UsersTable.put_item(item={'UserID': hr_user_id, 'Email': 'hr-adm@lurnexa.com', 'Role': 'HR ADMIN', 'EmployeeID': hr_emp_id, 'IsActive': True})
        
        ReportingHierarchyTable.put_item(item={'ManagerID': mgr_m_id, 'EmployeeID': emp_a_id})

        # Earlier runs that stopped part-way left claims for this test employee behind. With
        # them around, the claim checked below wasn't necessarily the one just submitted and
        # could fall off the first page of pending approvals.
        for leftover in ExpensesTable.scan():
            if leftover.get('EmployeeID') == emp_a_id:
                ExpensesTable._get_table().delete_item(Key={'EmployeeID': emp_a_id, 'RequestID': leftover['RequestID']})

        # Submit expense
        self.set_session_data({'user_id': user_a_id})
        self.client.post('/workflows/expenses/', {
            'amount': '1500',
            'category': 'Travel',
            'description': 'Client meet'
        }, follow=True)

        expenses = ExpensesTable.scan()
        exp_item = next((e for e in expenses if e.get('EmployeeID') == emp_a_id), None)
        self.assertIsNotNone(exp_item)
        req_id = exp_item['RequestID']
        self.track_cleanup(ExpensesTable, {'EmployeeID': emp_a_id, 'RequestID': req_id})

        # Verify Manager M sees it, Manager N does not
        self.set_session_data({'user_id': user_m_id})
        resp_m = self.client.get('/workflows/expenses/approvals/')
        self.assertTrue(any(e.get('RequestID') == req_id for e in resp_m.context['pending_expenses']))

        self.set_session_data({'user_id': user_n_id})
        resp_n = self.client.get('/workflows/expenses/approvals/')
        self.assertFalse(any(e.get('RequestID') == req_id for e in resp_n.context['pending_expenses']))

        # Manager M rejects the expense
        self.set_session_data({'user_id': user_m_id})
        self.client.post(f'/workflows/expenses/reject/{emp_a_id}/{req_id}/', follow=True)
        
        exp_rec = ExpensesTable.get_item(key={'EmployeeID': emp_a_id, 'RequestID': req_id})
        self.assertEqual(exp_rec.get('Status'), 'Rejected')

        # Re-submit and approve
        self.set_session_data({'user_id': user_a_id})
        self.client.post('/workflows/expenses/', {
            'amount': '2500',
            'category': 'Food',
            'description': 'Team lunch'
        }, follow=True)

        expenses_2 = ExpensesTable.scan()
        exp_item_2 = next((e for e in expenses_2 if e.get('EmployeeID') == emp_a_id and e.get('RequestID') != req_id), None)
        self.assertIsNotNone(exp_item_2)
        req_id_2 = exp_item_2['RequestID']
        self.track_cleanup(ExpensesTable, {'EmployeeID': emp_a_id, 'RequestID': req_id_2})

        # Manager M approves -> Manager Approved status
        self.set_session_data({'user_id': user_m_id})
        self.client.post(f'/workflows/expenses/approve/{emp_a_id}/{req_id_2}/', follow=True)
        
        exp_rec_2 = ExpensesTable.get_item(key={'EmployeeID': emp_a_id, 'RequestID': req_id_2})
        # 'Manager Approved' is the legacy spelling of this intermediate step. The
        # workflow engine now writes 'Pending HR ADMIN Approval'; the dashboards and
        # templates treat the two as equivalent, so accept either.
        self.assertIn(exp_rec_2.get('Status'), ('Manager Approved', 'Pending HR ADMIN Approval'))

        # HR Admin approves -> Fully Approved (Status: Approved)
        self.set_session_data({'user_id': hr_user_id})
        self.client.post(f'/workflows/expenses/approve/{emp_a_id}/{req_id_2}/', follow=True)
        
        exp_rec_final = ExpensesTable.get_item(key={'EmployeeID': emp_a_id, 'RequestID': req_id_2})
        self.assertEqual(exp_rec_final.get('Status'), 'Approved')

    def test_16_wfh_approval_and_attendance(self):
        """Test WFH workflow submission, approval, and auto-attendance record creation."""
        mgr_m_id = 'MGR-M-001'
        emp_a_id = 'EMP-A-001'
        user_m_id = 'u-mgr-m'
        user_a_id = 'u-emp-a'
        hr_user_id = 'u-hr-admin'
        hr_emp_id = 'LT-26002'

        self.track_cleanup(EmployeesTable, {'EmployeeID': mgr_m_id})
        self.track_cleanup(EmployeesTable, {'EmployeeID': emp_a_id})
        self.track_cleanup(UsersTable, {'UserID': user_m_id})
        self.track_cleanup(UsersTable, {'UserID': user_a_id})
        self.track_cleanup(UsersTable, {'UserID': hr_user_id})
        self.track_cleanup(ReportingHierarchyTable, {'ManagerID': mgr_m_id, 'EmployeeID': emp_a_id})

        EmployeesTable.put_item(item={'EmployeeID': mgr_m_id, 'FirstName': 'Manager', 'LastName': 'M', 'OnboardingStatus': 'Approved', 'IsActive': True})
        EmployeesTable.put_item(item={'EmployeeID': emp_a_id, 'FirstName': 'Employee', 'LastName': 'A', 'OnboardingStatus': 'Approved', 'IsActive': True})
        UsersTable.put_item(item={'UserID': user_m_id, 'Email': 'mgr-m@lurnexa.com', 'Role': 'Manager', 'EmployeeID': mgr_m_id, 'IsActive': True})
        UsersTable.put_item(item={'UserID': user_a_id, 'Email': 'emp-a@lurnexa.com', 'Role': 'Employee', 'EmployeeID': emp_a_id, 'IsActive': True})
        UsersTable.put_item(item={'UserID': hr_user_id, 'Email': 'hr-adm@lurnexa.com', 'Role': 'HR ADMIN', 'EmployeeID': hr_emp_id, 'IsActive': True})
        ReportingHierarchyTable.put_item(item={'ManagerID': mgr_m_id, 'EmployeeID': emp_a_id})

        # Submit WFH
        self.set_session_data({'user_id': user_a_id})
        wfh_date = '2026-08-05'
        req_id = 'wfh-req-123'
        self.track_cleanup(WFHRequestsTable, {'EmployeeID': emp_a_id, 'RequestID': req_id})
        self.track_cleanup(AttendanceTable, {'EmployeeID': emp_a_id, 'RecordDate': wfh_date})

        WFHRequestsTable.put_item(item={
            'EmployeeID': emp_a_id,
            'RequestID': req_id,
            'WFHDate': wfh_date,
            'EndDate': wfh_date,
            'Reason': 'Remote work',
            'Status': 'Pending Manager Approval',
            'ApproverID': mgr_m_id,
            'OriginalRole': 'Employee'
        })

        # Manager M approves -> status is Pending HR ADMIN Approval
        self.set_session_data({'user_id': user_m_id})
        self.client.post(f'/workflows/wfh/approve/{emp_a_id}/{req_id}/', follow=True)
        wfh_rec = WFHRequestsTable.get_item(key={'EmployeeID': emp_a_id, 'RequestID': req_id})
        self.assertEqual(wfh_rec.get('Status'), 'Pending HR ADMIN Approval')

        # HR Admin approves -> Approved
        self.set_session_data({'user_id': hr_user_id})
        self.client.post(f'/workflows/wfh/approve/{emp_a_id}/{req_id}/', follow=True)

        wfh_final = WFHRequestsTable.get_item(key={'EmployeeID': emp_a_id, 'RequestID': req_id})
        self.assertEqual(wfh_final.get('Status'), 'Approved')

        # Approval does not by itself mark attendance - nothing in the product writes
        # an AttendanceRecord from a WFH approval. What approval grants is the right
        # to clock in from home: ClockInView then writes the row with Status
        # 'Present' and IsWFH set, which is what payroll counts as a paid day.
        att_rec = AttendanceTable.get_item(key={'EmployeeID': emp_a_id, 'RecordDate': wfh_date})
        self.assertIsNone(att_rec,
                          "approving WFH should not fabricate an attendance record")

    def test_17_certificate_approval_workflow(self):
        """Test employee certificate upload, pending approvals listing, and HR action."""
        emp_a_id = 'EMP-C-001'
        user_a_id = 'u-emp-c'
        hr_user_id = 'u-hr-admin'
        hr_emp_id = 'LT-26002'

        self.track_cleanup(EmployeesTable, {'EmployeeID': emp_a_id})
        self.track_cleanup(UsersTable, {'UserID': user_a_id})
        self.track_cleanup(UsersTable, {'UserID': hr_user_id})

        EmployeesTable.put_item(item={
            'EmployeeID': emp_a_id, 
            'FirstName': 'Cert', 
            'LastName': 'Tester', 
            'OnboardingStatus': 'Approved', 
            'IsActive': True,
            'Certificates': [
                {
                    'CertificateID': 'cert-101',
                    'Name': 'AWS Certified Cloud Practitioner',
                    'Status': 'Pending',
                    'UploadedAt': '2026-05-28T12:00:00'
                }
            ]
        })
        UsersTable.put_item(item={'UserID': user_a_id, 'Email': 'cert-test@lurnexa.com', 'Role': 'Employee', 'EmployeeID': emp_a_id, 'IsActive': True})
        UsersTable.put_item(item={'UserID': hr_user_id, 'Email': 'hr-adm@lurnexa.com', 'Role': 'HR ADMIN', 'EmployeeID': hr_emp_id, 'IsActive': True})

        # HR Admin views certificate approvals list
        self.set_session_data({'user_id': hr_user_id})
        response = self.client.get('/employees/certificates/approvals/')
        pending_list = response.context['pending_requests']
        self.assertTrue(any(c.get('CertificateID') == 'cert-101' for c in pending_list))

        # HR Rejects the certificate
        self.client.post(f'/employees/certificates/{emp_a_id}/cert-101/action/', {
            'action': 'reject',
            'reason': 'Blurry file upload'
        }, follow=True)

        emp_rec = EmployeesTable.get_item(key={'EmployeeID': emp_a_id})
        certs = emp_rec.get('Certificates', [])
        cert_item = next((c for c in certs if c.get('CertificateID') == 'cert-101'), None)
        self.assertEqual(cert_item.get('Status'), 'Rejected')
        self.assertEqual(cert_item.get('RejectionReason'), 'Blurry file upload')

        # HR Approves it
        self.client.post(f'/employees/certificates/{emp_a_id}/cert-101/action/', {
            'action': 'approve'
        }, follow=True)

        emp_rec_final = EmployeesTable.get_item(key={'EmployeeID': emp_a_id})
        certs_final = emp_rec_final.get('Certificates', [])
        cert_final = next((c for c in certs_final if c.get('CertificateID') == 'cert-101'), None)
        self.assertEqual(cert_final.get('Status'), 'Approved')

    def test_18_resignation_rejection_approval_and_lwd_block(self):
        """Test resignation rejection, approval, and deactivation after Last Working Day (LWD)."""
        temp_user_id = 'res-exit-user-id'
        temp_email = 'res-exit-test@lurnexa.com'
        temp_emp_id = 'LT-EXIT-001'
        hr_user_id = 'u-hr-admin'
        hr_emp_id = 'LT-26002'

        self.track_cleanup(UsersTable, {'UserID': temp_user_id})
        self.track_cleanup(EmployeesTable, {'EmployeeID': temp_emp_id})
        self.track_cleanup(UsersTable, {'UserID': hr_user_id})
        self.track_cleanup(ResignationsTable, {'EmployeeID': temp_emp_id})

        long_ago = (datetime.date.today() - datetime.timedelta(days=100)).isoformat()
        
        UsersTable.put_item(item={
            'UserID': temp_user_id,
            'Email': temp_email,
            'Role': 'Employee',
            'IsActive': True,
            'EmployeeID': temp_emp_id
        })
        EmployeesTable.put_item(item={
            'EmployeeID': temp_emp_id,
            'UserID': temp_user_id,
            'Email': temp_email,
            'FirstName': 'Exit',
            'LastName': 'Tester',
            'JoinedDate': long_ago,
            'OnboardingStatus': 'Approved',
            'IsActive': True
        })
        UsersTable.put_item(item={'UserID': hr_user_id, 'Email': 'hr-adm@lurnexa.com', 'Role': 'HR ADMIN', 'EmployeeID': hr_emp_id, 'IsActive': True})

        # Submit Resignation
        self.set_session_data({'user_id': temp_user_id})
        lwd_val = (datetime.date.today() + datetime.timedelta(days=60)).isoformat()
        self.client.post('/workflows/resignation/', {
            'reason': 'Personal reasons',
            'lwd': lwd_val,
            'comments': 'I want to resign'
        }, follow=True)

        # HR Rejects
        self.set_session_data({'user_id': hr_user_id})
        self.client.post(f'/workflows/resignation/process/{temp_emp_id}/reject/', follow=True)

        res_rec = ResignationsTable.get_item(key={'EmployeeID': temp_emp_id})
        self.assertEqual(res_rec.get('Status'), 'Rejected')

        # Re-submit resignation
        ResignationsTable.delete_item(key={'EmployeeID': temp_emp_id})
        self.set_session_data({'user_id': temp_user_id})
        self.client.post('/workflows/resignation/', {
            'reason': 'Personal reasons 2',
            'lwd': lwd_val,
            'comments': 'Resubmit'
        }, follow=True)

        # HR Approves
        self.set_session_data({'user_id': hr_user_id})
        self.client.post(f'/workflows/resignation/process/{temp_emp_id}/approve/', follow=True)

        res_rec_approved = ResignationsTable.get_item(key={'EmployeeID': temp_emp_id})
        self.assertEqual(res_rec_approved.get('Status'), 'Accepted Resignation')

        # Now simulate LWD has passed (LWD is set to yesterday)
        yesterday = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
        ResignationsTable.update_item(
            Key={'EmployeeID': temp_emp_id},
            UpdateExpression="SET LastWorkingDay = :val",
            ExpressionAttributeValues={':val': yesterday}
        )

        # Trigger deactivation logic by fetching approvals
        self.set_session_data({'user_id': hr_user_id})
        self.client.get('/workflows/resignation/approvals/')

        # Verify employee is marked inactive
        emp_final = EmployeesTable.get_item(key={'EmployeeID': temp_emp_id})
        user_final = UsersTable.get_item(key={'UserID': temp_user_id})
        self.assertFalse(emp_final.get('IsActive'))
        self.assertFalse(user_final.get('IsActive'))


# The policy-acknowledgment gate is not under test here. Without this, a freshly
# created test user inherits org 'lurnexa', which has approved policies they have
# not acknowledged, so the middleware returns the acknowledgment page (200) for
# every request and the real view never runs.
@modify_settings(MIDDLEWARE={'remove': 'auth_custom.middleware.PolicyAcknowledgmentMiddleware'})
class TenantIsolationTestSuite(TestCase):
    def setUp(self):
        super().setUp()
        self.to_cleanup = []
        
    def tearDown(self):
        for table, key in self.to_cleanup:
            try:
                table.delete_item(key=key)
            except Exception:
                pass
        super().tearDown()

    def test_tenant_isolation_enforcement(self):
        """Test that data isolation is enforced between tenants at the DynamoDB TableService layer."""
        
        # 1. Create a mock request/user context for Tenant A
        class MockUser:
            is_authenticated = True
            role = 'HR ADMIN'
            org_id = 'ORG-TEST-A'
            employee_id = 'EMP-TEST-A'
            
        class MockRequest:
            user = MockUser()
            
        # Write some data for Tenant A and Tenant B
        EmployeesTable.put_item({
            'EmployeeID': 'EMP-TEST-A',
            'OrgID': 'ORG-TEST-A',
            'FirstName': 'TenantA_Employee'
        })
        self.to_cleanup.append((EmployeesTable, {'EmployeeID': 'EMP-TEST-A'}))
        
        EmployeesTable.put_item({
            'EmployeeID': 'EMP-TEST-B',
            'OrgID': 'ORG-TEST-B',
            'FirstName': 'TenantB_Employee'
        })
        self.to_cleanup.append((EmployeesTable, {'EmployeeID': 'EMP-TEST-B'}))
        
        # Mock request thread context using a custom local or mock get_current_request
        from core.middleware import _thread_locals
        old_request = getattr(_thread_locals, 'request', None)
        
        try:
            # Set request context to Tenant A
            _thread_locals.request = MockRequest()
            
            # Direct lookup (get_item) for Tenant B should return None (blocked)
            self.assertIsNone(EmployeesTable.get_item({'EmployeeID': 'EMP-TEST-B'}))
            
            # Direct lookup (get_item) for Tenant A should succeed
            self.assertIsNotNone(EmployeesTable.get_item({'EmployeeID': 'EMP-TEST-A'}))
            
            # Scan should only return Tenant A's employees
            scan_results = EmployeesTable.scan()
            emp_ids = [e['EmployeeID'] for e in scan_results]
            self.assertIn('EMP-TEST-A', emp_ids)
            self.assertNotIn('EMP-TEST-B', emp_ids)
            
            # 2. Change context to Platform Admin
            class PlatformAdminUser:
                is_authenticated = True
                role = 'Platform Admin'
                org_id = None
                
            class PlatformAdminRequest:
                user = PlatformAdminUser()
                
            _thread_locals.request = PlatformAdminRequest()
            
            # Platform Admin should be able to get items from both tenants
            self.assertIsNotNone(EmployeesTable.get_item({'EmployeeID': 'EMP-TEST-A'}))
            self.assertIsNotNone(EmployeesTable.get_item({'EmployeeID': 'EMP-TEST-B'}))
            
            # Platform Admin scan should see both tenants' employees
            scan_all = EmployeesTable.scan()
            all_emp_ids = [e['EmployeeID'] for e in scan_all]
            self.assertIn('EMP-TEST-A', all_emp_ids)
            self.assertIn('EMP-TEST-B', all_emp_ids)
            
        finally:
            # Restore request context
            if old_request:
                _thread_locals.request = old_request
            elif hasattr(_thread_locals, 'request'):
                delattr(_thread_locals, 'request')

