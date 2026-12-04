# Subscription Plans & Feature Matrix Config

FEATURE_REGISTRY = {
    # Basic Plan Features
    'onboarding':           ('Employee Self-Onboarding', 'employees', 'All Industries'),
    'employee_directory':   ('Employee Directory & Organization Hierarchy', 'employees', 'All Industries'),
    'leave_management':     ('Leave Management', 'leave', 'All Industries'),
    'attendance':           ('Attendance Management', 'attendance', 'All Industries'),
    'holiday_calendar':     ('Holiday Calendar', 'leave', 'All Industries'),
    'ess_portal':           ('Employee Self-Service (ESS) Portal', 'core', 'All Industries'),

    # Elite Plan Features (Includes Basic + these)
    'okrs_appraisals':      ('Performance Management & OKRs', 'core', 'Software IT, Corporate & Showrooms'),
    'asset_management':     ('Asset Management', 'employees', 'Software IT, Hospitals & Factories'),
    'wfh_requests':         ('Work From Home (WFH) Management', 'workflows', 'Software IT & Corporate'),
    'expense_management':   ('Expense & Reimbursement Management', 'workflows', 'Car Showrooms, Sales & All Industries'),
    'resignation_workflow': ('Resignation & Exit Management', 'workflows', 'All Industries'),

    # Professional Plan Features (Includes Elite + these)
    'payroll':              ('Payroll Processing', 'payroll', 'All Industries'),
    'payslips':             ('Digital Payslip Generation', 'payroll', 'All Industries'),
    'pf_management':        ('Statutory Compliance', 'payroll', 'All Industries'),
    'hr_letters':           ('Document Generation', 'core', 'All Industries'),
    'alumni_management':    ('Alumni Management', 'employees', 'Software IT & Corporate'),
    'enterprise_security':  ('Enterprise Security', 'auth_custom', 'All Industries'),
    'rbac':                 ('Advanced Role-Based Access Control (RBAC)', 'auth_custom', 'All Industries'),

    # Multi-Industry Specialized Modules
    'helpdesk_tickets':     ('Universal Multi-Industry Helpdesk & Ticketing', 'tickets', 'All Industries (POS, Biomedical, Machinery, IT)'),
    'shift_roster':         ('Rotational Shift Roster & Duty Swapping', 'attendance', 'Hospitals, Supermarkets & Factories'),
    'supermarket_pos':      ('Supermarket POS Clock-In & Till Reconciliation', 'attendance', 'Supermarkets & Hypermarkets (e.g. DMart)'),
    'flexible_industry_payroll': ('Flexible Industry Payroll (Piece-Rate & Commissions)', 'payroll', 'Factories, Showrooms, Poultry & Hospitals'),
    'field_sales_tracking': ('Live GPS Location & Field Sales Executive Tracking', 'sales', 'Car Showrooms, Seed Distributors & Field Delivery'),
}

PLAN_FEATURES = {
    'basic': [
        'onboarding',
        'employee_directory',
        'leave_management',
        'attendance',
        'holiday_calendar',
        'ess_portal',
        'helpdesk_tickets',
        'shift_roster',
    ],
    'elite': [
        'onboarding',
        'employee_directory',
        'leave_management',
        'attendance',
        'holiday_calendar',
        'ess_portal',
        'okrs_appraisals',
        'asset_management',
        'wfh_requests',
        'expense_management',
        'resignation_workflow',
        'helpdesk_tickets',
        'shift_roster',
        'supermarket_pos',
        'field_sales_tracking',
    ],
    'professional': [
        'onboarding',
        'employee_directory',
        'leave_management',
        'attendance',
        'holiday_calendar',
        'ess_portal',
        'okrs_appraisals',
        'asset_management',
        'wfh_requests',
        'expense_management',
        'resignation_workflow',
        'payroll',
        'payslips',
        'pf_management',
        'hr_letters',
        'alumni_management',
        'enterprise_security',
        'rbac',
        'helpdesk_tickets',
        'shift_roster',
        'supermarket_pos',
        'flexible_industry_payroll',
        'field_sales_tracking',
    ],
    'custom': [],
}

