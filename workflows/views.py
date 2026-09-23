from django.shortcuts import render, redirect, reverse
from django.core.paginator import Paginator
from django.contrib import messages
from django.views import View
from django.views.generic import TemplateView
from auth_custom.mixins import LoginRequiredMixin, ApprovedOnboardingMixin, ManagerRequiredMixin, HRRequiredMixin, FeatureRequiredMixin
from core.dynamodb_service import (
    UsersTable, EmployeesTable, LeaveRequestsTable, AttendanceTable, 
    PayslipsTable, ExpensesTable, ResignationsTable, 
    ReportingHierarchyTable, LoginHistoryTable, WFHRequestsTable
)
from core.utils import save_uploaded_file, send_notification, get_lurnexa_logo_base64, get_authorized_signature_stamp_base64, get_local_date, get_local_now, resolve_workflow_step, get_org_name, can_act_on_request
from boto3.dynamodb.conditions import Key
import datetime
import uuid
import json
from decimal import Decimal
from django.template.loader import render_to_string
import io
from xhtml2pdf import pisa

def link_callback(uri, rel):
    """
    Convert HTML images or stylesheets to absolute paths so xhtml2pdf can find them.
    """
    import os
    from django.conf import settings
    from django.contrib.staticfiles import finders

    # Clean up the URI by removing static/media prefixes to get the relative path
    if uri.startswith(settings.STATIC_URL):
        rel_path = uri[len(settings.STATIC_URL):]
    elif uri.startswith(settings.MEDIA_URL):
        rel_path = uri[len(settings.MEDIA_URL):]
    else:
        rel_path = uri

    # Try to find using Django staticfiles finders
    result = finders.find(rel_path)
    if result:
        if not isinstance(result, (list, tuple)):
            result = [result]
        s_file = result[0]
    else:
        s_media = os.path.join(settings.MEDIA_ROOT, rel_path)
        s_static = os.path.join(settings.STATIC_ROOT, rel_path)

        if os.path.exists(s_media):
            s_file = s_media
        elif os.path.exists(s_static):
            s_file = s_static
        else:
            return uri

    # Make sure that file actually exists
    if not os.path.isfile(s_file):
        return uri
    return s_file

def html_to_pdf_bytes(html_content):
    pdf_buffer = io.BytesIO()
    pisa_status = pisa.CreatePDF(html_content, dest=pdf_buffer, link_callback=link_callback)
    if not pisa_status.err:
        return pdf_buffer.getvalue()
    return None

def save_employee_letter_if_not_exists(emp_id, letter_type, html_content):
    try:
        from core.dynamodb_service import EmployeeLettersTable
        from django.core.files.base import ContentFile
        from django.core.files.storage import default_storage

        existing_letters = EmployeeLettersTable.query(
            KeyConditionExpression=Key('EmployeeID').eq(emp_id)
        )
        existing = next((l for l in existing_letters if l.get('LetterType') == letter_type), None)
        if not existing:
            letter_id = str(uuid.uuid4())
            file_path = f"letters/{letter_id}.html"
            default_storage.save(file_path, ContentFile(html_content.encode('utf-8')))
            
            letter_item = {
                'EmployeeID': emp_id,
                'LetterID': letter_id,
                'LetterType': letter_type,
                'GeneratedDate': get_local_now().isoformat(),
                'FilePath': file_path
            }
            EmployeeLettersTable.put_item(letter_item)
            print(f"SUCCESS: Saved {letter_type} to EmployeeLettersTable for {emp_id}")
    except Exception as e:
        print(f"Error saving employee letter to table: {e}")

class ExpensesView(FeatureRequiredMixin, LoginRequiredMixin, ApprovedOnboardingMixin, View):
    required_feature = 'expense_management'
    def get(self, request):
        records = ExpensesTable.query(KeyConditionExpression=Key('EmployeeID').eq(request.user.employee_id))
        sorted_records = sorted(records, key=lambda x: x.get('Date', ''), reverse=True)
        
        paginator = Paginator(sorted_records, 10)
        page_number = request.GET.get('page')
        page_obj = paginator.get_page(page_number)
        
        return render(request, 'workflows/expenses.html', {
            'records': page_obj,
            'total_count': len(sorted_records)
        })

    def post(self, request):
        amount = request.POST.get('amount')
        category = request.POST.get('category')
        description = request.POST.get('description')
        receipt = request.FILES.get('receipt')
        req_id = str(uuid.uuid4())

        try:
            amount_val = Decimal(str(amount).strip())
        except Exception:
            amount_val = None
        if amount_val is None or not amount_val.is_finite() or amount_val <= 0:
            messages.error(request, "Please enter a valid expense amount greater than zero.")
            return redirect('expenses_view')
        if not category or not (description or '').strip():
            messages.error(request, "Category and description are required.")
            return redirect('expenses_view')
        amount = str(amount_val)

        user_emp_id = request.user.employee_id
        
        user_role = request.user.role
        org_id = getattr(request.user, 'org_id', None)
        status, approver_id, is_final = resolve_workflow_step(
            employee_id=user_emp_id,
            org_id=org_id,
            current_status=None,
            action='submit',
            request_type='expense_claim'
        )
        if user_role == 'Super admin':
            status = 'Approved'
            approver_id = user_emp_id

        # Determine manager_id for reference
        hierarchy = ReportingHierarchyTable.scan(
            FilterExpression="EmployeeID = :eid",
            ExpressionAttributeValues={":eid": user_emp_id}
        )
        manager_id = hierarchy[0].get('ManagerID') if hierarchy else None

        receipt_name = None
        if receipt:
            receipt_name = save_uploaded_file(receipt, 'receipts')

        item = {
            'EmployeeID': user_emp_id,
            'OrgID': org_id,
            'RequestID': req_id,
            'Amount': amount,
            'Category': category,
            'Description': description,
            'Status': status,
            'Date': get_local_date().isoformat(),
            'ReceiptImage': receipt_name,
            'ApproverID': approver_id,
            'ManagerID': manager_id
        }
        ExpensesTable.put_item(item)
        
        # --- Send Notification to Approver ---
        if approver_id:
            emp_name = f"{request.user.first_name} {request.user.last_name}"
            send_notification(
                employee_id=approver_id,
                title="New Expense Claim",
                message=f"{emp_name} has submitted an expense claim of ₹{amount} for {category}.",
                n_type='Expense Request',
                icon='fa-file-invoice-dollar',
                color='info',
                email_subject=f"Expense Claim: {emp_name}",
                email_body=f"Hi,\n\n{emp_name} has submitted a new expense claim.\nCategory: {category}\nAmount: ₹{amount}\nDescription: {description}\n\nPlease log in to the portal to review and take action.\n\nBest regards,\n{get_org_name(request)} HR Admin"
            )

        messages.success(request, f"Expense claim submitted. Current Status: {status}")
        return redirect('expenses_view')



