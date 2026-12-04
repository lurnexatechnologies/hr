from django.views import View
from django.shortcuts import render, redirect
from django.contrib import messages
from auth_custom.mixins import RoleRequiredMixin
from core.dynamodb_service import OrganizationsTable, UsersTable, EmployeesTable, SubscriptionsTable, DepartmentsTable
from core.features import (
    FEATURE_REGISTRY, PLAN_FEATURES, PLAN_LIMITS, PLAN_CATALOG, ORG_STATUSES, PAYMENT_MODES,
    TENURE_OPTIONS, PLAN_ALIASES, normalize_plan, get_max_employees, get_gst_rate, get_gst_percent, with_gst,
)
import bcrypt
import datetime
import uuid
from decimal import Decimal


def _tenure_months(term_start, term_end):
    """Whole months covered by a term (start .. end inclusive), or None if the dates don't span whole months."""
    try:
        start = datetime.date.fromisoformat(str(term_start)[:10])
        end = datetime.date.fromisoformat(str(term_end)[:10]) + datetime.timedelta(days=1)
    except (TypeError, ValueError):
        return None
    months = (end.year - start.year) * 12 + (end.month - start.month)
    return months if months > 0 and end.day == start.day else None


def _org_form_context(org=None):
    """Everything org_form.html needs to render plans, billing defaults and options from config."""
    from core.industry_templates import INDUSTRY_PROFILES
    tenure = _tenure_months(org.get('TermStart'), org.get('TermEnd')) if org else None
    preset_tenures = [m for m, _ in TENURE_OPTIONS]
    selected_plan = normalize_plan(org.get('Plan')) if org else 'basic'
    return {
        'selected_plan': selected_plan,
        'initial_rate': (org.get('PlanRate') if org and org.get('PlanRate') is not None else PLAN_CATALOG[selected_plan]['default_rate']),
        'initial_seats': (org.get('BillingSeats') if org and org.get('BillingSeats') else PLAN_CATALOG[selected_plan]['default_seats']),
        'org': org,
        'feature_registry': FEATURE_REGISTRY,
        'plan_features': PLAN_FEATURES,
        'plan_catalog': {
            key: {**info, 'max_employees': PLAN_LIMITS.get(key, {}).get('max_employees')}
            for key, info in PLAN_CATALOG.items()
        },
        'plan_limits': PLAN_LIMITS,
        'org_statuses': ORG_STATUSES,
        'payment_modes': PAYMENT_MODES,
        'tenure_options': TENURE_OPTIONS,
        'selected_tenure': (tenure if tenure in preset_tenures else 'custom') if tenure else 12,
        'custom_tenure_months': tenure or 12,
        'gst_rate': get_gst_rate(),
        'gst_percent': get_gst_percent(),
        'industry_profiles': INDUSTRY_PROFILES,
        'custom_features_enabled': (org.get('CustomFeatures') or []) if org else [],
    }


def _parse_org_form(post, existing=None):
    """
    Read and validate the org form. Missing billing numbers fall back to the org's current
    values, then to the plan's catalog defaults. Returns (values, error).
    """
    from core.industry_templates import INDUSTRY_PROFILES
    existing = existing or {}
    raw_plan = (post.get('plan') or '').strip().lower()
    if raw_plan and PLAN_ALIASES.get(raw_plan, raw_plan) not in PLAN_CATALOG:
        return None, "Please choose a valid subscription plan."
    plan = normalize_plan(raw_plan or existing.get('Plan') or 'basic')
    status = (post.get('status') or existing.get('Status') or 'active').strip().lower()
    if status not in ORG_STATUSES:
        return None, "Please choose a valid organization status."
    industry_type = (post.get('industry_type') or existing.get('IndustryType') or 'SOFTWARE_IT').strip()
    if industry_type not in INDUSTRY_PROFILES:
        return None, "Please choose a valid industry."
    payment_mode = (post.get('payment_mode') or 'Cash').strip()
    if payment_mode not in PAYMENT_MODES:
        return None, "Please choose a valid payment mode."

    catalog = PLAN_CATALOG[plan]

    def number(field, current, default, cast):
        raw = (post.get(field) or '').strip()
        for candidate in (raw, current, default):
            try:
                if candidate not in (None, ''):
                    return cast(candidate)
            except (TypeError, ValueError):
                continue
        return cast(default)

    discount = number('discount_percent', existing.get('DiscountPercent'), 0, float)
    if not 0 <= discount <= 100:
        return None, "Discount must be between 0 and 100%."

    max_employees_raw = (post.get('max_employees') or '').strip()
    max_employees = None
    if max_employees_raw:
        try:
            max_employees = int(max_employees_raw)
        except ValueError:
            return None, "Custom employee limit must be a whole number."
        if max_employees < 1:
            return None, "Custom employee limit must be at least 1."

    return {
        'name': (post.get('name') or '').strip(),
        'plan': plan,
        'status': status,
        'industry_type': industry_type,
        'max_employees': max_employees,
        'custom_features': [f for f in post.getlist('custom_features') if f in FEATURE_REGISTRY],
        'plan_rate': number('plan_rate', existing.get('PlanRate'), catalog['default_rate'], float),
        'billing_seats': number('billing_seats', existing.get('BillingSeats'), catalog['default_seats'], int),
        'discount_percent': discount,
        'term_start': (post.get('term_start') or '').strip(),
        'term_end': (post.get('term_end') or '').strip(),
        'payment_mode': payment_mode,
        'transaction_id': (post.get('transaction_id') or '').strip(),
        'hierarchy_mode': (post.get('hierarchy_mode') or existing.get('HierarchyMode') or 'flat').strip(),
    }, None


