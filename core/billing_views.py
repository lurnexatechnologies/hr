from django.views import View
from django.shortcuts import render, redirect
from django.contrib import messages
from auth_custom.mixins import RoleRequiredMixin
from core.dynamodb_service import OrganizationsTable, SubscriptionsTable, EmployeesTable
from core.features import PLAN_CATALOG, PAYMENT_MODES, TENURE_OPTIONS, normalize_plan, get_max_employees, get_gst_rate, get_gst_percent, with_gst
import datetime


class InvoiceDetailView(RoleRequiredMixin, View):
    allowed_roles = ['Super admin', 'Platform Admin']

    def get(self, request, period_start):
        user_role = getattr(request.user, 'role', None)
        if user_role == 'Platform Admin':
            org_id = request.GET.get('org_id')
            fallback_redirect = 'platform_billing'
        else:
            org_id = getattr(request.user, 'org_id', None)
            fallback_redirect = 'tenant_billing_dashboard'

        if not org_id:
            messages.error(request, "Organization context not found.")
            return redirect(fallback_redirect)

        org = OrganizationsTable.get_item({'OrgID': org_id})
        if not org:
            messages.error(request, "Organization not found.")
            return redirect(fallback_redirect)

        # Fetch the specific subscription record
        try:
            subs = SubscriptionsTable.query(
                KeyConditionExpression="OrgID = :oid",
                ExpressionAttributeValues={":oid": org_id}
            )
            sub = next((s for s in subs if s.get('PeriodStart', '').replace(':', '%3A') == period_start or s.get('PeriodStart', '') == period_start), None)
        except Exception:
            sub = None

        if not sub:
            messages.error(request, "Invoice not found.")
            return redirect('tenant_billing_dashboard')

        # Parse amounts
        try:
            base_amount = float(sub.get('Amount', 0))
        except (ValueError, TypeError):
            base_amount = 0.0

        try:
            plan_rate = float(org.get('PlanRate', 0))
        except (ValueError, TypeError):
            plan_rate = 0.0

        try:
            billing_seats = int(org.get('BillingSeats', 0))
        except (ValueError, TypeError):
            billing_seats = 0

        try:
            discount_pct = float(org.get('DiscountPercent', 0))
        except (ValueError, TypeError):
            discount_pct = 0.0

        # Calculate breakdown
        gross_amount = plan_rate * billing_seats if plan_rate and billing_seats else base_amount
        discount_amount = round(gross_amount * (discount_pct / 100), 2)
        net_amount = round(gross_amount - discount_amount, 2)
        gst_amount = round(net_amount * get_gst_rate(), 2)
        total_amount = round(net_amount + gst_amount, 2)

        # Generate invoice number from period start
        period_start_clean = sub.get('PeriodStart', '').split('T')[0]
        period_end_clean = sub.get('PeriodEnd', '').split('T')[0]
        inv_number = f"INV-{org_id[:6].upper()}-{period_start_clean.replace('-', '')}"

        invoice = {
            'InvoiceNumber': inv_number,
            'InvoiceDate': period_start_clean,
            'OrgID': org_id,
            'OrgName': org.get('Name', 'Organization'),
            'Plan': sub.get('Plan', 'basic'),
            'PlanRate': plan_rate,
            'BillingSeats': billing_seats,
            'PeriodStart': period_start_clean,
            'PeriodEnd': period_end_clean,
            'BaseAmount': f"{gross_amount:,.2f}",
            'DiscountPercent': discount_pct,
            'DiscountAmount': f"{discount_amount:,.2f}",
            'NetAmount': f"{net_amount:,.2f}",
            'GSTAmount': f"{gst_amount:,.2f}",
            'GSTPercent': get_gst_percent(),
            'TotalAmount': f"{total_amount:,.2f}",
            'TransactionID': sub.get('TransactionID', ''),
            'Gateway': sub.get('Gateway', 'Platform'),
            'Status': sub.get('Status', 'Paid'),
        }

        return render(request, 'billing/invoice.html', {'invoice': invoice})