class ResignationView(FeatureRequiredMixin, LoginRequiredMixin, ApprovedOnboardingMixin, View):
    required_feature = 'resignation_workflow'
    def get(self, request):
        record = ResignationsTable.get_item({'EmployeeID': request.user.employee_id})
        
        # Minimum LWD is today (notice period constraint removed)
        min_lwd_date = get_local_date()
        min_lwd = min_lwd_date.isoformat()
        
        return render(request, 'workflows/resignation.html', {
            'record': record,
            'min_lwd': min_lwd,
            'is_hr': request.user.role == 'HR ADMIN'
        })

    def post(self, request):
        emp_id = getattr(request.user, 'employee_id', None)
        if not emp_id:
            messages.error(request, "Employee ID not found. Please contact HR.")
            return redirect('resignation_view')

        reason = request.POST.get('reason')
        lwd = request.POST.get('lwd')
        comments = request.POST.get('comments')
        
        if not reason or not lwd:
            messages.error(request, "Reason and Last Working Day are required.")
            return redirect('resignation_view')

        # --- REJECTION COOLING OFF PERIOD CHECK (3 Days) ---
        existing_record = ResignationsTable.get_item({'EmployeeID': emp_id})
        if existing_record and existing_record.get('Status') == 'Rejected':
            rejected_on_str = existing_record.get('RejectedOn')
            if rejected_on_str:
                try:
                    rejected_on = datetime.datetime.fromisoformat(rejected_on_str).date()
                    days_since_rejection = (get_local_date() - rejected_on).days
                    if days_since_rejection < 3:
                        wait_days = 3 - days_since_rejection
                        messages.error(request, f"Your previous resignation was rejected. You can apply again in {wait_days} day{'s' if wait_days > 1 else ''}.")
                        return redirect('resignation_view')
                except Exception:
                    pass

        try:
            user_org_id = getattr(request.user, 'org_id', None)
            wf_status, wf_approver_id, is_final = resolve_workflow_step(
                employee_id=emp_id,
                org_id=user_org_id,
                current_status=None,
                action='submit',
                request_type='resignation_request'
            )
            approver_id = wf_approver_id
            if not approver_id:
                hierarchy = ReportingHierarchyTable.scan(
                    FilterExpression="EmployeeID = :eid",
                    ExpressionAttributeValues={":eid": emp_id}
                )
                if hierarchy:
                    approver_id = hierarchy[0].get('ManagerID')
                else:
                    hr_users = [u for u in UsersTable.scan() if u.get('Role') == 'HR ADMIN' and (not user_org_id or u.get('OrgID') == user_org_id)]
                    if hr_users: approver_id = hr_users[0].get('EmployeeID')

            item = {
                'EmployeeID': emp_id,
                'Reason': reason,
                'LastWorkingDay': lwd,
                'Comments': comments,
                'Status': 'Pending HR ADMIN Review',
                'SubmittedOn': get_local_date().isoformat(),
                'ApproverID': approver_id
            }
            ResignationsTable.put_item(item)
            
            # --- Send Notification to HR/Approver ---
            if approver_id:
                emp_name = f"{request.user.first_name} {request.user.last_name}"
                send_notification(
                    employee_id=approver_id,
                    title="New Resignation Request",
                    message=f"{emp_name} has submitted a resignation request for LWD: {lwd}.",
                    n_type='Resignation Request',
                    icon='fa-user-minus',
                    color='warning',
                    email_subject=f"Resignation Request: {emp_name}",
                    email_body=f"Hi,\n\n{emp_name} has submitted a new resignation request.\nReason: {reason}\nProposed Last Working Day: {lwd}\nComments: {comments}\n\nPlease log in to the portal to review and take action.\n\nBest regards,\n{get_org_name(request)} HR Admin"
                )

            messages.success(request, f"Your resignation has been submitted successfully for LWD: {lwd}")
        except Exception as e:
            messages.error(request, f"Database Error: {str(e)}")
            
        return redirect('resignation_view')