def _net_billing_amount(values):
    """Monthly amount before GST, worked out on the server rather than trusted from the page."""
    gross = values['plan_rate'] * values['billing_seats']
    return round(gross * (1 - values['discount_percent'] / 100), 2)


class PlatformDashboardView(RoleRequiredMixin, View):
    allowed_roles = ['Platform Admin']

    def get(self, request):
        # Fetch all orgs
        try:
            orgs = OrganizationsTable.scan()
        except Exception:
            orgs = []

        # Fetch all employees
        try:
            all_emps = EmployeesTable.scan()
        except Exception:
            all_emps = []

        # Fetch all users for dashboard metric
        try:
            all_users = UsersTable.scan()
        except Exception:
            all_users = []

        # Fetch all subscriptions for revenue
        try:
            subscriptions = SubscriptionsTable.scan()
        except Exception:
            subscriptions = []

        # Compute metrics
        total_orgs = len(orgs)
        active_orgs = sum(1 for o in orgs if o.get('Status', 'active') == 'active')
        suspended_orgs = total_orgs - active_orgs
        # Exclude Platform Admin from counts - they are system accounts, not tenant users
        total_employees = sum(1 for e in all_emps if e.get('Designation') != 'Platform Admin')
        total_users = sum(1 for u in all_users if (u.get('Role') or '').strip().upper() not in ['PLATFORM ADMIN', 'PLATFORM SUPER ADMIN'])

        # Plan distribution
        plan_dist = {}
        for org in orgs:
            p = PLAN_CATALOG[normalize_plan(org.get('Plan'))]['label']
            plan_dist[p] = plan_dist.get(p, 0) + 1

        # Revenue
        total_revenue = 0.0
        for sub in subscriptions:
            try:
                amt = float(sub.get('Amount', 0))
                if sub.get('Gateway') == 'Platform':
                    total_revenue += amt
                else:
                    total_revenue += with_gst(amt)
            except (ValueError, TypeError):
                pass

        # Employee distribution per org (top 5)
        emp_counts = {}
        single_org_id = orgs[0].get('OrgID') if len(orgs) == 1 else None
        for emp in all_emps:
            if emp.get('Designation') == 'Platform Admin':
                continue
            oid = emp.get('OrgID') or single_org_id
            if oid:
                emp_counts[oid] = emp_counts.get(oid, 0) + 1

        org_name_map = {o.get('OrgID'): o.get('Name', 'Unnamed') for o in orgs}
        top_orgs = sorted(emp_counts.items(), key=lambda x: x[1], reverse=True)[:5]
        top_orgs_data = [{'name': org_name_map.get(oid, oid), 'count': cnt} for oid, cnt in top_orgs]

        # Recent orgs (sorted by creation, most recent first, top 5)
        recent_orgs = sorted(orgs, key=lambda x: x.get('CreatedAt', ''), reverse=True)[:5]
        recent_orgs_data = []
        for o in recent_orgs:
            recent_orgs_data.append({
                'OrgID': o.get('OrgID'),
                'Name': o.get('Name', 'Unnamed'),
                'Plan': normalize_plan(o.get('Plan')),
                'Status': o.get('Status', 'active'),
                'CreatedAt': o.get('CreatedAt', '')[:10],
            })

        context = {
            'total_orgs': total_orgs,
            'active_orgs': active_orgs,
            'suspended_orgs': suspended_orgs,
            'total_employees': total_employees,
            'total_users': total_users,
            'total_revenue': total_revenue,
            'plan_distribution': plan_dist,
            'top_orgs': top_orgs_data,
            'recent_orgs': recent_orgs_data,
            'total_subscriptions': len(subscriptions),
        }
        return render(request, 'platform/dashboard.html', context)


class PlatformOrgListView(RoleRequiredMixin, View):
    allowed_roles = ['Platform Admin']

    def get(self, request):
        try:
            orgs = OrganizationsTable.scan()
        except Exception as e:
            messages.error(request, f"Error scanning organizations: {e}")
            orgs = []

        try:
            all_emps = EmployeesTable.scan()
        except Exception:
            all_emps = []

        try:
            all_users = UsersTable.scan()
        except Exception:
            all_users = []

        emp_counts = {}
        for emp in all_emps:
            if emp.get('Designation') == 'Platform Admin':
                continue
            oid = emp.get('OrgID')
            if oid:
                emp_counts[oid] = emp_counts.get(oid, 0) + 1

        org_admins = {}
        for u in all_users:
            oid = u.get('OrgID')
            role = u.get('Role')
            if oid and role in ['Super admin', 'HR ADMIN']:
                if oid not in org_admins:
                    org_admins[oid] = []
                org_admins[oid].append({
                    'Email': u.get('Email'),
                    'Role': role
                })

        enriched_orgs = []
        for org in orgs:
            oid = org.get('OrgID')
            plan = normalize_plan(org.get('Plan'))
            max_emp = get_max_employees(org)
            admins = org_admins.get(oid, [])

            enriched_orgs.append({
                'OrgID': oid,
                'Name': org.get('Name', 'Unnamed'),
                'Slug': org.get('Slug', ''),
                'Plan': plan,
                'Status': org.get('Status', 'active'),
                'CreatedAt': org.get('CreatedAt', ''),
                'EmployeeCount': emp_counts.get(oid, 0),
                'MaxEmployees': max_emp,
                'Admins': admins,
            })

        context = {
            'organizations': enriched_orgs
        }
        return render(request, 'platform/org_list.html', context)

