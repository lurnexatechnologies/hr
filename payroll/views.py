from django.shortcuts import render, redirect
from django.core.paginator import Paginator
from django.contrib import messages
from django.http import HttpResponse
from django.views import View
from django.views.generic import TemplateView
from auth_custom.mixins import LoginRequiredMixin, HRRequiredMixin, RoleRequiredMixin, SuperAdminRequiredMixin, FeatureRequiredMixin
from core.dynamodb_service import PayslipsTable, EmployeesTable, AttendanceTable, LeaveRequestsTable, HolidaysTable, PayrollApprovalsTable, UsersTable, ExpensesTable
from core.bank_service import UniversalBankService
from payroll import statutory
from core.utils import safe_float, safe_decimal, get_local_date, get_local_now, send_notification, resolve_workflow_step, format_day_with_ordinal, get_org_name
from boto3.dynamodb.conditions import Key
import io
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import letter
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
import datetime
import calendar
from decimal import Decimal
from django.urls import reverse, reverse_lazy
import os
from django.conf import settings

def check_and_release_scheduled_payslips():
    """
    Checks PayslipsTable for any payslips with ReleaseStatus == 'Scheduled'
    and releases them if current date & time >= ScheduledReleaseDate 08:00:00.
    Dispatches in-app notifications and email notifications at 8:00 AM on that day.
    """
    now = get_local_now()
    today_str = now.strftime('%Y-%m-%d')

    try:
        scheduled_payslips = PayslipsTable.scan(
            FilterExpression="ReleaseStatus = :rs",
            ExpressionAttributeValues={":rs": "Scheduled"}
        )
        for ps in scheduled_payslips:
            rel_date = ps.get('ScheduledReleaseDate', today_str)
            rel_time = ps.get('ScheduledReleaseTime', '08:00:00')
            
            try:
                target_dt = datetime.datetime.strptime(f"{rel_date} {rel_time}", "%Y-%m-%d %H:%M:%S")
                if now.tzinfo:
                    target_dt = target_dt.replace(tzinfo=now.tzinfo)
                if now >= target_dt:
                    ps['ReleaseStatus'] = 'Released'
                    ps['ReleasedAt'] = now.isoformat()
                    PayslipsTable.put_item(ps)

                    emp_id = ps.get('EmployeeID')
                    month_year = ps.get('MonthYear', '')
                    emp = EmployeesTable.get_item({'EmployeeID': emp_id})
                    if emp:
                        month_name = month_year.split('_')[0].upper() if '_' in month_year else ''
                        year_val = month_year.split('_')[1] if '_' in month_year else ''
                        email_subject = f"Payslip for {month_name} {year_val} Released"
                        email_body = f"Hi {emp.get('FirstName', 'Employee')},\n\nYour payslip for {month_name} {year_val} has been released and is now available in your ESS portal.\n\nNet Pay: INR {ps.get('NetPay')}\n\nPlease log in to view and download your payslip.\n\nBest regards,\n{get_org_name(org_id=emp.get('OrgID'))} HR Team"
                        send_notification(
                            employee_id=emp_id,
                            title=f"Payslip Released - {month_name} {year_val}",
                            message=f"Your payslip for {month_name} {year_val} is now available in your portal.",
                            n_type='Payroll',
                            icon='fa-file-invoice-dollar',
                            color='success',
                            email_subject=email_subject,
                            email_body=email_body
                        )
            except Exception as ex:
                print(f"Error releasing scheduled payslip for {ps.get('EmployeeID')}: {ex}")
    except Exception as e:
        print(f"Error in check_and_release_scheduled_payslips: {e}")