class ExpenseApprovalsView(FeatureRequiredMixin, ManagerRequiredMixin, TemplateView):
    required_feature = 'expense_management'
    template_name = 'workflows/expense_approvals.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user_emp_id = self.request.user.employee_id
        user_role = self.request.user.role
        
        all_expenses = ExpensesTable.scan()
        all_employees = EmployeesTable.scan()
        emp_obj_map = {e['EmployeeID']: e for e in all_employees}
        
        # Filter Params
        q = self.request.GET.get('q', '').strip().lower()
        dept = self.request.GET.get('dept', '')
        date_range = self.request.GET.get('range', 'all')
        sort_order = self.request.GET.get('sort', 'desc')
        today = get_local_date()
        
        pending = []
        processed = []
        
        user_org_id = getattr(self.request.user, 'org_id', None)
        for exp in all_expenses:
            emp = emp_obj_map.get(exp['EmployeeID'], {})
            
            # Multi-Tenant isolation: Only process expense approvals from the user's own organization
            if user_org_id and emp.get('OrgID') and emp.get('OrgID') != user_org_id:
                continue

            status = exp.get('Status')
            exp['EmployeeName'] = f"{emp.get('FirstName', '')} {emp.get('LastName', '')}"
            exp['Department'] = emp.get('Department', '')

            # --- Apply Filters ---
            if q and q not in exp['EmployeeName'].lower() and q not in exp['EmployeeID'].lower():
                continue
            if dept and exp['Department'] != dept:
                continue
            
            exp_date_str = exp.get('Date', '')
            if date_range != 'all' and exp_date_str:
                try:
                    exp_date = datetime.datetime.strptime(exp_date_str, '%Y-%m-%d').date()
                    if date_range == 'month' and exp_date.strftime('%Y-%m') != today.strftime('%Y-%m'):
                        continue
                    elif date_range == '3months' and (today - exp_date).days > 90:
                        continue
                    elif date_range == 'year' and exp_date.year != today.year:
                        continue
                except: pass

            st = str(status or '')
            app_id = exp.get('ApproverID')
            emp_id = exp.get('EmployeeID')
            if st in ['Approved', 'Rejected']:
                processed.append(exp)
            elif st.startswith('Pending') or st == 'Manager Approved':
                if emp_id == user_emp_id:
                    continue
                if user_role == 'HR ADMIN':
                    if st == 'Pending Super admin Approval':
                        continue
                    pending.append(exp)
                elif user_role == 'Super admin':
                    pending.append(exp)
                elif user_role == 'Manager':
                    # Any manager used to match on the status text alone, so every
                    # manager in the org saw every employee's claim - amounts,
                    # descriptions and receipts included - even outside their own
                    # reporting line. Approval was already restricted by
                    # can_act_on_request; the list now uses the same rule so what a
                    # manager can see matches what they can act on.
                    if can_act_on_request(self.request.user, exp):
                        pending.append(exp)
            else:
                processed.append(exp)

        context['departments'] = sorted(list(set(e.get('Department') for e in all_employees if e.get('Department'))))

        # Sort
        pending.sort(key=lambda x: x.get('Date', ''), reverse=(sort_order == 'desc'))
        processed.sort(key=lambda x: x.get('Date', ''), reverse=(sort_order == 'desc'))

        # Paginate Pending
        paginator_p = Paginator(pending, 10)
        page_p = self.request.GET.get('page_p')
        context['pending_expenses'] = paginator_p.get_page(page_p)
        context['pending_count'] = len(pending)
        
        # Mapping Processor Names
        for exp in processed:
             pb_id = exp.get('ProcessedBy') or exp.get('ApprovedByHR') or exp.get('ApprovedByManager') or exp.get('RejectedBy')
             if pb_id:
                 pb_emp = emp_obj_map.get(pb_id)
                 if pb_emp:
                     name = f"{pb_emp.get('FirstName', '')} {pb_emp.get('LastName', '')}".strip()
                     exp['ProcessorName'] = name if name else pb_id
                 else:
                     exp['ProcessorName'] = pb_id
             else:
                 exp['ProcessorName'] = "System"

        # Paginate Processed
        paginator_h = Paginator(processed, 10)
        page_h = self.request.GET.get('page_h')
        context['processed_expenses'] = paginator_h.get_page(page_h)
        context['processed_count'] = len(processed)
        context['active_tab'] = self.request.GET.get('tab', 'pending')
        return context

class ApproveExpenseView(FeatureRequiredMixin, ManagerRequiredMixin, View):
    required_feature = 'expense_management'
    def post(self, request, emp_id, req_id):
        user_role = request.user.role
        expense = ExpensesTable.get_item({'EmployeeID': emp_id, 'RequestID': req_id})
        
        if not expense:
            messages.error(request, "Expense record not found.")
            return redirect('expense_approvals')

        if not can_act_on_request(request.user, expense):
            messages.error(request, "This claim is awaiting approval from someone else.")
            return redirect('expense_approvals')

        new_status = 'Approved'
        msg = "Expense claim fully approved."
        # Check applicant's role
        applicant_users = UsersTable.scan(
            FilterExpression="EmployeeID = :eid",
            ExpressionAttributeValues={":eid": emp_id}
        )
        applicant_role = applicant_users[0].get('Role') if applicant_users else 'Employee'
        
        org_id = getattr(request.user, 'org_id', None)
        current_status = expense.get('Status', 'Pending')
        new_status, next_approver_id, is_final = resolve_workflow_step(
            employee_id=emp_id,
            org_id=org_id,
            current_status=current_status,
            action='approve',
            request_type='expense_claim'
        )

        if new_status == 'Approved':
            msg = "Expense claim fully approved."
            est_date = (get_local_date() + datetime.timedelta(days=2)).isoformat()
            update_expr = "SET #s = :s, ApprovedByHR = :u, HRApprovalDate = :d, PaymentStatus = :ps, EstimatedTransferDate = :etd, ProcessedBy = :pb REMOVE ApproverID"
            expr_vals = {
                ':s': new_status,
                ':u': request.user.employee_id,
                ':d': get_local_date().isoformat(),
                ':ps': 'Scheduled',
                ':etd': est_date,
                ':pb': request.user.employee_id
            }
        else:
            msg = f"Expense claim approved by you. Moved to: {new_status}."
            if next_approver_id:
                update_expr = "SET #s = :s, ApprovedByManager = :u, ManagerApprovalDate = :d, ProcessedBy = :pb, ApproverID = :approver"
                expr_vals = {
                    ':s': new_status,
                    ':u': request.user.employee_id,
                    ':d': get_local_date().isoformat(),
                    ':pb': request.user.employee_id,
                    ':approver': next_approver_id
                }
            else:
                update_expr = "SET #s = :s, ApprovedByManager = :u, ManagerApprovalDate = :d, ProcessedBy = :pb REMOVE ApproverID"
                expr_vals = {
                    ':s': new_status,
                    ':u': request.user.employee_id,
                    ':d': get_local_date().isoformat(),
                    ':pb': request.user.employee_id
                }

        ExpensesTable.update_item(
            Key={'EmployeeID': emp_id, 'RequestID': req_id},
            UpdateExpression=update_expr,
            ExpressionAttributeNames={'#s': 'Status'},
            ExpressionAttributeValues=expr_vals
        )
        
        # --- Send Notification to Employee ---
        employee = EmployeesTable.get_item({'EmployeeID': emp_id})
        emp_name = f"{employee.get('FirstName')} {employee.get('LastName')}" if employee else emp_id
        
        if new_status == 'Approved':
            notif_title = "Expense Fully Approved"
            notif_msg = f"Your expense claim of ₹{expense.get('Amount')} has been fully approved."
            email_subj = "Expense Claim Fully Approved"
            email_body = f"Hi {emp_name},\n\nYour expense claim of ₹{expense.get('Amount')} has been fully approved.\n\nBest regards,\n{get_org_name(request)} HR Admin"
        else:
            notif_title = f"Expense Approved: {new_status}"
            notif_msg = f"Your expense claim of ₹{expense.get('Amount')} was approved and forwarded to the next stage."
            email_subj = "Expense Claim Approved"
            email_body = f"Hi {emp_name},\n\nYour expense claim of ₹{expense.get('Amount')} has been approved and moved to: {new_status}.\n\nBest regards,\n{get_org_name(request)} HR Admin"
            
        send_notification(
            employee_id=emp_id,
            title=notif_title,
            message=notif_msg,
            n_type='Expense',
            icon='fa-check-double' if new_status == 'Approved' else 'fa-user-check',
            color='success' if new_status == 'Approved' else 'primary',
            email_subject=email_subj,
            email_body=email_body
        )

        messages.success(request, msg)
        return redirect('expense_approvals')