class PlatformCreateOrgView(RoleRequiredMixin, View):
    allowed_roles = ['Platform Admin']

    def get(self, request):
        context = _org_form_context()
        context.update({'subscription_history': [], 'active_sub': None})
        return render(request, 'platform/org_form.html', context)

    def post(self, request):
        org_id = request.POST.get('org_id', '').strip()
        values, error = _parse_org_form(request.POST)
        if error:
            messages.error(request, error)
            return self.get(request)

        if not org_id or not values['name']:
            messages.error(request, "Organization ID and Name are required.")
            return self.get(request)

        if values['term_start'] and values['term_end'] and values['term_end'] < values['term_start']:
            messages.error(request, "Term End cannot be before Term Start.")
            return self.get(request)

        if values['payment_mode'] != 'Cash' and not values['transaction_id']:
            messages.error(request, f"Proof ID / Transaction ID is required for {values['payment_mode']} payments.")
            return self.get(request)

        try:
            # Check if OrgID already exists
            existing = OrganizationsTable.get_item({'OrgID': org_id})
            if existing:
                messages.error(request, f"Organization ID '{org_id}' already exists.")
                return self.get(request)
        except Exception:
            pass

        net_amount = _net_billing_amount(values)
        term_start, term_end = values['term_start'], values['term_end']

        org_item = {
            'OrgID': org_id,
            'Name': values['name'],
            'Slug': org_id.lower(),
            'Plan': values['plan'],
            'Status': values['status'],
            'IndustryType': values['industry_type'],
            'CustomFeatures': values['custom_features'],
            'CreatedAt': datetime.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ'),
            'PlanRate': Decimal(str(values['plan_rate'])),
            'BillingSeats': values['billing_seats'],
            'DiscountPercent': Decimal(str(values['discount_percent'])),
            'BillingAmount': Decimal(str(with_gst(net_amount))),
            'TermStart': term_start,
            'TermEnd': term_end,
            'HierarchyMode': values['hierarchy_mode'],
        }

        if values['max_employees']:
            org_item['MaxEmployees'] = values['max_employees']

        try:
            OrganizationsTable.put_item(org_item)

            # Log this as a subscription transaction so it reflects in global revenue
            payment_id = "" if values['payment_mode'] == 'Cash' else values['transaction_id']
            period_start = f"{term_start}T00:00:00Z" if term_start else datetime.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ')
            period_end = f"{term_end}T23:59:59Z" if term_end else (datetime.date.today() + datetime.timedelta(days=365)).isoformat() + "T23:59:59Z"

            sub_item = {
                'OrgID': org_id,
                'PeriodStart': period_start,
                'PeriodEnd': period_end,
                'Plan': values['plan'],
                'Amount': str(net_amount),
                'TransactionID': payment_id,
                'Status': 'Paid',
                'Gateway': values['payment_mode'],
            }
            SubscriptionsTable.put_item(sub_item)

            messages.success(request, f"Organization '{values['name']}' created successfully with plan transaction registered.")
            return redirect('platform_org_list')
        except Exception as e:
            messages.error(request, f"Error saving organization: {e}")
            return self.get(request)

