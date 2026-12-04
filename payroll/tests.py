from django.test import TestCase, SimpleTestCase
from payroll.views import process_payroll_logic, get_attendance_summary
from payroll import statutory
from decimal import Decimal
import datetime

class PayrollLogicTests(TestCase):
    def setUp(self):
        self.standard_employee = {
            'EmployeeID': 'EMP001',
            'SalaryPA': '1200000',  # 12 LPA (100k/month)
            'pf_enabled': True,
            'is_pf_applicable': True,
            'EmployeePFContribution': '12',
            'EmployerPFContribution': '12',
            'EPS_Eligible': True,
            'EDLI_Applicable': True,
            'EmploymentType': 'Full-Time'
        }

        self.intern_employee = {
            'EmployeeID': 'INT001',
            'SalaryPA': '300000',   # 3 LPA (25k/month)
            'EmploymentType': 'Intern'
        }

        self.standard_attendance = {
            'total_days': 30,
            'paid_days': 30,
            'lop_days': 0
        }

    def test_standard_payroll_calculation(self):
        result = process_payroll_logic(self.standard_employee, self.standard_attendance, 5, 2026)

        self.assertEqual(result['GrossSalary'], Decimal('100000.00'))
        self.assertEqual(result['LOPDeduction'], Decimal('0.00'))
        self.assertEqual(result['AdjustedGross'], Decimal('100000.00'))

        # Code wages: Basic 40,000 + special allowance 20,000 (HRA is excluded) -> PF = 12% of 60,000
        self.assertEqual(result['PFWages'], Decimal('60000.00'))
        self.assertEqual(result['PF'], Decimal('7200.00'))

        # Default PT slabs (Telangana): > 20k -> 200
        self.assertEqual(result['PT'], Decimal('200.00'))

        # Above the ESI wage ceiling
        self.assertEqual(result['ESI'], Decimal('0.00'))

        # 12L - 75k standard deduction is within the 12L new-regime rebate
        self.assertEqual(result['TDS'], Decimal('0.00'))

        self.assertTrue(result['NetPay'] > 0)

    def test_intern_payroll_bypass(self):
        result = process_payroll_logic(self.intern_employee, self.standard_attendance, 5, 2026)

        self.assertEqual(result['GrossSalary'], Decimal('25000.00'))

        # Interns should not have PF, ESI, PT, or TDS
        self.assertEqual(result['PF'], Decimal('0.00'))
        self.assertEqual(result['ESI'], Decimal('0.00'))
        self.assertEqual(result['PT'], Decimal('0.00'))
        self.assertEqual(result['TDS'], Decimal('0.00'))

        self.assertEqual(result['NetPay'], Decimal('25000.00'))

    def test_extreme_lop_handling(self):
        # Admin accidentally inputs 40 days LOP for a 30 day month
        heavy_lop_attendance = {
            'total_days': 30,
            'paid_days': 0,
            'lop_days': 40
        }
        result = process_payroll_logic(self.standard_employee, heavy_lop_attendance, 5, 2026)

        # Adjusted Gross could drop below 0 if not capped
        self.assertTrue(result['AdjustedGross'] >= 0, "Adjusted Gross should not be negative")

        # ESI should not be negative
        self.assertTrue(result['ESI'] >= 0, "ESI should not be negative")

        # NetPay should never be negative
        self.assertTrue(result['NetPay'] >= 0, "NetPay should not be negative")

    def test_lop_changes_only_the_lop_deduction_and_net_pay(self):
        full = process_payroll_logic(self.standard_employee, self.standard_attendance, 5, 2026)
        half_month = {'total_days': 30, 'paid_days': 15, 'lop_days': 15}
        result = process_payroll_logic(self.standard_employee, half_month, 5, 2026)
        for field in ('PFWages', 'PF', 'EmployerPF', 'EmployerEPS', 'EmployerEDLI', 'ESI', 'EmployerESI', 'PT', 'TDS',
                      'TotalDeductions', 'Basic', 'HRA', 'GrossSalary'):
            self.assertEqual(result[field], full[field], f'{field} must not change with LOP')
        self.assertEqual(result['LOPDeduction'], Decimal('50000.00'))
        self.assertEqual(result['NetPay'], full['NetPay'] - Decimal('50000.00'))

    def test_pf_on_basic_before_labour_codes(self):
        result = process_payroll_logic(self.standard_employee, self.standard_attendance, 10, 2025)
        self.assertEqual(result['PFWages'], Decimal('40000.00'))