class RejectExpenseView(FeatureRequiredMixin, ManagerRequiredMixin, View):
    required_feature = 'expense_management'
    def post(self, request, emp_id, req_id):
        existing_expense = ExpensesTable.get_item({'EmployeeID': emp_id, 'RequestID': req_id})
        if not existing_expense:
            messages.error(request, "Expense record not found.")
            return redirect('expense_approvals')
        if not can_act_on_request(request.user, existing_expense):
            messages.error(request, "This claim is awaiting approval from someone else.")
            return redirect('expense_approvals')

        ExpensesTable.update_item(
            Key={'EmployeeID': emp_id, 'RequestID': req_id},
            UpdateExpression="SET #s = :val, RejectedBy = :u, RejectionDate = :d, ProcessedBy = :pb",
            ExpressionAttributeNames={'#s': 'Status'},
            ExpressionAttributeValues={
                ':val': 'Rejected',
                ':u': request.user.employee_id,
                ':d': get_local_date().isoformat(),
                ':pb': request.user.employee_id
            }
        )
        
        # --- Send Notification to Employee ---
        expense = ExpensesTable.get_item({'EmployeeID': emp_id, 'RequestID': req_id})
        employee = EmployeesTable.get_item({'EmployeeID': emp_id})
        emp_name = f"{employee.get('FirstName')} {employee.get('LastName')}" if employee else emp_id
        
        send_notification(
            employee_id=emp_id,
            title="Expense Claim Rejected",
            message=f"Your expense claim of ₹{expense.get('Amount') if expense else ''} has been rejected.",
            n_type='Expense',
            icon='fa-file-circle-xmark',
            color='danger',
            email_subject="Expense Claim Rejected",
            email_body=f"Hi {emp_name},\n\nYour expense claim for ₹{expense.get('Amount') if expense else ''} has been REJECTED.\n\nPlease contact your manager or HR for more details.\n\nBest regards,\n{get_org_name(request)} HR Admin"
        )

        messages.error(request, "Expense request rejected.")
        return redirect('expense_approvals')

class ProcessPaymentView(FeatureRequiredMixin, HRRequiredMixin, View):
    required_feature = 'expense_management'
    def post(self, request, emp_id, req_id):
        ExpensesTable.update_item(
            Key={'EmployeeID': emp_id, 'RequestID': req_id},
            UpdateExpression="SET PaymentStatus = :p, PaymentDate = :d, ProcessedBy = :pb",
            ExpressionAttributeValues={
                ':p': 'Paid',
                ':d': get_local_date().isoformat(),
                ':pb': request.user.employee_id
            }
        )
        
        # Notify Employee
        expense = ExpensesTable.get_item({'EmployeeID': emp_id, 'RequestID': req_id})
        employee = EmployeesTable.get_item({'EmployeeID': emp_id})
        emp_name = f"{employee.get('FirstName')} {employee.get('LastName')}" if employee else emp_id

        send_notification(
            employee_id=emp_id,
            title="Expense Reimbursed",
            message=f"Amount of ₹{expense.get('Amount')} has been transferred to your bank account.",
            n_type='Expense',
            icon='fa-building-columns',
            color='success',
            email_subject="Expense Reimbursement Processed",
            email_body=f"Hi {emp_name},\n\nGood news! Your expense reimbursement for ₹{expense.get('Amount')} has been processed and the funds have been transferred to your bank account.\n\nBest regards,\n{get_org_name(request)} HR Admin"
        )
        
        messages.success(request, "Payment processed and employee notified.")
        return redirect(f"{reverse('expense_approvals')}?tab=history")