class PlatformEditOrgView(RoleRequiredMixin, View):
    allowed_roles = ['Platform Admin']

    def get(self, request, org_id):
        try:
            org = OrganizationsTable.get_item({'OrgID': org_id})
        except Exception as e:
            messages.error(request, f"Error fetching organization: {e}")
            return redirect('platform_org_list')

        if not org:
            messages.error(request, "Organization not found.")
            return redirect('platform_org_list')

        org['Plan'] = normalize_plan(org.get('Plan'))

        # Get subscription history
        try:
            subs = SubscriptionsTable.query(
                KeyConditionExpression="OrgID = :oid",
                ExpressionAttributeValues={":oid": org_id}
            )
            subs = sorted(subs, key=lambda x: x.get('PeriodStart', ''), reverse=True)
        except Exception:
            subs = []

        subscription_history = []
        active_sub = None
        for i, sub in enumerate(subs):
            try:
                amt = float(sub.get('Amount', 0.0))
            except (ValueError, TypeError):
                amt = 0.0
            
            amount_paid = with_gst(amt)
            
            sub_status = "Paid"
            try:
                pe_str = sub.get('PeriodEnd', '').split('T')[0]
                pe_date = datetime.datetime.strptime(pe_str, '%Y-%m-%d').date()
                if pe_date < datetime.date.today():
                    sub_status = "Expired"
                else:
                    sub_status = "Active"
            except Exception:
                pass
                
            sub_history_item = {
                'Plan': sub.get('Plan', 'basic').upper(),
                'AmountPaid': amount_paid,
                'TransactionID': sub.get('TransactionID'),
                'PeriodStart': sub.get('PeriodStart', '').split('T')[0],
                'PeriodEnd': sub.get('PeriodEnd', '').split('T')[0],
                'Status': sub_status,
                'Gateway': sub.get('Gateway', 'Platform'),
            }
            subscription_history.append(sub_history_item)
            
            if i == 0:
                active_sub = sub_history_item

        org_users = []
        try:
            org_users = [u for u in UsersTable.scan() if u.get('OrgID') == org_id]
        except Exception:
            pass

        context = _org_form_context(org)
        context.update({
            'subscription_history': subscription_history,
            'active_sub': active_sub,
            'org_users': org_users,
        })
        return render(request, 'platform/org_form.html', context)

    def post(self, request, org_id):
        try:
            org = OrganizationsTable.get_item({'OrgID': org_id})
            if not org:
                messages.error(request, "Organization not found.")
                return redirect('platform_org_list')
        except Exception as e:
            messages.error(request, f"Error fetching organization: {e}")
            return redirect('platform_org_list')

        values, error = _parse_org_form(request.POST, existing=org)
        if error:
            messages.error(request, error)
            return self.get(request, org_id)

        name = values['name']
        if not name:
            messages.error(request, "Organization Name is required.")
            return self.get(request, org_id)

        # The term dates aren't required on edit: blank keeps the org's current term
        term_start = values['term_start'] or org.get('TermStart', '')
        term_end = values['term_end'] or org.get('TermEnd', '')
        if term_start and term_end and term_end < term_start:
            messages.error(request, "Term End cannot be before Term Start.")
            return self.get(request, org_id)

        def as_float(value):
            try:
                return float(value or 0)
            except (TypeError, ValueError):
                return 0.0

        net_amount = _net_billing_amount(values)
        billing_amount_with_gst = with_gst(net_amount)
        billing_changed = (
            normalize_plan(org.get('Plan')) != values['plan'] or
            as_float(org.get('PlanRate')) != values['plan_rate'] or
            int(as_float(org.get('BillingSeats'))) != values['billing_seats'] or
            as_float(org.get('DiscountPercent')) != values['discount_percent'] or
            abs(as_float(org.get('BillingAmount')) - billing_amount_with_gst) > 0.005 or
            (org.get('TermStart') or '') != term_start or
            (org.get('TermEnd') or '') != term_end
        )

        # Only a new billing transaction needs payment proof; renaming or toggling features doesn't
        payment_mode = values['payment_mode']
        if billing_changed and payment_mode != 'Cash' and not values['transaction_id']:
            messages.error(request, f"Proof ID / Transaction ID is required for {payment_mode} payments.")
            return self.get(request, org_id)

        org['Name'] = name
        org['Plan'] = values['plan']
        org['Status'] = values['status']
        org['IndustryType'] = values['industry_type']
        org['CustomFeatures'] = values['custom_features']
        org['PlanRate'] = Decimal(str(values['plan_rate']))
        org['BillingSeats'] = values['billing_seats']
        org['DiscountPercent'] = Decimal(str(values['discount_percent']))
        org['BillingAmount'] = Decimal(str(billing_amount_with_gst))
        org['TermStart'] = term_start
        org['TermEnd'] = term_end
        org['HierarchyMode'] = values['hierarchy_mode']
        org['MaxEmployees'] = values['max_employees']
        org['UpdatedAt'] = datetime.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ')

        try:
            OrganizationsTable.put_item(org)

            from auth_custom.middleware import invalidate_org_cache
            invalidate_org_cache(org_id)

            if billing_changed:
                payment_id = "" if payment_mode == 'Cash' else values['transaction_id']
                period_start = f"{term_start}T00:00:00Z" if term_start else datetime.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ')
                period_end = f"{term_end}T23:59:59Z" if term_end else (datetime.date.today() + datetime.timedelta(days=365)).isoformat() + "T23:59:59Z"

                sub_item = {
                    'OrgID': org_id,
                    'PeriodStart': period_start,
                    'PeriodEnd': period_end,
                    'Plan': values['plan'],
                    'Amount': str(net_amount),
                    'TransactionID': payment_id,
                    'Status': 'Paid',
                    'Gateway': payment_mode,
                }
                SubscriptionsTable.put_item(sub_item)
                messages.success(request, f"Organization '{name}' updated successfully and new billing transaction logged.")
            else:
                messages.success(request, f"Organization '{name}' updated successfully.")
            return redirect('platform_org_list')
        except Exception as e:
            messages.error(request, f"Error saving organization: {e}")
            return self.get(request, org_id)