class RunAttendanceTests(SimpleTestCase):
    """LOP days used for a payroll run row in automatic and manual mode."""
    TODAY = datetime.date(2026, 5, 30)  # cycle 27 Apr - 26 May: 30 days
    AUTO = {'total_days': 30, 'paid_days': 28, 'lop_days': 2.0}

    def run_attendance(self, mode, days):
        from unittest import mock
        from payroll.views import build_run_attendance
        with mock.patch('payroll.views.get_attendance_summary', return_value=dict(self.AUTO)):
            return build_run_attendance({'EmployeeID': 'EMP001'}, mode, days, self.TODAY.month, self.TODAY.year)

    def test_manual_days_used(self):
        self.assertEqual(self.run_attendance('manual', '3.5'),
                         {'total_days': 30, 'paid_days': 26.5, 'lop_days': 3.5})

    def test_blank_manual_falls_back_to_automatic(self):
        self.assertEqual(self.run_attendance('manual', ''), self.AUTO)
        self.assertEqual(self.run_attendance('manual', None), self.AUTO)

    def test_manual_days_kept_within_cycle(self):
        self.assertEqual(self.run_attendance('manual', '-4')['lop_days'], 0.0)
        over = self.run_attendance('manual', '45')
        self.assertEqual((over['lop_days'], over['paid_days']), (30.0, 0.0))

    def test_manual_matching_automatic_gives_same_pay(self):
        employee = {'EmployeeID': 'EMP001', 'SalaryPA': '1200000', 'EmploymentType': 'Intern'}
        auto = process_payroll_logic(employee, self.run_attendance('automatic', ''), 5, 2026)
        manual = process_payroll_logic(employee, self.run_attendance('manual', '2'), 5, 2026)
        self.assertEqual(auto, manual)