class ResignationApprovalsView(FeatureRequiredMixin, HRRequiredMixin, TemplateView):
    required_feature = 'resignation_workflow'
    template_name = 'workflows/resignation_approvals.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        all_resignations = ResignationsTable.scan()
        all_employees = EmployeesTable.scan()
        emp_map = {e['EmployeeID']: e for e in all_employees}
        today = get_local_date()
        
        # Build assets mapping
        from core.dynamodb_service import AssetsTable
        try:
            all_assets = AssetsTable.scan()
        except Exception:
            all_assets = []
        assets_by_employee = {}
        for asset in all_assets:
            if asset.get('Status') == 'Assigned' and asset.get('AssignedTo'):
                assets_by_employee.setdefault(asset['AssignedTo'], []).append(asset)
        
        # Get Filter Params
        query = self.request.GET.get('q', '').strip().lower()
        dept_filter = self.request.GET.get('dept', '')
        range_filter = self.request.GET.get('range', 'all')
        sort_order = self.request.GET.get('sort', 'desc')
        active_tab = self.request.GET.get('tab', 'pending')

        # Calculate unique departments for filter dropdown
        context['departments'] = sorted(list(set(e.get('Department') for e in all_employees if e.get('Department'))))
        context['active_tab'] = active_tab

        pending = []
        history = []
        
        all_users = UsersTable.scan()
        user_role_map = {u.get('EmployeeID'): u.get('Role') for u in all_users if u.get('EmployeeID')}
        user_role = self.request.user.role

        for r in all_resignations:
            emp_id = r.get('EmployeeID')
            resigner_role = user_role_map.get(emp_id)
            employee_data = emp_map.get(emp_id, {})
            
            status = r.get('Status')
            
            # Hierarchy Logic:
            # 1. Super admin only sees HR ADMIN resignations in Pending, but sees EVERYTHING in History
            if user_role == 'Super admin':
                if status == 'Pending HR ADMIN Review' and resigner_role != 'HR ADMIN':
                    continue
            
            # 2. HR ADMIN sees Employees and Managers, but NOT other HR ADMINs (managed by SA)
            elif user_role == 'HR ADMIN':
                if resigner_role in ['HR ADMIN', 'Super admin']:
                    continue

            # --- Applied Filters ---
            emp_name = f"{employee_data.get('FirstName', '')} {employee_data.get('LastName', '')}".lower()
            emp_dept = employee_data.get('Department', '')
            submitted_on_str = r.get('SubmittedOn', '')

            # 1. Search Filter
            if query and query not in emp_name and query not in emp_id.lower():
                continue
            
            # 2. Department Filter
            if dept_filter and emp_dept != dept_filter:
                continue
            
            # 3. Date Range Filter
            if range_filter != 'all':
                if not submitted_on_str:
                    continue
                try:
                    sub_date = datetime.date.fromisoformat(submitted_on_str)
                    if range_filter == 'month' and (today - sub_date).days > 30:
                        continue
                    if range_filter == '3months' and (today - sub_date).days > 90:
                        continue
                    if range_filter == 'year' and sub_date.year != today.year:
                        continue
                except Exception:
                    continue

            r['EmployeeName'] = f"{employee_data.get('FirstName', '')} {employee_data.get('LastName', '')}" if employee_data else emp_id
            r['PhoneNumber'] = employee_data.get('Phone', 'N/A')
            r['is_pf_applicable'] = employee_data.get('is_pf_applicable', False)
            r['AssignedAssets'] = assets_by_employee.get(emp_id, [])
            r['HasOutstandingAssets'] = len(r['AssignedAssets']) > 0
            lwd_str = r.get('LastWorkingDay')
            status = r.get('Status')
            
            if status == 'Pending HR ADMIN Review':
                pending.append(r)
            
            # Check for inactivation logic
            if status == 'Accepted Resignation' and lwd_str:
                try:
                    lwd = datetime.datetime.strptime(lwd_str, '%Y-%m-%d').date()
                    if today > lwd:
                        emp = next((e for e in all_employees if e.get('EmployeeID') == emp_id), None)
                        if emp and emp.get('IsActive', True):
                            EmployeesTable.update_item(
                                Key={'EmployeeID': emp_id},
                                UpdateExpression="SET IsActive = :val",
                                ExpressionAttributeValues={":val": False}
                            )
                            user_id = emp.get('UserID')
                            if user_id:
                                UsersTable.update_item(
                                    Key={'UserID': user_id},
                                    UpdateExpression="SET IsActive = :val",
                                    ExpressionAttributeValues={":val": False}
                                )
                        r['IsInactive'] = True
                        
                    if today >= (lwd + datetime.timedelta(days=7)):
                        r['CanDelete'] = True
                except Exception:
                    pass
            
            if status != 'Pending HR ADMIN Review':
                history.append(r)
        
        # Sort
        pending.sort(key=lambda x: x.get('SubmittedOn', ''), reverse=(sort_order == 'desc'))
        history.sort(key=lambda x: x.get('SubmittedOn', ''), reverse=(sort_order == 'desc'))
                
        paginator_p = Paginator(pending, 10)
        context['pending_resignations'] = paginator_p.get_page(self.request.GET.get('page_p'))
        context['pending_count'] = len(pending)
        
        # Mapping Processor Names
        for r in history:
             pb_id = r.get('ProcessedBy') or r.get('ApprovedBy') or r.get('RejectedBy')
             if pb_id:
                 pb_emp = emp_map.get(pb_id)
                 if pb_emp:
                     name = f"{pb_emp.get('FirstName', '')} {pb_emp.get('LastName', '')}".strip()
                     r['ProcessorName'] = name if name else pb_id
                 else:
                     r['ProcessorName'] = pb_id
             else:
                 r['ProcessorName'] = "System"

        paginator_h = Paginator(history, 10)
        context['processed_resignations'] = paginator_h.get_page(self.request.GET.get('page_h'))
        context['processed_count'] = len(history)
        
        return context

