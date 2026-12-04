"""
Indian statutory payroll rules: income tax (TDS on salary), Professional Tax, ESI, Labour Code
wages and gratuity. Pure functions with no database access, so the payroll engine, previews,
arrears and final settlements all compute the same numbers.

Rates change with each Union Budget and state notification. Every table that has changed is
kept with the date it took effect, so a month is always calculated under the rules of its time.
Add new rates as new dated entries rather than editing old ones.
"""
import datetime
import math

NEW_REGIME = 'New Regime'
OLD_REGIME = 'Old Regime'

# All four Labour Codes came into force on this date
LABOUR_CODE_START = datetime.date(2025, 11, 21)

# ---------------------------------------------------------------------------
# Income tax, by the financial year (starting April of the given year) a rule applies from
# ---------------------------------------------------------------------------
TAX_TABLES = [
    (2024, {
        'new_slabs': [(300000, 0.00), (700000, 0.05), (1000000, 0.10), (1200000, 0.15),
                      (1500000, 0.20), (None, 0.30)],
        'new_rebate_limit': 700000,
        'new_std_deduction': 75000,
    }),
    # Budget 2025, carried into the Income-tax Act 2025
    (2025, {
        'new_slabs': [(400000, 0.00), (800000, 0.05), (1200000, 0.10), (1600000, 0.15),
                      (2000000, 0.20), (2400000, 0.25), (None, 0.30)],
        'new_rebate_limit': 1200000,  # s.87A: no tax up to 12L taxable, with marginal relief above it
        'new_std_deduction': 75000,
    }),
]
NEW_REGIME_STD_DEDUCTION = TAX_TABLES[-1][1]['new_std_deduction']

# Old regime, individuals below 60
OLD_REGIME_SLABS = [(250000, 0.00), (500000, 0.05), (1000000, 0.20), (None, 0.30)]
OLD_REGIME_REBATE_LIMIT = 500000
OLD_REGIME_STD_DEDUCTION = 50000
SECTION_80C_LIMIT = 150000

# (taxable income above, surcharge rate). The new regime caps surcharge at 25%.
SURCHARGE_BANDS = [(5000000, 0.10), (10000000, 0.15), (20000000, 0.25), (50000000, 0.37)]
NEW_REGIME_SURCHARGE_CAP = 0.25
CESS_RATE = 0.04


def fy_start_year(month, year):
    return year if month >= 4 else year - 1


def tax_rules(fy_year=None):
    rules = TAX_TABLES[0][1]
    for start, table in TAX_TABLES:
        if fy_year is None or start <= fy_year:
            rules = table
    return rules


def _slab_tax(taxable, slabs):
    tax = 0.0
    lower = 0.0
    for upper, rate in slabs:
        if upper is None or taxable <= upper:
            tax += (taxable - lower) * rate
            break
        tax += (upper - lower) * rate
        lower = upper
    return max(0.0, tax)


def _tax_before_cess(taxable, regime, fy_year):
    new = regime != OLD_REGIME
    rules = tax_rules(fy_year)
    slabs = rules['new_slabs'] if new else OLD_REGIME_SLABS
    rebate_limit = rules['new_rebate_limit'] if new else OLD_REGIME_REBATE_LIMIT

    tax = _slab_tax(taxable, slabs)
    if taxable <= rebate_limit:
        return 0.0
    if new:
        # Marginal relief on the 87A rebate: tax can't exceed the income above the rebate limit
        tax = min(tax, taxable - rebate_limit)

    rate = 0.0
    threshold = 0.0
    for above, band_rate in SURCHARGE_BANDS:
        if taxable > above:
            rate, threshold = band_rate, above
    if new:
        rate = min(rate, NEW_REGIME_SURCHARGE_CAP)
    if rate:
        with_surcharge = tax * (1 + rate)
        # Marginal relief: crossing a surcharge band can't cost more than the income above it
        at_threshold = _tax_before_cess(threshold, regime, fy_year)
        tax = min(with_surcharge, at_threshold + (taxable - threshold))
    return tax