class PayrollMonthTests(SimpleTestCase):
    """Choosing the month a payroll run is for, and who can be in it."""
    TODAY = datetime.date(2026, 10, 15)

    def test_choices_are_current_month_and_the_twelve_before(self):
        from payroll.views import payroll_month_choices
        choices = payroll_month_choices(self.TODAY)
        self.assertEqual(len(choices), 13)
        self.assertEqual(choices[0], (10, 2026))
        self.assertEqual(choices[1], (9, 2026))
        self.assertEqual(choices[-1], (10, 2025))

    def test_parse_month(self):
        from payroll.views import parse_payroll_month
        self.assertEqual(parse_payroll_month('', self.TODAY), (10, 2026))
        self.assertEqual(parse_payroll_month('sep_2026', self.TODAY), (9, 2026))
        self.assertEqual(parse_payroll_month('JAN_2026', self.TODAY), (1, 2026))
        self.assertIsNone(parse_payroll_month('nov_2026', self.TODAY), 'future months are not offered')
        self.assertIsNone(parse_payroll_month('sep_2025', self.TODAY), 'beyond the twelve earlier months')
        self.assertIsNone(parse_payroll_month('garbage', self.TODAY))

    def block(self, payslip_months=(), pending=False, is_current=False, **employee):
        from payroll.views import payroll_run_block
        emp = {'EmployeeID': 'E1', **employee}
        payslips = [{'MonthYear': m} for m in payslip_months]
        return payroll_run_block(emp, 8, 2026, payslips, {'E1'} if pending else set(), is_current)

    def test_earlier_month_runs_in_order(self):
        self.assertIsNone(self.block(['jun_2026', 'jul_2026']))
        self.assertEqual(self.block(['aug_2026']), 'Already generated')
        self.assertEqual(self.block(['jul_2026', 'sep_2026']), 'Later month already processed')

    def test_current_month_can_be_rerun(self):
        self.assertIsNone(self.block(['aug_2026'], is_current=True))

    def test_employment_dates_and_pending_batches(self):
        # August's cycle is 27 Jul - 26 Aug
        self.assertEqual(self.block(JoinedDate='2026-08-27'), 'Joined after this month')
        self.assertIsNone(self.block(JoinedDate='2026-08-26'))
        self.assertEqual(self.block(LastWorkingDate='2026-07-26'), 'Left before this month')
        self.assertIsNone(self.block(LastWorkingDate='2026-07-27'))
        self.assertEqual(self.block(pending=True, is_current=True), 'Awaiting approval')

    def test_days_before_joining_are_unpaid(self):
        from unittest import mock
        from payroll import views
        # Cycle 27 Jul - 26 Aug 2026 (31 days), no attendance, holidays or leave on record
        with mock.patch.object(views.AttendanceTable, 'scan', return_value=[]), \
                mock.patch.object(views.HolidaysTable, 'scan', return_value=[]), \
                mock.patch.object(views.LeaveRequestsTable, 'scan', return_value=[]), \
                mock.patch.object(views, 'get_local_date', return_value=self.TODAY):
            whole = views.get_attendance_summary('E1', 8, 2026)
            joined = views.get_attendance_summary('E1', 8, 2026, joined=datetime.date(2026, 8, 17))
        # Weekends are paid either way while employed; before joining, every day is unpaid
        self.assertEqual(whole['total_days'], 31)
        self.assertEqual(whole['paid_days'], 8)  # the 8 weekend days in the cycle
        self.assertEqual(joined['paid_days'], 2)  # only the weekend from 17 Aug: 22 and 23 Aug
        self.assertEqual(joined['paid_days'] + joined['lop_days'], 31)