class ProcessResignationView(FeatureRequiredMixin, HRRequiredMixin, View):
    required_feature = 'resignation_workflow'
    def post(self, request, emp_id, action):
        if action == 'approve':
            from core.dynamodb_service import AssetsTable
            try:
                all_assets = AssetsTable.scan()
                assigned_assets = [a for a in all_assets if a.get('Status') == 'Assigned' and a.get('AssignedTo') == emp_id]
                if assigned_assets:
                    asset_names = ", ".join([a.get('AssetName', 'Unknown') for a in assigned_assets])
                    messages.error(request, f"Cannot approve resignation. Employee has outstanding assigned assets: {asset_names}.")
                    return redirect('resignation_approvals')
            except Exception as e:
                print(f"Error checking assets during resignation approval: {e}")
                
        status = 'Accepted Resignation' if action == 'approve' else 'Rejected'
        update_expr = "SET #s = :val, ProcessedBy = :pb"
        expr_vals = {':val': status, ':pb': request.user.employee_id}
        
        if status == 'Rejected':
            update_expr += ", RejectedOn = :d"
            expr_vals[':d'] = get_local_now().isoformat()

        ResignationsTable.update_item(
            Key={'EmployeeID': emp_id},
            UpdateExpression=update_expr,
            ExpressionAttributeNames={'#s': 'Status'},
            ExpressionAttributeValues=expr_vals
        )

        # --- Send Notification to Employee ---
        employee = EmployeesTable.get_item({'EmployeeID': emp_id})
        emp_full_name = f"{employee.get('FirstName', '')} {employee.get('LastName', '')}" if employee else emp_id
        
        res_record = ResignationsTable.get_item({'EmployeeID': emp_id})
        lwd = res_record.get('LastWorkingDay') if res_record else None
        lwd_fmt = lwd
        if lwd:
            try:
                lwd_fmt = datetime.datetime.strptime(lwd, '%Y-%m-%d').strftime('%B %d, %Y')
            except Exception:
                pass

        attachments = []
        if status == 'Accepted Resignation':
            notif_title = "Resignation Accepted"
            notif_msg = f"Your resignation request has been accepted. Your Last Working Day is confirmed as {lwd_fmt}." if lwd_fmt else "Your resignation request has been accepted. Your Last Working Day is confirmed."
            email_subj = "Resignation Request Accepted"
            email_body = f"Hi {emp_full_name},\n\nYour resignation request has been accepted by HR. Your Last Working Day has been confirmed as {lwd_fmt}.\n\nPlease complete any pending offboarding tasks.\n\nBest regards,\n{get_org_name(request)} HR Admin" if lwd_fmt else f"Hi {emp_full_name},\n\nYour resignation request has been accepted by HR. Your Last Working Day has been confirmed.\n\nPlease complete any pending offboarding tasks.\n\nBest regards,\n{get_org_name(request)} HR Admin"
        else:
            notif_title = "Resignation Rejected"
            notif_msg = f"Your resignation request has been rejected. Please contact HR for details."
            email_subj = "Resignation Request Rejected"
            email_body = f"Hi {emp_full_name},\n\nYour resignation request has been rejected by HR. Please reach out to your HR representative or manager for further clarification.\n\nBest regards,\n{get_org_name(request)} HR Admin"

        send_notification(
            employee_id=emp_id,
            title=notif_title,
            message=notif_msg,
            n_type='Resignation',
            icon='fa-check-circle' if status == 'Accepted Resignation' else 'fa-times-circle',
            color='success' if status == 'Accepted Resignation' else 'danger',
            email_subject=email_subj,
            email_body=email_body,
            attachments=attachments if attachments else None
        )
        
        if status == 'Accepted Resignation':
            res_record = ResignationsTable.get_item({'EmployeeID': emp_id})
            lwd = res_record.get('LastWorkingDay') if res_record else None
            
            # --- SYNC STATUS TO EMPLOYEES TABLE ---
            today = get_local_date()
            emp = EmployeesTable.get_item({'EmployeeID': emp_id})
            if emp:
                upd_expr = "SET OnboardingStatus = :s, LastWorkingDate = :lwd"
                vals = {':s': 'Accepted Resignation', ':lwd': lwd}
                
                is_past_lwd = False
                if lwd:
                    try:
                        lwd_date = datetime.datetime.strptime(lwd, '%Y-%m-%d').date()
                        if today > lwd_date:
                            is_past_lwd = True
                    except:
                        pass

                if is_past_lwd:
                    upd_expr += ", IsActive = :a"
                    vals[':a'] = False
                    user_id = emp.get('UserID')
                    if user_id:
                        UsersTable.update_item(Key={'UserID': user_id}, UpdateExpression="SET IsActive = :a", ExpressionAttributeValues={':a': False})
                
                EmployeesTable.update_item(Key={'EmployeeID': emp_id}, UpdateExpression=upd_expr, ExpressionAttributeValues=vals)

            messages.success(request, f"Resignation for {emp_id} has been accepted. Access will expire after {lwd}.")
        else:
            messages.error(request, f"Resignation for {emp_id} has been rejected.")
            
        return redirect('resignation_approvals')

class DeleteEmployeeView(FeatureRequiredMixin, HRRequiredMixin, View):
    required_feature = 'resignation_workflow'
    def post(self, request, emp_id):
        emp = EmployeesTable.get_item({'EmployeeID': emp_id})
        if not emp:
            messages.error(request, "Employee not found.")
            return redirect('resignation_approvals')
            
        user_id = emp.get('UserID')
        if user_id: UsersTable.delete_item({'UserID': user_id})
        EmployeesTable.delete_item({'EmployeeID': emp_id})
        ResignationsTable.delete_item({'EmployeeID': emp_id})
        
        for table in [AttendanceTable, LeaveRequestsTable, PayslipsTable, ExpensesTable]:
            try:
                items = table.query(KeyConditionExpression=Key('EmployeeID').eq(emp_id))
                for item in items:
                    key = {'EmployeeID': emp_id}
                    if 'RecordDate' in item: key['RecordDate'] = item['RecordDate']
                    elif 'LeaveDate' in item: key['LeaveDate'] = item['LeaveDate']
                    elif 'MonthYear' in item: key['MonthYear'] = item['MonthYear']
                    elif 'RequestID' in item: key['RequestID'] = item['RequestID']
                    table.delete_item(key)
            except: pass

        messages.success(request, f"All data for employee {emp_id} has been permanently deleted.")
        return redirect('resignation_approvals')

