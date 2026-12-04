"""
Full and final settlement for employees leaving through resignation or termination.

Wages due on exit must be paid within two working days of the last working day (Code on
Wages s.17(2)). The settlement covers salary for days not yet paid, leave encashment, notice
pay or recovery, gratuity, unpaid approved reimbursements, and the statutory deductions on
them. HR can adjust each input before saving or paying it.
"""
import datetime

from boto3.dynamodb.conditions import Key

from core.utils import safe_float, get_local_date
from payroll import statutory

# Exits that need a settlement, and the exit record statuses that mean the employee is leaving
EXIT_STATUSES = ('Accepted Resignation', 'Terminated')

# Leave encashment on retirement or resignation is exempt from tax up to this limit, and to
# ten months' wages (Income-tax Act s.10(10AA) for non-government employees)
LEAVE_ENCASHMENT_EXEMPTION_CAP = 2500000

INPUT_FIELDS = ['days_payable', 'leave_days', 'notice_pay_days', 'notice_recovery_days',
                'other_earnings', 'other_deductions', 'tds_override']
FLAG_FIELDS = ['fixed_term', 'death_or_disablement']


def _date(value):
    try:
        return datetime.datetime.strptime(str(value)[:10], '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return None


def payroll_month_for(day):
    """The payroll month whose cycle (27th to 26th) contains a date."""
    if day.day > 26:
        return (1, day.year + 1) if day.month == 12 else (day.month + 1, day.year)
    return day.month, day.year


def settlement_due_date(lwd):
    from core.dynamodb_service import HolidaysTable
    try:
        holidays = [h.get('HolidayDate') for h in HolidaysTable.scan() if h.get('HolidayDate')]
    except Exception:
        holidays = []
    return statutory.add_working_days(lwd, statutory.FNF_DUE_WORKING_DAYS, holidays)


def unpaid_reimbursements(employee_id):
    from core.dynamodb_service import ExpensesTable
    try:
        claims = ExpensesTable.query(KeyConditionExpression=Key('EmployeeID').eq(employee_id))
    except Exception:
        return 0.0
    return round(sum(safe_float(c.get('Amount')) for c in claims
                     if c.get('Status') == 'Approved' and c.get('PaymentStatus') != 'Paid'), 2)


def default_inputs(employee, exit_record, payslips):
    """Starting values for the HR-editable settlement inputs."""
    from payroll.views import _month_sort_key, payroll_cycle

    lwd = _date(exit_record.get('LastWorkingDay')) or get_local_date()
    joined = _date(employee.get('JoinedDate'))

    # Salary is owed from the day after the last paid payroll cycle up to the last working day
    start = joined or lwd
    paid = [_month_sort_key(p.get('MonthYear')) for p in payslips]
    paid = [k for k in paid if k != (0, 0)]
    if paid:
        year, month = max(paid)
        start = max(start, payroll_cycle(month, year)[1] + datetime.timedelta(days=1))
    days_payable = max(0, (lwd - start).days + 1)

    is_intern = employee.get('EmploymentType') == 'Intern'
    notice_handling = exit_record.get('NoticeHandling')
    return {
        'days_payable': days_payable,
        'leave_days': 0 if is_intern else safe_float(employee.get('Balance_PL')),
        'notice_pay_days': 30 if notice_handling == 'Pay in Lieu of Notice' else 0,
        'notice_recovery_days': 0,
        'other_earnings': 0,
        'other_deductions': 0,
        'tds_override': None,
        'fixed_term': False,
        'death_or_disablement': False,
        'period_start': start.isoformat(),
    }


def compute_final_settlement(employee, exit_record, inputs=None):
    """Settlement figures for an exiting employee. `inputs` overrides the defaults."""
    from payroll.views import (get_payroll_settings, load_employee_org, salary_components, statutory_wages,
                               compute_pf, compute_esi, compute_pt, projected_tds, get_employee_payslips,
                               payroll_cycle, _month_key)

    emp_id = employee.get('EmployeeID')
    settings = get_payroll_settings(load_employee_org(employee))
    payslips = get_employee_payslips(emp_id)
    values = default_inputs(employee, exit_record, payslips)
    for field, value in (inputs or {}).items():
        if field in INPUT_FIELDS or field in FLAG_FIELDS:
            values[field] = value

    lwd = _date(exit_record.get('LastWorkingDay')) or get_local_date()
    joined = _date(employee.get('JoinedDate'))
    month, year = payroll_month_for(lwd)
    is_intern = employee.get('EmploymentType') == 'Intern'

    components = salary_components(employee, settings)
    gross = sum(components.values())
    cycle_start, cycle_end = payroll_cycle(month, year)
    cycle_days = (cycle_end - cycle_start).days + 1
    monthly_wages = statutory_wages(components, settings, month, year)

    days_payable = max(0.0, safe_float(values['days_payable']))
    leave_days = max(0.0, safe_float(values['leave_days']))
    notice_pay_days = max(0.0, safe_float(values['notice_pay_days']))
    notice_recovery_days = max(0.0, safe_float(values['notice_recovery_days']))
    other_earnings = max(0.0, safe_float(values['other_earnings']))
    other_deductions = max(0.0, safe_float(values['other_deductions']))

    # --- Earnings ---
    final_salary = gross / cycle_days * days_payable if cycle_days else 0
    leave_encashment = monthly_wages / 30 * leave_days
    notice_pay = gross / 30 * notice_pay_days
    gratuity_amount, gratuity_years, gratuity_eligible = (0.0, 0, False)
    if joined and not is_intern:
        gratuity_amount, gratuity_years, gratuity_eligible = statutory.gratuity(
            monthly_wages, joined, lwd,
            fixed_term=bool(values['fixed_term']), death_or_disablement=bool(values['death_or_disablement']))
    reimbursements = unpaid_reimbursements(emp_id)

    # --- Statutory deductions on the final salary ---
    fy_months = {_month_key(m, y) for m, y in statutory.financial_year_months(month, year)
                 if (y, m) <= (year, month)}
    history = {p['MonthYear']: p for p in payslips if p.get('MonthYear') in fy_months}
    ratio = final_salary / gross if gross > 0 else 0

    pf = {'PF': 0.0, 'EmployerPF': 0.0, 'EmployerEPS': 0.0, 'EmployerEDLI': 0.0}
    esi_employee = esi_employer = pt = 0.0
    if not is_intern and final_salary > 0:
        if settings['pf_enabled']:
            pf = compute_pf(employee, settings, statutory_wages(components, settings, month, year, ratio))
        esi_employee, esi_employer = compute_esi(settings, gross, final_salary, month, year, history)
        # Half-yearly PT states collect the half's tax on exit
        from payroll.views import employee_pt_state
        pt_month, pt_year = month, year
        if statutory.is_half_yearly_pt(employee_pt_state(employee, settings), datetime.date(year, month, 1)):
            pt_month, pt_year = statutory.half_year_months(month, year)[-1]
        pt = compute_pt(employee, settings, final_salary, pt_month, pt_year, history)

    # --- TDS on the year's income, with nothing projected after the exit ---
    exempt_encashment = min(leave_encashment, LEAVE_ENCASHMENT_EXEMPTION_CAP, monthly_wages * 10)
    taxable_now = final_salary + notice_pay + other_earnings + (leave_encashment - exempt_encashment)
    tds_calculated = 0.0
    if not is_intern and settings['tds_enabled']:
        annual_tax = projected_tds(employee, settings, month, year, history, taxable_now, pt, pf['PF'], 0, 0)
        tds_calculated = max(0.0, annual_tax - sum(safe_float(p.get('TDS')) for p in history.values()))
    tds_override = values.get('tds_override')
    tds = tds_calculated if tds_override in (None, '') else max(0.0, safe_float(tds_override))

    notice_recovery = gross / 30 * notice_recovery_days

    earnings = {
        'Salary for days worked': final_salary,
        'Leave encashment': leave_encashment,
        'Notice pay': notice_pay,
        'Gratuity': gratuity_amount,
        'Approved reimbursements': reimbursements,
        'Other earnings': other_earnings,
    }
    deductions = {
        'Provident Fund (PF)': pf['PF'],
        'ESI': esi_employee,
        'Professional Tax (PT)': pt,
        'Income Tax (TDS)': tds,
        'Notice period recovery': notice_recovery,
        'Other deductions / recoveries': other_deductions,
    }
    total_earnings = sum(earnings.values())
    total_deductions = sum(deductions.values())

    def r(v):
        return round(float(v), 2)

    return {
        'inputs': values,
        'lwd': lwd.isoformat(),
        'due_date': settlement_due_date(lwd).isoformat(),
        'payroll_month': _month_key(month, year),
        'monthly_gross': r(gross),
        'monthly_wages': r(monthly_wages),
        'gratuity_years': gratuity_years,
        'gratuity_eligible': gratuity_eligible,
        'earnings': {k: r(v) for k, v in earnings.items()},
        'deductions': {k: r(v) for k, v in deductions.items()},
        'employer': {
            'Employer PF (EPF)': r(pf['EmployerPF']),
            'Employer EPS': r(pf['EmployerEPS']),
            'Employer EDLI': r(pf['EmployerEDLI']),
            'Employer ESI': r(esi_employer),
        },
        'tds_calculated': r(tds_calculated),
        'tax_exempt_encashment': r(exempt_encashment),
        'total_earnings': r(total_earnings),
        'total_deductions': r(total_deductions),
        'net_payable': r(total_earnings - total_deductions),
    }


def parse_inputs(post):
    """Settlement inputs from a submitted form."""
    values = {}
    for field in INPUT_FIELDS:
        raw = (post.get(field) or '').strip()
        if field == 'tds_override':
            values[field] = raw if raw else None
        else:
            values[field] = safe_float(raw)
    for field in FLAG_FIELDS:
        values[field] = post.get(field) == 'on'
    return values