class PlatformCreateOrgAdminView(RoleRequiredMixin, View):
    allowed_roles = ['Platform Admin']

    def get(self, request, org_id):
        try:
            org = OrganizationsTable.get_item({'OrgID': org_id})
        except Exception:
            org = None
        if not org:
            messages.error(request, "Organization not found.")
            return redirect('platform_org_list')

        context = {
            'org': org
        }
        return render(request, 'platform/admin_form.html', context)

    def post(self, request, org_id):
        email = request.POST.get('email', '').strip()
        password = request.POST.get('password', '').strip()
        first_name = request.POST.get('first_name', '').strip()
        last_name = request.POST.get('last_name', '').strip()
        role = request.POST.get('role', 'Super admin').strip()

        if role not in ['Super admin', 'HR ADMIN']:
            role = 'Super admin'

        if role == 'Super admin':
            try:
                all_users = UsersTable.scan()
                existing_sa = any(u.get('OrgID') == org_id and u.get('Role') == 'Super admin' for u in all_users)
                if existing_sa:
                    messages.error(request, f"Organization '{org_id}' already has a Super Admin. Only one Super Admin can exist per organization.")
                    return self.get(request, org_id)
            except Exception:
                pass

        if not email or not password or not first_name:
            messages.error(request, "Email, Password, and First Name are required.")
            return self.get(request, org_id)

        # Emails are login names, so they must be unique across every organization
        from core.utils import email_in_use
        if email_in_use(email):
            messages.error(request, f"User with email '{email}' already exists.")
            return self.get(request, org_id)

        # Hash password using bcrypt exactly like onboarding and employee creation views
        hashed_pw = bcrypt.hashpw(password.encode('utf-8')[:72], bcrypt.gensalt()).decode('utf-8')
        
        # Let's count existing employees for this org to generate a unique Employee ID prefix
        try:
            all_emps = EmployeesTable.scan()
            org_emps_count = sum(1 for e in all_emps if e.get('OrgID') == org_id)
        except Exception:
            org_emps_count = 0
            
        role_code = 'SA' if role == 'Super admin' else 'HR'
        seq = org_emps_count + 1
        emp_id = f"{org_id.upper()}-{role_code}-{seq:03d}"
        # The count can repeat after deletions; never reuse an ID that is already taken
        while EmployeesTable.get_item_unscoped({'EmployeeID': emp_id}):
            seq += 1
            emp_id = f"{org_id.upper()}-{role_code}-{seq:03d}"

        user_item = {
            'UserID': email,
            'Email': email,
            'Role': role,
            'PasswordHash': hashed_pw,
            'EmployeeID': emp_id,
            'IsActive': True,
            'OrgID': org_id,
        }

        dept_name = 'Human Resources' if role == 'HR ADMIN' else ''
        emp_item = {
            'EmployeeID': emp_id,
            'UserID': email,
            'Email': email,
            'FirstName': first_name,
            'LastName': last_name,
            'Role': role,
            'Department': dept_name,
            'Designation': 'HR Administrator' if role == 'HR ADMIN' else 'Super Administrator',
            'OrgID': org_id,
            'IsActive': True,
            'OnboardingStatus': 'Approved',
        }

        try:
            UsersTable.put_item(user_item)
            EmployeesTable.put_item(emp_item)

            # Auto-create 'Human Resources' department if role is HR ADMIN
            if role == 'HR ADMIN':
                try:
                    existing_depts = DepartmentsTable.scan(
                        FilterExpression="OrgID = :oid",
                        ExpressionAttributeValues={":oid": org_id}
                    )
                    hr_dept_exists = any((d.get('Name') or '').strip().lower() == 'human resources' for d in existing_depts)
                    if not hr_dept_exists:
                        dept_id = f"DEPT-{uuid.uuid4().hex[:6].upper()}"
                        dept_item = {
                            'OrgID': org_id,
                            'DepartmentID': dept_id,
                            'Name': 'Human Resources',
                            'Description': 'Core HR, Personnel, and Talent Management',
                            'CreatedAt': datetime.datetime.utcnow().isoformat()
                        }
                        DepartmentsTable.put_item(dept_item)
                except Exception as dept_err:
                    print(f"Error auto-creating HR department: {dept_err}")

            # Send welcome email containing login credentials in a background thread
            try:
                from core.utils import send_notification
                login_url = request.build_absolute_uri('/auth/login/')
                email_subject = f"Welcome to Kyro People - Your {role} Account Credentials"
                email_body = f"""Dear {first_name} {last_name},

Your {role} account for organization '{org_id}' has been successfully provisioned by the Kyro People Admin team.

Here are your account credentials to access the Kyro People Portal:

  Portal URL: {login_url}
  Username / Email: {email}
  Temporary Password: {password}
  Role: {role}
  Organization ID: {org_id}

For security purposes, please log in and change your password after your initial sign-in.

Best regards,
Kyro People Administration Team"""
                send_notification(
                    employee_id=emp_id,
                    title=f"Account Provisioned - {role}",
                    message=f"Welcome! Your {role} account for organization {org_id} has been created.",
                    n_type='System',
                    icon='fa-user-shield',
                    color='success',
                    email_subject=email_subject,
                    email_body=email_body,
                    org_id=org_id
                )
            except Exception as email_err:
                print(f"Error sending credentials email to {email}: {email_err}")

            messages.success(request, f"{role} '{email}' created successfully for {org_id}. Credentials email sent.")
            return redirect('platform_org_list')
        except Exception as e:
            messages.error(request, f"Error creating user/employee: {e}")
            return self.get(request, org_id)