class TenantBillingDashboardView(RoleRequiredMixin, View):
    allowed_roles = ['Super admin']

    def get(self, request):
        org_id = getattr(request.user, 'org_id', None)
        if not org_id:
            messages.error(request, "Organization context not found.")
            return redirect('super_admin_dashboard')

        org = OrganizationsTable.get_item({'OrgID': org_id})
        if not org:
            messages.error(request, "Organization not found.")
            return redirect('super_admin_dashboard')

        try:
            invoices = SubscriptionsTable.query(
                KeyConditionExpression="OrgID = :oid",
                ExpressionAttributeValues={":oid": org_id}
            )
        except Exception:
            invoices = []

        invoices = sorted(invoices, key=lambda x: x.get('PeriodStart', ''), reverse=True)
        for inv in invoices:
            try:
                inv['DisplayAmount'] = with_gst(inv.get('Amount', 0.0))
            except (ValueError, TypeError):
                inv['DisplayAmount'] = 0.0

        try:
            current_count = len(EmployeesTable.scan(
                FilterExpression="OrgID = :oid AND IsActive = :active",
                ExpressionAttributeValues={":oid": org_id, ":active": True}
            ))
        except Exception:
            current_count = 0

        plan = normalize_plan(org.get('Plan'))
        max_emp = get_max_employees(org)

        context = {
            'org': org,
            'plan': plan,
            'max_employees': max_emp,
            'current_employees': current_count,
            'usage_pct': min(100, int((current_count / max_emp) * 100)) if max_emp else 100,
            'invoices': invoices,
        }
        return render(request, 'billing/dashboard.html', context)

# There is deliberately no tenant self-service upgrade endpoint. No payment gateway is
# integrated, so nothing could prove a payment happened; plan changes go through the
# Platform Admin's edit/renew screens, which record the payment proof.

class PlatformBillingView(RoleRequiredMixin, View):
    allowed_roles = ['Platform Admin']

    def get(self, request):
        try:
            subscriptions = SubscriptionsTable.scan()
        except Exception:
            subscriptions = []

        try:
            orgs = OrganizationsTable.scan()
        except Exception:
            orgs = []

        org_map = {o.get('OrgID'): o.get('Name', 'Unnamed') for o in orgs}
        
        total_revenue = 0.0
        enriched_subs = []
        for sub in subscriptions:
            try:
                amt = float(sub.get('Amount', 0.0))
            except ValueError:
                amt = 0.0
            
            # Apply GST to all subscription amounts
            display_amt = with_gst(amt)
            total_revenue += display_amt
            
            enriched_subs.append({
                'OrgID': sub.get('OrgID'),
                'OrgName': org_map.get(sub.get('OrgID'), 'Unknown'),
                'PeriodStart': sub.get('PeriodStart', '').split('T')[0],
                'RawPeriodStart': sub.get('PeriodStart', ''),
                'PeriodEnd': sub.get('PeriodEnd', '').split('T')[0],
                'Plan': normalize_plan(sub.get('Plan', 'basic')),
                'Amount': round(display_amt, 2),
                'TransactionID': sub.get('TransactionID'),
                'Status': sub.get('Status'),
                'Gateway': sub.get('Gateway', 'Platform'),
            })

        enriched_subs = sorted(enriched_subs, key=lambda x: x.get('PeriodStart', ''), reverse=True)

        context = {
            'subscriptions': enriched_subs,
            'total_revenue': round(total_revenue, 2),
            'orgs_count': len(orgs),
            'organizations': sorted(orgs, key=lambda o: o.get('Name', '').lower()),
            'plan_catalog': PLAN_CATALOG,
            'payment_modes': PAYMENT_MODES,
            'tenure_options': TENURE_OPTIONS,
            'gst_rate': get_gst_rate(),
            'gst_percent': get_gst_percent(),
        }
        return render(request, 'platform/billing.html', context)