def annual_income_tax(taxable, regime=NEW_REGIME, fy_year=None):
    """Total tax (including surcharge and 4% cess) on an annual taxable salary."""
    taxable = max(0.0, float(taxable or 0))
    return round(_tax_before_cess(taxable, regime, fy_year) * (1 + CESS_RATE), 2)


def taxable_salary(gross_annual, regime=NEW_REGIME, std_deduction=None, annual_pt=0, annual_employee_pf=0, fy_year=None):
    """Taxable salary from projected annual gross. The old regime also allows Professional
    Tax and employee PF (under 80C); other declarations aren't collected yet."""
    gross_annual = max(0.0, float(gross_annual or 0))
    if regime == OLD_REGIME:
        deductions = OLD_REGIME_STD_DEDUCTION + float(annual_pt or 0) + min(float(annual_employee_pf or 0), SECTION_80C_LIMIT)
    else:
        deductions = tax_rules(fy_year)['new_std_deduction'] if std_deduction is None else float(std_deduction)
    return max(0.0, gross_annual - deductions)


def financial_year_months(month, year):
    """(month, year) pairs of the April-March financial year containing month/year."""
    start_year = fy_start_year(month, year)
    return [(m, start_year) for m in range(4, 13)] + [(m, start_year + 1) for m in range(1, 4)]


def months_left_in_fy(month):
    """Payroll months left in the financial year, counting the current one (April = 12, March = 1)."""
    return (3 - month) % 12 + 1


def half_year_months(month, year):
    """(month, year) pairs of the April-September or October-March half containing month/year.
    These are the ESI contribution periods and the half-years for half-yearly PT."""
    if 4 <= month <= 9:
        return [(m, year) for m in range(4, 10)]
    start = year if month >= 10 else year - 1
    return [(m, start) for m in range(10, 13)] + [(m, start + 1) for m in range(1, 4)]


# ---------------------------------------------------------------------------
# Professional Tax
# ---------------------------------------------------------------------------
# Each state maps to dated rules: (effective from, rule). Monthly rules list (monthly gross
# above, tax) slabs; 'february' collects the annual balance in February; half-yearly rules list
# (half-year income above, tax) and are deducted in September and March.
_ALWAYS = datetime.date(2000, 1, 1)
PT_STATES = {
    'Telangana': [(_ALWAYS, {'slabs': [(15000, 150), (20000, 200)]})],
    'Andhra Pradesh': [(_ALWAYS, {'slabs': [(15000, 150), (20000, 200)]})],
    'Karnataka': [
        (_ALWAYS, {'slabs': [(14999.99, 200)], 'february': 300}),
        (datetime.date(2025, 4, 1), {'slabs': [(24999.99, 200)], 'february': 300}),
    ],
    'Maharashtra': [(_ALWAYS, {
        'slabs': [(7500, 175), (10000, 200)],
        'female_slabs': [(25000, 200)],
        'february': 300,
    })],
    'West Bengal': [(_ALWAYS, {'slabs': [(10000, 110), (15000, 130), (25000, 150), (40000, 200)]})],
    'Gujarat': [(_ALWAYS, {'slabs': [(11999.99, 200)]})],
    'Assam': [(_ALWAYS, {'slabs': [(15000, 180), (25000, 208)]})],
    'Madhya Pradesh': [(_ALWAYS, {'annual': True})],
    'Tamil Nadu': [
        (_ALWAYS, {'half_yearly': True, 'slabs': [(21000, 135), (30000, 315), (45000, 690), (60000, 1025), (75000, 1250)]}),
        (datetime.date(2024, 10, 1), {'half_yearly': True, 'slabs': [(21000, 180), (30000, 425), (45000, 930), (60000, 1025), (75000, 1250)]}),
    ],
    'Kerala': [(_ALWAYS, {'half_yearly': True, 'slabs': [
        (11999.99, 120), (17999.99, 180), (29999.99, 300), (44999.99, 450), (59999.99, 600),
        (74999.99, 750), (99999.99, 1000), (124999.99, 1250)]})],
    'No Professional Tax': [(_ALWAYS, {'slabs': []})],
}
DEFAULT_PT_STATE = 'Telangana'  # Matches the single slab the engine used before states were configurable
PT_STATE_CHOICES = list(PT_STATES.keys()) + ['Custom']