class PlatformRenewOrgView(RoleRequiredMixin, View):
    allowed_roles = ['Platform Admin']

    def post(self, request, org_id):
        raw_plan = (request.POST.get('renew_plan') or 'basic').strip().lower()
        if PLAN_ALIASES.get(raw_plan, raw_plan) not in PLAN_CATALOG:
            messages.error(request, "Please choose a valid subscription plan.")
            return redirect('platform_billing')
        plan = normalize_plan(raw_plan)
        plan_defaults = PLAN_CATALOG[plan]
        plan_rate = request.POST.get('renew_plan_rate', str(plan_defaults['default_rate'])).strip()
        billing_seats = request.POST.get('renew_billing_seats', str(plan_defaults['default_seats'])).strip()
        discount_percent = request.POST.get('renew_discount_percent', '0').strip()
        term_start = request.POST.get('renew_term_start', '').strip()
        term_end = request.POST.get('renew_term_end', '').strip()
        payment_mode = request.POST.get('renew_payment_mode', 'Cash').strip()
        transaction_id_input = request.POST.get('renew_transaction_id', '').strip()

        if payment_mode != 'Cash' and not transaction_id_input:
            messages.error(request, f"Proof ID / Transaction ID is required for {payment_mode} renewal.")
            return redirect('platform_billing')

        try:
            org = OrganizationsTable.get_item({'OrgID': org_id})
            if not org:
                messages.error(request, "Organization not found.")
                return redirect('platform_org_list')
        except Exception as e:
            messages.error(request, f"Error: {e}")
            return redirect('platform_org_list')

        # Parsing inputs
        try:
            plan_rate_val = float(plan_rate)
        except ValueError:
            plan_rate_val = float(plan_defaults['default_rate'])

        try:
            billing_seats_val = int(billing_seats)
        except ValueError:
            billing_seats_val = int(plan_defaults['default_seats'])

        try:
            discount_percent_val = float(discount_percent)
        except ValueError:
            discount_percent_val = 0.0

        if payment_mode not in PAYMENT_MODES:
            messages.error(request, "Please choose a valid payment mode.")
            return redirect('platform_billing')
        if term_start and term_end and term_end < term_start:
            messages.error(request, "Term End cannot be before Term Start.")
            return redirect('platform_billing')

        base_amount = round(plan_rate_val * billing_seats_val * (1 - discount_percent_val / 100), 2)
        billing_amount_with_gst = with_gst(base_amount)

        # Update Org
        org['Plan'] = plan
        org['PlanRate'] = Decimal(str(plan_rate_val))
        org['BillingSeats'] = billing_seats_val
        org['DiscountPercent'] = Decimal(str(discount_percent_val))
        org['BillingAmount'] = Decimal(str(billing_amount_with_gst))
        
        if term_start:
            org['TermStart'] = term_start
        if term_end:
            org['TermEnd'] = term_end

        try:
            OrganizationsTable.put_item(org)

            from auth_custom.middleware import invalidate_org_cache
            invalidate_org_cache(org_id)

            # Create a new subscription record
            payment_id = "" if payment_mode == 'Cash' else transaction_id_input
            
            period_start = f"{term_start}T00:00:00Z" if term_start else datetime.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ')
            period_end = f"{term_end}T23:59:59Z" if term_end else (datetime.date.today() + datetime.timedelta(days=365)).isoformat() + "T23:59:59Z"

            sub_item = {
                'OrgID': org_id,
                'PeriodStart': period_start,
                'PeriodEnd': period_end,
                'Plan': plan.lower(),
                'Amount': str(base_amount),
                'TransactionID': payment_id,
                'Status': 'Paid',
                'Gateway': payment_mode,
            }
            SubscriptionsTable.put_item(sub_item)
            messages.success(request, f"Subscription for '{org.get('Name')}' renewed successfully!")
        except Exception as e:
            messages.error(request, f"Error renewing subscription: {e}")
            
        return redirect('platform_billing')