class WFHApprovalsView(FeatureRequiredMixin, ManagerRequiredMixin, TemplateView):
    required_feature = 'wfh_requests'
    template_name = 'workflows/wfh_approvals.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user_emp_id = self.request.user.employee_id
        user_role = self.request.user.role
        all_wfh = WFHRequestsTable.scan()
        all_employees = EmployeesTable.scan()
        emp_obj_map = {e['EmployeeID']: e for e in all_employees}
        
        # Filter Params
        q = self.request.GET.get('q', '').strip().lower()
        dept = self.request.GET.get('dept', '')
        date_range = self.request.GET.get('range', 'all')
        sort_order = self.request.GET.get('sort', 'desc')
        today = datetime.date.today()
        
        pending, history = [], []
        for w in all_wfh:
            emp = emp_obj_map.get(w['EmployeeID'], {})
            w['EmployeeName'] = f"{emp.get('FirstName', '')} {emp.get('LastName', '')}"
            w['Department'] = emp.get('Department', '')
            status = w.get('Status')
            
            # --- Apply Filters ---
            if q and q not in w['EmployeeName'].lower() and q not in w['EmployeeID'].lower():
                continue
            if dept and w['Department'] != dept:
                continue
            
            w_date_str = w.get('WFHDate', '')
            if date_range != 'all' and w_date_str:
                try:
                    w_date = datetime.datetime.strptime(w_date_str, '%Y-%m-%d').date()
                    if date_range == 'month' and w_date.strftime('%Y-%m') != today.strftime('%Y-%m'):
                        continue
                    elif date_range == '3months' and (today - w_date).days > 90:
                        continue
                    elif date_range == 'year' and w_date.year != today.year:
                        continue
                except: pass

            if status in ['Approved', 'Rejected']:
                if user_role in ['Super admin', 'HR ADMIN'] or w['EmployeeID'] == user_emp_id or w.get('ProcessedBy') == user_emp_id:
                    history.append(w)
            elif status and status.startswith('Pending'):
                if w['EmployeeID'] == user_emp_id:
                    continue
                if user_role == 'HR ADMIN':
                    if status == 'Pending Super admin Approval':
                        continue
                    pending.append(w)
                elif user_role == 'Super admin':
                    pending.append(w)
                elif user_role == 'Manager':
                    # Matching on the status text alone showed every manager in the
                    # org every employee's WFH request, reporting line or not - the
                    # same leak the expense approvals list had. Approval was already
                    # limited by can_act_on_request; the list now uses it too.
                    if can_act_on_request(self.request.user, w):
                        pending.append(w)
        
        context['departments'] = sorted(list(set(e.get('Department') for e in all_employees if e.get('Department'))))

        # Sort
        pending.sort(key=lambda x: x.get('WFHDate', ''), reverse=(sort_order == 'desc'))
        history.sort(key=lambda x: x.get('WFHDate', ''), reverse=(sort_order == 'desc'))

        context['pending_wfh'] = Paginator(pending, 10).get_page(self.request.GET.get('page_p'))
        context['pending_count'] = len(pending)
        # Mapping Processor Names
        for w in history:
             pb_id = w.get('ProcessedBy') or w.get('ApprovedBy') or w.get('RejectedBy')
             if pb_id:
                 pb_emp = emp_obj_map.get(pb_id)
                 if pb_emp:
                     name = f"{pb_emp.get('FirstName', '')} {pb_emp.get('LastName', '')}".strip()
                     w['ProcessorName'] = name if name else pb_id
                 else:
                     w['ProcessorName'] = pb_id
             else:
                 w['ProcessorName'] = "System"

        context['history_wfh'] = Paginator(history, 10).get_page(self.request.GET.get('page_h'))
        context['history_count'] = len(history)
        context['active_tab'] = self.request.GET.get('tab', 'pending')
        return context

class ApproveWFHView(FeatureRequiredMixin, ManagerRequiredMixin, View):
    required_feature = 'wfh_requests'
    def post(self, request, emp_id, req_id):
        user_role = request.user.role
        wfh = WFHRequestsTable.get_item({'EmployeeID': emp_id, 'RequestID': req_id})
        if not wfh: return redirect('wfh_approvals')

        if not can_act_on_request(request.user, wfh):
            messages.error(request, "This request is awaiting approval from someone else.")
            return redirect('wfh_approvals')
        
        org_id = getattr(request.user, 'org_id', None)
        current_status = wfh.get('Status', 'Pending')
        
        new_status, next_approver_id, is_final = resolve_workflow_step(
            employee_id=emp_id,
            org_id=org_id,
            current_status=current_status,
            action='approve',
            request_type='wfh_request'
        )
        msg = "WFH request fully approved." if new_status == 'Approved' else f"Approved by you. Sent for next stage: {new_status}"
        
        # Always update the status in DynamoDB
        if next_approver_id:
            update_expr = "SET #s = :val, ApprovedBy = :u, ApprovalDate = :d, ProcessedBy = :pb, ApproverID = :approver"
            expr_vals = {
                ':val': new_status, 
                ':u': request.user.employee_id, 
                ':d': get_local_date().isoformat(),
                ':pb': request.user.employee_id,
                ':approver': next_approver_id
            }
        else:
            update_expr = "SET #s = :val, ApprovedBy = :u, ApprovalDate = :d, ProcessedBy = :pb REMOVE ApproverID"
            expr_vals = {
                ':val': new_status, 
                ':u': request.user.employee_id, 
                ':d': get_local_date().isoformat(),
                ':pb': request.user.employee_id
            }
        WFHRequestsTable.update_item(
            Key={'EmployeeID': emp_id, 'RequestID': req_id}, 
            UpdateExpression=update_expr, 
            ExpressionAttributeNames={'#s': 'Status'}, 
            ExpressionAttributeValues=expr_vals
        )
        
        # Notify Employee
        employee = EmployeesTable.get_item({'EmployeeID': emp_id})
        emp_name = f"{employee.get('FirstName')} {employee.get('LastName')}" if employee else emp_id
        
        email_subj = "WFH Request Update"
        email_body = f"Hi {emp_name},\n\nYour Work From Home request for {wfh.get('WFHDate')} has been {new_status}.\n\nBest regards,\n{get_org_name(request)} HR Admin"

        send_notification(
            employee_id=emp_id, 
            title="WFH Update", 
            message=f"Your request for {wfh.get('WFHDate')} is {new_status}", 
            n_type='WFH', 
            icon='fa-check-double', 
            color='success',
            email_subject=email_subj,
            email_body=email_body
        )
        messages.success(request, msg)
        return redirect('wfh_approvals')