PLAN_LIMITS = {
    'basic':        {'max_employees': 9999},
    'elite':        {'max_employees': 9999},
    'professional': {'max_employees': 9999},
    'custom':       {'max_employees': 9999},
}

# Display text and billing-calculator defaults for each plan. Every plan picker,
# calculator and invoice reads from here, so a plan is added or repriced in one place.
PLAN_CATALOG = {
    'basic':        {'label': 'Basic',        'description': 'Essential HR Foundations',          'default_rate': 50,  'default_seats': 25},
    'elite':        {'label': 'Elite',        'description': 'Workforce Management',              'default_rate': 100, 'default_seats': 100},
    'professional': {'label': 'Professional', 'description': 'Complete HR & Payroll Suite',       'default_rate': 150, 'default_seats': 500},
    'custom':       {'label': 'Custom',       'description': 'Custom Tailored Enterprise Suite',  'default_rate': 150, 'default_seats': 25},
}

# Legacy plan names still found on older org records
PLAN_ALIASES = {'whitelabel': 'professional', 'unlimited': 'professional'}

# Orgs created before plans existed have no Plan; they have always had the full suite
DEFAULT_PLAN = 'professional'

ORG_STATUSES = {'active': 'Active', 'suspended': 'Suspended / Locked'}

PAYMENT_MODES = ['Cash', 'UPI', 'NEFT', 'IMPS']

TENURE_OPTIONS = [(12, '1 Year (12 Months)'), (6, '6 Months'), (3, '3 Months'), (1, '1 Month')]


def get_gst_rate():
    """GST charged on platform subscriptions, as a fraction (0.18 = 18%). Set PLATFORM_GST_RATE to change it."""
    from django.conf import settings
    try:
        return float(getattr(settings, 'PLATFORM_GST_RATE', 0.18))
    except (TypeError, ValueError):
        return 0.18


def get_gst_percent():
    """The GST rate for display, e.g. 18 or 12.5."""
    pct = round(get_gst_rate() * 100, 2)
    return int(pct) if float(pct).is_integer() else pct


def with_gst(amount):
    return round(float(amount) * (1 + get_gst_rate()), 2)


def normalize_plan(raw_plan):
    """Lower-cased plan key, with legacy names mapped and a missing plan treated as DEFAULT_PLAN."""
    plan = str(raw_plan or '').strip().lower()
    if plan in ('', 'none', 'null'):
        return DEFAULT_PLAN
    plan = PLAN_ALIASES.get(plan, plan)
    return plan if plan in PLAN_FEATURES else DEFAULT_PLAN


def get_org_features(org):
    """
    Features an org is entitled to: its plan's features plus the add-ons the platform admin ticked.
    A Custom plan has no built-in features, so it gets exactly the ticked ones.
    """
    if not org:
        return set(PLAN_FEATURES[DEFAULT_PLAN])
    plan = normalize_plan(org.get('Plan'))
    custom = org.get('CustomFeatures') or []
    return set(PLAN_FEATURES.get(plan, [])) | {f for f in custom if f in FEATURE_REGISTRY}


def get_max_employees(org):
    """The org's employee limit: the platform admin's override, else the plan default."""
    if not org:
        return PLAN_LIMITS[DEFAULT_PLAN]['max_employees']
    override = org.get('MaxEmployees')
    try:
        if override not in (None, '') and int(override) > 0:
            return int(override)
    except (TypeError, ValueError):
        pass
    return PLAN_LIMITS.get(normalize_plan(org.get('Plan')), {}).get('max_employees', PLAN_LIMITS[DEFAULT_PLAN]['max_employees'])


def is_org_suspended(org):
    return bool(org) and str(org.get('Status') or 'active').strip().lower() == 'suspended'


def user_has_feature(user, feature_key):
    """Feature check shared by the view mixin, the view decorator and the {% has_feature %} tag."""
    if getattr(user, 'role', '') == 'Platform Admin':
        return True
    features = getattr(user, 'features', None)
    if features is None:
        # The middleware never resolved an org for this user (no org on the account)
        features = PLAN_FEATURES[DEFAULT_PLAN]
    return feature_key in features