class SalaryForMonthTests(SimpleTestCase):
    """The salary an earlier month is paid on, when it has changed since."""
    TODAY = datetime.date(2026, 10, 15)

    def salary(self, month, employee=None, letters=(), payslips=(), year=2026):
        from payroll.views import salary_for_month
        emp = {'EmployeeID': 'E1', 'SalaryPA': '1500000', **(employee or {})}
        return salary_for_month(emp, month, year, letters=list(letters), payslips=list(payslips), today=self.TODAY)

    def raised_in_august(self):
        return {'SalaryRevisions': [{'EffectiveDate': '2026-08-01', 'PreviousSalaryPA': '1200000',
                                     'SalaryPA': '1500000', 'Source': 'Hike Letter'}]}

    def test_raise_after_the_backfilled_month(self):
        emp = self.raised_in_august()
        self.assertEqual(self.salary(6, emp), 1200000)
        self.assertEqual(self.salary(7, emp), 1200000)
        # In effect from the August cycle (27 Jul - 26 Aug) onwards
        self.assertEqual(self.salary(8, emp), 1500000)
        self.assertEqual(self.salary(9, emp), 1500000)

    def test_current_month_uses_the_current_salary(self):
        emp = {'SalaryRevisions': [{'EffectiveDate': '2026-10-28', 'PreviousSalaryPA': '1200000', 'SalaryPA': '1500000'}]}
        self.assertEqual(self.salary(10, emp), 1500000)

    def test_several_raises_unwind_in_order(self):
        emp = {'SalaryRevisions': [
            {'EffectiveDate': '2026-09-01', 'PreviousSalaryPA': '1300000', 'SalaryPA': '1500000'},
            {'EffectiveDate': '2026-05-01', 'PreviousSalaryPA': '1000000', 'SalaryPA': '1300000'},
        ]}
        self.assertEqual(self.salary(4, emp), 1000000)
        self.assertEqual(self.salary(6, emp), 1300000)
        self.assertEqual(self.salary(9, emp), 1500000)

    def test_hike_letter_from_before_revisions_were_recorded(self):
        letters = [{'EmployeeID': 'E1', 'LetterID': 'L1', 'LetterType': 'Hike Letter', 'EffectiveDate': '2026-08-01',
                    'HikePercentage': '25', 'HikeApplied': True},
                   # Not applied yet, so today's salary doesn't include it
                   {'EmployeeID': 'E1', 'LetterID': 'L2', 'LetterType': 'Hike Letter', 'EffectiveDate': '2026-12-01',
                    'HikePercentage': '10', 'HikeApplied': False}]
        self.assertEqual(self.salary(6, letters=letters), 1200000)
        self.assertEqual(self.salary(8, letters=letters), 1500000)

    def test_recorded_letter_is_not_counted_twice(self):
        emp = self.raised_in_august()
        emp['SalaryRevisions'][0]['LetterID'] = 'L1'
        letters = [{'EmployeeID': 'E1', 'LetterID': 'L1', 'LetterType': 'Hike Letter', 'EffectiveDate': '2026-08-01',
                    'HikePercentage': '25', 'HikeApplied': True}]
        self.assertEqual(self.salary(6, emp, letters), 1200000)

    def test_falls_back_to_the_latest_earlier_payslip(self):
        payslips = [{'MonthYear': 'apr_2026', 'NewSalaryPA': '1000000'}, {'MonthYear': 'may_2026', 'NewSalaryPA': '1100000'}]
        # A promotion letter doesn't say what the salary was before it
        promotion = [{'EmployeeID': 'E1', 'LetterID': 'P1', 'LetterType': 'Promotion Letter', 'EffectiveDate': '2026-09-01',
                      'NewSalary': '1500000', 'PromotionApplied': True}]
        self.assertEqual(self.salary(6, letters=promotion, payslips=payslips), 1100000)
        # Nothing recorded at all: the latest payslip, then the current salary
        self.assertEqual(self.salary(6, payslips=payslips), 1100000)
        self.assertEqual(self.salary(6), 1500000)

    def test_record_salary_revision(self):
        from unittest import mock
        from core import utils
        emp = {'EmployeeID': 'E1', 'SalaryPA': '1200000'}
        with mock.patch.object(utils, 'get_local_now', return_value=datetime.datetime(2026, 8, 3, 10, 0)):
            utils.record_salary_revision(emp, 1500000.0, datetime.date(2026, 8, 1), 'Hike Letter', 'L1')
            utils.record_salary_revision(emp, '1500000', datetime.date(2026, 8, 2), 'Employee record edited')
        self.assertEqual(emp['SalaryPA'], '1500000')
        # The second call didn't change the salary, so only the raise is recorded
        self.assertEqual(emp['SalaryRevisions'], [{
            'EffectiveDate': '2026-08-01', 'PreviousSalaryPA': '1200000', 'SalaryPA': '1500000.0',
            'Source': 'Hike Letter', 'RecordedAt': '2026-08-03T10:00:00', 'LetterID': 'L1'}])