class RejectWFHView(FeatureRequiredMixin, ManagerRequiredMixin, View):
    required_feature = 'wfh_requests'
    def post(self, request, emp_id, req_id):
        existing_wfh = WFHRequestsTable.get_item({'EmployeeID': emp_id, 'RequestID': req_id})
        if not existing_wfh:
            messages.error(request, "WFH request not found.")
            return redirect('wfh_approvals')
        if not can_act_on_request(request.user, existing_wfh):
            messages.error(request, "This request is awaiting approval from someone else.")
            return redirect('wfh_approvals')

        WFHRequestsTable.update_item(Key={'EmployeeID': emp_id, 'RequestID': req_id}, UpdateExpression="SET #s = :val, RejectedBy = :u, RejectionDate = :d, ProcessedBy = :pb", ExpressionAttributeNames={'#s': 'Status'}, ExpressionAttributeValues={':val': 'Rejected', ':u': request.user.employee_id, ':d': get_local_date().isoformat(), ':pb': request.user.employee_id})
        # Notify Employee
        wfh = WFHRequestsTable.get_item({'EmployeeID': emp_id, 'RequestID': req_id})
        employee = EmployeesTable.get_item({'EmployeeID': emp_id})
        emp_name = f"{employee.get('FirstName')} {employee.get('LastName')}" if employee else emp_id

        send_notification(
            employee_id=emp_id, 
            title="WFH Rejected", 
            message=f"Your WFH request for {wfh.get('WFHDate') if wfh else ''} was rejected.", 
            n_type='WFH', 
            icon='fa-house-circle-xmark', 
            color='danger',
            email_subject="WFH Request Rejected",
            email_body=f"Hi {emp_name},\n\nYour Work From Home request for {wfh.get('WFHDate') if wfh else ''} has been REJECTED.\n\nPlease contact your manager for more details.\n\nBest regards,\n{get_org_name(request)} HR Admin"
        )
        messages.error(request, "Rejected.")
        return redirect('wfh_approvals')

class GenerateExperienceLetterView(FeatureRequiredMixin, HRRequiredMixin, TemplateView):
    required_feature = 'resignation_workflow'
    template_name = 'workflows/experience_letter.html'

    def get(self, request, *args, **kwargs):
        emp_id = self.kwargs.get('emp_id')
        from core.dynamodb_service import AssetsTable
        try:
            all_assets = AssetsTable.scan()
            assigned_assets = [a for a in all_assets if a.get('Status') == 'Assigned' and a.get('AssignedTo') == emp_id]
            if assigned_assets:
                messages.error(request, "Cannot generate Experience Letter. Employee has outstanding assigned assets.")
                return redirect('resignation_approvals')
        except Exception:
            pass
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        emp_id = self.kwargs.get('emp_id')
        employee = EmployeesTable.get_item({'EmployeeID': emp_id})
        resignation = ResignationsTable.get_item({'EmployeeID': emp_id})
        
        if not employee or not resignation:
            return context # Will handle error in template or view
            
        context['employee'] = employee
        context['resignation'] = resignation
        context['today'] = get_local_date().strftime('%B %d, %Y')
        context['logo_base64'] = get_lurnexa_logo_base64()
        context['signature_stamp_base64'] = get_authorized_signature_stamp_base64(org_id=employee.get('OrgID'))
        org_id = employee.get('OrgID')
        org_name = "Kyro People"
        if org_id:
            from core.dynamodb_service import OrganizationsTable
            org = OrganizationsTable.get_item({'OrgID': org_id})
            if org:
                org_name = org.get('Name', 'Kyro People')
        context['org_name'] = org_name
        try:
            context['joined_date_fmt'] = datetime.datetime.strptime(employee['JoinedDate'], '%Y-%m-%d').strftime('%B %d, %Y')
        except Exception:
            context['joined_date_fmt'] = context['today']
        try:
            context['lwd_fmt'] = datetime.datetime.strptime(resignation['LastWorkingDay'], '%Y-%m-%d').strftime('%B %d, %Y')
        except Exception:
            context['lwd_fmt'] = context['today']
        return context



class GeneratePFLetterView(FeatureRequiredMixin, HRRequiredMixin, TemplateView):
    required_feature = 'resignation_workflow'
    template_name = 'workflows/pf_letter.html'

    def get(self, request, *args, **kwargs):
        emp_id = self.kwargs.get('emp_id')
        from core.dynamodb_service import AssetsTable
        try:
            all_assets = AssetsTable.scan()
            assigned_assets = [a for a in all_assets if a.get('Status') == 'Assigned' and a.get('AssignedTo') == emp_id]
            if assigned_assets:
                messages.error(request, "Cannot generate PF Letter. Employee has outstanding assigned assets.")
                return redirect('resignation_approvals')
        except Exception:
            pass
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        emp_id = self.kwargs.get('emp_id')
        employee = EmployeesTable.get_item({'EmployeeID': emp_id})
        resignation = ResignationsTable.get_item({'EmployeeID': emp_id})
        
        if not employee or not resignation:
            return context
            
        context['employee'] = employee
        context['resignation'] = resignation
        context['today'] = get_local_date().strftime('%B %d, %Y')
        context['logo_base64'] = get_lurnexa_logo_base64()
        context['signature_stamp_base64'] = get_authorized_signature_stamp_base64(org_id=employee.get('OrgID'))
        org_id = employee.get('OrgID')
        org_name = "Kyro People"
        if org_id:
            from core.dynamodb_service import OrganizationsTable
            org = OrganizationsTable.get_item({'OrgID': org_id})
            if org:
                org_name = org.get('Name', 'Kyro People')
        context['org_name'] = org_name
        try:
            context['lwd_fmt'] = datetime.datetime.strptime(resignation['LastWorkingDay'], '%Y-%m-%d').strftime('%B %d, %Y')
        except Exception:
            context['lwd_fmt'] = context['today']
        return context