def _dated(entries, on_date):
    rule = entries[0][1]
    for start, value in entries:
        if on_date is None or start <= on_date:
            rule = value
    return rule


def pt_rule(state, on_date=None):
    """The PT rule for a state on a date. 'Custom' and unknown states return None and the
    default state's rule respectively."""
    if state == 'Custom':
        return None
    return _dated(PT_STATES.get(state or DEFAULT_PT_STATE) or PT_STATES[DEFAULT_PT_STATE], on_date)


def is_half_yearly_pt(state, on_date=None):
    rule = pt_rule(state, on_date)
    return bool(rule and rule.get('half_yearly'))


def parse_custom_pt_slabs(text):
    """'15000:150, 20000:200' -> [(15000.0, 150.0), (20000.0, 200.0)]. Bad entries are skipped."""
    slabs = []
    for part in str(text or '').replace('\n', ',').split(','):
        if ':' not in part:
            continue
        above, tax = part.split(':', 1)
        try:
            slabs.append((float(above.strip()), float(tax.strip())))
        except ValueError:
            continue
    return sorted(slabs)


def _slab_lookup(amount, slabs):
    pt = 0.0
    for above, tax in sorted(slabs):
        if amount > above:
            pt = float(tax)
    return pt


def professional_tax(monthly_gross, month, state=None, gender=None, custom_slabs=None, year=None, half_year_income=None):
    """Professional Tax for a payroll month. Half-yearly states charge the whole half's tax in
    September and March, on half_year_income (the half's gross, including this month)."""
    monthly_gross = float(monthly_gross or 0)
    if state == 'Custom':
        return _slab_lookup(monthly_gross, parse_custom_pt_slabs(custom_slabs))

    on_date = datetime.date(year, month, 1) if year else None
    rule = pt_rule(state, on_date)

    if rule.get('half_yearly'):
        if month not in (9, 3):
            return 0.0
        income = monthly_gross * 6 if half_year_income is None else float(half_year_income)
        return _slab_lookup(income, rule['slabs'])

    if rule.get('annual'):
        # Madhya Pradesh: annual slabs, paid monthly with the rounding balance in March
        annual = monthly_gross * 12
        if annual <= 225000:
            return 0.0
        if annual <= 300000:
            return 125.0
        if annual <= 400000:
            return 174.0 if month == 3 else 166.0
        return 212.0 if month == 3 else 208.0

    slabs = rule['slabs']
    if gender and str(gender).lower() == 'female' and 'female_slabs' in rule:
        slabs = rule['female_slabs']
    pt = _slab_lookup(monthly_gross, slabs)
    if pt and month == 2 and rule.get('february') and pt == max(t for _, t in slabs):
        pt = float(rule['february'])
    return pt


# ---------------------------------------------------------------------------
# ESI
# ---------------------------------------------------------------------------
ESI_EMPLOYEE_RATE = 0.75
ESI_EMPLOYER_RATE = 3.25
ESI_WAGE_CEILING = 21000


def esi_contribution_period(month, year):
    """ESI contribution periods run April-September and October-March."""
    m, y = half_year_months(month, year)[0]
    return f"{y}-{'H1' if m == 4 else 'H2'}"