class PayrollStatutoryEngineTests(TestCase):
    """Org settings, payslip history and the TDS true-up, against DynamoDB Local."""
    ORG = 'T-PAY-STAT-ORG'

    def setUp(self):
        from core.dynamodb_service import OrganizationsTable
        OrganizationsTable.put_item({'OrgID': self.ORG, 'Name': 'Payroll Statutory Org',
                                     'ESIEnabled': True, 'PTState': 'Karnataka'})
        self.created_payslips = []
        self.attendance = {'total_days': 30, 'paid_days': 30, 'lop_days': 0}

    def tearDown(self):
        from core.dynamodb_service import OrganizationsTable, PayslipsTable
        for key in self.created_payslips:
            PayslipsTable.delete_item(key)
        OrganizationsTable.delete_item({'OrgID': self.ORG})

    def _employee(self, emp_id, salary_pa, **extra):
        emp = {'EmployeeID': emp_id, 'SalaryPA': str(salary_pa), 'EmploymentType': 'Full-Time',
               'JoinedDate': '2020-01-15'}
        emp.update(extra)
        return emp

    def _payslip(self, emp_id, month_year, **fields):
        from core.dynamodb_service import PayslipsTable
        item = {'EmployeeID': emp_id, 'MonthYear': month_year}
        item.update({k: Decimal(str(v)) for k, v in fields.items()})
        PayslipsTable.put_item(item)
        self.created_payslips.append({'EmployeeID': emp_id, 'MonthYear': month_year})

    def test_tds_trues_up_earlier_over_deduction(self):
        emp = self._employee('T-PAY-TDS-1', 1800000)
        # Apr-Sep paid at the old, wrong rate of 20,000 a month
        for my in ['apr_2026', 'may_2026', 'jun_2026', 'jul_2026', 'aug_2026', 'sep_2026']:
            self._payslip(emp['EmployeeID'], my, AdjustedGross=150000, TDS=20000, PT=200, PF=9000)
        result = process_payroll_logic(emp, self.attendance, 10, 2026)
        # 18L - 75k = 17.25L -> tax 1,45,000 + 4% cess = 1,50,800; 1,20,000 already deducted
        self.assertEqual(result['TDS'], Decimal(str(round((150800 - 120000) / 6, 2))))

    def test_tds_without_history_spreads_over_the_year(self):
        emp = self._employee('T-PAY-TDS-2', 1800000)
        result = process_payroll_logic(emp, self.attendance, 10, 2026)
        self.assertEqual(result['TDS'], Decimal(str(round(150800 / 12, 2))))

    def test_bonus_tax_is_taken_in_the_month_paid(self):
        emp = self._employee('T-PAY-TDS-3', 1800000)
        plain = process_payroll_logic(emp, self.attendance, 10, 2026)
        with_bonus = process_payroll_logic(emp, self.attendance, 10, 2026, bonus=100000)
        # The extra 1L is taxed at 20% + cess
        self.assertEqual(with_bonus['TDS'] - plain['TDS'], Decimal('20800.00'))

    def test_old_regime_employee_override(self):
        emp = self._employee('T-PAY-TDS-4', 1200000, TaxRegime='Old Regime')
        result = process_payroll_logic(emp, self.attendance, 4, 2026)
        self.assertEqual(result['TaxRegime'], 'Old Regime')
        self.assertTrue(result['TDS'] > 0)

    def test_esi_and_state_pt_for_low_wage_employee(self):
        emp = self._employee('T-PAY-ESI-1', 240000, OrgID=self.ORG)  # 20,000 a month
        result = process_payroll_logic(emp, self.attendance, 5, 2026)
        self.assertEqual(result['ESI'], Decimal('150.00'))
        self.assertEqual(result['EmployerESI'], Decimal('650.00'))
        # Karnataka: no PT below 25,000
        self.assertEqual(result['PT'], Decimal('0.00'))

    def test_half_yearly_pt_for_work_state(self):
        emp = self._employee('T-PAY-PT-1', 240000, WorkState='Tamil Nadu')  # 20,000 a month
        self.assertEqual(process_payroll_logic(emp, self.attendance, 8, 2026)['PT'], Decimal('0.00'))
        for my in ['apr_2026', 'may_2026', 'jun_2026', 'jul_2026', 'aug_2026']:
            self._payslip(emp['EmployeeID'], my, AdjustedGross=20000)
        # Half-year income 1,20,000 -> top slab
        self.assertEqual(process_payroll_logic(emp, self.attendance, 9, 2026)['PT'], Decimal('1250.00'))

    def test_statutory_arrears_recalculate_and_settle(self):
        from core.dynamodb_service import EmployeesTable
        from payroll.views import compute_statutory_arrears, get_employee_payslips, settle_statutory_arrears, _plain_arrears
        emp = self._employee('T-PAY-ARR-1', 1200000)
        EmployeesTable.put_item(dict(emp))
        self.addCleanup(EmployeesTable.delete_item, {'EmployeeID': emp['EmployeeID']})
        # December 2025 was paid with PF on Basic alone
        self._payslip(emp['EmployeeID'], 'dec_2025', Basic=40000, HRA=40000, SpecialAllowance=20000,
                      GrossSalary=100000, AdjustedGross=100000, PF=4800, EmployerPF=3550.5,
                      EmployerEPS=1249.5, EmployerEDLI=75, ESI=0, EmployerESI=0)
        arrears = compute_statutory_arrears(emp, get_employee_payslips(emp['EmployeeID']), 11, 2025, 10, 2026, org_rec={})
        self.assertEqual(arrears['Months']['dec_2025'], {'PF': 2400.0, 'EmployerPF': 2400.0})

        # Approved arrears are deducted in the next run, then recorded against December
        EmployeesTable.update_item(Key={'EmployeeID': emp['EmployeeID']},
                                   UpdateExpression="SET PendingStatutoryArrears = :a",
                                   ExpressionAttributeValues={':a': _plain_arrears(arrears)})
        current = process_payroll_logic(EmployeesTable.get_item({'EmployeeID': emp['EmployeeID']}), self.attendance, 10, 2026)
        self.assertEqual(current['PFArrears'], Decimal('2400.00'))
        self.assertEqual(current['TotalDeductions'] - current['PF'] - current['PT'] - current['TDS'] - current['ESI'], Decimal('2400.00'))
        settle_statutory_arrears(emp['EmployeeID'], {'MonthYear': 'oct_2026', 'ArrearsDetail': current['ArrearsDetail']})
        self.assertIsNone(EmployeesTable.get_item({'EmployeeID': emp['EmployeeID']}).get('PendingStatutoryArrears'))
        again = compute_statutory_arrears(emp, get_employee_payslips(emp['EmployeeID']), 11, 2025, 10, 2026, org_rec={})
        self.assertEqual(again['Months'], {})

    def test_final_settlement(self):
        from payroll.settlement import compute_final_settlement
        emp = self._employee('T-PAY-FNF-1', 600000, JoinedDate='2019-01-01', Balance_PL='10')  # 50,000 a month
        self._payslip(emp['EmployeeID'], 'sep_2026', AdjustedGross=50000, TDS=0)
        record = {'EmployeeID': emp['EmployeeID'], 'LastWorkingDay': '2026-10-09', 'ExitType': 'Termination',
                  'NoticeHandling': 'Pay in Lieu of Notice'}
        figures = compute_final_settlement(emp, record)
        # Unpaid days run from 27 Sep (after the September cycle) to the 9 Oct last day
        self.assertEqual(figures['inputs']['days_payable'], 13)
        self.assertEqual(figures['earnings']['Salary for days worked'], round(50000 / 30 * 13, 2))
        # Code wages are Basic 20,000 + special allowance 10,000
        self.assertEqual(figures['monthly_wages'], 30000)
        self.assertEqual(figures['earnings']['Leave encashment'], 10000)
        self.assertEqual(figures['earnings']['Notice pay'], 50000)
        # 7 years 282 days of service counts as 8 years
        self.assertEqual(figures['earnings']['Gratuity'], round(30000 * 15 / 26 * 8, 2))
        self.assertGreaterEqual(figures['due_date'], '2026-10-13')
        self.assertEqual(figures['net_payable'], round(figures['total_earnings'] - figures['total_deductions'], 2))

        # HR inputs override the defaults
        adjusted = compute_final_settlement(emp, record, {'notice_pay_days': 0, 'other_deductions': 5000, 'tds_override': '0'})
        self.assertEqual(adjusted['earnings']['Notice pay'], 0)
        self.assertEqual(adjusted['deductions']['Other deductions / recoveries'], 5000)
        self.assertEqual(adjusted['deductions']['Income Tax (TDS)'], 0)

    def test_backfilled_month_is_paid_on_the_salary_in_effect_then(self):
        from payroll.views import salary_for_month
        # 12L until a raise to 15L from August; HR now backfills June
        emp = self._employee('T-PAY-SAL-1', 1500000, SalaryRevisions=[
            {'EffectiveDate': '2026-08-01', 'PreviousSalaryPA': '1200000', 'SalaryPA': '1500000'}])
        today = datetime.date(2026, 10, 15)
        june_salary = salary_for_month(emp, 6, 2026, letters=[], today=today)
        june = process_payroll_logic(emp, self.attendance, 6, 2026, salary_pa=june_salary)
        self.assertEqual(june['BaseSalaryPA'], Decimal('1200000.00'))
        self.assertEqual(june['NewSalaryPA'], Decimal('1200000.00'))
        self.assertEqual(june['GrossSalary'], Decimal('100000.00'))
        self.assertEqual(june['Basic'], Decimal('40000.00'))

        # The current month is unchanged: today's salary, with or without the helper
        self.assertEqual(salary_for_month(emp, 10, 2026, letters=[], today=today), 1500000)
        october = process_payroll_logic(emp, self.attendance, 10, 2026)
        self.assertEqual(october['GrossSalary'], Decimal('125000.00'))
        self.assertEqual(process_payroll_logic(emp, self.attendance, 10, 2026, salary_pa=1500000), october)
        self.assertEqual(emp['SalaryPA'], '1500000', 'the employee record is not changed')

    def test_esi_continues_through_contribution_period(self):
        emp = self._employee('T-PAY-ESI-2', 264000, OrgID=self.ORG)  # 22,000 a month, above the ceiling
        self.assertEqual(process_payroll_logic(emp, self.attendance, 11, 2026)['ESI'], Decimal('0.00'))
        self._payslip(emp['EmployeeID'], 'oct_2026', AdjustedGross=20000, ESI=150)
        self.assertEqual(process_payroll_logic(emp, self.attendance, 11, 2026)['ESI'], Decimal('165.00'))
        # A new contribution period starts in April of the next FY
        self.assertEqual(process_payroll_logic(emp, self.attendance, 4, 2027)['ESI'], Decimal('0.00'))