def _parse_date(value):
    try:
        return datetime.datetime.strptime(str(value)[:10], '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return None


def get_attendance_summary(employee_id, month, year, joined=None, last_day=None):
    """
    Calculates total days, paid days, and lop days for a given employee and month.
    The payroll cycle is from the 27th of the previous month to the 26th of the current month.
    Days before joined or after last_day (dates, optional) are unpaid.
    """
    # Determine the start date (27th of previous month)
    if month == 1:
        prev_month = 12
        prev_year = year - 1
    else:
        prev_month = month - 1
        prev_year = year
    
    start_date = datetime.date(prev_year, prev_month, 27)
    end_date = datetime.date(year, month, 26)

    # Total days in this payroll period
    total_days = (end_date - start_date).days + 1
    
    # Fetch attendance data
    attendance_records = AttendanceTable.scan(
        FilterExpression="EmployeeID = :eid",
        ExpressionAttributeValues={":eid": employee_id}
    )
    
    start_date_str = start_date.isoformat()
    end_date_str = end_date.isoformat()
    
    # Fetch holidays
    holidays = HolidaysTable.scan()
    holiday_dates = {h.get('HolidayDate') for h in holidays if h.get('HolidayDate') and start_date_str <= h.get('HolidayDate') <= end_date_str}

    # Filter present/wfh dates within the period
    present_dates = {
        r['RecordDate'] for r in attendance_records 
        if r.get('Status') in ['Present', 'WFH'] and start_date_str <= r.get('RecordDate') <= end_date_str
    }
    
    # Fetch leave data
    leave_records = LeaveRequestsTable.scan(
        FilterExpression="EmployeeID = :eid AND #s = :status",
        ExpressionAttributeNames={"#s": "Status"},
        ExpressionAttributeValues={":eid": employee_id, ":status": "Approved"}
    )

    # Approved leaves are paid (excluding Unpaid Leave and handling Half-Day)
    approved_leave_map = {} # Date -> PaidValue (1.0 or 0.5)
    for l in leave_records:
        l_type = l.get('Type', '')
        if 'Unpaid Leave' in l_type:
            continue
            
        try:
            l_start = datetime.datetime.strptime(l['LeaveDate'], '%Y-%m-%d').date()
            l_end = datetime.datetime.strptime(l['EndDate'], '%Y-%m-%d').date()
            is_half = l.get('IsHalfDay', False)
            
            curr = l_start
            while curr <= l_end:
                if start_date <= curr <= end_date:
                    date_str = curr.isoformat()
                    # If it's a half day, it only counts as 0.5
                    val = 0.5 if is_half else 1.0
                    # Store the highest value if there's any overlap (though overlap is usually blocked)
                    approved_leave_map[date_str] = max(approved_leave_map.get(date_str, 0), val)
                curr += datetime.timedelta(days=1)
        except: continue

    lop_days = 0.0
    paid_days = 0.0 # Use float for half-days
    
    # Iterate through each day in the payroll period
    for i in range(total_days):
        date_obj = start_date + datetime.timedelta(days=i)
        date_str = date_obj.isoformat()

        # 0. Not employed yet, or already left: unpaid, weekends and holidays included
        if (joined and date_obj < joined) or (last_day and date_obj > last_day):
            if date_obj <= get_local_date():
                lop_days += 1
            continue

        # 1. Holidays are paid
        if date_str in holiday_dates:
            paid_days += 1
            continue
            
        # 2. Weekends are paid (Assume Saturday/Sunday are non-working but paid)
        if date_obj.weekday() >= 5:
            paid_days += 1
            continue
            
        # 3. Present or WFH days are paid
        if date_str in present_dates:
            paid_days += 1
        # 4. Approved leaves are paid (Weighted)
        elif date_str in approved_leave_map:
            weight = approved_leave_map[date_str]
            paid_days += weight
            # If it's a half-day leave and they aren't present, the other half is LOP
            if weight < 1.0 and date_obj <= get_local_date():
                lop_days += (1.0 - weight)
        # 5. Otherwise it's LOP (Only if the day has already passed)
        else:
            if date_obj <= get_local_date():
                lop_days += 1
            # Future days are not counted as LOP yet in the preview/calculation
            
    return {
        "total_days": total_days,
        "paid_days": paid_days,
        "lop_days": lop_days
    }

def calculate_industry_allowances_and_deductions(employee, attendance, month, year):
    """
    Multi-Industry Payroll Engine Strategy Evaluator with Super Admin Configurable Rates.
    Supports Piece-rate, Sales commissions, Till adjustments, and Shift differentials.
    """
    custom_fields = employee.get('CustomFields') or {}

    piece_rate_earnings = 0.0
    sales_commission = 0.0
    till_shortage_deduction = 0.0
    shift_differential_allowance = 0.0

    # Fetch Super Admin Payroll Config
    org_id = employee.get('OrgID')
    payroll_cfg = {}
    if org_id:
        from core.dynamodb_service import OrganizationsTable
        org = OrganizationsTable.get_item({'OrgID': org_id})
        if org:
            payroll_cfg = org.get('PayrollConfig', {}) or {}

    rate_per_unit_cfg = safe_float(payroll_cfg.get('piece_rate_unit_amount', 0))
    commission_per_unit_cfg = safe_float(payroll_cfg.get('sales_commission_per_unit', 0))
    target_bonus_cfg = safe_float(payroll_cfg.get('sales_target_bonus_flat', 0))
    till_limit_cfg = safe_float(payroll_cfg.get('till_shortage_allowance_limit', 0))
    night_allowance_cfg = safe_float(payroll_cfg.get('night_shift_allowance_per_day', 0))

    # 1. Piece-Rate Payroll (Tiles factory / Poultry processing)
    rate_per_unit = safe_float(custom_fields.get('rate_per_unit', rate_per_unit_cfg))
    if rate_per_unit > 0:
        units_produced = safe_float(custom_fields.get('monthly_units_produced', 0))
        piece_rate_earnings = units_produced * rate_per_unit

    # 2. Sales Commission & Target Bonus (Car Showrooms / Auto Retail)
    sales_target = safe_float(custom_fields.get('monthly_sales_target_units', 0))
    if sales_target > 0:
        actual_units = safe_float(custom_fields.get('actual_units_sold', sales_target))
        if actual_units >= sales_target:
            sales_commission = (actual_units * commission_per_unit_cfg) + (target_bonus_cfg if actual_units > sales_target else 0)

    # 3. Supermarket Cash Till Shortage Deduction (DMart Cashier)
    till_limit = safe_float(custom_fields.get('till_variance_allowance', till_limit_cfg))
    recorded_shortage = safe_float(custom_fields.get('recorded_till_shortage', 0))
    if recorded_shortage > till_limit:
        till_shortage_deduction = recorded_shortage - till_limit

    # 4. Shift Differential & On-Call Allowance (Hospitals / 24-7 Plants)
    if employee.get('Shift') in ['Night Shift', 'Night Emergency / ICU Shift']:
        night_days = attendance.get('paid_days', 0)
        shift_differential_allowance = night_days * night_allowance_cfg

    return {
        'piece_rate_earnings': piece_rate_earnings,
        'sales_commission': sales_commission,
        'till_shortage_deduction': till_shortage_deduction,
        'shift_differential_allowance': shift_differential_allowance
    }

def load_employee_org(employee):
    org_id = employee.get('OrgID')
    if not org_id:
        return {}
    try:
        from core.dynamodb_service import OrganizationsTable
        return OrganizationsTable.get_item({'OrgID': org_id}) or {}
    except Exception:
        return {}


def get_payroll_settings(org_rec):
    """An org's payroll and statutory settings, with standard defaults."""
    org_rec = org_rec or {}
    return {
        'pf_enabled': org_rec.get('PFEnabled', True),
        'tds_enabled': org_rec.get('TDSEnabled', True),
        'emp_pf_pct': float(org_rec.get('EmployeePFPercent', 12.0)) / 100.0,
        'mgr_pf_pct': float(org_rec.get('EmployerPFPercent', 12.0)) / 100.0,
        'basic_pct': float(org_rec.get('BasicPercent', 40.0)) / 100.0,
        'hra_pct': float(org_rec.get('HRAPercent', 40.0)) / 100.0,
        'std_deduction': float(org_rec.get('TaxStandardDeduction', statutory.NEW_REGIME_STD_DEDUCTION)),
        'pf_wage_ceiling': float(org_rec.get('PFWageCeiling', 15000)),
        'pf_restrict_to_ceiling': bool(org_rec.get('PFRestrictToCeiling', False)),
        'labour_code_wages': org_rec.get('LabourCodeWages', True),
        'special_allowance_is_wage': org_rec.get('SpecialAllowanceIsWage', True),
        'tax_regime': org_rec.get('TaxRegime') or statutory.NEW_REGIME,
        'pt_state': org_rec.get('PTState'),
        'pt_custom_slabs': org_rec.get('PTCustomSlabs'),
        'esi': get_esi_settings(org_rec),
    }


def salary_components(employee, settings, increment=0, ind_comp=None):
    """Full-month pay components before LOP."""
    monthly_ctc = (safe_float(employee.get('SalaryPA')) + increment) / 12
    basic = settings['basic_pct'] * monthly_ctc
    hra = settings['hra_pct'] * monthly_ctc
    ind_comp = ind_comp or {}
    return {
        'Basic': basic,
        'HRA': hra,
        'SpecialAllowance': max(0, monthly_ctc - (basic + hra)),
        'PieceRateEarnings': ind_comp.get('piece_rate_earnings', 0),
        'SalesCommission': ind_comp.get('sales_commission', 0),
        'ShiftDifferential': ind_comp.get('shift_differential_allowance', 0),
    }


def statutory_wages(components, settings, month, year, earned_ratio=1.0):
    """Wages that PF, gratuity and encashment are calculated on. From the Labour Codes' start
    these are Code wages; before it, Basic."""
    earned = {k: float(v or 0) * earned_ratio for k, v in components.items()}
    if settings['labour_code_wages'] and statutory.labour_code_applies(month, year):
        return statutory.code_wages(earned, settings['special_allowance_is_wage'])
    return earned.get('Basic', 0)


def compute_pf(employee, settings, pf_wages, manual_amount=None):
    """Employee PF and the employer's EPF, EPS and EDLI shares."""
    capped = min(pf_wages, settings['pf_wage_ceiling'])
    eps = 0.0833 * capped if employee.get('EPS_Eligible', True) else 0
    if manual_amount is not None:
        # Manual PF transaction ("cutting") for the month overrides the calculation
        pf_employee = float(manual_amount)
        return {'PF': pf_employee, 'EmployerPF': pf_employee - eps, 'EmployerEPS': eps, 'EmployerEDLI': 0.0}
    if not employee.get('is_pf_applicable', True):
        return {'PF': 0.0, 'EmployerPF': 0.0, 'EmployerEPS': 0.0, 'EmployerEDLI': 0.0}
    base = capped if settings['pf_restrict_to_ceiling'] else pf_wages
    return {
        'PF': settings['emp_pf_pct'] * base,
        'EmployerPF': settings['mgr_pf_pct'] * base - eps,
        'EmployerEPS': eps,
        'EmployerEDLI': 0.005 * capped if employee.get('EDLI_Applicable', True) else 0.0,
    }


def compute_esi(settings, gross_salary, adjusted_gross, month, year, history):
    """(employee, employer) ESI. Coverage is decided on the regular monthly wage; once covered,
    an employee stays covered for the rest of the contribution period even after a raise."""
    esi = settings['esi']
    if not esi['enabled']:
        return 0.0, 0.0
    period = statutory.esi_contribution_period(month, year)
    covered_earlier = any(
        safe_float(p.get('ESI')) > 0 and statutory.esi_contribution_period(*_month_year_parts(my)) == period
        for my, p in history.items()
    )
    covered = gross_salary <= esi['ceiling'] or covered_earlier
    return statutory.esi_contributions(adjusted_gross, covered, esi['employee_rate'], esi['employer_rate'])


def statutory_income(payslip):
    """A past payslip's income for PT and TDS: its full-month salary, so LOP in an earlier
    month doesn't lower later deductions. Older payslips without GrossSalary use AdjustedGross."""
    return safe_float(payslip.get('GrossSalary') or payslip.get('AdjustedGross'))


def employee_pt_state(employee, settings):
    return employee.get('WorkState') or settings['pt_state']


def compute_pt(employee, settings, adjusted_gross, month, year, history):
    """PT for the employee's work state (or the org's). Half-yearly states are charged on the
    whole half's gross in September and March."""
    state = employee_pt_state(employee, settings)
    half_income = None
    if statutory.is_half_yearly_pt(state, datetime.date(year, month, 1)):
        half = {_month_key(m, y) for m, y in statutory.half_year_months(month, year)}
        half_income = adjusted_gross + sum(statutory_income(p) for my, p in history.items() if my in half)
    return statutory.professional_tax(
        adjusted_gross, month, state=state, gender=employee.get('Gender'),
        custom_slabs=settings['pt_custom_slabs'], year=year, half_year_income=half_income)


def projected_tds(employee, settings, month, year, history, current_income, current_pt, current_pf,
                  monthly_gross_ahead, months_ahead, extra_income=0):
    """Tax for the year on actual pay so far plus projected pay, less TDS already deducted."""
    regime = employee.get('TaxRegime') or settings['tax_regime']
    fy_year = statutory.fy_start_year(month, year)
    ytd_income = sum(statutory_income(p) + safe_float(p.get('Bonus')) for p in history.values())
    ytd_pt = sum(safe_float(p.get('PT')) for p in history.values())
    ytd_pf = sum(safe_float(p.get('PF')) for p in history.values())
    gross_annual = ytd_income + current_income + extra_income + monthly_gross_ahead * months_ahead
    taxable = statutory.taxable_salary(
        gross_annual, regime, settings['std_deduction'],
        annual_pt=ytd_pt + current_pt * (months_ahead + 1),
        annual_employee_pf=ytd_pf + current_pf * (months_ahead + 1),
        fy_year=fy_year,
    )
    return statutory.annual_income_tax(taxable, regime, fy_year)


def process_payroll_logic(employee, attendance, month, year, increment=0, bonus=0, salary_pa=None):
    """salary_pa: the annual salary to pay the month on, when it isn't the employee's current
    SalaryPA (see salary_for_month)."""
    if not attendance or not isinstance(attendance, dict):
        attendance = {"total_days": 30, "paid_days": 30, "lop_days": 0}
    if salary_pa is not None:
        employee = {**employee, 'SalaryPA': salary_pa}

    # Evaluate Multi-Industry Compensation Strategies
    ind_comp = calculate_industry_allowances_and_deductions(employee, attendance, month, year)

    # =========================
    # 1. MONTHLY CTC & SETTINGS
    # =========================
    salary_pa = safe_float(employee.get('SalaryPA'))
    current_annual_salary = salary_pa + increment
    settings = get_payroll_settings(load_employee_org(employee))
    tax_regime = employee.get('TaxRegime') or settings['tax_regime']

    # =========================
    # 2. SALARY STRUCTURE (DYNAMIC)
    # =========================
    components = salary_components(employee, settings, increment, ind_comp)
    basic = components['Basic']
    hra = components['HRA']
    special_allowance = components['SpecialAllowance']
    gross_salary = sum(components.values())

    # =========================
    # 3. LOP (LEAVE DEDUCTION)
    # =========================
    total_days = attendance["total_days"]
    lop_days = attendance["lop_days"]

    per_day_salary = gross_salary / total_days if total_days > 0 else 0
    lop_deduction = per_day_salary * lop_days

    # Cap LOP Deduction so it never exceeds Gross Salary
    if lop_deduction > gross_salary:
        lop_deduction = gross_salary

    adjusted_gross = max(0, gross_salary - lop_deduction)
    # PF, ESI, PT and TDS are worked out on the full-month salary, so LOP only reduces the
    # LOP deduction line and net pay, not the statutory deductions
    pf_wages = statutory_wages(components, settings, month, year)

    # Payslips already generated this financial year drive the TDS true-up, ESI continuity and half-yearly PT
    is_intern = employee.get('EmploymentType') == 'Intern'
    history = get_fy_payslip_history(employee.get('EmployeeID'), month, year) if not is_intern else {}

    # =========================
    # 4. PF CALCULATION (DYNAMIC ORG SETTINGS)
    # =========================
    pf = {'PF': 0.0, 'EmployerPF': 0.0, 'EmployerEPS': 0.0, 'EmployerEDLI': 0.0}
    if not is_intern and settings['pf_enabled']:
        from core.dynamodb_service import PFTransactionsTable
        manual_pf = PFTransactionsTable.get_item({'EmployeeID': employee.get('EmployeeID'), 'MonthYear': _month_key(month, year)})
        pf = compute_pf(employee, settings, pf_wages, manual_pf.get('Amount', 0) if manual_pf else None)
    pf_employee = pf['PF']

    # =========================
    # 5. ESI CALCULATION
    # =========================
    esi_employee, esi_employer = (0.0, 0.0) if is_intern else compute_esi(
        settings, gross_salary, gross_salary, month, year, history)

    # =========================
    # 6. PROFESSIONAL TAX
    # =========================
    pt = 0 if is_intern else compute_pt(employee, settings, gross_salary, month, year, history)

    # =========================
    # 7. TDS CALCULATION (DYNAMIC ORG SETTINGS)
    # =========================
    # Projects the year's salary from payslips already paid this FY plus the current pay for the
    # months left, then spreads the tax still owed over those months. This self-corrects any
    # over- or under-deduction from earlier months. Tax on a bonus is taken in the month it's paid.
    tds = 0
    if not is_intern and settings['tds_enabled']:
        # Earlier months of this FY with no payslip here (e.g. the org started using payroll
        # mid-year) are assumed paid at the current rate, with TDS spread evenly over them too
        unrecorded = count_unrecorded_fy_months(employee.get('JoinedDate'), month, year, history)
        months_ahead = statutory.months_left_in_fy(month) - 1 + unrecorded
        ytd_tds = sum(safe_float(p.get('TDS')) for p in history.values())
        regular_tax = projected_tds(employee, settings, month, year, history, gross_salary, pt, pf_employee,
                                    gross_salary, months_ahead)
        tds = max(0, regular_tax - ytd_tds) / (months_ahead + 1)
        if bonus:
            with_bonus = projected_tds(employee, settings, month, year, history, gross_salary, pt, pf_employee,
                                       gross_salary, months_ahead, extra_income=bonus)
            tds += max(0, with_bonus - regular_tax)

    # =========================
    # 8. STATUTORY ARREARS
    # =========================
    # PF/ESI differences for closed months, approved by HR from the arrears screen
    arrears = {} if is_intern else pending_arrears_for(employee, month, year)
    arrears_totals = arrears.get('Totals', {})
    pf_arrears = safe_float(arrears_totals.get('PF'))
    esi_arrears = safe_float(arrears_totals.get('ESI'))

    # =========================
    # 9. TOTAL DEDUCTIONS
    # =========================
    till_shortage = ind_comp['till_shortage_deduction']
    total_deductions = pf_employee + esi_employee + pt + tds + till_shortage + pf_arrears + esi_arrears

    # =========================
    # 10. NET SALARY
    # =========================
    net_salary = (adjusted_gross - total_deductions) + bonus
    net_salary = max(0, net_salary)

    result = {
        "BaseSalaryPA": Decimal(str(round(salary_pa, 2))),
        "IncrementAdded": Decimal(str(round(increment, 2))),
        "NewSalaryPA": Decimal(str(round(current_annual_salary, 2))),
        "Basic": Decimal(str(round(basic, 2))),
        "HRA": Decimal(str(round(hra, 2))),
        "SpecialAllowance": Decimal(str(round(special_allowance, 2))),
        "PieceRateEarnings": Decimal(str(round(ind_comp['piece_rate_earnings'], 2))),
        "SalesCommission": Decimal(str(round(ind_comp['sales_commission'], 2))),
        "ShiftDifferential": Decimal(str(round(ind_comp['shift_differential_allowance'], 2))),
        "TillShortageDeduction": Decimal(str(round(till_shortage, 2))),
        "GrossSalary": Decimal(str(round(gross_salary, 2))),
        "LOPDeduction": Decimal(str(round(lop_deduction, 2))),
        "AdjustedGross": Decimal(str(round(adjusted_gross, 2))),
        "PFWages": Decimal(str(round(pf_wages, 2))),
        "PF": Decimal(str(round(pf_employee, 2))),
        "EmployerPF": Decimal(str(round(pf['EmployerPF'], 2))),
        "EmployerEPS": Decimal(str(round(pf['EmployerEPS'], 2))),
        "EmployerEDLI": Decimal(str(round(pf['EmployerEDLI'], 2))),
        "ESI": Decimal(str(round(esi_employee, 2))),
        "EmployerESI": Decimal(str(round(esi_employer, 2))),
        "PT": Decimal(str(round(pt, 2))),
        "TDS": Decimal(str(round(tds, 2))),
        "TaxRegime": tax_regime,
        "PFArrears": Decimal(str(round(pf_arrears, 2))),
        "ESIArrears": Decimal(str(round(esi_arrears, 2))),
        "Bonus": Decimal(str(round(bonus, 2))),
        "TotalDeductions": Decimal(str(round(total_deductions, 2))),
        "NetPay": Decimal(str(round(net_salary, 2))),
    }
    if arrears:
        result["ArrearsDetail"] = arrears
    return result


# Numeric payslip fields stored as Decimal when an approved batch is published
PAYSLIP_DECIMAL_FIELDS = [
    'NetPay', 'Basic', 'HRA', 'SpecialAllowance', 'PFWages', 'PF', 'EmployerPF', 'EmployerEPS',
    'EmployerEDLI', 'ESI', 'EmployerESI', 'PT', 'TDS', 'PFArrears', 'ESIArrears', 'Bonus',
    'GrossSalary', 'TotalDeductions', 'AdjustedGross', 'LOPDeduction', 'IncrementAdded',
    'BaseSalaryPA', 'NewSalaryPA',
]

# Statutory lines that arrears recalculate, and which of them come out of the employee's pay
ARREARS_FIELDS = ['PF', 'EmployerPF', 'EmployerEPS', 'EmployerEDLI', 'ESI', 'EmployerESI']
ARREARS_EMPLOYEE_FIELDS = ['PF', 'ESI']


def _month_key(month, year):
    return datetime.date(year, month, 1).strftime("%b_%Y").lower()


def _month_year_parts(month_year):
    """'apr_2026' -> (4, 2026)"""
    dt = datetime.datetime.strptime(month_year, "%b_%Y")
    return dt.month, dt.year


def _month_sort_key(month_year):
    try:
        m, y = _month_year_parts(month_year)
        return (y, m)
    except (TypeError, ValueError):
        return (0, 0)


def fy_history_from(payslips, month, year):
    """From a list of payslips, those for earlier months of the FY containing month/year."""
    fy_months = statutory.financial_year_months(month, year)
    earlier = {_month_key(m, y) for m, y in fy_months[:fy_months.index((month, year))]}
    return {p['MonthYear']: p for p in payslips if p.get('MonthYear') in earlier}


def get_employee_payslips(employee_id):
    if not employee_id:
        return []
    try:
        return PayslipsTable.query(KeyConditionExpression=Key('EmployeeID').eq(employee_id))
    except Exception as e:
        print(f"Error fetching payslips for {employee_id}: {e}")
        return []


def get_fy_payslip_history(employee_id, month, year):
    """Payslips generated for earlier months of the financial year containing month/year,
    keyed by MonthYear."""
    if not employee_id or month == 4:
        return {}
    return fy_history_from(get_employee_payslips(employee_id), month, year)


def count_unrecorded_fy_months(joined_date, month, year, history):
    """Earlier months of this FY, from joining onwards, that have no payslip."""
    joined = None
    try:
        joined = datetime.datetime.strptime(str(joined_date), '%Y-%m-%d').date().replace(day=1)
    except (TypeError, ValueError):
        pass
    fy_months = statutory.financial_year_months(month, year)
    count = 0
    for m, y in fy_months[:fy_months.index((month, year))]:
        if joined and datetime.date(y, m, 1) < joined:
            continue
        if _month_key(m, y) not in history:
            count += 1
    return count


def get_esi_settings(org_rec):
    """Per-org ESI settings. Orgs that never saved them keep ESI on only if the old global
    flat-amount setting was in use."""
    org_rec = org_rec or {}
    enabled = org_rec.get('ESIEnabled')
    if enabled is None:
        from core.dynamodb_service import SettingsTable
        try:
            legacy = SettingsTable.get_item({'SettingKey': 'Global_ESI_Amount'})
        except Exception:
            legacy = None
        enabled = bool(legacy and legacy.get('Value'))
    return {
        'enabled': bool(enabled),
        'employee_rate': float(org_rec.get('ESIEmployeePercent', statutory.ESI_EMPLOYEE_RATE)),
        'employer_rate': float(org_rec.get('ESIEmployerPercent', statutory.ESI_EMPLOYER_RATE)),
        'ceiling': float(org_rec.get('ESIWageCeiling', statutory.ESI_WAGE_CEILING)),
    }


# ---------------------------------------------------------------------------
# Statutory arrears
# ---------------------------------------------------------------------------
def _settled_adjustments(payslip):
    """Arrears already settled against a payslip, summed per field. Keyed by the month that
    settled them, so re-running that month doesn't count them twice."""
    totals = {}
    for adjustment in (payslip.get('ArrearsSettled') or {}).values():
        for field, amount in (adjustment or {}).items():
            totals[field] = totals.get(field, 0.0) + safe_float(amount)
    return totals


def compute_statutory_arrears(employee, payslips, from_month, from_year, before_month, before_year, org_rec=None):
    """Recalculate PF and ESI on payslips from from_month/year up to (not including)
    before_month/year under the current rules, and return the differences.
    Returns {'Months': {month_year: {field: diff}}, 'Totals': {field: total}}."""
    if employee.get('EmploymentType') == 'Intern':
        return {'Months': {}, 'Totals': {}}
    settings = get_payroll_settings(org_rec if org_rec is not None else load_employee_org(employee))
    start = (from_year, from_month)
    end = (before_year, before_month)
    from core.dynamodb_service import PFTransactionsTable

    months = {}
    totals = {f: 0.0 for f in ARREARS_FIELDS}
    for p in sorted(payslips, key=lambda x: _month_sort_key(x.get('MonthYear'))):
        key = _month_sort_key(p.get('MonthYear'))
        if not (start <= key < end):
            continue
        year, month = key
        # Same basis as process_payroll_logic: statutory amounts on the full-month salary, not net of LOP
        gross = safe_float(p.get('GrossSalary'))
        components = {name: safe_float(p.get(name)) for name in statutory.COMPONENT_CLASSES}

        recalculated = {f: 0.0 for f in ARREARS_FIELDS}
        if settings['pf_enabled']:
            manual = PFTransactionsTable.get_item({'EmployeeID': employee.get('EmployeeID'), 'MonthYear': p['MonthYear']})
            if manual:
                # A manually recorded PF amount stands; only recompute what isn't manual
                recalculated.update({f: safe_float(p.get(f)) for f in ['PF', 'EmployerPF', 'EmployerEPS', 'EmployerEDLI']})
            else:
                recalculated.update(compute_pf(employee, settings, statutory_wages(components, settings, month, year)))
        esi_employee, esi_employer = compute_esi(settings, gross, gross, month, year, fy_history_from(payslips, month, year))
        recalculated['ESI'], recalculated['EmployerESI'] = esi_employee, esi_employer

        already = _settled_adjustments(p)
        diffs = {}
        for f in ARREARS_FIELDS:
            diff = round(recalculated[f] - safe_float(p.get(f)) - already.get(f, 0.0), 2)
            if abs(diff) >= 1:
                diffs[f] = diff
                totals[f] += diff
        if diffs:
            months[p['MonthYear']] = diffs
    return {'Months': months, 'Totals': {f: round(v, 2) for f, v in totals.items() if v}}


def pending_arrears_for(employee, month, year):
    """Arrears to settle in this month's payslip: the employee's approved pending arrears, or,
    when this month is being re-run, the arrears its existing payslip already carries."""
    pending = employee.get('PendingStatutoryArrears')
    if pending and pending.get('Months'):
        return _plain_arrears(pending)
    existing = PayslipsTable.get_item({'EmployeeID': employee.get('EmployeeID'), 'MonthYear': _month_key(month, year)}) \
        if employee.get('EmployeeID') else None
    if existing and existing.get('ArrearsDetail'):
        return _plain_arrears(existing['ArrearsDetail'])
    return {}


def _plain_arrears(arrears):
    """Arrears as plain strings, safe to serialize into approval batches and DynamoDB."""
    return {
        'Months': {my: {f: str(round(safe_float(v), 2)) for f, v in diffs.items()}
                   for my, diffs in (arrears.get('Months') or {}).items()},
        'Totals': {f: str(round(safe_float(v), 2)) for f, v in (arrears.get('Totals') or {}).items()},
    }


def settle_statutory_arrears(employee_id, payslip):
    """After a payslip carrying arrears is published, record them against the months they
    correct and clear the employee's pending arrears."""
    detail = payslip.get('ArrearsDetail')
    if not detail:
        return
    settling_month = payslip.get('MonthYear')
    for month_year, diffs in (detail.get('Months') or {}).items():
        try:
            PayslipsTable.update_item(
                Key={'EmployeeID': employee_id, 'MonthYear': month_year},
                UpdateExpression="SET ArrearsSettled = if_not_exists(ArrearsSettled, :empty)",
                ExpressionAttributeValues={':empty': {}},
            )
            PayslipsTable.update_item(
                Key={'EmployeeID': employee_id, 'MonthYear': month_year},
                UpdateExpression="SET ArrearsSettled.#m = :d",
                ExpressionAttributeNames={'#m': settling_month},
                ExpressionAttributeValues={':d': {f: Decimal(str(v)) for f, v in diffs.items()}},
            )
        except Exception as e:
            print(f"Error recording settled arrears on {employee_id} {month_year}: {e}")
    try:
        EmployeesTable.update_item(
            Key={'EmployeeID': employee_id},
            UpdateExpression="REMOVE PendingStatutoryArrears",
        )
    except Exception as e:
        print(f"Error clearing pending arrears for {employee_id}: {e}")


def employee_attendance_summary(employee, month, year):
    """Attendance for the payroll month, with days outside the employee's employment unpaid."""
    return get_attendance_summary(employee.get('EmployeeID'), month, year,
                                  joined=_parse_date(employee.get('JoinedDate')),
                                  last_day=_parse_date(employee.get('LastWorkingDate')))


def build_run_attendance(employee, lop_mode, manual_lop_days, month, year):
    """Attendance for a payroll run row: automatic from records, or HR-entered LOP days.
    A blank manual entry falls back to the automatic figure rather than silently meaning 0."""
    if lop_mode != 'manual' or str(manual_lop_days if manual_lop_days is not None else '').strip() == '':
        return employee_attendance_summary(employee, month, year)
    start_date, end_date = payroll_cycle(month, year)
    num_days_period = (end_date - start_date).days + 1
    # Keep HR's figure within the cycle so it can't push pay above gross or paid days below 0
    manual_days = min(max(safe_float(manual_lop_days), 0.0), float(num_days_period))
    return {
        "total_days": num_days_period,
        "paid_days": num_days_period - manual_days,
        "lop_days": manual_days
    }


def payroll_cycle(month, year):
    """The payroll period for a month: the 27th of the previous month to the 26th."""
    if month == 1:
        prev_month, prev_year = 12, year - 1
    else:
        prev_month, prev_year = month - 1, year
    return datetime.date(prev_year, prev_month, 27), datetime.date(year, month, 26)


# Earlier months, besides the current one, that payroll can be run for from the run screen
PAST_PAYROLL_MONTHS = 12


def payroll_month_choices(today):
    """(month, year) pairs payroll can be run for: the current month and the ones before it, newest first."""
    choices = []
    month, year = today.month, today.year
    for _ in range(PAST_PAYROLL_MONTHS + 1):
        choices.append((month, year))
        month, year = (12, year - 1) if month == 1 else (month - 1, year)
    return choices


def parse_payroll_month(value, today):
    """(month, year) for a run-screen month such as 'sep_2026'. Blank means the current month;
    anything that isn't one of the choices returns None."""
    value = str(value or '').strip().lower()
    if not value:
        return today.month, today.year
    try:
        parsed = _month_year_parts(value)
    except ValueError:
        return None
    return parsed if parsed in payroll_month_choices(today) else None


def pending_payroll_employee_ids(month_year):
    """Employees in a payroll batch for month_year that is still waiting for approval."""
    try:
        requests = PayrollApprovalsTable.scan()
    except Exception as e:
        print(f"Error loading payroll approvals: {e}")
        return set()
    ids = set()
    for r in requests:
        status = str(r.get('Status') or '')
        if r.get('MonthYear') != month_year or status == 'Approved' or status.startswith('Rejected'):
            continue
        ids.update(b.get('EmployeeID') for b in (r.get('BatchData') or []))
    return ids


def payroll_run_block(employee, month, year, payslips, pending_ids, is_current):
    """Why an employee can't be in the payroll run for month/year, or None if they can.
    Earlier months run in order, like a locked payroll calendar: a month that already has the
    employee's payslip, or comes before one, is closed and is corrected through arrears instead."""
    start, end = payroll_cycle(month, year)
    joined = _parse_date(employee.get('JoinedDate'))
    if joined and joined > end:
        return 'Joined after this month'
    last_day = _parse_date(employee.get('LastWorkingDate'))
    if last_day and last_day < start:
        return 'Left before this month'
    if employee.get('EmployeeID') in pending_ids:
        return 'Awaiting approval'
    if is_current:
        return None  # the current month can be re-run to correct it
    processed = {_month_sort_key(p.get('MonthYear')) for p in payslips}
    if (year, month) in processed:
        return 'Already generated'
    if any(m > (year, month) for m in processed):
        return 'Later month already processed'
    return None


def salary_revisions(employee, letters=None):
    """The employee's salary changes, oldest first. Recorded SalaryRevisions, plus applied hike and
    promotion letters from before revisions were recorded (a hike gives its percentage, a promotion
    only the new salary)."""
    recorded = [dict(r) for r in (employee.get('SalaryRevisions') or []) if r.get('EffectiveDate')]
    seen = {r.get('LetterID') for r in recorded if r.get('LetterID')}
    if letters is None:
        from core.dynamodb_service import EmployeeLettersTable
        try:
            letters = EmployeeLettersTable.query(KeyConditionExpression=Key('EmployeeID').eq(employee.get('EmployeeID'))) \
                if employee.get('EmployeeID') else []
        except Exception as e:
            print(f"Error fetching letters for {employee.get('EmployeeID')}: {e}")
            letters = []
    legacy = []
    for l in letters:
        if l.get('EmployeeID') != employee.get('EmployeeID') or not l.get('EffectiveDate') or l.get('LetterID') in seen:
            continue
        if l.get('LetterType') == 'Hike Letter' and l.get('HikeApplied'):
            legacy.append({'EffectiveDate': l['EffectiveDate'], 'HikePercentage': l.get('HikePercentage')})
        elif l.get('LetterType') == 'Promotion Letter' and l.get('PromotionApplied') and l.get('NewSalary'):
            legacy.append({'EffectiveDate': l['EffectiveDate'], 'SalaryPA': l['NewSalary']})
    return sorted(recorded + legacy, key=lambda r: (str(r['EffectiveDate'])[:10], r.get('RecordedAt', '')))


def salary_for_month(employee, month, year, letters=None, payslips=None, today=None):
    """Annual salary in effect for a payroll month. The current month uses the employee's SalaryPA.
    For an earlier month, salary changes effective after that month's cycle are unwound from the
    current salary, newest first. If one can't be unwound (an old promotion letter doesn't say what
    the salary was before), or no changes have been recorded for the employee, the salary on their
    latest payslip at or before the month is used, then the current salary."""
    current = safe_float(employee.get('SalaryPA'))
    today = today or get_local_date()
    if (year, month) >= (today.year, today.month):
        return current
    cycle_end = payroll_cycle(month, year)[1].isoformat()
    revisions = salary_revisions(employee, letters)
    later = [r for r in revisions if str(r['EffectiveDate'])[:10] > cycle_end]
    salary, resolved = current, True
    for r in reversed(later):
        if r.get('PreviousSalaryPA') not in (None, ''):
            salary = safe_float(r['PreviousSalaryPA'])
        elif 'HikePercentage' in r:
            salary = salary / (1 + safe_float(r['HikePercentage']) / 100)
        else:
            resolved = False
            break
    if resolved and (later or employee.get('SalaryRevisions')):
        return round(salary, 2)

    if payslips is None:
        payslips = get_employee_payslips(employee.get('EmployeeID'))
    paid = [p for p in payslips if _month_sort_key(p.get('MonthYear')) <= (year, month)
            and safe_float(p.get('NewSalaryPA') or p.get('BaseSalaryPA')) > 0]
    if paid:
        latest = max(paid, key=lambda p: _month_sort_key(p.get('MonthYear')))
        return safe_float(latest.get('NewSalaryPA') or latest.get('BaseSalaryPA'))
    return current


def payroll_month_label(month, year):
    return datetime.date(year, month, 1).strftime('%B %Y')


def has_payroll_access(request):
    """Payroll is for the org's designated Payroll Manager (or anyone granted payroll_access).
    Orgs that never designated one fall back to their admins, as before."""
    user = request.user
    if 'payroll_access' in (getattr(user, 'permissions', None) or []):
        return True
    org = getattr(user, 'org', None) or {}
    if org.get('PayrollManagerUserID'):
        return False
    return getattr(user, 'role', '') in ['Super admin', 'HR ADMIN', 'HR', 'Platform Admin']


def _vault_lock_state(user_id):
    """Failed vault logins are tracked on the user record, not the session cookie, so a
    replayed older cookie can't reset the counter."""
    rec = UsersTable.get_item({'UserID': user_id}) or {}
    return int(rec.get('PayrollFailedAttempts') or 0), float(rec.get('PayrollLockoutUntil') or 0)


def _vault_usernames(user_data, request):
    """Usernames the Payroll Vault accepts: the vault username once one is set, otherwise
    whatever the user signs in to the app with - email or Employee ID. Matching only the email
    rejected designated payroll managers who sign in with their Employee ID."""
    custom = str(user_data.get('PayrollVaultUsername') or '').strip()
    if custom:
        return {custom.lower()}
    names = [user_data.get('Username'), user_data.get('Email'), user_data.get('EmployeeID'), request.user.email]
    return {str(n).strip().lower() for n in names if n and str(n).strip()}


def reset_vault_credentials(user_id):
    """Drop a user's separate Payroll Vault credentials and lockout, so their login email or
    Employee ID and password unlock the vault again. Used when payroll is handed to them and
    when the Super admin resets a payroll officer who has forgotten their vault credentials."""
    if not user_id:
        return
    UsersTable.update_item(
        Key={'UserID': user_id},
        UpdateExpression="REMOVE PayrollVaultUsername, PayrollVaultPasswordHash SET PayrollFailedAttempts = :z, PayrollLockoutUntil = :z",
        ExpressionAttributeValues={':z': 0},
    )


def _save_vault_lock_state(user_id, attempts, lockout_until):
    UsersTable.update_item(
        Key={'UserID': user_id},
        UpdateExpression="SET PayrollFailedAttempts = :a, PayrollLockoutUntil = :l",
        ExpressionAttributeValues={':a': int(attempts), ':l': Decimal(str(round(lockout_until, 3)))}
    )


class PayrollRequiredMixin(LoginRequiredMixin):
    """Verify that the user has authorized access to payroll management
    AND has completed secondary payroll authentication."""
    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect('login')
        if not has_payroll_access(request):
            return redirect('forbidden_403')

        # Enforce secondary payroll authentication
        if not request.session.get('payroll_authenticated'):
            messages.info(request, "Please authenticate to access Payroll Management.")
            return redirect('payroll_login')
            
        return super().dispatch(request, *args, **kwargs)

class PayrollLoginView(FeatureRequiredMixin, LoginRequiredMixin, View):
    """Secure secondary authentication gate for payroll management.
    Re-verifies the user's password before granting access."""
    required_feature = 'payroll'
    MAX_ATTEMPTS = 5
    LOCKOUT_SECONDS = 300  # 5 minutes

    def get(self, request):
        # If already authenticated for payroll, go straight to manage
        if request.session.get('payroll_authenticated'):
            return redirect('manage_payroll')

        if not has_payroll_access(request):
            return redirect('forbidden_403')

        _, lockout_until = _vault_lock_state(request.user.user_id)
        now_ts = get_local_now().timestamp()
        is_locked = now_ts < lockout_until
        remaining_seconds = int(lockout_until - now_ts) if is_locked else 0

        context = {
            'is_locked': is_locked,
            'remaining_seconds': remaining_seconds,
        }
        return render(request, 'payroll/login.html', context)

    def post(self, request):
        import bcrypt
        from django.contrib.auth.hashers import check_password

        if not has_payroll_access(request):
            return redirect('forbidden_403')

        attempts, lockout_until = _vault_lock_state(request.user.user_id)
        now_ts = get_local_now().timestamp()
        if now_ts < lockout_until:
            remaining = int(lockout_until - now_ts)
            messages.error(request, f"Account locked. Try again in {remaining // 60} min {remaining % 60} sec.")
            return redirect('payroll_login')
        if lockout_until:
            attempts = 0  # previous lockout has expired

        username = (request.POST.get('payroll_username') or '').strip()
        password = (request.POST.get('payroll_password') or '').strip()

        if not username or not password:
            messages.error(request, "Please enter both Vault Username and Vault Password.")
            return redirect('payroll_login')

        # Look up the current user's stored password hash & vault username from DynamoDB
        user_data = UsersTable.get_item({'UserID': request.user.user_id})
        if not user_data:
            messages.error(request, "Authentication failed. User record not found.")
            return redirect('payroll_login')

        hashed = user_data.get('PayrollVaultPasswordHash') or user_data.get('PasswordHash') or user_data.get('Password') or ''

        is_user_valid = username.lower() in _vault_usernames(user_data, request)
        is_pw_valid = False

        if is_user_valid:
            # 1. Try Django's check_password
            try:
                if check_password(password, hashed):
                    is_pw_valid = True
            except Exception:
                pass

            # 2. Fallback to raw bcrypt
            if not is_pw_valid:
                try:
                    if bcrypt.checkpw(password.encode('utf-8')[:72], hashed.encode('utf-8')):
                        is_pw_valid = True
                except Exception:
                    pass

        if is_user_valid and is_pw_valid:
            # Clear failed attempts and grant access
            if attempts or lockout_until:
                _save_vault_lock_state(request.user.user_id, 0, 0)
            request.session['payroll_authenticated'] = True
            messages.success(request, "Payroll access granted. Welcome to Payroll Management.")
            return redirect('manage_payroll')
        else:
            # Increment failed attempts
            attempts += 1
            remaining = self.MAX_ATTEMPTS - attempts
            if attempts >= self.MAX_ATTEMPTS:
                _save_vault_lock_state(request.user.user_id, 0, get_local_now().timestamp() + self.LOCKOUT_SECONDS)
                messages.error(request, f"Too many failed attempts. Account locked for {self.LOCKOUT_SECONDS // 60} minutes.")
            else:
                _save_vault_lock_state(request.user.user_id, attempts, 0)
                hint = ""
                if user_data.get('PayrollVaultUsername') or user_data.get('PayrollVaultPasswordHash'):
                    hint = (" Your account uses separate Vault credentials, not your login password."
                            " If you've forgotten them, your Super admin can reset them in Organization Settings.")
                messages.error(request, f"Incorrect Vault credentials. {remaining} attempt(s) remaining.{hint}")

            return redirect('payroll_login')

class ChangePayrollVaultCredentialsView(FeatureRequiredMixin, PayrollRequiredMixin, View):
    required_feature = 'payroll'

    def post(self, request):
        import bcrypt
        from django.contrib.auth.hashers import check_password, make_password

        old_username = (request.POST.get('old_vault_username') or '').strip()
        old_password = (request.POST.get('old_vault_password') or '').strip()
        new_username = (request.POST.get('new_vault_username') or '').strip()
        new_password = (request.POST.get('new_vault_password') or '').strip()
        confirm_password = (request.POST.get('confirm_vault_password') or '').strip()

        if not old_username or not old_password or not new_username or not new_password:
            messages.error(request, "All fields are required to update Vault credentials.")
            return redirect('manage_payroll')

        if new_password != confirm_password:
            messages.error(request, "New Vault password and confirm password do not match.")
            return redirect('manage_payroll')

        user_data = UsersTable.get_item({'UserID': request.user.user_id})
        if not user_data:
            messages.error(request, "User record not found.")
            return redirect('manage_payroll')

        expected_hash = user_data.get('PayrollVaultPasswordHash') or user_data.get('PasswordHash') or user_data.get('Password') or ''

        # Verify old username
        if old_username.lower() not in _vault_usernames(user_data, request):
            messages.error(request, "Incorrect old Vault Username.")
            return redirect('manage_payroll')

        # Verify old password
        is_pw_valid = False
        try:
            if check_password(old_password, expected_hash):
                is_pw_valid = True
        except Exception:
            pass

        if not is_pw_valid:
            try:
                if bcrypt.checkpw(old_password.encode('utf-8')[:72], expected_hash.encode('utf-8')):
                    is_pw_valid = True
            except Exception:
                pass

        if not is_pw_valid:
            messages.error(request, "Incorrect old Vault Password.")
            return redirect('manage_payroll')

        # Hash new vault password and update user record
        hashed_new_pw = make_password(new_password)
        UsersTable.update_item(
            Key={'UserID': request.user.user_id},
            UpdateExpression="SET PayrollVaultUsername = :u, PayrollVaultPasswordHash = :p",
            ExpressionAttributeValues={
                ':u': new_username,
                ':p': hashed_new_pw,
            }
        )

        messages.success(request, "Payroll Vault credentials updated successfully!")
        return redirect('manage_payroll')

class PayrollLogoutView(FeatureRequiredMixin, LoginRequiredMixin, View):
    required_feature = 'payroll'
    def get(self, request):
        # Clear payroll session authentication
        request.session.pop('payroll_authenticated', None)
        request.session.pop('payroll_failed_attempts', None)
        request.session.pop('payroll_lockout_until', None)
        messages.success(request, "Exited Payroll Management.")
        return redirect('payroll_login')

class PayslipsView(FeatureRequiredMixin, LoginRequiredMixin, TemplateView):
    required_feature = 'payslips'
    template_name = 'payroll/payslips.html'

    def get_context_data(self, **kwargs):
        check_and_release_scheduled_payslips()
        context = super().get_context_data(**kwargs)
        user_id = self.request.user.employee_id
        
        # Static month list
        context['months'] = [
            ('jan', 'January'), ('feb', 'February'), ('mar', 'March'), ('apr', 'April'),
            ('may', 'May'), ('jun', 'June'), ('jul', 'July'), ('aug', 'August'),
            ('sep', 'September'), ('oct', 'October'), ('nov', 'November'), ('dec', 'December')
        ]
        
        # Dynamic year list (2024 to current year)
        current_year = get_local_date().year
        context['years'] = list(range(2024, current_year + 1))
        
        # Check for selected period
        selected_month = self.request.GET.get('month')
        selected_year = self.request.GET.get('year')
        
        if selected_month and selected_year:
            month_year = f"{selected_month}_{selected_year}"
            record = PayslipsTable.get_item({'EmployeeID': user_id, 'MonthYear': month_year})
            context['selected_month'] = selected_month
            context['selected_year'] = selected_year
            
            if record:
                rel_status = record.get('ReleaseStatus', 'Released')
                rel_date = record.get('ScheduledReleaseDate')
                now = get_local_now()
                
                if rel_status == 'Scheduled' and rel_date:
                    try:
                        target_dt = datetime.datetime.strptime(f"{rel_date} 08:00:00", "%Y-%m-%d %H:%M:%S")
                        if now.tzinfo:
                            target_dt = target_dt.replace(tzinfo=now.tzinfo)
                        if now < target_dt:
                            context['is_scheduled_pending'] = True
                            context['scheduled_release_date'] = rel_date
                    except Exception:
                        pass
                
                if not context.get('is_scheduled_pending'):
                    context['selected_record'] = record
            
        return context

class ManagePayrollView(FeatureRequiredMixin, PayrollRequiredMixin, View):
    required_feature = 'payroll'
    def get(self, request):
        from core.utils import apply_pending_hikes
        apply_pending_hikes()
        all_employees = EmployeesTable.scan()
        all_users = UsersTable.scan()
        all_payslips = PayslipsTable.scan()
        today = get_local_date()
        
        # Filter out Super admin from payroll processing, and leavers paid through a final settlement
        settled_ids = settled_employee_ids()
        active_employees_list = []
        for emp in all_employees:
            user = next((u for u in all_users if u.get('UserID') == emp.get('UserID')), None)
            if user and user.get('Role') == 'Super admin':
                continue
            if emp.get('EmployeeID') in settled_ids:
                continue
            active_employees_list.append(emp)
        all_employees = active_employees_list
        
        # Create a mapping for employee names (for History Tab)
        emp_map = {e['EmployeeID']: f"{e.get('FirstName', '')} {e.get('LastName', '')}" for e in all_employees}
        
        from core.dynamodb_service import EmployeeLettersTable
        all_letters = EmployeeLettersTable.scan()

        # The payroll month being run: the current month, or an earlier one picked on the run screen
        selected = parse_payroll_month(request.GET.get('month'), today)
        if selected is None:
            messages.warning(request, "That payroll month isn't available, so the current month is shown.")
            selected = (today.month, today.year)
        run_month, run_year = selected
        is_current = (run_month, run_year) == (today.month, today.year)
        run_key = _month_key(run_month, run_year)
        run_month_str = f"{run_year}-{run_month:02d}"
        pending_ids = pending_payroll_employee_ids(run_key)

        payroll_data = []
        for emp in all_employees:
            emp_id = emp.get('EmployeeID')
            emp_payslips = [p for p in all_payslips if p.get('EmployeeID') == emp_id]
            latest = sorted(emp_payslips, key=lambda x: _month_sort_key(x.get('MonthYear')), reverse=True)
            block = payroll_run_block(emp, run_month, run_year, emp_payslips, pending_ids, is_current)
            existing = next((p for p in emp_payslips if p.get('MonthYear') == run_key), None)

            attendance = employee_attendance_summary(emp, run_month, run_year)

            # Bonus letters issued in the payroll month
            auto_bonus = 0
            for l in all_letters:
                if l.get('EmployeeID') == emp_id and l.get('LetterType') == 'Bonus Letter' and l.get('GeneratedDate', '').startswith(run_month_str):
                    auto_bonus += float(l.get('BonusAmount', 0))

            # An earlier month is paid on the salary in effect then, not today's
            salary_used = None
            if block == 'Already generated' and existing:
                preview = existing  # show what was paid rather than a recalculation
                salary_used = safe_float(existing.get('NewSalaryPA')) or None
            elif block in ('Joined after this month', 'Left before this month'):
                preview = None
            else:
                if not is_current:
                    salary_used = salary_for_month(emp, run_month, run_year, payslips=emp_payslips, today=today,
                                                   letters=[l for l in all_letters if l.get('EmployeeID') == emp_id])
                preview = process_payroll_logic(emp, attendance, run_month, run_year, bonus=auto_bonus,
                                                salary_pa=salary_used)

            payroll_data.append({
                'employee': emp,
                'payslips': emp_payslips,
                'latest': latest[0] if latest else None,
                'preview': preview,
                'attendance': attendance,
                'auto_bonus': auto_bonus,
                'block': block,
                'month_salary': salary_used if salary_used is not None
                and round(salary_used, 2) != round(safe_float(emp.get('SalaryPA')), 2) else None,
            })

        # Month picker: how far along each month's payroll is
        active_ids = {e.get('EmployeeID') for e in all_employees}
        done_by_month = {}
        for p in all_payslips:
            if p.get('EmployeeID') in active_ids:
                done_by_month[p.get('MonthYear')] = done_by_month.get(p.get('MonthYear'), 0) + 1
        month_choices = [{
            'value': _month_key(m, y),
            'label': payroll_month_label(m, y),
            'is_current': (m, y) == (today.month, today.year),
            'generated': done_by_month.get(_month_key(m, y), 0),
            'selected': (m, y) == (run_month, run_year),
        } for m, y in payroll_month_choices(today)]
        cycle_start, cycle_end = payroll_cycle(run_month, run_year)
            
        # Global History Data
        global_history = []
        for ps in all_payslips:
            app_by = ps.get('ApprovedBy')
            if app_by:
                name = emp_map.get(app_by, '').strip()
                ps_approved_by = name if name else app_by
            else:
                ps_approved_by = 'System'
                
            global_history.append({
                'EmployeeID': ps.get('EmployeeID'),
                'EmployeeName': emp_map.get(ps.get('EmployeeID'), 'Unknown'),
                'MonthYear': ps.get('MonthYear'),
                'NetPay': ps.get('NetPay'),
                'GeneratedAt': ps.get('GeneratedAt', ''),
                'ApprovedBy': ps_approved_by
            })
        global_history = sorted(global_history, key=lambda x: x.get('GeneratedAt', ''), reverse=True)

        # Paginate Run List
        paginator_run = Paginator(payroll_data, 10)
        page_run = request.GET.get('page_run')
        payroll_data_page = paginator_run.get_page(page_run)
        
        # Paginate History List
        paginator_hist = Paginator(global_history, 15)
        page_hist = request.GET.get('page_hist')
        global_history_page = paginator_hist.get_page(page_hist)
        
        from core.dynamodb_service import SettingsTable, OrganizationsTable
        user_org_id = getattr(request.user, 'org_id', None)
        user_org_rec = None
        if user_org_id:
            try:
                user_org_rec = OrganizationsTable.get_item({'OrgID': user_org_id})
            except Exception:
                pass

        gen_date_setting = SettingsTable.get_item({'SettingKey': 'Payroll_Generation_Date'})
        gen_date_str = gen_date_setting.get('Value') if gen_date_setting else None
        formatted_gen_date = None
        if gen_date_str:
            formatted_gen_date = format_day_with_ordinal(gen_date_str)

        context = {
            'payroll_data': payroll_data_page,
            'total_run': len(payroll_data),
            'global_history': global_history_page,
            'total_hist': len(global_history),
            'esi_settings': get_esi_settings(user_org_rec),
            'generation_date': formatted_gen_date,
            'month_choices': month_choices,
            'run_month_value': run_key,
            'run_month_label': payroll_month_label(run_month, run_year),
            'is_past_month': not is_current,
            'run_cycle_start': cycle_start,
            'run_cycle_end': cycle_end,
            'run_eligible_count': sum(1 for d in payroll_data if not d['block']),
            'active_tab': request.GET.get('active_tab', 'generate')
        }
        return render(request, 'payroll/manage.html', context)

    def post(self, request):
        from core.utils import apply_pending_hikes
        apply_pending_hikes()
        today = get_local_date()
        _, max_days_in_month = calendar.monthrange(today.year, today.month)

        selected = parse_payroll_month(request.POST.get('payroll_month'), today)
        if selected is None:
            messages.error(request, "Payroll Run Failed: choose a payroll month from the list.")
            return redirect('manage_payroll')
        run_month, run_year = selected
        is_current = (run_month, run_year) == (today.month, today.year)
        month_year = _month_key(run_month, run_year)
        back = redirect(f"{reverse('manage_payroll')}?month={month_year}&active_tab=generate")

        # Enforce payroll generation only on the day/date set by Super Admin. An earlier month's
        # cycle has already closed, so it can be run any day.
        from core.dynamodb_service import SettingsTable
        gen_date_setting = SettingsTable.get_item({'SettingKey': 'Payroll_Generation_Date'})
        gen_date_str = gen_date_setting.get('Value') if gen_date_setting else None
        
        if gen_date_str:
            val_upper = str(gen_date_str).strip().upper()
            if val_upper in ('LAST', 'LAST_DAY'):
                target_day = max_days_in_month
                label = "last day of month"
            else:
                try:
                    cfg_day = int(gen_date_str)
                    target_day = min(cfg_day, max_days_in_month)
                    if cfg_day > max_days_in_month:
                        label = f"last day of month ({target_day}th)"
                    else:
                        label = format_day_with_ordinal(cfg_day)
                except ValueError:
                    try:
                        dt_obj = datetime.datetime.strptime(gen_date_str, "%Y-%m-%d")
                        target_day = min(dt_obj.day, max_days_in_month)
                        label = format_day_with_ordinal(dt_obj.day)
                    except ValueError:
                        target_day = min(30, max_days_in_month)
                        label = "30th of month"
        else:
            # Fallback to default (30th of the month, or last day if month has fewer days)
            target_day = min(30, max_days_in_month)
            if max_days_in_month < 30:
                label = f"last day of month ({target_day}th)"
            else:
                label = "30th of month"

        if is_current and today.day != target_day:
            messages.error(request, f"Payroll Run Failed: Today is the {today.day}th. Payroll can only be executed on the {label} for the current month; earlier months can be run any day.")
            return back

        selected_ids = request.POST.getlist('selected_employees')
        if not selected_ids:
            messages.warning(request, "No employees were selected.")
            return back

        # Bundle data for Super Admin Approval
        batch_data = []
        skipped = {}
        settled_ids = settled_employee_ids()
        pending_ids = pending_payroll_employee_ids(month_year)
        for emp_id in selected_ids:
            if emp_id in settled_ids:
                continue
            try:
                emp = EmployeesTable.get_item({'EmployeeID': emp_id})
                if not emp: continue

                block = payroll_run_block(emp, run_month, run_year, get_employee_payslips(emp_id), pending_ids, is_current)
                if block:
                    skipped[block] = skipped.get(block, 0) + 1
                    continue

                # Get increment percentage. Increments apply from the current month only: one
                # entered on an earlier month would overwrite today's salary when published.
                increment_percent = float(request.POST.get(f'increment_{emp_id}', '0') or '0') if is_current else 0
                salary_pa = safe_float(emp.get('SalaryPA'))
                increment_amount = salary_pa * (increment_percent / 100)

                # Get bonus amount
                bonus_amount = float(request.POST.get(f'bonus_{emp_id}', '0') or '0')
                bonus_percent = 0

                attendance = build_run_attendance(
                    emp,
                    request.POST.get(f'lop_mode_{emp_id}', 'automatic'),
                    request.POST.get(f'manual_lop_days_{emp_id}', 0),
                    run_month, run_year,
                )

                month_salary = None if is_current else salary_for_month(emp, run_month, run_year, today=today)
                payslip_item = process_payroll_logic(emp, attendance, run_month, run_year, increment=increment_amount,
                                                     bonus=bonus_amount, salary_pa=month_salary)

                # Serialize PayslipData
                serialized_payslip = {k: str(v) if isinstance(v, (Decimal, float)) else v for k, v in payslip_item.items()}
                serialized_payslip['PaidDays'] = str(attendance.get('paid_days', 0))
                if not is_current:
                    serialized_payslip['Backdated'] = True
                
                # Bundle data
                batch_data.append({
                    'EmployeeID': emp_id,
                    'EmployeeName': f"{emp.get('FirstName')} {emp.get('LastName')}",
                    'MonthYear': month_year,
                    'PayslipData': serialized_payslip,
                    'Attendance': {k: str(v) if isinstance(v, (Decimal, float)) else v for k, v in attendance.items()},
                    'IncrementPercent': str(increment_percent),
                    'BonusPercent': str(bonus_percent)
                })
            except Exception as e:
                import traceback
                print(f"Error bundling payroll for {emp_id}: {e}")
                traceback.print_exc()

        month_label = payroll_month_label(run_month, run_year)
        if skipped:
            messages.warning(request, f"Skipped for {month_label}: " + ", ".join(f"{n} - {reason.lower()}" for reason, n in skipped.items()) + ".")
        if not batch_data:
            messages.error(request, f"No payroll was generated for {month_label}." if skipped else "Failed to process selected employees.")
            return back
        # Create Payroll Approval Request
        import uuid
        request_id = str(uuid.uuid4())
        # Resolve submitter name
        try:
            submitter_emp = EmployeesTable.get_item({'EmployeeID': request.user.employee_id})
            submitter_name = f"{submitter_emp.get('FirstName', '')} {submitter_emp.get('LastName', '')}" if submitter_emp else str(request.user.employee_id)
        except Exception:
            submitter_name = str(request.user.employee_id or 'HR Admin')
        
        # Resolve dynamic workflow step
        org_id = getattr(request.user, 'org_id', None)
        status, approver_id, is_final = resolve_workflow_step(
            employee_id=request.user.employee_id,
            org_id=org_id,
            current_status=None,
            action='submit',
            request_type='payroll_approval'
        )

        if is_final:
            # 0 Approval steps configured (Auto-Approved immediately)
            count = 0
            for item in batch_data:
                try:
                    emp_id = item['EmployeeID']
                    payslip_data = item['PayslipData']
                    attendance = item['Attendance']
                    m_year = item['MonthYear']
                    final_payslip = {k: Decimal(v) if k in PAYSLIP_DECIMAL_FIELDS else v for k, v in payslip_data.items()}
                    final_payslip.update({
                        'EmployeeID': emp_id,
                        'MonthYear': m_year,
                        'PaidDays': payslip_data.get('PaidDays', str(attendance.get('paid_days', 0))),
                        'GeneratedAt': get_local_now().isoformat(),
                        'ApprovedBy': request.user.employee_id,
                        'IncrementPercentage': item.get('IncrementPercent', '0'),
                        'BonusPercentage': item.get('BonusPercent', '0')
                    })
                    PayslipsTable.put_item(final_payslip)
                    settle_statutory_arrears(emp_id, final_payslip)
                    count += 1
                except Exception as e:
                    print(f"Error publishing payslip for {emp_id}: {e}")

            messages.success(request, f"Payroll for {month_label} for {count} employees generated and approved immediately (0 Approval Steps Workflow).")
            return back

        approval_item = {
            'OrgID': org_id,
            'RequestID': request_id,
            'MonthYear': month_year,
            'Status': status,
            'ApproverID': approver_id,
            'SubmittedBy': submitter_name,
            'SubmittedByID': request.user.employee_id,
            'SubmittedAt': get_local_now().isoformat(),
            'BatchData': batch_data,
            'TotalNetPay': str(round(sum(float(b['PayslipData']['NetPay']) for b in batch_data), 2)),
            'EmployeeCount': len(batch_data),
            'Backdated': not is_current,
        }
        
        PayrollApprovalsTable.put_item(approval_item)
        
        messages.success(request, f"Payroll for {month_label} for {len(batch_data)} employees submitted. Status: {status}")
        return back

class DownloadPayslipView(FeatureRequiredMixin, LoginRequiredMixin, View):
    required_feature = 'payslips'
    def get(self, request, month_year, emp_id=None):
        target_emp_id = emp_id if (emp_id and request.user.role in ['HR ADMIN', 'Super admin', 'Platform Admin']) else request.user.employee_id
        record = PayslipsTable.get_item({'EmployeeID': target_emp_id, 'MonthYear': month_year})
        if not record: return HttpResponse("Payslip not found.", status=404)

        # Employees must not get a scheduled payslip before its release time (the payslips page
        # already hides it; the direct download URL has to enforce the same rule)
        is_admin_view = request.user.role in ['HR ADMIN', 'Super admin', 'Platform Admin']
        if not is_admin_view and record.get('ReleaseStatus') == 'Scheduled' and record.get('ScheduledReleaseDate'):
            try:
                release_at = datetime.datetime.strptime(
                    f"{record['ScheduledReleaseDate']} {record.get('ScheduledReleaseTime', '08:00:00')}", "%Y-%m-%d %H:%M:%S")
                now = get_local_now()
                if now.tzinfo:
                    release_at = release_at.replace(tzinfo=now.tzinfo)
                if now < release_at:
                    return HttpResponse(f"This payslip will be released on {record['ScheduledReleaseDate']}.", status=404)
            except ValueError:
                pass

        employee = EmployeesTable.get_item({'EmployeeID': target_emp_id})
        emp_name = f"{employee.get('FirstName', '')} {employee.get('LastName', '')}"
        
        org_id = employee.get('OrgID') if employee else None
        org_name = get_org_name(request, org_id=org_id)
        
        buffer = io.BytesIO()
        p = canvas.Canvas(buffer, pagesize=letter)
        width, height = letter
        
        # Register Fonts (Windows Support for Rupee Symbol)
        font_regular = "Helvetica"
        font_bold = "Helvetica-Bold"
        font_italic = "Helvetica-Oblique"
        currency_symbol = "Rs."
        
        try:
            arial_path = "C:/Windows/Fonts/arial.ttf"
            arial_bold_path = "C:/Windows/Fonts/arialbd.ttf"
            if os.path.exists(arial_path):
                pdfmetrics.registerFont(TTFont('Arial', arial_path))
                font_regular = "Arial"
                currency_symbol = "₹"
            if os.path.exists(arial_bold_path):
                pdfmetrics.registerFont(TTFont('Arial-Bold', arial_bold_path))
                font_bold = "Arial-Bold"
            
            arial_italic_path = "C:/Windows/Fonts/ariali.ttf"
            if os.path.exists(arial_italic_path):
                pdfmetrics.registerFont(TTFont('Arial-Italic', arial_italic_path))
                font_italic = "Arial-Italic"
        except: pass

        # 1. Header (Centered without logo)
        header_text = org_name.upper()
        header_font_size = 26
        while header_font_size > 14 and p.stringWidth(header_text, font_bold, header_font_size) > (width - 100):
            header_font_size -= 2
        p.setFont(font_bold, header_font_size)
        p.setFillColorRGB(0.07, 0.2, 0.45) # Corporate Blue
        p.drawCentredString(width / 2, height - 75, header_text)
        
        p.setStrokeColorRGB(0.07, 0.2, 0.45)
        p.setLineWidth(1.5)
        p.line(50, height - 100, width - 50, height - 100)
        
        p.setFont(font_bold, 12)
        p.setFillColorRGB(0.3, 0.3, 0.3)
        p.drawCentredString(width / 2, height - 125, f"PAYROLL STATEMENT - {month_year.upper()}")

        # 2. Employee Details Box (Rounded with subtle fill)
        p.setStrokeColorRGB(0.85, 0.85, 0.85)
        p.roundRect(50, height - 255, width - 100, 115, 5, fill=0, stroke=1)
        
        p.setFont(font_bold, 10)
        p.setFillColorRGB(0, 0, 0)
        p.drawString(70, height - 165, "Employee Name:")
        p.drawString(70, height - 185, "Employee ID:")
        p.drawString(70, height - 205, "Joining Date:")
        p.drawString(70, height - 225, "PF Number:")
        
        p.drawString(330, height - 165, "Designation:")
        p.drawString(330, height - 185, "Department:")
        p.drawString(330, height - 205, "Working Days:")
        p.drawString(330, height - 225, "UAN Number:")
        
        p.setFont(font_regular, 10)
        p.setFillColorRGB(0, 0, 0)
        
        # Calculate dynamic font size for name to prevent overlap
        name_font_size = 10.0
        available_width = 330 - 165 - 10 # 155 points
        while name_font_size > 7.0 and p.stringWidth(emp_name, font_regular, name_font_size) > available_width:
            name_font_size -= 0.5
            
        p.setFont(font_regular, name_font_size)
        p.drawString(165, height - 165, emp_name)
        
        # Reset font to regular 10 for other details
        p.setFont(font_regular, 10)
        p.drawString(165, height - 185, target_emp_id)
        p.drawString(165, height - 205, employee.get('JoinedDate') or 'N/A')
        p.drawString(165, height - 225, employee.get('PFNumber') or 'N/A')
        
        p.drawString(420, height - 165, employee.get('Designation', 'N/A'))
        p.drawString(420, height - 185, employee.get('Department', 'Engineering'))
        
        # Working Days with fallback for old records
        working_days = record.get('PaidDays')
        if working_days is None:
            try:
                parts = month_year.split('_')
                m_idx = datetime.datetime.strptime(parts[0], "%b").month
                y_idx = int(parts[1])
                summary = get_attendance_summary(target_emp_id, m_idx, y_idx)
                working_days = summary['paid_days']
            except:
                working_days = 'N/A'
        
        p.drawString(420, height - 205, str(working_days))
        p.drawString(420, height - 225, employee.get('UANNumber') or 'N/A')

        # 3. Salary Table (Earnings & Deductions)
        y = height - 270
        
        # Table Headers
        p.setStrokeColorRGB(0, 0, 0)
        p.rect(50, y - 20, 250, 20, fill=0, stroke=1) # Earnings Header
        p.rect(310, y - 20, 250, 20, fill=0, stroke=1) # Deductions Header
        
        p.setFont(font_bold, 10)
        p.setFillColorRGB(0, 0, 0) # Black text for headers
        p.drawString(60, y - 13, "Earnings")
        p.drawRightString(290, y - 13, "Amount")
        p.drawString(320, y - 13, "Deductions")
        p.drawRightString(550, y - 13, "Amount")
        
        y -= 20
        p.setFont(font_regular, 10)
        p.setFillColorRGB(0, 0, 0)

        # Helper for row drawing
        def draw_row(p, label_e, val_e, label_d, val_d, curr_y, is_tint=False):
            p.setFillColorRGB(0, 0, 0)
            
            p.drawString(60, curr_y - 12, label_e)
            if val_e is not None:
                p.drawRightString(290, curr_y - 12, f"{currency_symbol} {float(val_e):,.2f}")
            
            if label_d:
                p.drawString(320, curr_y - 12, label_d)
                if val_d is not None:
                    p.drawRightString(550, curr_y - 12, f"{currency_symbol} {float(val_d):,.2f}")
            return curr_y - 18

        y = draw_row(p, "Basic Salary", record.get('Basic', 0), "Income Tax (TDS)", record.get('TDS', 0), y, True)
        y = draw_row(p, "HRA", record.get('HRA', 0), "Provident Fund (PF)", record.get('PF', 0), y, False)
        y = draw_row(p, "Special Allowance", record.get('SpecialAllowance', 0), "ESI", record.get('ESI', 0), y, True)
        
        # Professional Tax (only deduction side)
        y = draw_row(p, "", None, "Professional Tax (PT)", record.get('PT', 0), y, False)
        if float(record.get('PFArrears', 0) or 0) or float(record.get('ESIArrears', 0) or 0):
            y = draw_row(p, "", None, "PF Arrears", record.get('PFArrears', 0), y, True)
            y = draw_row(p, "", None, "ESI Arrears", record.get('ESIArrears', 0), y, False)

        # Increment Row (Conditional)
        if float(record.get('IncrementAdded', 0)) > 0:
            inc_pct = record.get('IncrementPercentage', 0)
            monthly_inc = float(record.get('IncrementAdded', 0)) / 12
            p.setFillColorRGB(0, 0, 0)
            p.setFont(font_bold, 9)
            p.drawString(60, y - 12, f"Salary Increment ({inc_pct}%)")
            p.drawRightString(290, y - 12, f"+ {currency_symbol} {monthly_inc:,.2f}")
            y -= 18

        # Bonus Row (Conditional)
        if float(record.get('Bonus', 0)) > 0:
            bonus_pct = record.get('BonusPercentage', 0)
            p.setFillColorRGB(0, 0, 0)
            p.setFont(font_bold, 9)
            p.drawString(60, y - 12, f"Performance Bonus ({bonus_pct}%)")
            p.drawRightString(290, y - 12, f"+ {currency_symbol} {float(record.get('Bonus', 0)):,.2f}")
            y -= 18

        # LOP Row (Deduction on Earnings Side)
        if float(record.get('LOPDeduction', 0)) > 0:
            p.setFillColorRGB(0, 0, 0)
            p.setFont(font_italic, 9)
            p.drawString(60, y - 12, "LOP Deduction")
            p.drawRightString(290, y - 12, f"- {currency_symbol} {float(record.get('LOPDeduction', 0)):,.2f}")
            y -= 18

        # Table Totals
        y -= 10
        p.setStrokeColorRGB(0, 0, 0)
        p.line(50, y, 290, y)
        p.line(320, y, 550, y)
        
        y -= 15
        p.setFont(font_bold, 10)
        p.setFillColorRGB(0, 0, 0)
        p.drawString(60, y, "Adjusted Gross")
        p.drawRightString(290, y, f"{currency_symbol} {float(record.get('AdjustedGross', 0)):,.2f}")
        p.drawString(320, y, "Total Deductions")
        p.drawRightString(550, y, f"{currency_symbol} {float(record.get('TotalDeductions', 0)):,.2f}")

        # 4. NET PAYABLE (Highlight Box)
        y -= 70
        p.setStrokeColorRGB(0, 0, 0)
        p.roundRect(50, y - 15, width - 100, 50, 8, fill=0, stroke=1)
        
        p.setFont(font_bold, 16)
        p.setFillColorRGB(0, 0, 0)
        p.drawString(75, y + 5, "NET PAYABLE")
        p.setFont(font_bold, 20)
        p.drawRightString(width - 75, y + 5, f"{currency_symbol} {float(record.get('NetPay', 0)):,.2f}")
        
        # 5. Footer
        p.setFont(font_italic, 8)
        p.setFillColorRGB(0, 0, 0)
        p.drawCentredString(width / 2, 40, "This is a computer-generated document and does not require a physical signature.")
        
        p.showPage()
        p.save()
        buffer.seek(0)
        response = HttpResponse(buffer, content_type='application/pdf')
        disposition = 'inline' if request.GET.get('inline') == '1' else 'attachment'
        response['Content-Disposition'] = f'{disposition}; filename="Payslip_{month_year}.pdf"'
        return response

class PayrollApprovalView(FeatureRequiredMixin, LoginRequiredMixin, TemplateView):
    required_feature = 'payroll'
    template_name = 'payroll/approvals.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        all_requests = PayrollApprovalsTable.scan()
        
        filter_month = self.request.GET.get('month', '')
        filter_year = self.request.GET.get('year', '')

        user_emp_id = self.request.user.employee_id
        user_role = self.request.user.role

        if user_role == 'Super admin':
            pending = [r for r in all_requests if r.get('Status', '').startswith('Pending')]
            history = [r for r in all_requests if not r.get('Status', '').startswith('Pending')]
        else:
            pending = [r for r in all_requests if r.get('Status', '').startswith('Pending') and r.get('ApproverID') == user_emp_id]
            history = [r for r in all_requests if not r.get('Status', '').startswith('Pending') and (r.get('SubmittedByID') == user_emp_id or r.get('ProcessedBy') == user_emp_id)]
        
        if filter_month:
            history = [r for r in history if r.get('MonthYear', '').startswith(f"{filter_month}_")]
        if filter_year:
            history = [r for r in history if r.get('MonthYear', '').endswith(f"_{filter_year}")]
        
        # Map Processor Names
        all_emps = EmployeesTable.scan()
        emp_obj_map = {e['EmployeeID']: f"{e.get('FirstName', '')} {e.get('LastName', '')}" for e in all_emps}
        
        for r in history:
            pb_id = r.get('ProcessedBy')
            if pb_id:
                name = emp_obj_map.get(pb_id, '').strip()
                r['ProcessorName'] = name if name else pb_id
            else:
                r['ProcessorName'] = 'System'

        context['pending_requests'] = sorted(pending, key=lambda x: x.get('SubmittedAt', ''), reverse=True)
        
        history_sorted = sorted(history, key=lambda x: x.get('SubmittedAt', ''), reverse=True)
        context['history_requests'] = history_sorted
        
        paginator_hist = Paginator(history_sorted, 10)
        page_hist = self.request.GET.get('page')
        context['history_page_obj'] = paginator_hist.get_page(page_hist)
        
        context['pending_count'] = len(pending)
        
        requested_tab = self.request.GET.get('tab', 'pending')
        details_id = self.request.GET.get('details')
        if details_id:
            details_req = next((r for r in all_requests if r.get('RequestID') == details_id), None)
            if details_req:
                pb_id = details_req.get('ProcessedBy')
                if pb_id:
                    name = emp_obj_map.get(pb_id, '').strip()
                    details_req['ProcessorName'] = name if name else pb_id
                else:
                    details_req['ProcessorName'] = 'System'
                context['selected_details'] = details_req
                
                batch_data = details_req.get('BatchData', [])
                paginator_batch = Paginator(batch_data, 10)
                page_batch = self.request.GET.get('batch_page')
                context['batch_page_obj'] = paginator_batch.get_page(page_batch)
                requested_tab = 'details'
            else:
                if requested_tab == 'details':
                    requested_tab = 'history'
        else:
            if requested_tab == 'details':
                requested_tab = 'history'
                
        context['active_tab'] = requested_tab
        
        # Filters context
        context['months'] = [
            ('jan', 'January'), ('feb', 'February'), ('mar', 'March'), ('apr', 'April'),
            ('may', 'May'), ('jun', 'June'), ('jul', 'July'), ('aug', 'August'),
            ('sep', 'September'), ('oct', 'October'), ('nov', 'November'), ('dec', 'December')
        ]
        context['years'] = list(range(2024, get_local_date().year + 1))
        context['filter_month'] = filter_month
        context['filter_year'] = filter_year
        context['is_active'] = False

        # Get payroll generation date setting
        from core.dynamodb_service import SettingsTable
        gen_date_setting = SettingsTable.get_item({'SettingKey': 'Payroll_Generation_Date'})
        gen_val = gen_date_setting.get('Value') if gen_date_setting else ''
        if gen_val:
            try:
                day_str = str(int(gen_val))
            except ValueError:
                try:
                    dt_obj = datetime.datetime.strptime(str(gen_val), "%Y-%m-%d")
                    day_str = str(dt_obj.day)
                except ValueError:
                    day_str = str(gen_val)
        else:
            day_str = ''

        context['payroll_generation_date'] = day_str
        context['payroll_generation_date_formatted'] = format_day_with_ordinal(day_str) if day_str else '30th of month'

        days_list = []
        for d in range(1, 32):
            if 11 <= (d % 100) <= 13:
                suf = 'th'
            else:
                suf = {1: 'st', 2: 'nd', 3: 'rd'}.get(d % 10, 'th')
            days_list.append({'value': str(d), 'label': f"{d}{suf} of month"})
        days_list.append({'value': 'LAST', 'label': 'Last day of month'})
        context['days_list'] = days_list

        tomorrow_dt = get_local_date() + datetime.timedelta(days=1)
        context['tomorrow_date'] = tomorrow_dt.strftime('%Y-%m-%d')
        context['tomorrow_formatted'] = tomorrow_dt.strftime('%d %B, %Y')

        return context

class SetPayrollGenerationDateView(FeatureRequiredMixin, SuperAdminRequiredMixin, View):
    required_feature = 'payroll'
    def post(self, request):
        from core.dynamodb_service import SettingsTable
        
        # Check if they clicked the clear button
        if request.POST.get('clear') == 'true':
            SettingsTable.delete_item({'SettingKey': 'Payroll_Generation_Date'})
            messages.success(request, 'Payroll generation date cleared. Reverted to default (30th of month).')
        else:
            generation_date = request.POST.get('generation_date', '').strip()
            if generation_date:
                if generation_date.upper() in ('LAST', 'LAST_DAY'):
                    SettingsTable.put_item({
                        'SettingKey': 'Payroll_Generation_Date',
                        'Value': 'LAST'
                    })
                    messages.success(request, 'Payroll generation day successfully set to Last day of month.')
                else:
                    try:
                        day_num = int(generation_date)
                        if 1 <= day_num <= 31:
                            SettingsTable.put_item({
                                'SettingKey': 'Payroll_Generation_Date',
                                'Value': str(day_num)
                            })
                            formatted_label = format_day_with_ordinal(day_num)
                            messages.success(request, f'Payroll generation day successfully set to {formatted_label}.')
                        else:
                            messages.error(request, 'Invalid day selected. Please select a day between 1 and 31.')
                    except ValueError:
                        try:
                            dt_obj = datetime.datetime.strptime(generation_date, "%Y-%m-%d")
                            day_num = dt_obj.day
                            SettingsTable.put_item({
                                'SettingKey': 'Payroll_Generation_Date',
                                'Value': str(day_num)
                            })
                            formatted_label = format_day_with_ordinal(day_num)
                            messages.success(request, f'Payroll generation day successfully set to {formatted_label}.')
                        except ValueError:
                            messages.error(request, 'Invalid day selected. Please select a valid day of the month.')
            else:
                messages.error(request, 'Please select a day of the month.')
                
        return redirect('payroll_approval_list')

class UpdateESIConfigView(FeatureRequiredMixin, PayrollRequiredMixin, View):
    """ESI is a percentage of gross wages for employees earning up to the wage ceiling,
    configured per organization."""
    required_feature = 'payroll'
    def post(self, request):
        from core.dynamodb_service import OrganizationsTable
        org_id = getattr(request.user, 'org_id', None)
        if not org_id:
            messages.error(request, "Organization context missing.")
            return redirect('manage_payroll')
        try:
            employee_rate = Decimal(request.POST.get('esi_employee_percent', '').strip() or str(statutory.ESI_EMPLOYEE_RATE))
            employer_rate = Decimal(request.POST.get('esi_employer_percent', '').strip() or str(statutory.ESI_EMPLOYER_RATE))
            ceiling = Decimal(request.POST.get('esi_wage_ceiling', '').strip() or str(statutory.ESI_WAGE_CEILING))
        except Exception:
            messages.error(request, 'Invalid ESI settings. Please enter valid numbers.')
            return redirect('manage_payroll')
        if employee_rate < 0 or employer_rate < 0 or ceiling < 0:
            messages.error(request, 'ESI rates and wage ceiling cannot be negative.')
            return redirect('manage_payroll')
        try:
            OrganizationsTable.update_item(
                Key={'OrgID': org_id},
                UpdateExpression="SET ESIEnabled = :en, ESIEmployeePercent = :ee, ESIEmployerPercent = :er, ESIWageCeiling = :c",
                ExpressionAttributeValues={
                    ':en': request.POST.get('esi_enabled') == 'on',
                    ':ee': employee_rate,
                    ':er': employer_rate,
                    ':c': ceiling,
                }
            )
            messages.success(request, 'ESI settings updated.')
        except Exception as e:
            messages.error(request, f'Failed to update ESI configuration: {e}')

        return redirect('manage_payroll')


class PayrollPreviewView(FeatureRequiredMixin, PayrollRequiredMixin, View):
    """Recalculates one row of the payroll run table as HR edits increment, bonus or LOP,
    using the same engine as the actual run."""
    required_feature = 'payroll'
    def post(self, request):
        from django.http import JsonResponse
        emp_id = request.POST.get('emp_id', '')
        emp = EmployeesTable.get_item({'EmployeeID': emp_id})
        if not emp:
            return JsonResponse({'error': 'Employee not found'}, status=404)
        today = get_local_date()
        selected = parse_payroll_month(request.POST.get('payroll_month'), today)
        if selected is None:
            return JsonResponse({'error': 'Invalid payroll month'}, status=400)
        run_month, run_year = selected
        is_current = (run_month, run_year) == (today.month, today.year)
        increment_percent = safe_float(request.POST.get('increment_percent')) if is_current else 0
        increment_amount = safe_float(emp.get('SalaryPA')) * (increment_percent / 100)
        bonus_amount = safe_float(request.POST.get('bonus'))
        attendance = build_run_attendance(emp, request.POST.get('lop_mode', 'automatic'),
                                          request.POST.get('manual_lop_days', 0), run_month, run_year)
        month_salary = None if is_current else salary_for_month(emp, run_month, run_year, today=today)
        result = process_payroll_logic(emp, attendance, run_month, run_year,
                                       increment=increment_amount, bonus=bonus_amount, salary_pa=month_salary)
        data = {k: float(v) for k, v in result.items() if isinstance(v, Decimal)}
        data['LOPDays'] = attendance.get('lop_days', 0)
        return JsonResponse(data)

class ProcessPayrollApprovalView(FeatureRequiredMixin, LoginRequiredMixin, View):
    required_feature = 'payroll'
    def post(self, request, request_id):
        action = request.POST.get('action') # 'approve' or 'reject'
        approval_request = PayrollApprovalsTable.get_item({'RequestID': request_id})
        
        if not approval_request:
            messages.error(request, "Approval request not found.")
            return redirect('payroll_approval_list')
            
        user_emp_id = request.user.employee_id
        user_role = request.user.role
        current_approver_id = approval_request.get('ApproverID')
        
        if user_role != 'Super admin' and current_approver_id != user_emp_id:
            messages.error(request, "You are not authorized to approve/reject this payroll request.")
            return redirect('payroll_approval_list')
            
        org_id = getattr(request.user, 'org_id', None)
        current_status = approval_request.get('Status', 'Pending')
        
        new_status, next_approver_id, is_final = resolve_workflow_step(
            employee_id=approval_request.get('SubmittedByID'),
            org_id=org_id,
            current_status=current_status,
            action=action,
            request_type='payroll_approval'
        )
            
        if action == 'reject':
            approval_request['Status'] = f'Rejected by {user_role}'
            approval_request['ProcessedAt'] = get_local_now().isoformat()
            approval_request['ProcessedBy'] = user_emp_id
            approval_request['ApproverID'] = None
            PayrollApprovalsTable.put_item(approval_request)
            messages.warning(request, "Payroll request has been rejected.")
            return redirect('payroll_approval_list')
            
        if action == 'approve':
            if not is_final:
                approval_request['Status'] = new_status
                approval_request['ApproverID'] = next_approver_id
                approval_request['ProcessedAt'] = get_local_now().isoformat()
                approval_request['ProcessedBy'] = user_emp_id
                PayrollApprovalsTable.put_item(approval_request)
                messages.success(request, f"Payroll approved by you. Sent for next stage: {new_status}")
                return redirect('payroll_approval_list')
                
            default_next_date = (get_local_date() + datetime.timedelta(days=1)).isoformat()
            scheduled_release_date = request.POST.get('scheduled_release_date', '').strip() or default_next_date
            now = get_local_now()
            
            # Determine if payslip release is scheduled for future/morning 8 AM or immediate
            scheduled_at_8am = False
            try:
                target_dt = datetime.datetime.strptime(f"{scheduled_release_date} 08:00:00", "%Y-%m-%d %H:%M:%S")
                if now.tzinfo:
                    target_dt = target_dt.replace(tzinfo=now.tzinfo)
                if now < target_dt:
                    scheduled_at_8am = True
            except Exception:
                pass

            release_status = 'Scheduled' if scheduled_at_8am else 'Released'

            batch_data = approval_request.get('BatchData', [])
            count = 0
            error_count = 0
            from core.dynamodb_service import OrganizationsTable
            org = OrganizationsTable.get_item({'OrgID': org_id}) if org_id else None
            bank_service = UniversalBankService(org)
            
            for item in batch_data:
                try:
                    emp_id = item['EmployeeID']
                    payslip_data = item['PayslipData']
                    attendance = item['Attendance']
                    month_year = item['MonthYear']

                    # An earlier month is closed once its payslip exists; don't publish (or pay) it twice
                    if payslip_data.get('Backdated') and PayslipsTable.get_item({'EmployeeID': emp_id, 'MonthYear': month_year}):
                        print(f"Skipping {emp_id} {month_year}: payslip already published")
                        error_count += 1
                        continue

                    # 1. Create Payslip Record
                    final_payslip = {k: Decimal(v) if k in PAYSLIP_DECIMAL_FIELDS else v for k, v in payslip_data.items()}
                    final_payslip.update({
                        'EmployeeID': emp_id,
                        'MonthYear': month_year,
                        'PaidDays': payslip_data.get('PaidDays', str(attendance.get('paid_days', 0))),
                        'GeneratedAt': get_local_now().isoformat(),
                        'ApprovedBy': request.user.employee_id,
                        'IncrementPercentage': item.get('IncrementPercent', '0'),
                        'BonusPercentage': item.get('BonusPercent', '0'),
                        'ScheduledReleaseDate': scheduled_release_date,
                        'ScheduledReleaseTime': '08:00:00',
                        'ReleaseStatus': release_status
                    })
                    PayslipsTable.put_item(final_payslip)
                    settle_statutory_arrears(emp_id, final_payslip)
                    
                    # 2. Update Employee (SalaryPA, PF_Balance)
                    emp = EmployeesTable.get_item({'EmployeeID': emp_id})
                    if emp:
                        pf_deduction = float(payslip_data.get('PF', 0))
                        if pf_deduction > 0:
                            curr_bal = float(emp.get('PF_Balance', 0))
                            emp['PF_Balance'] = str(round(curr_bal + pf_deduction, 2))
                        
                        # An increment in the run becomes the salary from that month on. Other payslips
                        # leave it alone: a backdated one carries the older salary it was paid on.
                        if payslip_data.get('NewSalaryPA') and safe_float(payslip_data.get('IncrementAdded')) > 0 \
                                and not payslip_data.get('Backdated'):
                            from core.utils import record_salary_revision
                            m, y = _month_year_parts(month_year)
                            record_salary_revision(emp, payslip_data['NewSalaryPA'], datetime.date(y, m, 1), 'Payroll increment')
                            
                        EmployeesTable.put_item(emp)
                        
                        # Send notification & email ONLY if release_status == 'Released'
                        if release_status == 'Released':
                            try:
                                month_name = month_year.split('_')[0].upper()
                                year_val = month_year.split('_')[1]
                                email_subject = f"Payslip for {month_name} {year_val} Released"
                                email_body = f"Hi {emp.get('FirstName', 'Employee')},\n\nYour payslip for the month of {month_name} {year_val} has been generated and released.\n\nGross Salary: INR {payslip_data.get('GrossSalary')}\nTotal Deductions: INR {payslip_data.get('TotalDeductions')}\nNet Payable: INR {payslip_data.get('NetPay')}\n\nYou can view and download your detailed payslip from the employee portal.\n\nBest regards,\n{get_org_name(request)} HR Team"
                                
                                send_notification(
                                    employee_id=emp_id,
                                    title=f"Payslip Generated - {month_name} {year_val}",
                                    message=f"Your payslip for {month_name} {year_val} has been released with Net Pay of INR {payslip_data.get('NetPay')}.",
                                    n_type='Payroll',
                                    icon='fa-file-invoice-dollar',
                                    color='success',
                                    email_subject=email_subject,
                                    email_body=email_body
                                )
                            except Exception as email_err:
                                print(f"Error sending payslip notification for {emp_id}: {email_err}")
                    
                    # 3. Trigger Bank API Transfer
                    net_pay = float(payslip_data.get('NetPay', 0))
                    if net_pay > 0:
                        try:
                            bank_service.transfer_funds(emp, net_pay, f"Salary_{month_year}")
                        except Exception as e:
                            print(f"Bank Transfer Error during Approval for {emp_id}: {e}")
                    
                    count += 1
                except Exception as e:
                    print(f"Error processing approved payroll item for {emp_id}: {e}")
                    error_count += 1
            
            approval_request['Status'] = 'Approved'
            approval_request['ApproverID'] = None
            approval_request['ScheduledReleaseDate'] = scheduled_release_date
            approval_request['ScheduledReleaseTime'] = '08:00:00'
            approval_request['ReleaseStatus'] = release_status
            approval_request['ProcessedAt'] = get_local_now().isoformat()
            approval_request['ProcessedBy'] = request.user.employee_id
            PayrollApprovalsTable.put_item(approval_request)
            
            if release_status == 'Scheduled':
                messages.success(request, f"Payroll approved! Payslip release scheduled for {scheduled_release_date} at 08:00 AM for {count} employees.")
            else:
                messages.success(request, f"Payroll approved and executed for {count} employees. {error_count} errors.")
            return redirect('payroll_approval_list')
        
        return redirect('payroll_approval_list')

class HistoricalPayrollView(FeatureRequiredMixin, LoginRequiredMixin, TemplateView):
    required_feature = 'payroll'
    template_name = 'payroll/historical.html'

    def dispatch(self, request, *args, **kwargs):
        is_super_admin = getattr(request.user, 'role', '') == 'Super admin'
        user_permissions = getattr(request.user, 'permissions', [])
        if not is_super_admin and 'historical_payroll_access' not in user_permissions:
            return redirect('forbidden_403')
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        
        # Fetch all users to find Super Admins
        all_users = UsersTable.scan()

        super_admin_ids = {u.get('UserID') for u in all_users if u.get('Role') == 'Super admin'}

        # Fetch all active employees for the dropdown and filter out Super Admins
        all_employees = EmployeesTable.scan()
        filtered_employees = [e for e in all_employees if e.get('UserID') not in super_admin_ids]
        filtered_employees = sorted(filtered_employees, key=lambda e: e.get('FirstName', ''))
        context['employees'] = filtered_employees

        # Calculate earliest joining year dynamically
        earliest_year = get_local_date().year
        for e in all_employees:
            joined_str = e.get('JoinedDate')
            if joined_str:
                try:
                    y = int(joined_str.split('-')[0])
                    if y < earliest_year:
                        earliest_year = y
                except:
                    pass
        if earliest_year > 2024:
            earliest_year = 2024
        context['years'] = list(range(earliest_year, get_local_date().year + 1))

        selected_emp_id = self.request.GET.get('employee_id')
        
        if selected_emp_id:
            try:
                selected_emp = EmployeesTable.get_item({'EmployeeID': selected_emp_id})
                context['selected_employee'] = selected_emp
                
                payslips = PayslipsTable.query(
                    KeyConditionExpression=Key('EmployeeID').eq(selected_emp_id)
                )
                
                # Combine and Sort
                combined_history = []
                total_net_paid = 0.0
                total_expenses_paid = 0.0
                
                for ps in payslips:
                    date_val = datetime.datetime.min
                    try:
                        month_str, year_str = ps.get('MonthYear', '').split('_')
                        date_val = datetime.datetime.strptime(f"{month_str[:3]} {year_str}", "%b %Y")
                    except: pass
                    
                    net_pay = float(ps.get('NetPay', 0))
                    total_net_paid += net_pay
                    
                    combined_history.append({
                        'Type': 'Salary',
                        'DateObj': date_val,
                        'DisplayDate': ps.get('GeneratedAt', '')[:10] if ps.get('GeneratedAt') else ps.get('MonthYear', ''),
                        'Description': f"Payroll for {ps.get('MonthYear', '').replace('_', ' ').title()}",
                        'Amount': net_pay
                    })
                
                expenses = ExpensesTable.query(
                    KeyConditionExpression=Key('EmployeeID').eq(selected_emp_id)
                )
                paid_expenses = [e for e in expenses if e.get('Status') == 'Paid']
                
                for exp in paid_expenses:
                    date_val = datetime.datetime.min
                    try:
                        date_val = datetime.datetime.strptime(exp.get('RequestDate', ''), "%Y-%m-%d")
                    except: pass
                    
                    amt = float(exp.get('Amount', 0))
                    total_expenses_paid += amt
                    
                    combined_history.append({
                        'Type': 'Expense',
                        'DateObj': date_val,
                        'DisplayDate': exp.get('RequestDate', ''),
                        'Description': exp.get('ExpenseCategory', 'Expense Reimbursement'),
                        'Amount': amt
                    })
                    
                combined_history = sorted(combined_history, key=lambda x: x['DateObj'], reverse=True)
                
                # Apply Filters
                filter_month = self.request.GET.get('month', '')
                filter_year = self.request.GET.get('year', '')
                
                if filter_month or filter_year:
                    filtered_history = []
                    for item in combined_history:
                        if item['DateObj'] != datetime.datetime.min:
                            match = True
                            if filter_month and str(item['DateObj'].month) != filter_month:
                                match = False
                            if filter_year and str(item['DateObj'].year) != filter_year:
                                match = False
                            if match:
                                filtered_history.append(item)
                    combined_history = filtered_history

                # Pagination
                paginator = Paginator(combined_history, 10)
                page_number = self.request.GET.get('page')
                page_obj = paginator.get_page(page_number)
                
                context['page_obj'] = page_obj
                context['filter_month'] = filter_month
                context['filter_year'] = filter_year
                context['current_year'] = get_local_now().year
                
                context['combined_history'] = combined_history
                context['total_net_paid'] = total_net_paid
                context['total_expenses_paid'] = total_expenses_paid
                context['show_payroll_history'] = True
            except Exception as e:
                print(f"Error fetching historical payroll: {e}")
                
        return context


class ManagePayrollConfigView(FeatureRequiredMixin, LoginRequiredMixin, RoleRequiredMixin, View):
    required_feature = 'flexible_industry_payroll'
    allowed_roles = ['Super admin', 'HR ADMIN', 'HR', 'Platform Admin']
    allowed_permissions = ['payroll_access']

    def get(self, request):
        from core.dynamodb_service import OrganizationsTable
        from core.industry_templates import get_industry_profile
        org_id = getattr(request.user, 'org_id', None)
        if not org_id:
            messages.error(request, "Organization context missing.")
            return redirect('payslips_view')

        org = OrganizationsTable.get_item({'OrgID': org_id}) or {}
        payroll_config = org.get('PayrollConfig', {}) or {}
        industry_type = org.get('IndustryType', 'SOFTWARE_IT')
        industry_profile = get_industry_profile(industry_type)

        context = {
            'payroll_config': payroll_config,
            'org': org,
            'industry_type': industry_type,
            'industry_profile': industry_profile
        }
        return render(request, 'payroll/manage_payroll_config.html', context)

    def post(self, request):
        from core.dynamodb_service import OrganizationsTable
        org_id = getattr(request.user, 'org_id', None)
        if not org_id:
            messages.error(request, "Organization context missing.")
            return redirect('payslips_view')

        org = OrganizationsTable.get_item({'OrgID': org_id})
        if not org:
            messages.error(request, "Organization record not found.")
            return redirect('manage_payroll_config')

        payroll_config = {
            'piece_rate_unit_amount': safe_decimal(request.POST.get('piece_rate_unit_amount', 0)),
            'sales_commission_per_unit': safe_decimal(request.POST.get('sales_commission_per_unit', 0)),
            'sales_target_bonus_flat': safe_decimal(request.POST.get('sales_target_bonus_flat', 0)),
            'till_shortage_allowance_limit': safe_decimal(request.POST.get('till_shortage_allowance_limit', 0)),
            'night_shift_allowance_per_day': safe_decimal(request.POST.get('night_shift_allowance_per_day', 0)),
            'cold_storage_risk_allowance': safe_decimal(request.POST.get('cold_storage_risk_allowance', 0)),
            'lecture_rate_per_hour': safe_decimal(request.POST.get('lecture_rate_per_hour', 0)),
            'exam_duty_allowance_per_session': safe_decimal(request.POST.get('exam_duty_allowance_per_session', 0)),
            'paper_evaluation_rate_per_sheet': safe_decimal(request.POST.get('paper_evaluation_rate_per_sheet', 0)),
            'overtime_multiplier': safe_decimal(request.POST.get('overtime_multiplier', 1.0)),
            'pf_deduction_percentage': safe_decimal(request.POST.get('pf_deduction_percentage', 0)),
            'esi_deduction_percentage': safe_decimal(request.POST.get('esi_deduction_percentage', 0)),
            'UpdatedAt': get_local_now().isoformat()
        }

        try:
            OrganizationsTable.update_item(
                Key={'OrgID': org_id},
                UpdateExpression="SET PayrollConfig = :pcfg",
                ExpressionAttributeValues={':pcfg': payroll_config}
            )
            messages.success(request, "Industry Payroll rates & rules saved successfully.")
        except Exception as e:
            messages.error(request, f"Failed to save payroll rates: {e}")

        return redirect('manage_payroll_config')



# ---------------------------------------------------------------------------
# Full and final settlements
# ---------------------------------------------------------------------------
def payroll_employees():
    """Employees payroll is run for: everyone except the org's Super admin."""
    super_admin_users = {u.get('UserID') for u in UsersTable.scan() if u.get('Role') == 'Super admin'}
    return [e for e in EmployeesTable.scan() if e.get('UserID') not in super_admin_users or not e.get('UserID')]


def settled_employee_ids():
    """Employees whose full and final settlement has been paid. They're no longer in monthly payroll."""
    from core.dynamodb_service import ResignationsTable
    try:
        return {r['EmployeeID'] for r in ResignationsTable.scan()
                if (r.get('Settlement') or {}).get('Status') == 'Paid'}
    except Exception as e:
        print(f"Error loading settled employees: {e}")
        return set()


class FinalSettlementsView(FeatureRequiredMixin, PayrollRequiredMixin, TemplateView):
    """Every exit that needs a full and final settlement, with its two-working-day deadline."""
    required_feature = 'payroll'
    template_name = 'payroll/final_settlements.html'

    def get_context_data(self, **kwargs):
        from core.dynamodb_service import ResignationsTable
        from payroll.settlement import EXIT_STATUSES, settlement_due_date, _date
        context = super().get_context_data(**kwargs)
        today = get_local_date()
        emp_map = {e['EmployeeID']: e for e in EmployeesTable.scan() if e.get('EmployeeID')}

        rows = []
        for r in ResignationsTable.scan():
            if r.get('Status') not in EXIT_STATUSES:
                continue
            emp = emp_map.get(r.get('EmployeeID'))
            lwd = _date(r.get('LastWorkingDay'))
            if not emp or not lwd:
                continue
            settlement = r.get('Settlement') or {}
            due = _date(settlement.get('DueDate')) or settlement_due_date(lwd)
            status = settlement.get('Status') or 'Not started'
            rows.append({
                'EmployeeID': r['EmployeeID'],
                'Name': f"{emp.get('FirstName', '')} {emp.get('LastName', '')}".strip() or r['EmployeeID'],
                'Department': emp.get('Department', ''),
                'ExitType': r.get('ExitType') or 'Resignation',
                'LastWorkingDay': lwd,
                'DueDate': due,
                'Status': status,
                'Overdue': status != 'Paid' and today > due,
                'NetPayable': (settlement.get('Figures') or {}).get('net_payable'),
                'PaidOn': settlement.get('PaidOn'),
            })
        rows.sort(key=lambda x: (x['Status'] == 'Paid', x['DueDate']))
        context['settlements'] = rows
        context['overdue_count'] = sum(1 for r in rows if r['Overdue'])
        context['open_count'] = sum(1 for r in rows if r['Status'] != 'Paid')
        return context


class FinalSettlementView(FeatureRequiredMixin, PayrollRequiredMixin, View):
    required_feature = 'payroll'

    def _load(self, emp_id):
        from core.dynamodb_service import ResignationsTable
        from payroll.settlement import EXIT_STATUSES
        record = ResignationsTable.get_item({'EmployeeID': emp_id})
        employee = EmployeesTable.get_item({'EmployeeID': emp_id})
        if not record or not employee or record.get('Status') not in EXIT_STATUSES:
            return None, None
        return employee, record

    def _render(self, request, employee, record, figures):
        from payroll.settlement import _date
        settlement = record.get('Settlement') or {}
        due = _date(figures.get('due_date'))
        is_paid = settlement.get('Status') == 'Paid'
        return render(request, 'payroll/final_settlement.html', {
            'employee': employee,
            'employee_name': f"{employee.get('FirstName', '')} {employee.get('LastName', '')}".strip(),
            'record': record,
            'settlement': settlement,
            'figures': figures,
            'inputs': figures.get('inputs', {}),
            'is_paid': is_paid,
            'due_date': due,
            'overdue': not is_paid and due and get_local_date() > due,
            'org_name': get_org_name(org_id=employee.get('OrgID')),
            'today': get_local_date().isoformat(),
        })

    def get(self, request, emp_id):
        from payroll.settlement import compute_final_settlement
        employee, record = self._load(emp_id)
        if not employee:
            messages.error(request, "No resignation or termination is on record for this employee.")
            return redirect('final_settlements')
        settlement = record.get('Settlement') or {}
        if settlement.get('Status') == 'Paid':
            figures = settlement.get('Figures') or {}
        else:
            figures = compute_final_settlement(employee, record, settlement.get('Inputs'))
        return self._render(request, employee, record, figures)

    def post(self, request, emp_id):
        from core.dynamodb_service import ResignationsTable
        from payroll.settlement import compute_final_settlement, parse_inputs
        employee, record = self._load(emp_id)
        if not employee:
            messages.error(request, "No resignation or termination is on record for this employee.")
            return redirect('final_settlements')
        if (record.get('Settlement') or {}).get('Status') == 'Paid':
            messages.error(request, "This settlement has already been paid and can't be changed.")
            return redirect('final_settlement', emp_id=emp_id)

        action = request.POST.get('action', 'recalculate')
        figures = compute_final_settlement(employee, record, parse_inputs(request.POST))
        if action == 'recalculate':
            return self._render(request, employee, record, figures)

        now = get_local_now()
        settlement = {
            'Status': 'Draft',
            'Inputs': figures['inputs'],
            'Figures': figures,
            'DueDate': figures['due_date'],
            'SavedBy': request.user.employee_id,
            'SavedAt': now.isoformat(),
        }
        if action == 'mark_paid':
            paid_on = request.POST.get('paid_on', '').strip() or get_local_date().isoformat()
            settlement.update({
                'Status': 'Paid',
                'PaidOn': paid_on,
                'PaymentReference': request.POST.get('payment_reference', '').strip(),
                'PaidBy': request.user.employee_id,
            })
        ResignationsTable.update_item(
            Key={'EmployeeID': emp_id},
            UpdateExpression="SET Settlement = :s",
            ExpressionAttributeValues={':s': settlement},
        )

        if action != 'mark_paid':
            messages.success(request, "Settlement saved as a draft.")
            return redirect('final_settlement', emp_id=emp_id)

        # Encashed leave is paid out, so the balance goes to zero
        if safe_float(figures['inputs'].get('leave_days')) > 0:
            EmployeesTable.update_item(
                Key={'EmployeeID': emp_id},
                UpdateExpression="SET Balance_PL = :pl",
                ExpressionAttributeValues={':pl': '0.0'},
            )
        emp_name = f"{employee.get('FirstName', '')} {employee.get('LastName', '')}".strip() or emp_id
        lines = "\n".join(f"- {k}: INR {v:,.2f}" for k, v in figures['earnings'].items() if v) or "- None"
        deductions = "\n".join(f"- {k}: INR {v:,.2f}" for k, v in figures['deductions'].items() if v) or "- None"
        send_notification(
            employee_id=emp_id,
            title="Full and Final Settlement Paid",
            message=f"Your full and final settlement of INR {figures['net_payable']:,.2f} has been paid.",
            n_type='Payroll',
            icon='fa-file-invoice-dollar',
            color='success',
            email_subject="Your Full and Final Settlement",
            email_body=(
                f"Hi {emp_name},\n\n"
                f"Your full and final settlement has been paid on {settlement['PaidOn']}.\n\n"
                f"Earnings:\n{lines}\n\nDeductions:\n{deductions}\n\n"
                f"Net amount paid: INR {figures['net_payable']:,.2f}\n\n"
                f"Best regards,\n{get_org_name(org_id=employee.get('OrgID'))} HR Team"
            ),
        )
        messages.success(request, f"Full and final settlement for {emp_name} marked as paid.")
        return redirect('final_settlement', emp_id=emp_id)


# ---------------------------------------------------------------------------
# Statutory arrears
# ---------------------------------------------------------------------------
class StatutoryArrearsView(FeatureRequiredMixin, PayrollRequiredMixin, View):
    """Recalculates PF and ESI for months already paid (by default since the Labour Codes took
    effect) and lets HR carry the differences into the next payroll run."""
    required_feature = 'payroll'

    def _from_month(self, request):
        raw = (request.POST.get('from') or request.GET.get('from') or '').strip()
        try:
            dt = datetime.datetime.strptime(raw, '%Y-%m')
            return dt.month, dt.year
        except ValueError:
            return statutory.LABOUR_CODE_START.month, statutory.LABOUR_CODE_START.year

    def _arrears(self, employee, from_month, from_year, org_rec):
        today = get_local_date()
        return compute_statutory_arrears(employee, get_employee_payslips(employee['EmployeeID']),
                                         from_month, from_year, today.month, today.year, org_rec)

    def get(self, request):
        from_month, from_year = self._from_month(request)
        org_rec = None
        if getattr(request.user, 'org_id', None):
            from core.dynamodb_service import OrganizationsTable
            org_rec = OrganizationsTable.get_item({'OrgID': request.user.org_id}) or {}

        rows = []
        for emp in payroll_employees():
            if not emp.get('EmployeeID'):
                continue
            arrears = self._arrears(emp, from_month, from_year, org_rec)
            pending = emp.get('PendingStatutoryArrears')
            if not arrears['Months'] and not pending:
                continue
            totals = arrears['Totals']
            rows.append({
                'EmployeeID': emp['EmployeeID'],
                'Name': f"{emp.get('FirstName', '')} {emp.get('LastName', '')}".strip(),
                'Months': sorted(arrears['Months'].keys(), key=_month_sort_key),
                'PF': totals.get('PF', 0),
                'ESI': totals.get('ESI', 0),
                'EmployerPF': round(sum(totals.get(f, 0) for f in ['EmployerPF', 'EmployerEPS', 'EmployerEDLI']), 2),
                'EmployerESI': totals.get('EmployerESI', 0),
                'EmployeeTotal': round(totals.get('PF', 0) + totals.get('ESI', 0), 2),
                'Pending': bool(pending),
                'PendingTotal': round(sum(safe_float((pending or {}).get('Totals', {}).get(f)) for f in ARREARS_EMPLOYEE_FIELDS), 2),
            })
        rows.sort(key=lambda r: r['Name'].lower())
        return render(request, 'payroll/arrears.html', {
            'rows': rows,
            'from_value': f"{from_year}-{from_month:02d}",
            'labour_code_start': statutory.LABOUR_CODE_START,
        })

    def post(self, request):
        from_month, from_year = self._from_month(request)
        action = request.POST.get('action')
        selected = request.POST.getlist('selected_employees')
        if not selected:
            messages.warning(request, "No employees were selected.")
            return redirect(f"{reverse_lazy('statutory_arrears')}?from={from_year}-{from_month:02d}")

        count = 0
        for emp_id in selected:
            emp = EmployeesTable.get_item({'EmployeeID': emp_id})
            if not emp:
                continue
            if action == 'clear':
                EmployeesTable.update_item(Key={'EmployeeID': emp_id}, UpdateExpression="REMOVE PendingStatutoryArrears")
                count += 1
                continue
            arrears = self._arrears(emp, from_month, from_year, None)
            if not arrears['Months']:
                continue
            pending = _plain_arrears(arrears)
            pending['From'] = f"{from_year}-{from_month:02d}"
            pending['ComputedAt'] = get_local_now().isoformat()
            EmployeesTable.update_item(
                Key={'EmployeeID': emp_id},
                UpdateExpression="SET PendingStatutoryArrears = :a",
                ExpressionAttributeValues={':a': pending},
            )
            count += 1

        if action == 'clear':
            messages.success(request, f"Cleared pending arrears for {count} employee{'s' if count != 1 else ''}.")
        else:
            messages.success(request, f"Arrears for {count} employee{'s' if count != 1 else ''} will be settled in the next payroll run.")
        return redirect(f"{reverse_lazy('statutory_arrears')}?from={from_year}-{from_month:02d}")