def esi_contributions(esi_wages, covered, employee_rate=ESI_EMPLOYEE_RATE, employer_rate=ESI_EMPLOYER_RATE):
    """(employee, employer) ESI. ESIC rounds each share up to the next rupee."""
    if not covered or esi_wages <= 0:
        return 0.0, 0.0
    return (float(math.ceil(esi_wages * employee_rate / 100 - 1e-9)),
            float(math.ceil(esi_wages * employer_rate / 100 - 1e-9)))


# ---------------------------------------------------------------------------
# Labour Codes
# ---------------------------------------------------------------------------
# How each pay component counts under the Code on Wages s.2(y). Basic, DA and allowances the
# Code doesn't exclude are wages; HRA, conveyance, commission, overtime and bonus are excluded.
# Special allowance isn't on the exclusion list, so it counts as wages unless the org chooses
# otherwise.
COMPONENT_CLASSES = {
    'Basic': 'wage',
    'HRA': 'excluded',
    'SpecialAllowance': 'wage',
    'PieceRateEarnings': 'wage',
    'SalesCommission': 'excluded',
    'ShiftDifferential': 'wage',
}


def labour_code_applies(month, year):
    """Payroll months whose cycle ends (on the 26th) on or after the Codes' start date."""
    return datetime.date(year, month, 26) >= LABOUR_CODE_START


def code_wages(components, special_allowance_is_wage=True):
    """Statutory wages from pay components. If excluded components exceed half of total
    remuneration, the excess counts as wages, so wages are never below half of pay."""
    wages = 0.0
    excluded = 0.0
    for name, amount in components.items():
        cls = COMPONENT_CLASSES.get(name)
        if cls is None:
            continue
        if name == 'SpecialAllowance' and not special_allowance_is_wage:
            cls = 'excluded'
        if cls == 'wage':
            wages += float(amount or 0)
        else:
            excluded += float(amount or 0)
    total = wages + excluded
    if excluded > 0.5 * total:
        wages += excluded - 0.5 * total
    return wages


# ---------------------------------------------------------------------------
# Gratuity and exits
# ---------------------------------------------------------------------------
GRATUITY_CAP = 2000000
FNF_DUE_WORKING_DAYS = 2  # Code on Wages s.17(2)


def service_length(joined, last_day):
    """(completed years, remaining days) of continuous service, last day inclusive."""
    end = last_day + datetime.timedelta(days=1)
    years = end.year - joined.year
    try:
        anniversary = joined.replace(year=joined.year + years)
    except ValueError:  # 29 Feb
        anniversary = joined.replace(year=joined.year + years, day=28)
    if anniversary > end:
        years -= 1
        try:
            anniversary = joined.replace(year=joined.year + years)
        except ValueError:
            anniversary = joined.replace(year=joined.year + years, day=28)
    return max(0, years), max(0, (end - anniversary).days)


def gratuity(monthly_wages, joined, last_day, fixed_term=False, death_or_disablement=False):
    """Gratuity under the Code on Social Security: 15 days' wages (monthly wages x 15/26) per
    year of service, capped at 20 lakh. Needs 5 years of service (4 years and 240 days is
    accepted as 5), 1 year for fixed-term employees, and none on death or disablement. A part
    year over six months counts as a full year.
    Returns (amount, years counted, eligible)."""
    years, days = service_length(joined, last_day)
    if death_or_disablement:
        eligible = True
    elif fixed_term:
        eligible = years >= 1
    else:
        eligible = years >= 5 or (years == 4 and days >= 240)
    counted = years + (1 if days > 182 else 0)
    if not eligible:
        return 0.0, counted, False
    amount = min(float(monthly_wages or 0) * 15 / 26 * counted, GRATUITY_CAP)
    return round(amount, 2), counted, True


def add_working_days(start, days, holidays=()):
    """The date `days` working days after `start`, skipping weekends and listed holidays."""
    holidays = set(holidays)
    current = start
    remaining = days
    while remaining > 0:
        current += datetime.timedelta(days=1)
        if current.weekday() < 5 and current.isoformat() not in holidays:
            remaining -= 1
    return current