class PlatformOrgWorkflowsView(RoleRequiredMixin, View):
    allowed_roles = ['Platform Admin', 'Super admin']

    def get(self, request, org_id):
        # Multi-tenant safety check
        if request.user.role == 'Super admin' and request.user.org_id != org_id:
            return redirect('forbidden_403')

        try:
            org = OrganizationsTable.get_item({'OrgID': org_id})
        except Exception:
            org = None
        if not org:
            messages.error(request, "Organization not found.")
            if request.user.role == 'Super admin':
                return redirect('index')
            return redirect('platform_org_list')

        # Fetch departments
        try:
            departments = DepartmentsTable.scan(
                FilterExpression="OrgID = :oid",
                ExpressionAttributeValues={":oid": org_id}
            )
        except Exception:
            departments = []

        from core.utils import get_organization_roles
        roles_list = get_organization_roles(org)

        approvers_pool = list(roles_list)
        for extra in ['Shift Manager', 'Team Lead']:
            if extra not in approvers_pool:
                approvers_pool.append(extra)

        # Get existing workflow rules, or initialize with defaults
        workflow_rules = org.get('WorkflowRules')
        if not workflow_rules or not isinstance(workflow_rules, dict):
            workflow_rules = {}

        req_types = ['leave_request', 'expense_claim', 'wfh_request', 'resignation_request', 'payroll_approval']
        for r_type in req_types:
            if r_type not in workflow_rules or not isinstance(workflow_rules[r_type], dict):
                workflow_rules[r_type] = {}
            for r in roles_list:
                if r not in workflow_rules[r_type]:
                    if r == 'Employee':
                        workflow_rules[r_type][r] = ['Manager']
                    elif r == 'Manager':
                        workflow_rules[r_type][r] = ['HR ADMIN']
                    elif r == 'HR ADMIN':
                        workflow_rules[r_type][r] = ['Super admin']
                    else:
                        workflow_rules[r_type][r] = []

        import json
        is_platform_admin = (request.user.role == 'Platform Admin')
        context = {
            'org': org,
            'departments': departments,
            'workflow_rules': workflow_rules,
            'workflow_rules_json': json.dumps(workflow_rules),
            'roles_list': roles_list,
            'roles_list_json': json.dumps(roles_list),
            'approvers_pool': approvers_pool,
            'is_platform_admin': is_platform_admin
        }
        return render(request, 'platform/org_workflows.html', context)

    def post(self, request, org_id):
        # Multi-tenant safety check
        if request.user.role == 'Super admin' and request.user.org_id != org_id:
            return redirect('forbidden_403')

        # Read-only restriction for Platform Admin
        if request.user.role == 'Platform Admin':
            messages.error(request, "Platform Admins are only authorized to view workflows, not change them.")
            return redirect('platform_org_workflows', org_id=org_id)

        action = request.POST.get('action')
        try:
            org = OrganizationsTable.get_item({'OrgID': org_id})
        except Exception:
            org = None
        if not org:
            messages.error(request, "Organization not found.")
            if request.user.role == 'Super admin':
                return redirect('index')
            return redirect('platform_org_list')

        if action == 'create_department':
            dept_name = request.POST.get('department_name', '').strip()
            dept_desc = request.POST.get('department_desc', '').strip()
            live_tracking_enabled = request.POST.get('live_tracking_enabled') == 'on' or request.POST.get('live_tracking_enabled') == 'true'
            if not dept_name:
                messages.error(request, "Department name is required.")
                return redirect('platform_org_workflows', org_id=org_id)

            dept_id = f"DEPT-{uuid.uuid4().hex[:6].upper()}"
            dept_item = {
                'OrgID': org_id,
                'DepartmentID': dept_id,
                'Name': dept_name,
                'Description': dept_desc,
                'LiveTrackingEnabled': live_tracking_enabled,
                'CreatedAt': datetime.datetime.utcnow().isoformat()
            }
            try:
                DepartmentsTable.put_item(dept_item)
                if live_tracking_enabled:
                    t_depts = org.get('TrackingDepartments', []) or []
                    if dept_name not in t_depts:
                        t_depts.append(dept_name)
                        OrganizationsTable.update_item(
                            Key={'OrgID': org_id},
                            UpdateExpression="SET TrackingDepartments = :tdepts",
                            ExpressionAttributeValues={':tdepts': t_depts}
                        )
                messages.success(request, f"Department '{dept_name}' created successfully.")
            except Exception as e:
                messages.error(request, f"Error creating department: {e}")

        elif action == 'toggle_tracking':
            dept_id = request.POST.get('department_id', '').strip()
            enabled = request.POST.get('enabled') == 'true'
            try:
                dept_item = DepartmentsTable.get_item({'OrgID': org_id, 'DepartmentID': dept_id})
                if dept_item:
                    dept_name = dept_item.get('Name')
                    DepartmentsTable.update_item(
                        Key={'OrgID': org_id, 'DepartmentID': dept_id},
                        UpdateExpression="SET LiveTrackingEnabled = :lte",
                        ExpressionAttributeValues={':lte': enabled}
                    )
                    t_depts = org.get('TrackingDepartments', []) or []
                    if enabled and dept_name not in t_depts:
                        t_depts.append(dept_name)
                    elif not enabled and dept_name in t_depts:
                        t_depts.remove(dept_name)
                    OrganizationsTable.update_item(
                        Key={'OrgID': org_id},
                        UpdateExpression="SET TrackingDepartments = :tdepts",
                        ExpressionAttributeValues={':tdepts': t_depts}
                    )
                    messages.success(request, f"Live tracking for '{dept_name}' {'enabled' if enabled else 'disabled'}.")
            except Exception as e:
                messages.error(request, f"Error toggling tracking: {e}")

        elif action == 'delete_department':
            dept_id = request.POST.get('department_id', '').strip()
            try:
                dept_item = DepartmentsTable.get_item({'OrgID': org_id, 'DepartmentID': dept_id})
                if dept_item:
                    dept_name = dept_item.get('Name')
                    t_depts = org.get('TrackingDepartments', []) or []
                    if dept_name in t_depts:
                        t_depts.remove(dept_name)
                        OrganizationsTable.update_item(
                            Key={'OrgID': org_id},
                            UpdateExpression="SET TrackingDepartments = :tdepts",
                            ExpressionAttributeValues={':tdepts': t_depts}
                        )
                DepartmentsTable.delete_item({'OrgID': org_id, 'DepartmentID': dept_id})
                messages.success(request, "Department deleted successfully.")
            except Exception as e:
                messages.error(request, f"Error deleting department: {e}")

        elif action == 'save_workflows':
            from core.utils import get_organization_roles
            roles_list = get_organization_roles(org)
            req_types = ['leave_request', 'expense_claim', 'wfh_request', 'resignation_request', 'payroll_approval']

            new_rules = {t: {} for t in req_types}
            for req_type in req_types:
                for r in roles_list:
                    steps_str = request.POST.get(f"{req_type}_{r}", "").strip()
                    if steps_str:
                        steps_list = [s.strip() for s in steps_str.split(',') if s.strip()]
                    else:
                        steps_list = []
                    new_rules[req_type][r] = steps_list

            org['WorkflowRules'] = new_rules
            try:
                OrganizationsTable.put_item(org)
                messages.success(request, "Workflow rules updated successfully.")
            except Exception as e:
                messages.error(request, f"Error saving workflow rules: {e}")

        return redirect('platform_org_workflows', org_id=org_id)