class StatutoryRulesTests(SimpleTestCase):
    def test_new_regime_rebate_and_marginal_relief(self):
        self.assertEqual(statutory.annual_income_tax(1200000), 0)
        # 61,500 by slabs, capped at the 10,000 earned above 12L
        self.assertEqual(statutory.annual_income_tax(1210000), 10400.0)
        self.assertEqual(statutory.annual_income_tax(1600000), 124800.0)

    def test_old_regime(self):
        self.assertEqual(statutory.annual_income_tax(500000, statutory.OLD_REGIME), 0)
        self.assertEqual(statutory.annual_income_tax(1000000, statutory.OLD_REGIME), 117000.0)

    def test_surcharge_with_marginal_relief(self):
        self.assertEqual(statutory.annual_income_tax(6000000), 1578720.0)
        # Just above 50L: surcharge limited to the income above the threshold
        self.assertEqual(statutory.annual_income_tax(5010000), 1133600.0)

    def test_old_regime_deductions(self):
        taxable = statutory.taxable_salary(1000000, statutory.OLD_REGIME, annual_pt=2400, annual_employee_pf=200000)
        self.assertEqual(taxable, 1000000 - 50000 - 2400 - 150000)
        self.assertEqual(statutory.taxable_salary(1000000), 925000)

    def test_financial_year_helpers(self):
        self.assertEqual(statutory.months_left_in_fy(4), 12)
        self.assertEqual(statutory.months_left_in_fy(10), 6)
        self.assertEqual(statutory.months_left_in_fy(3), 1)
        self.assertEqual(statutory.financial_year_months(2, 2027)[0], (4, 2026))
        self.assertEqual(statutory.esi_contribution_period(3, 2027), statutory.esi_contribution_period(10, 2026))

    def test_professional_tax_by_state(self):
        self.assertEqual(statutory.professional_tax(18000, 5), 150)  # default Telangana slabs
        self.assertEqual(statutory.professional_tax(30000, 5, 'Maharashtra'), 200)
        self.assertEqual(statutory.professional_tax(30000, 2, 'Maharashtra'), 300)
        self.assertEqual(statutory.professional_tax(9000, 5, 'Maharashtra'), 175)
        self.assertEqual(statutory.professional_tax(20000, 5, 'Maharashtra', gender='Female'), 0)
        self.assertEqual(statutory.professional_tax(24000, 5, 'Karnataka'), 0)
        self.assertEqual(statutory.professional_tax(25000, 5, 'Karnataka'), 200)
        self.assertEqual(statutory.professional_tax(50000, 5, 'West Bengal'), 200)
        self.assertEqual(statutory.professional_tax(50000, 5, 'No Professional Tax'), 0)
        self.assertEqual(statutory.professional_tax(40000, 3, 'Madhya Pradesh'), 212)
        self.assertEqual(statutory.professional_tax(18000, 5, 'Custom', custom_slabs='10000:100, 15000: 175'), 175)

    def test_esi_rounds_up(self):
        self.assertEqual(statutory.esi_contributions(20000, True), (150.0, 650.0))
        self.assertEqual(statutory.esi_contributions(15001, True), (113.0, 488.0))
        self.assertEqual(statutory.esi_contributions(15001, False), (0.0, 0.0))

    def test_code_wages(self):
        structure = {'Basic': 40000, 'HRA': 40000, 'SpecialAllowance': 20000}
        self.assertEqual(statutory.code_wages(structure), 60000)
        # With special allowance excluded, exclusions (60%) above half of pay are added back
        self.assertEqual(statutory.code_wages(structure, special_allowance_is_wage=False), 50000)
        self.assertEqual(statutory.code_wages({'Basic': 30000, 'HRA': 50000, 'SalesCommission': 20000}), 50000)
        self.assertFalse(statutory.labour_code_applies(10, 2025))
        self.assertTrue(statutory.labour_code_applies(11, 2025))

    def test_tax_rules_follow_the_financial_year(self):
        self.assertEqual(statutory.annual_income_tax(1200000, fy_year=2024), 83200.0)
        self.assertEqual(statutory.annual_income_tax(1200000, fy_year=2026), 0)

    def test_dated_and_half_yearly_pt(self):
        self.assertEqual(statutory.professional_tax(20000, 5, 'Karnataka', year=2024), 200)
        self.assertEqual(statutory.professional_tax(20000, 5, 'Karnataka', year=2025), 0)
        self.assertEqual(statutory.professional_tax(9000, 5, 'Tamil Nadu', year=2026), 0)
        self.assertEqual(statutory.professional_tax(9000, 9, 'Tamil Nadu', year=2026, half_year_income=50000), 930)
        self.assertEqual(statutory.professional_tax(9000, 3, 'Tamil Nadu', year=2024, half_year_income=50000), 690)
        self.assertEqual(statutory.professional_tax(9000, 3, 'Kerala', year=2026, half_year_income=130000), 1250)

    def test_gratuity(self):
        d = datetime.date
        amount, years, eligible = statutory.gratuity(30000, d(2020, 1, 1), d(2025, 6, 30))
        self.assertEqual((amount, years, eligible), (86538.46, 5, True))
        # A part year over six months counts as a full year
        self.assertEqual(statutory.gratuity(30000, d(2020, 1, 1), d(2025, 8, 15))[1], 6)
        self.assertFalse(statutory.gratuity(30000, d(2022, 1, 1), d(2025, 12, 31))[2])
        self.assertEqual(statutory.gratuity(30000, d(2022, 1, 1), d(2025, 12, 31), fixed_term=True), (69230.77, 4, True))
        # 4 years and 240 days is treated as 5 years
        self.assertEqual(statutory.gratuity(30000, d(2021, 1, 1), d(2025, 8, 31))[1:], (5, True))
        self.assertEqual(statutory.gratuity(1000000, d(1990, 1, 1), d(2025, 1, 1))[0], statutory.GRATUITY_CAP)

    def test_working_day_deadline(self):
        friday = datetime.date(2026, 10, 9)
        self.assertEqual(statutory.add_working_days(friday, 2), datetime.date(2026, 10, 13))
        self.assertEqual(statutory.add_working_days(friday, 2, ['2026-10-12']), datetime.date(2026, 10, 14))