class PlatformResetDatabaseView(RoleRequiredMixin, View):
    allowed_roles = ['Platform Admin']

    def post(self, request):
        from core.dynamodb_service import (
            OrganizationsTable, UsersTable, EmployeesTable, ReportingHierarchyTable,
            LeaveRequestsTable, AttendanceTable, PayslipsTable, ExpensesTable,
            ResignationsTable, HolidaysTable, PoliciesTable, OnboardingTokensTable,
            LoginHistoryTable, PasswordResetTokensTable, NotificationsTable,
            SettingsTable, SubscriptionsTable, WFHRequestsTable, PFSettingsTable,
            PFTransactionsTable, PayrollApprovalsTable, EmployeeLettersTable,
            AssetsTable, OKRsTable, AssetRequestsTable, AppraisalCyclesTable,
            AppraisalsTable, DeviceTokensTable, DepartmentsTable
        )

        # Keep the signed-in admin's own records (including their password) across the wipe
        current_user_id = getattr(request.user, 'id', None)
        current_emp_id = getattr(request.user, 'employee_id', None)
        preserved_user = UsersTable._get_table().get_item(Key={'UserID': current_user_id}).get('Item') if current_user_id else None
        preserved_employee = EmployeesTable._get_table().get_item(Key={'EmployeeID': current_emp_id}).get('Item') if current_emp_id else None
        if not preserved_user:
            messages.error(request, "Could not load your account, so the database was not reset.")
            return redirect('platform_dashboard')

        tables_and_keys = [
            (OrganizationsTable, ['OrgID']),
            (UsersTable, ['UserID']),
            (EmployeesTable, ['EmployeeID']),
            (ReportingHierarchyTable, ['ManagerID', 'EmployeeID']),
            (LeaveRequestsTable, ['EmployeeID', 'LeaveDate']),
            (AttendanceTable, ['EmployeeID', 'RecordDate']),
            (PayslipsTable, ['EmployeeID', 'MonthYear']),
            (ExpensesTable, ['EmployeeID', 'RequestID']),
            (ResignationsTable, ['EmployeeID']),
            (HolidaysTable, ['HolidayID']),
            (PoliciesTable, ['PolicyID']),
            (OnboardingTokensTable, ['Token']),
            (LoginHistoryTable, ['UserID', 'LoginTime']),
            (PasswordResetTokensTable, ['Token']),
            (NotificationsTable, ['EmployeeID', 'Timestamp']),
            (SettingsTable, ['SettingKey']),
            (SubscriptionsTable, ['OrgID', 'PeriodStart']),
            (DepartmentsTable, ['OrgID', 'DepartmentID']),
            (WFHRequestsTable, ['EmployeeID', 'RequestID']),
            (PFSettingsTable, ['SettingKey']),
            (PFTransactionsTable, ['EmployeeID', 'MonthYear']),
            (PayrollApprovalsTable, ['RequestID']),
            (EmployeeLettersTable, ['EmployeeID', 'LetterID']),
            (AssetsTable, ['AssetID']),
            (OKRsTable, ['EmployeeID', 'GoalID']),
            (AssetRequestsTable, ['EmployeeID', 'RequestID']),
            (AppraisalCyclesTable, ['CycleID']),
            (AppraisalsTable, ['EmployeeID', 'CycleID']),
            (DeviceTokensTable, ['EmployeeID', 'DeviceToken']),
        ]

        total_deleted = 0
        try:
            for tbl, key_fields in tables_and_keys:
                try:
                    items = tbl._get_table().scan().get('Items', [])
                    for item in items:
                        key = {k: item[k] for k in key_fields if k in item}
                        if len(key) == len(key_fields):
                            tbl._get_table().delete_item(Key=key)
                            total_deleted += 1
                except Exception as tbl_err:
                    print(f"Error resetting table {tbl.table_name}: {tbl_err}")

            # Restore the signed-in Platform Admin so they keep access
            UsersTable._get_table().put_item(Item=preserved_user)
            if preserved_employee:
                EmployeesTable._get_table().put_item(Item=preserved_employee)

            messages.success(request, f"Database reset completed successfully! Cleared {total_deleted} items across all tables. Platform Admin account preserved.")
        except Exception as e:
            messages.error(request, f"Error performing database reset: {e}")

        return redirect('platform_dashboard')
