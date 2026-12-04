from django.shortcuts import render, redirect
from django.core.paginator import Paginator
from django.contrib import messages
from django.views import View
from django.views.generic import TemplateView
from auth_custom.mixins import LoginRequiredMixin, HRRequiredMixin, FeatureRequiredMixin
from core.dynamodb_service import (
    AttendanceTable, EmployeesTable, LeaveRequestsTable, 
    SettingsTable, WFHRequestsTable, ReportingHierarchyTable, UsersTable,
    HolidaysTable
)
from core.utils import send_notification, get_local_now, get_local_date, resolve_workflow_step, get_org_name
import uuid
from boto3.dynamodb.conditions import Key
import datetime
import calendar
import math

def haversine_distance(lat1, lon1, lat2, lon2):
    R = 6371.0  # Earth radius in km
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2)**2
    a = min(1.0, max(0.0, a))
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return R * c * 1000  # distance in meters

class ClockInView(FeatureRequiredMixin, LoginRequiredMixin, View):
    required_feature = 'attendance'
    def post(self, request):
        now = get_local_now()
        today = now.date().isoformat()
        now_time_str = now.strftime("%H:%M")
        eid = request.user.employee_id
        
        # Fetch employee for shift info
        employee = EmployeesTable.get_item({'EmployeeID': eid})
        shift = employee.get('Shift', 'Day Shift')
        
        # 1. Check if user is on leave today
        my_leaves = LeaveRequestsTable.query(KeyConditionExpression=Key('EmployeeID').eq(eid))
        on_leave = False
        for l in my_leaves:
            if l.get('Status') == 'Approved':
                try:
                    if l.get('LeaveDate') and l.get('LeaveDate') <= today <= (l.get('EndDate') or l.get('LeaveDate')):  # EndDate may be absent on single-day/legacy rows
                        on_leave = True
                        break
                except:
                    continue
        
        if on_leave:
            messages.error(request, "Clock-in restricted. You are currently on an approved leave today.")
            return redirect('attendance_history')

        # 2. Check Office Timing Restrictions
        timings = SettingsTable.get_item({'SettingKey': 'office_timings'})
        if timings:
            if shift == 'Night Shift':
                start_time_str = timings.get('NightStartTime', '22:00')
                end_time_str = timings.get('NightEndTime', '06:00')
            else:
                start_time_str = timings.get('StartTime', '09:00')
                end_time_str = timings.get('EndTime', '18:00')
            
            try:
                start_time = datetime.datetime.strptime(start_time_str, "%H:%M").time()
                end_time = datetime.datetime.strptime(end_time_str, "%H:%M").time()
                current_time = now.time()
                
                is_valid = False
                if start_time <= end_time:
                    # Normal shift (Day)
                    if start_time <= current_time <= end_time:
                        is_valid = True
                else:
                    # Overnight shift (Night)
                    if current_time >= start_time or current_time <= end_time:
                        is_valid = True
                
                if not is_valid:
                    messages.error(request, f"Clock-in restricted. Your shift ({shift}) hours are {start_time_str} to {end_time_str}.")
                    return redirect('attendance_history')
            except Exception as e:
                print(f"Error validating timings: {e}")

        # 3. Proceed with Clock-In
        record = AttendanceTable.get_item({'EmployeeID': eid, 'RecordDate': today})
        if record:
            # Clean legacy auto-generated WFH records (09:00 - 18:00 without FaceVerified)
            if record.get('ClockIn') == '09:00' and record.get('ClockOut') == '18:00' and not record.get('FaceVerified'):
                try:
                    AttendanceTable.delete_item({'EmployeeID': eid, 'RecordDate': today})
                    record = None
                except Exception:
                    pass

        if record and record.get('ClockIn'):
            messages.error(request, "Already clocked in today.")
        else:
            # Geofencing & IP Check
            wfh_approved = False
            try:
                all_wfh = WFHRequestsTable.scan()
                for w in all_wfh:
                    if w.get('EmployeeID') == eid and w.get('Status') == 'Approved':
                        w_start = w.get('WFHDate')
                        w_end = w.get('EndDate') or w_start
                        if w_start <= today <= w_end:
                            wfh_approved = True
                            break
            except Exception as e:
                print(f"Error checking WFH requests: {e}")

            user_ip = request.META.get('HTTP_X_FORWARDED_FOR')
            if user_ip:
                user_ip = user_ip.split(',')[0].strip()
            else:
                user_ip = request.META.get('REMOTE_ADDR')

            latitude_str = request.POST.get('latitude')
            longitude_str = request.POST.get('longitude')
            face_verified = request.POST.get('face_verified') == 'true'

            # Face verification required ONLY for WFH employees
            if wfh_approved and not face_verified:
                messages.error(request, "WFH Clock-in restricted: Live face verification failed or was not completed.")
                return redirect('attendance_history')

            # WFH completely bypasses geofence & IP checks
            if not wfh_approved:
                geofence = SettingsTable.get_item({'SettingKey': 'geofencing_settings'})
                if geofence and geofence.get('Enabled', False):
                    # Check IP restriction
                    ip_whitelist = geofence.get('IPWhitelist', '')
                    if ip_whitelist and ip_whitelist.lower() != 'all' and ip_whitelist.lower() != 'none':
                        allowed_ips = [ip.strip() for ip in ip_whitelist.split(',') if ip.strip()]
                        if user_ip not in allowed_ips:
                            messages.error(request, f"Clock-in restricted: Your IP address ({user_ip}) is not whitelisted for office clock-in.")
                            return redirect('attendance_history')

                    # Check Geofencing coordinates
                    def is_invalid_coord(val):
                        if not val:
                            return True
                        v = str(val).strip().lower()
                        return v in ('', 'null', 'undefined', 'nan')

                    if is_invalid_coord(latitude_str) or is_invalid_coord(longitude_str):
                        messages.error(request, "Clock-in restricted: Location coordinates are required. Please allow location permissions in your browser.")
                        return redirect('attendance_history')

                    try:
                        lat1 = float(latitude_str)
                        lon1 = float(longitude_str)
                    except ValueError:
                        messages.error(request, "Clock-in restricted: Invalid coordinates format received from browser.")
                        return redirect('attendance_history')

                    try:
                        lat2 = float(geofence.get('Latitude', '0.0') or '0.0')
                        lon2 = float(geofence.get('Longitude', '0.0') or '0.0')
                        radius = float(geofence.get('Radius', '100') or '100')
                    except ValueError:
                        messages.error(request, "Clock-in restricted: Office geofencing configuration is invalid. Please contact HR.")
                        return redirect('attendance_history')

                    try:
                        dist = haversine_distance(lat1, lon1, lat2, lon2)
                        if dist > radius:
                            messages.error(request, f"Clock-in restricted: You are {round(dist, 1)}m away from the office. Required radius: {radius}m.")
                            return redirect('attendance_history')
                    except Exception as e:
                        messages.error(request, f"Clock-in restricted: Location calculation error: {e}")
                        return redirect('attendance_history')

            item = {
                'EmployeeID': eid,
                'RecordDate': today,
                'ClockIn': now_time_str,
                'ClockOut': None,
                'Status': 'Present',
                'Latitude': latitude_str or None,
                'Longitude': longitude_str or None,
                'IPAddress': user_ip,
                'IsGeofenced': not wfh_approved,
                'FaceVerified': face_verified if wfh_approved else False,
                'IsWFH': wfh_approved
            }
            AttendanceTable.put_item(item)
            msg = f"Clocked in successfully at {now_time_str}."
            if wfh_approved:
                msg += " [Work From Home Mode - Face Verified & Geofence Bypassed]"
            messages.success(request, msg)
            
        return redirect('attendance_history')

class ClockOutView(FeatureRequiredMixin, LoginRequiredMixin, View):
    required_feature = 'attendance'
    def post(self, request):
        now = get_local_now()
        today = now.date().isoformat()
        yesterday = (now.date() - datetime.timedelta(days=1)).isoformat()
        now_time = now.strftime("%H:%M")
        eid = request.user.employee_id

        # Check if user is on WFH today
        wfh_approved = False
        try:
            all_wfh = WFHRequestsTable.scan()
            for w in all_wfh:
                if w.get('EmployeeID') == eid and w.get('Status') == 'Approved':
                    w_start = w.get('WFHDate')
                    w_end = w.get('EndDate') or w_start
                    if w_start <= today <= w_end:
                        wfh_approved = True
                        break
        except Exception as e:
            print(f"Error checking WFH on clock-out: {e}")

        # 1. Check if user is on leave today
        my_leaves = LeaveRequestsTable.query(KeyConditionExpression=Key('EmployeeID').eq(eid))
        on_leave = False
        for l in my_leaves:
            if l.get('Status') == 'Approved':
                try:
                    if l.get('LeaveDate') and l.get('LeaveDate') <= today <= (l.get('EndDate') or l.get('LeaveDate')):  # EndDate may be absent on single-day/legacy rows
                        on_leave = True
                        break
                except:
                    continue
        
        if on_leave:
            messages.error(request, "Clock-out restricted. You are currently on an approved leave today.")
            return redirect('attendance_history')

        # 2. Proceed with Clock-Out
        # For night shift, the record might be from yesterday
        record_today = AttendanceTable.get_item({'EmployeeID': eid, 'RecordDate': today})
        record_yesterday = AttendanceTable.get_item({'EmployeeID': eid, 'RecordDate': yesterday})
        
        target_record = None
        target_date = None
        
        if record_today and not record_today.get('ClockOut'):
            target_record = record_today
            target_date = today
        elif record_yesterday and not record_yesterday.get('ClockOut'):
            # Only consider yesterday's record if it's an open night shift
            employee = EmployeesTable.get_item({'EmployeeID': eid})
            if employee.get('Shift') == 'Night Shift':
                target_record = record_yesterday
                target_date = yesterday
        
        if not target_record:
            if record_today and record_today.get('ClockOut'):
                messages.error(request, "Already clocked out today.")
            else:
                messages.error(request, "You haven't clocked in for an active shift.")
        else:
            face_verified = request.POST.get('face_verified') == 'true'
            # Face verification required ONLY for WFH
            if (target_record.get('IsWFH') or wfh_approved) and not face_verified:
                messages.error(request, "WFH Clock-out restricted: Live face verification failed or was not completed.")
                return redirect('attendance_history')

            AttendanceTable.update_item(
                Key={'EmployeeID': eid, 'RecordDate': target_date},
                UpdateExpression="SET ClockOut = :val, FaceVerifiedOut = :fv",
                ExpressionAttributeValues={':val': now_time, ':fv': face_verified if (target_record.get('IsWFH') or wfh_approved) else False}
            )
            
            # --- Credit Comp-Off if it's a weekend or public holiday ---
            try:
                from attendance.utils import check_and_credit_compoff
                check_and_credit_compoff(eid, target_date)
            except Exception as e:
                print(f"Error checking/crediting compoff on clock-out: {e}")

            messages.success(request, f"Clocked out successfully at {now_time}.")
            
        return redirect('attendance_history')

class AttendanceHistoryView(FeatureRequiredMixin, LoginRequiredMixin, TemplateView):
    required_feature = 'attendance'
    template_name = 'attendance/history.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        # Close any shift that already ended without a clock-out (cron fallback).
        try:
            from attendance.auto_clockout import maybe_run_auto_clock_out
            maybe_run_auto_clock_out(self.request)
        except Exception as e:
            print(f"Error running auto clock-out: {e}")

        local_today = get_local_date()
        today = local_today.isoformat()
        records = AttendanceTable.query(
            KeyConditionExpression=Key('EmployeeID').eq(self.request.user.employee_id)
        )
        # Add hours calculation and dynamic status
        for r in records:
            # Format date directly in Python for reliable template display
            raw_date = r.get('RecordDate')
            r['DisplayDate'] = raw_date # Fallback
            if raw_date:
                for fmt in ('%Y-%m-%d', '%d-%m-%Y'):
                    try:
                        dt = datetime.datetime.strptime(raw_date, fmt)
                        r['DisplayDate'] = dt.strftime('%Y-%m-%d')
                        break
                    except:
                        continue

            # Handle Total Hours
            if r.get('ClockIn') and r.get('ClockOut'):
                try:
                    fmt = "%H:%M"
                    t1 = datetime.datetime.strptime(r['ClockIn'], fmt)
                    t2 = datetime.datetime.strptime(r['ClockOut'], fmt)
                    diff = t2 - t1
                    r['TotalHours'] = round(diff.total_seconds() / 3600, 2)
                except:
                    r['TotalHours'] = 0
            else:
                r['TotalHours'] = "--"
            
            # Handle Status override if currently working
            if r.get('ClockIn') and not r.get('ClockOut') and r.get('RecordDate') == today:
                r['DisplayStatus'] = 'In Progress'
            else:
                r['DisplayStatus'] = r.get('Status', 'Present')

        all_records = sorted(records, key=lambda x: x.get('RecordDate', ''), reverse=True)
        
        paginator = Paginator(all_records, 10)
        page_number = self.request.GET.get('page')
        page_obj = paginator.get_page(page_number)
        
        context['records'] = page_obj
        context['total_count'] = len(all_records)
        
        # Check if on leave
        all_leaves = LeaveRequestsTable.scan()
        on_leave = False
        for l in all_leaves:
            if l.get('EmployeeID') == self.request.user.employee_id and l.get('Status') == 'Approved':
                try:
                    if l.get('LeaveDate') and l.get('LeaveDate') <= today <= (l.get('EndDate') or l.get('LeaveDate')):  # EndDate may be absent on single-day/legacy rows
                        on_leave = True
                        break
                except:
                    continue
        
        # Search in all_records to ensure active card appears on all paginated pages
        today_record = next((r for r in all_records if r.get('RecordDate') == today), None)
        yesterday = (local_today - datetime.timedelta(days=1)).isoformat()
        yesterday_record = next((r for r in all_records if r.get('RecordDate') == yesterday), None)
        
        employee = EmployeesTable.get_item({'EmployeeID': self.request.user.employee_id})
        is_night_shift = employee.get('Shift') == 'Night Shift'

        context['can_clock_in'] = not today_record and not on_leave
        
        active_record = None
        if today_record and not today_record.get('ClockOut'):
            active_record = today_record
        elif is_night_shift and yesterday_record and not yesterday_record.get('ClockOut'):
            active_record = yesterday_record
            
        context['active_record'] = active_record
        context['can_clock_out'] = active_record is not None and not on_leave
        context['today_record'] = today_record
        context['is_on_leave'] = on_leave

        # Formatted dates for template display
        context['active_shift_date'] = None
        if active_record:
            raw = active_record.get('RecordDate')
            if raw:
                for fmt in ('%Y-%m-%d', '%d-%m-%Y'):
                    try:
                        dt = datetime.datetime.strptime(raw, fmt)
                        context['active_shift_date'] = dt.strftime('%Y-%m-%d')
                        break
                    except: continue
                if not context['active_shift_date']:
                    context['active_shift_date'] = raw
        
        context['today_shift_date'] = today_record.get('DisplayDate') if today_record else None

        # --- WFH Requests ---
        wfh_requests = WFHRequestsTable.query(
            KeyConditionExpression=Key('EmployeeID').eq(self.request.user.employee_id)
        )

        # Check if user has an approved WFH request today
        is_wfh_today = False
        try:
            for w in wfh_requests:
                if w.get('Status') == 'Approved':
                    w_start = w.get('WFHDate')
                    w_end = w.get('EndDate') or w_start
                    if w_start <= today <= w_end:
                        is_wfh_today = True
                        break
        except Exception as e:
            print(f"Error checking WFH status for context: {e}")
        context['is_wfh_today'] = is_wfh_today

        # Add formatted strings to WFH requests
        for w in wfh_requests:
            raw_wfh = w.get('WFHDate')
            w['DisplayDate'] = raw_wfh
            if raw_wfh:
                for fmt in ('%Y-%m-%d', '%d-%m-%Y'):
                    try:
                        w['DisplayDate'] = datetime.datetime.strptime(raw_wfh, fmt).strftime('%Y-%m-%d')
                        break
                    except: continue

            raw_end = w.get('EndDate')
            w['DisplayEndDate'] = raw_end
            if raw_end:
                for fmt in ('%Y-%m-%d', '%d-%m-%Y'):
                    try:
                        w['DisplayEndDate'] = datetime.datetime.strptime(raw_end, fmt).strftime('%Y-%m-%d')
                        break
                    except: continue

            raw_req = w.get('RequestDate')
            w['DisplayReqDate'] = raw_req
            if raw_req:
                for fmt in ('%Y-%m-%d', '%d-%m-%Y'):
                    try:
                        w['DisplayReqDate'] = datetime.datetime.strptime(raw_req, fmt).strftime('%Y-%m-%d')
                        break
                    except: continue

        all_wfh_requests = sorted(wfh_requests, key=lambda x: x.get('RequestDate', ''), reverse=True)
        paginator_wfh = Paginator(all_wfh_requests, 10)
        page_wfh = self.request.GET.get('page_wfh')
        
        context['wfh_requests'] = paginator_wfh.get_page(page_wfh)
        context['wfh_count'] = len(all_wfh_requests)
        
        return context

class ApplyWFHView(FeatureRequiredMixin, LoginRequiredMixin, View):
    required_feature = 'wfh_requests'
    def post(self, request):
        start_date = request.POST.get('start_date')
        end_date = request.POST.get('end_date')
        wfh_type = request.POST.get('wfh_type', 'Full Day')
        reason = request.POST.get('reason')
        user_emp_id = request.user.employee_id
        
        if not start_date or not end_date or not reason:
            messages.error(request, "Start Date, End Date, and Reason are required.")
            return redirect('attendance_history')
            
        if end_date < start_date:
            messages.error(request, "End Date cannot be before Start Date.")
            return redirect('attendance_history')

        # Check Super Admin Role WFH Policy Rules
        org_id = getattr(request.user, 'org_id', None)
        user_role = getattr(request.user, 'raw_role', None) or getattr(request.user, 'role', '')
        if org_id:
            org = OrganizationsTable.get_item({'OrgID': org_id})
            if org and org.get('CustomRoles'):
                custom_roles = org.get('CustomRoles', {})
                matched_role = user_role if user_role in custom_roles else getattr(request.user, 'role', '')
                if matched_role in custom_roles:
                    user_role = matched_role
                    role_rule = custom_roles[matched_role]
                    if role_rule.get('wfh_allowed') is False:
                        messages.error(request, f"WFH requests are disabled for your role ('{user_role}') by Super Admin.")
                        return redirect('attendance_history')
                    
                    max_wfh = int(role_rule.get('max_wfh_per_month', 0))
                    cur_month = get_local_date().strftime('%Y-%m')
                    all_my_wfh = WFHRequestsTable.query(
                        KeyConditionExpression=Key('EmployeeID').eq(user_emp_id)
                    )
                    month_wfh_cnt = sum(1 for w in all_my_wfh if w.get('WFHDate', '').startswith(cur_month) and w.get('Status') != 'Rejected')
                    if month_wfh_cnt >= max_wfh:
                        messages.error(request, f"WFH limit reached ({month_wfh_cnt}/{max_wfh} days allowed this month) for role '{user_role}'.")
                        return redirect('attendance_history')
            
        # 1. Check for overlapping WFH requests (Simple check for StartDate overlap)
        existing = WFHRequestsTable.query(
            KeyConditionExpression=Key('EmployeeID').eq(user_emp_id)
        )
        for req in existing:
            if req.get('Status') == 'Rejected': continue
            r_start = req.get('WFHDate')
            r_end = req.get('EndDate') or r_start
            if (start_date <= r_end) and (end_date >= r_start):
                messages.error(request, f"You already have a WFH request overlapping with {start_date} to {end_date}.")
                return redirect('attendance_history')

        # 1a. Check for overlapping Approved Leaves
        all_leaves = LeaveRequestsTable.query(
            KeyConditionExpression=Key('EmployeeID').eq(user_emp_id)
        )
        for l in all_leaves:
            if l.get('Status') == 'Approved':
                l_start = l.get('LeaveDate')
                l_end = l.get('EndDate') or l_start
                if l_start and l_end:
                    if (start_date <= l_end) and (end_date >= l_start):
                        messages.error(request, f"You already have an approved leave from {l_start} to {l_end}.")
                        return redirect('attendance_history')

        # 2. Determine Approval Path
        org_id = getattr(request.user, 'org_id', None)
        user_role = request.user.role
        
        status, approver_id, is_final = resolve_workflow_step(
            employee_id=user_emp_id,
            org_id=org_id,
            current_status=None,
            action='submit',
            request_type='wfh_request'
        )
        if user_role == 'Super admin':
            status = 'Approved'
            approver_id = user_emp_id
        
        req_id = str(uuid.uuid4())
        item = {
            'EmployeeID': user_emp_id,
            'RequestID': req_id,
            'WFHDate': start_date, # Primary date
            'EndDate': end_date,
            'Reason': reason,
            'Status': status,
            'ApproverID': approver_id,
            'RequestDate': get_local_date().isoformat(),
            'OriginalRole': user_role,
            'WFHType': wfh_type
        }
        WFHRequestsTable.put_item(item)
        
        # Notify Approver
        if approver_id:
            emp_name = f"{request.user.first_name} {request.user.last_name}"
            send_notification(
                employee_id=approver_id,
                title="New WFH Request",
                message=f"{emp_name} has applied for WFH on {start_date}.",
                n_type='WFH Request',
                icon='fa-house-laptop',
                color='primary',
                email_subject=f"WFH Request: {emp_name}",
                email_body=f"Hi,\n\n{emp_name} has applied for Work From Home on {start_date}.\nReason: {reason}\n\nPlease review the request in your dashboard.\n\nBest regards,\n{get_org_name(request)} HR Admin"
            )

        messages.success(request, f"WFH request submitted for {start_date}. Status: {status}")
        return redirect('attendance_history')

class HRAttendanceView(FeatureRequiredMixin, HRRequiredMixin, TemplateView):
    required_feature = 'attendance'
    template_name = 'attendance/hr_attendance.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        # Close any shift that already ended without a clock-out (cron fallback).
        try:
            from attendance.auto_clockout import maybe_run_auto_clock_out
            maybe_run_auto_clock_out(self.request)
        except Exception as e:
            print(f"Error running auto clock-out: {e}")

        today_obj = get_local_date()
        today_str = today_obj.isoformat()
        
        # Get selected date or default to today
        view_date = self.request.GET.get('date', '').strip()
        if not view_date:
            view_date = today_str
            
        leave_type_filter = self.request.GET.get('leave_type', '')
        search_query = self.request.GET.get('q', '').strip().lower()
        
        # Prevent viewing future dates
        if view_date > today_str:
            messages.warning(self.request, "Cannot view attendance for future dates.")
            view_date = today_str
            
        # Office Timings for the modal
        timings = SettingsTable.get_item({'SettingKey': 'office_timings'})
        context['office_timings'] = timings or {
            'StartTime': '09:00',
            'EndTime': '18:00',
            'NightStartTime': '22:00',
            'NightEndTime': '06:00'
        }
        from attendance.auto_clockout import get_grace_minutes, is_enabled
        context['auto_clock_out_enabled'] = is_enabled(context['office_timings'])
        context['auto_clock_out_grace'] = get_grace_minutes(context['office_timings'])

        # Geofencing Settings
        geofence = SettingsTable.get_item({'SettingKey': 'geofencing_settings'})
        context['geofence_settings'] = geofence or {
            'Enabled': False,
            'Latitude': '0.0',
            'Longitude': '0.0',
            'Radius': '100',
            'IPWhitelist': 'all'
        }
        
        # 1. Fetch all employees (Excluding Super admin)
        all_users = UsersTable.scan()
        all_emp_raw = EmployeesTable.scan()
        employees = []
        for emp in all_emp_raw:
            user = next((u for u in all_users if u.get('UserID') == emp.get('UserID')), None)
            if user and user.get('Role') == 'Super admin':
                continue
                
            employees.append(emp)
        
        # 2. Fetch attendance records for selected date
        all_attendance = AttendanceTable.scan()
        selected_day_attendance = {r['EmployeeID']: r for r in all_attendance if r.get('RecordDate') == view_date}
        
        # 3. Fetch approved leaves for selected date
        all_leaves = LeaveRequestsTable.scan()
        
        # All available standard leave types for the filter dropdown
        context['leave_types'] = [
            'Casual Leave', 'Sick Leave', 'Earned Leave',
            'Maternity Leave', 'Paternity Leave', 'Marriage Leave', 'Unpaid Leave'
        ]
        context['selected_leave_type'] = leave_type_filter

        selected_day_leaves = {}
        for l in all_leaves:
            if l.get('Status') == 'Approved':
                try:
                    start = l.get('LeaveDate')
                    end = l.get('EndDate')
                    if start <= view_date <= end:
                        selected_day_leaves[l.get('EmployeeID')] = l
                except:
                    continue
        
        present_list = []
        on_leave_list = []
        all_members_list = []
        
        total_workforce = 0
        
        for emp in employees:
            eid = emp['EmployeeID']
            joined_date = emp.get('JoinedDate')
            
            record = selected_day_attendance.get(eid)
            leave_info = selected_day_leaves.get(eid)
            
            # Skip employees who have not joined yet relative to the viewed date
            # UNLESS they actually have a record for this day
            if joined_date and joined_date > view_date and not record and not leave_info:
                continue
                
            lwd_str = emp.get('LastWorkingDate')
            if lwd_str and view_date > lwd_str and not record:
                continue
                
            user = next((u for u in all_users if u.get('UserID') == emp.get('UserID')), None)
            is_user_active = user.get('IsActive', True) if user else True
            if not is_user_active and view_date >= today_str and not record:
                continue
                
            status = emp.get('OnboardingStatus')
            if status == 'Resigned' and view_date >= today_str and not record:
                continue
                
            total_workforce += 1
            
            if search_query:
                fname = emp.get('FirstName', '').lower()
                lname = emp.get('LastName', '').lower()
                eid_str = emp.get('EmployeeID', '').lower()
                full_name = f"{fname} {lname}"
                if search_query not in fname and search_query not in lname and search_query not in eid_str and search_query not in full_name:
                    continue
                
            emp_name = f"{emp.get('FirstName', '')} {emp.get('LastName', '')}"
            
            record = selected_day_attendance.get(eid)
            leave_info = selected_day_leaves.get(eid)
            
            status_data = {
                'id': eid,
                'name': emp_name,
                'shift': emp.get('Shift', 'Day Shift'),
                'clock_in': '--:--',
                'clock_out': '--:--',
                'hours': 0,
                'status': 'Unpaid',
                'leave_type': None
            }

            if record:
                # Calculate hours if clocked out
                hours = 0
                if record.get('ClockIn') and record.get('ClockOut'):
                    try:
                        fmt = "%H:%M"
                        t1 = datetime.datetime.strptime(record['ClockIn'], fmt)
                        t2 = datetime.datetime.strptime(record['ClockOut'], fmt)
                        diff = t2 - t1
                        hours = round(diff.total_seconds() / 3600, 2)
                    except:
                        pass
                
                status_data.update({
                    'clock_in': record.get('ClockIn'),
                    'clock_out': record.get('ClockOut') or '--:--',
                    'auto_clock_out': bool(record.get('AutoClockOut')),
                    'hours': hours,
                    'status': 'Present'
                })
            elif leave_info:
                status_data.update({
                    'status': 'On Leave',
                    'leave_type': leave_info.get('Type', 'Approved Leave')
                })
            else:
                status_data.update({
                    'status': 'On Leave',
                    'leave_type': 'Unpaid Leave'
                })

            # If not filtered out, append to respective lists
            if status_data['status'] == 'Present':
                present_list.append(status_data)
            elif status_data['status'] == 'On Leave':
                if not leave_type_filter:
                    on_leave_list.append(status_data)
                else:
                    lt_db = status_data.get('leave_type', '').lower()
                    lt_query = leave_type_filter.lower()
                    match = False
                    if lt_query == 'sick leave' and ('sick' in lt_db or '(sl)' in lt_db): match = True
                    elif lt_query == 'casual leave' and ('casual' in lt_db or '(cl)' in lt_db): match = True
                    elif lt_query == 'earned leave' and ('earned' in lt_db or '(el)' in lt_db): match = True
                    elif lt_query == 'paid leave' and ('paid' in lt_db or '(pl)' in lt_db): match = True
                    elif lt_query == 'unpaid leave' and ('unpaid' in lt_db or 'lop' in lt_db): match = True
                    elif lt_query.split(' ')[0] in lt_db: match = True
                    
                    if match:
                        on_leave_list.append(status_data)
            
            all_members_list.append(status_data)
        
        # Pagination for HR Attendance Tabs
        paginator_all = Paginator(all_members_list, 10)
        page_all = self.request.GET.get('page_all')
        context['all_members_list'] = paginator_all.get_page(page_all)
        context['all_count'] = len(all_members_list)
        
        paginator_pres = Paginator(present_list, 10)
        page_pres = self.request.GET.get('page_pres')
        context['present_employees'] = paginator_pres.get_page(page_pres)
        context['present_count'] = len(present_list)
        
        paginator_leave = Paginator(on_leave_list, 10)
        page_leave = self.request.GET.get('page_leave')
        context['on_leave_employees'] = paginator_leave.get_page(page_leave)
        context['leave_count'] = len(on_leave_list)
        
        context['employees'] = employees
        context['total_workforce'] = total_workforce
        context['view_date'] = view_date
        context['today_str'] = today_str
        context['is_today'] = view_date == today_str
        context['search_query'] = self.request.GET.get('q', '')
        
        return context

class OfficeTimingSettingsView(FeatureRequiredMixin, HRRequiredMixin, View):
    required_feature = 'attendance'
    def post(self, request):
        start_time = request.POST.get('start_time')
        end_time = request.POST.get('end_time')
        night_start_time = request.POST.get('night_start_time')
        night_end_time = request.POST.get('night_end_time')
        auto_clock_out = request.POST.get('auto_clock_out') == 'on'
        try:
            auto_clock_out_grace = max(0, int(request.POST.get('auto_clock_out_grace') or 30))
        except ValueError:
            auto_clock_out_grace = 30

        SettingsTable.put_item({
            'SettingKey': 'office_timings',
            'StartTime': start_time,
            'EndTime': end_time,
            'NightStartTime': night_start_time,
            'NightEndTime': night_end_time,
            'AutoClockOutEnabled': auto_clock_out,
            'AutoClockOutGrace': str(auto_clock_out_grace),
            'UpdatedAt': get_local_now().isoformat()
        })
        
        messages.success(request, "Office timings updated successfully.")
        return redirect('hr_attendance')

class UpdateGeofencingSettingsView(FeatureRequiredMixin, HRRequiredMixin, View):
    required_feature = 'attendance'
    def post(self, request):
        enabled = request.POST.get('enabled') == 'on'
        latitude = request.POST.get('latitude', '0.0').strip()
        longitude = request.POST.get('longitude', '0.0').strip()
        radius = request.POST.get('radius', '100').strip()
        ip_whitelist = request.POST.get('ip_whitelist', 'all').strip()

        SettingsTable.put_item({
            'SettingKey': 'geofencing_settings',
            'Enabled': enabled,
            'Latitude': latitude,
            'Longitude': longitude,
            'Radius': radius,
            'IPWhitelist': ip_whitelist,
            'UpdatedAt': get_local_now().isoformat()
        })

        messages.success(request, "Geofencing & IP restrictions updated successfully.")
        return redirect('hr_attendance')

from django.http import HttpResponse
import csv

MAX_EXPORT_RANGE_DAYS = 366

def _worked_hours(cin, cout):
    """Hours between HH:MM clock-in and clock-out; a clock-out earlier than the clock-in is an overnight shift."""
    if not cin or not cout or cout == '--:--':
        return 0
    try:
        t1 = datetime.datetime.strptime(cin, "%H:%M")
        t2 = datetime.datetime.strptime(cout, "%H:%M")
    except (ValueError, TypeError):
        return 0
    seconds = (t2 - t1).total_seconds()
    if seconds < 0:
        seconds += 24 * 3600
    return round(seconds / 3600, 2)

def _parse_export_range(request):
    """
    Read the export period from ?month=YYYY-MM or ?from=YYYY-MM-DD&to=YYYY-MM-DD.
    Returns (start_date, end_date, error); the end is clamped to today since later days have no attendance yet.
    """
    month = (request.GET.get('month') or '').strip()
    today = get_local_date()
    try:
        if month:
            start = datetime.datetime.strptime(month, '%Y-%m').date()
            last_day = calendar.monthrange(start.year, start.month)[1]
            end = start.replace(day=last_day)
        else:
            start = datetime.datetime.strptime(request.GET.get('from', ''), '%Y-%m-%d').date()
            end = datetime.datetime.strptime(request.GET.get('to', ''), '%Y-%m-%d').date()
    except ValueError:
        return None, None, "Please choose a valid month or a valid from and to date."

    if end < start:
        return None, None, "The 'To' date cannot be before the 'From' date."
    if start > today:
        return None, None, "The selected period is in the future, so there is no attendance to export yet."
    end = min(end, today)
    if (end - start).days + 1 > MAX_EXPORT_RANGE_DAYS:
        return None, None, f"Please export at most {MAX_EXPORT_RANGE_DAYS} days at a time."
    return start, end, None

def _build_range_attendance(start, end):
    """
    Work out every employee's day-by-day attendance between start and end (inclusive).
    Returns a list of (employee, days, totals) where days is a list of
    (date_str, status, clock_in, clock_out, hours) and totals is the per-employee calculation.
    """
    start_str, end_str = start.isoformat(), end.isoformat()

    all_users = UsersTable.scan()
    super_admin_ids = {u.get('UserID') for u in all_users if u.get('Role') == 'Super admin'}
    employees = []
    for emp in EmployeesTable.scan():
        if emp.get('UserID') in super_admin_ids:
            continue
        # Only people who were on the rolls for at least part of the period
        joined = emp.get('JoinedDate')
        lwd = emp.get('LastWorkingDate')
        if joined and joined > end_str:
            continue
        if lwd and lwd < start_str:
            continue
        employees.append(emp)
    employees.sort(key=lambda e: (f"{e.get('FirstName', '')} {e.get('LastName', '')}".lower(), e.get('EmployeeID', '')))

    records = {}
    for r in AttendanceTable.scan():
        d = r.get('RecordDate')
        if d and start_str <= d <= end_str:
            records[(r.get('EmployeeID'), d)] = r

    holidays = {}
    for h in HolidaysTable.scan():
        d = h.get('HolidayDate')
        if d and start_str <= d <= end_str:
            holidays[d] = h.get('Name') or 'Holiday'

    # (EmployeeID, date) -> (leave type, weight); half days weigh 0.5
    leaves = {}
    for l in LeaveRequestsTable.scan():
        if l.get('Status') != 'Approved':
            continue
        try:
            l_start = datetime.datetime.strptime(l['LeaveDate'], '%Y-%m-%d').date()
            l_end = datetime.datetime.strptime(l.get('EndDate') or l['LeaveDate'], '%Y-%m-%d').date()
        except (KeyError, ValueError, TypeError):
            continue
        l_type = l.get('Type') or l.get('LeaveType') or 'Approved Leave'
        weight = 0.5 if l.get('IsHalfDay') else 1.0
        curr = max(l_start, start)
        while curr <= min(l_end, end):
            key = (l.get('EmployeeID'), curr.isoformat())
            if weight >= leaves.get(key, (None, 0))[1]:
                leaves[key] = (l_type, weight)
            curr += datetime.timedelta(days=1)

    results = []
    for emp in employees:
        eid = emp.get('EmployeeID')
        joined = emp.get('JoinedDate')
        lwd = emp.get('LastWorkingDate')
        totals = {
            'calendar_days': 0, 'working_days': 0, 'present': 0, 'wfh': 0,
            'paid_leave': 0.0, 'unpaid_leave': 0.0, 'holidays': 0, 'weekends': 0,
            'absent': 0.0, 'total_hours': 0.0,
        }
        days = []
        curr = start
        while curr <= end:
            d = curr.isoformat()
            curr += datetime.timedelta(days=1)
            if (joined and d < joined) or (lwd and d > lwd):
                continue
            totals['calendar_days'] += 1

            record = records.get((eid, d))
            cin, cout, hours = '--:--', '--:--', 0
            if record and record.get('ClockIn'):
                cin = record.get('ClockIn')
                cout = record.get('ClockOut') or '--:--'
                hours = _worked_hours(cin, cout)
                totals['total_hours'] += hours

            is_weekend = datetime.date.fromisoformat(d).weekday() >= 5
            if d in holidays:
                totals['holidays'] += 1
                status = f"Holiday: {holidays[d]}" + (" (Worked)" if record else "")
            elif is_weekend:
                totals['weekends'] += 1
                status = "Weekend" + (" (Worked)" if record else "")
            else:
                totals['working_days'] += 1
                leave = leaves.get((eid, d))
                if record and record.get('Status', 'Present') in ('Present', 'WFH'):
                    if record.get('IsWFH') or record.get('Status') == 'WFH':
                        totals['wfh'] += 1
                        status = 'WFH'
                    else:
                        totals['present'] += 1
                        status = 'Present'
                elif leave:
                    l_type, weight = leave
                    if 'Unpaid' in l_type:
                        totals['unpaid_leave'] += weight
                    else:
                        totals['paid_leave'] += weight
                    # The other half of a half-day leave with no clock-in is an absence
                    totals['absent'] += 1.0 - weight
                    status = f"On Leave: {l_type}" + (" (Half Day)" if weight < 1 else "")
                else:
                    totals['absent'] += 1
                    status = record.get('Status') if record and record.get('Status') else 'Absent'
            days.append((d, status, cin, cout, hours))

        attended = totals['present'] + totals['wfh']
        totals['total_hours'] = round(totals['total_hours'], 2)
        totals['avg_hours'] = round(totals['total_hours'] / attended, 2) if attended else 0
        totals['paid_days'] = attended + totals['paid_leave'] + totals['holidays'] + totals['weekends']
        totals['lop_days'] = totals['absent'] + totals['unpaid_leave']
        totals['attendance_pct'] = round(attended / totals['working_days'] * 100, 1) if totals['working_days'] else 0
        results.append((emp, days, totals))
    return results

def _fmt_days(value):
    """Show 3.0 as 3 and 2.5 as 2.5 in the CSV."""
    return int(value) if float(value).is_integer() else value

class DownloadAttendanceReportView(FeatureRequiredMixin, HRRequiredMixin, View):
    required_feature = 'attendance'
    def get(self, request):
        if request.GET.get('month') or request.GET.get('from') or request.GET.get('to'):
            return self._export_range(request)

        target_date = request.GET.get('date')
        export_all = request.GET.get('export') == 'all'
        
        # 1. Fetch data (Excluding Super admin)
        all_users = UsersTable.scan()
        all_emp_raw = EmployeesTable.scan()
        employees = []
        today_str = get_local_date().isoformat()
        ref_date = target_date or today_str
        
        for emp in all_emp_raw:
            user = next((u for u in all_users if u.get('UserID') == emp.get('UserID')), None)
            if user and user.get('Role') == 'Super admin':
                continue
                
            if not export_all:
                joined_date = emp.get('JoinedDate')
                if joined_date and joined_date > ref_date:
                    continue
                    
                lwd_str = emp.get('LastWorkingDate')
                if lwd_str and ref_date > lwd_str:
                    continue
                    
                is_user_active = user.get('IsActive', True) if user else True
                if not is_user_active and ref_date >= today_str:
                    continue
                    
                status = emp.get('OnboardingStatus')
                if status == 'Resigned' and ref_date >= today_str:
                    continue
            else:
                is_user_active = user.get('IsActive', True) if user else True
                if not is_user_active:
                    continue
                status = emp.get('OnboardingStatus')
                if status == 'Resigned':
                    continue
                    
            employees.append(emp)
        all_attendance = AttendanceTable.scan()
        all_leaves = LeaveRequestsTable.scan()
        
        # 2. Prepare Response
        response = HttpResponse(content_type='text/csv')
        filename = f"attendance_report_{target_date}.csv" if target_date else "attendance_full_report.csv"
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        
        writer = csv.writer(response)
        writer.writerow(['Date', 'Employee Name', 'Employee ID', 'Shift', 'Status', 'Clock In', 'Clock Out', 'Total Hours'])
        
        if export_all:
            # Export everything sorted by date
            records = sorted(all_attendance, key=lambda x: x.get('RecordDate', ''), reverse=True)
            emp_map = {e['EmployeeID']: {'name': f"{e.get('FirstName', '')} {e.get('LastName', '')}", 'shift': e.get('Shift', 'Day Shift')} for e in employees}
            
            for r in records:
                eid = r.get('EmployeeID')
                emp_info = emp_map.get(eid, {'name': 'Unknown', 'shift': '--'})
                name = emp_info['name']
                shift = emp_info['shift']
                date = r.get('RecordDate', '--')
                status = r.get('Status', 'Present')
                cin = r.get('ClockIn', '--:--')
                cout = r.get('ClockOut', '--:--')
                
                hours = 0
                if cin and cout and cout != '--:--':
                    try:
                        fmt = "%H:%M"
                        t1 = datetime.datetime.strptime(cin, fmt)
                        t2 = datetime.datetime.strptime(cout, fmt)
                        hours = round((t2 - t1).total_seconds() / 3600, 2)
                    except: pass
                
                writer.writerow([date, name, eid, shift, status, cin, cout, hours])
        else:
            # Export specific day (existing logic improved)
            if not target_date:
                target_date = get_local_date().isoformat()
                
            target_attendance = {r['EmployeeID']: r for r in all_attendance if r.get('RecordDate') == target_date}
            target_leaves = {}
            for l in all_leaves:
                if l.get('Status') == 'Approved':
                    try:
                        start = l.get('LeaveDate')
                        end = l.get('EndDate')
                        if start and end and start <= target_date <= end:
                            target_leaves[l.get('EmployeeID')] = l.get('LeaveType', 'Approved Leave')
                    except: continue

            for emp in employees:
                eid = emp['EmployeeID']
                joined_date = emp.get('JoinedDate')
                
                # Skip if employee hadn't joined yet
                if joined_date and joined_date > target_date:
                    continue
                    
                name = f"{emp.get('FirstName', '')} {emp.get('LastName', '')}"
                record = target_attendance.get(eid)
                
                status = 'On Leave: Unpaid Leave'
                cin = '--:--'
                cout = '--:--'
                hours = 0
                
                if record:
                    status = 'Present'
                    cin = record.get('ClockIn')
                    cout = record.get('ClockOut') or '--:--'
                    if cin and cout != '--:--':
                        try:
                            fmt = "%H:%M"
                            t1 = datetime.datetime.strptime(cin, fmt)
                            t2 = datetime.datetime.strptime(cout, fmt)
                            hours = round((t2 - t1).total_seconds() / 3600, 2)
                        except: pass
                elif eid in target_leaves:
                    status = f"On Leave: {target_leaves[eid]}"
                
                shift = emp.get('Shift', 'Day Shift')
                writer.writerow([target_date, name, eid, shift, status, cin, cout, hours])

        return response

    def _export_range(self, request):
        start, end, error = _parse_export_range(request)
        if error:
            messages.error(request, error)
            return redirect('hr_attendance')

        report = request.GET.get('report', 'summary')
        month = (request.GET.get('month') or '').strip()
        period_label = start.strftime('%B %Y') if month else f"{start.isoformat()} to {end.isoformat()}"
        file_period = month if month else f"{start.isoformat()}_to_{end.isoformat()}"

        response = HttpResponse(content_type='text/csv')
        writer = csv.writer(response)
        results = _build_range_attendance(start, end)

        if report == 'detail':
            response['Content-Disposition'] = f'attachment; filename="attendance_daily_{file_period}.csv"'
            # Same leading columns as the import format, so the file can be re-imported
            writer.writerow(['Date', 'Employee Name', 'Employee ID', 'Shift', 'Status', 'Clock In', 'Clock Out', 'Total Hours'])
            rows = []
            for emp, days, _ in results:
                name = f"{emp.get('FirstName', '')} {emp.get('LastName', '')}".strip()
                shift = emp.get('Shift', 'Day Shift')
                for d, status, cin, cout, hours in days:
                    rows.append([d, name, emp.get('EmployeeID'), shift, status, cin, cout, hours])
            rows.sort(key=lambda row: row[0])
            writer.writerows(rows)
            return response

        response['Content-Disposition'] = f'attachment; filename="attendance_summary_{file_period}.csv"'
        writer.writerow([
            'Period', 'Employee Name', 'Employee ID', 'Department', 'Shift',
            'Calendar Days', 'Working Days', 'Present', 'WFH', 'Paid Leave', 'Unpaid Leave',
            'Holidays', 'Weekends', 'Absent', 'Paid Days', 'LOP Days',
            'Total Hours', 'Avg Hours/Day', 'Attendance %',
        ])
        for emp, _, t in results:
            writer.writerow([
                period_label,
                f"{emp.get('FirstName', '')} {emp.get('LastName', '')}".strip(),
                emp.get('EmployeeID'),
                emp.get('Department', ''),
                emp.get('Shift', 'Day Shift'),
                t['calendar_days'], t['working_days'], t['present'], t['wfh'],
                _fmt_days(t['paid_leave']), _fmt_days(t['unpaid_leave']),
                t['holidays'], t['weekends'], _fmt_days(t['absent']),
                _fmt_days(t['paid_days']), _fmt_days(t['lop_days']),
                t['total_hours'], t['avg_hours'], t['attendance_pct'],
            ])
        return response

class ExportMyAttendanceView(FeatureRequiredMixin, LoginRequiredMixin, View):
    required_feature = 'attendance'
    def get(self, request):
        eid = request.user.employee_id
        records = AttendanceTable.query(
            KeyConditionExpression=Key('EmployeeID').eq(eid)
        )
        records = sorted(records, key=lambda x: x.get('RecordDate', ''), reverse=True)
        
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = f'attachment; filename="my_attendance_{eid}.csv"'
        
        writer = csv.writer(response)
        employee = EmployeesTable.get_item({'EmployeeID': eid})
        shift = employee.get('Shift', 'Day Shift')
        writer.writerow(['Date', 'Shift', 'Status', 'Clock In', 'Clock Out', 'Total Hours'])
        
        for r in records:
            date = r.get('RecordDate', '--')
            status = r.get('Status', 'Present')
            cin = r.get('ClockIn', '--:--')
            cout = r.get('ClockOut', '--:--')
            
            hours = 0
            if cin and cout and cout != '--:--':
                try:
                    fmt = "%H:%M"
                    t1 = datetime.datetime.strptime(cin, fmt)
                    t2 = datetime.datetime.strptime(cout, fmt)
                    hours = round((t2 - t1).total_seconds() / 3600, 2)
                except: pass
            
            writer.writerow([date, shift, status, cin, cout, hours])
            
        return response

class ImportAttendanceView(FeatureRequiredMixin, HRRequiredMixin, View):
    required_feature = 'attendance'
    def post(self, request):
        if 'attendance_file' not in request.FILES:
            messages.error(request, "No file uploaded.")
            return redirect('hr_attendance')
        
        csv_file = request.FILES['attendance_file']
        if not csv_file.name.endswith('.csv'):
            messages.error(request, "Please upload a valid CSV file.")
            return redirect('hr_attendance')

        try:
            decoded_file = csv_file.read().decode('utf-8').splitlines()
            reader = csv.DictReader(decoded_file)
            
            # Normalize headers (strip spaces)
            reader.fieldnames = [f.strip() for f in reader.fieldnames] if reader.fieldnames else []
            
            import_count = 0
            error_count = 0
            skipped_details = []
            
            for index, row in enumerate(reader, start=1):
                try:
                    # Strip spaces from all values
                    clean_row = {k.strip(): v.strip() if v else '' for k, v in row.items()}
                    
                    # Mapping based on user requested columns:
                    # Date, Employee Name, Employee ID, Shift, Status, Clock In, Clock Out
                    
                    raw_date = clean_row.get('Date')
                    eid = clean_row.get('Employee ID') or clean_row.get('EmployeeID')
                    clock_in = clean_row.get('Clock In') or clean_row.get('ClockIn')
                    clock_out = clean_row.get('Clock Out') or clean_row.get('ClockOut')
                    status = clean_row.get('Status', 'Present')

                    if not eid or not raw_date:
                        error_count += 1
                        skipped_details.append(f"Row {index}: Missing Employee ID or Date")
                        continue

                    # Handle Date format: Prioritize YYYY-MM-DD
                    try:
                        # Try YYYY-MM-DD first
                        date_obj = datetime.datetime.strptime(raw_date, '%Y-%m-%d').date()
                        iso_date = date_obj.isoformat()
                    except ValueError:
                        try:
                            # Fallback to DD-MM-YYYY
                            date_obj = datetime.datetime.strptime(raw_date, '%d-%m-%Y').date()
                            iso_date = date_obj.isoformat()
                        except ValueError:
                            error_count += 1
                            skipped_details.append(f"Row {index}: Invalid Date format '{raw_date}'. Use YYYY-MM-DD")
                            continue

                    # Validate if employee exists
                    emp = EmployeesTable.get_item({'EmployeeID': eid})
                    if not emp:
                        error_count += 1
                        skipped_details.append(f"Row {index}: Employee ID {eid} not found in database")
                        continue

                    # Put item into DynamoDB
                    item = {
                        'EmployeeID': eid,
                        'RecordDate': iso_date,
                        'ClockIn': clock_in if clock_in and clock_in != '--:--' else None,
                        'ClockOut': clock_out if clock_out and clock_out != '--:--' else None,
                        'Status': status
                    }
                    AttendanceTable.put_item(item)
                    
                    # Check and credit Comp-Off if it's a weekend or public holiday and status is Present or WFH
                    if status in ['Present', 'WFH']:
                        try:
                            from attendance.utils import check_and_credit_compoff
                            check_and_credit_compoff(eid, iso_date)
                        except Exception as e:
                            print(f"Error checking/crediting compoff on import: {e}")

                    import_count += 1
                except Exception as e:
                    error_count += 1
                    skipped_details.append(f"Row {index}: Unexpected error - {str(e)}")
            
            if import_count > 0:
                messages.success(request, f"Successfully imported {import_count} attendance records.")
            
            if error_count > 0:
                error_msg = f"Skipped {error_count} records. Reasons: " + ", ".join(skipped_details[:5])
                if len(skipped_details) > 5:
                    error_msg += f" ... and {len(skipped_details) - 5} more."
                messages.warning(request, error_msg)
                
        except Exception as e:
            messages.error(request, f"Error processing file: {str(e)}")
            
        return redirect('hr_attendance')


from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from django.http import JsonResponse
import json
from core.dynamodb_service import OrganizationsTable

def _device_api_key(request, data):
    auth_header = request.headers.get('Authorization', '')
    api_key = request.headers.get('X-API-Key')
    if not api_key and auth_header:
        api_key = auth_header.split(' ', 1)[1].strip() if auth_header.startswith(('Bearer ', 'Token ')) else auth_header.strip()
    return api_key or (
        request.GET.get('api_key') or request.GET.get('apiKey') or request.GET.get('token') or
        data.get('api_key') or data.get('token') or data.get('apiKey')
    )


def find_device_org(api_key, device_id=None):
    """Authenticate an attendance device. The API key is the credential; a device serial number
    alone is only accepted for orgs that have not configured an API key (serials are not secret)."""
    import hmac
    all_orgs = OrganizationsTable.scan()
    if api_key:
        for org in all_orgs:
            key = (org.get('BiometricAPIKey') or '').strip()
            if key and hmac.compare_digest(key, str(api_key).strip()):
                return org
        return None
    if device_id:
        for org in all_orgs:
            if (org.get('BiometricDeviceID') or '').strip() == str(device_id).strip() and not (org.get('BiometricAPIKey') or '').strip():
                return org
    return None


@method_decorator(csrf_exempt, name='dispatch')
class BiometricPunchAPIView(View):
    """
    Device-Agnostic Biometric Attendance API.
    Supports push logs from any biometric hardware (ZKTeco, Essl, Hikvision, Matrix, etc.).
    Authenticates via API Key (Header `X-API-Key` or JSON body `api_key` / `token`).
    """

    def get(self, request, *args, **kwargs):
        # Biometric hardware device ping/heartbeat check
        return JsonResponse({
            "status": "online",
            "message": "Biometric Push Endpoint Active. Ready to receive punch logs."
        }, status=200)

    def post(self, request, *args, **kwargs):
        try:
            try:
                data = json.loads(request.body.decode('utf-8'))
            except Exception:
                data = request.POST.dict()

            # 1. Extract credentials from Headers, GET params, or Body payload
            auth_header = request.headers.get('Authorization', '')
            api_key = request.headers.get('X-API-Key')
            if not api_key and auth_header:
                if auth_header.startswith('Bearer ') or auth_header.startswith('Token '):
                    api_key = auth_header.split(' ', 1)[1].strip()
                else:
                    api_key = auth_header.strip()

            if not api_key:
                api_key = (
                    request.GET.get('api_key') or request.GET.get('apiKey') or request.GET.get('token') or
                    data.get('api_key') or data.get('token') or data.get('apiKey')
                )

            device_id = (
                request.headers.get('X-Device-ID') or request.headers.get('X-Serial-Number') or
                request.GET.get('device_id') or request.GET.get('DeviceID') or request.GET.get('sn') or request.GET.get('SN') or
                data.get('device_id') or data.get('DeviceID') or data.get('serial_number') or data.get('sn') or data.get('SN')
            )

            # 2. Find Organization by BiometricAPIKey or BiometricDeviceID
            target_org = find_device_org(api_key, device_id)

            if not target_org:
                return JsonResponse({
                    "status": "error", 
                    "message": "Authentication failed. Invalid API Key or Device ID."
                }, status=401)

            is_enabled = bool(target_org.get('BiometricEnabled')) or str(target_org.get('BiometricEnabled', '')).lower() in ['true', 'on', '1']
            if not is_enabled:
                return JsonResponse({
                    "status": "error",
                    "message": "Biometric integration is disabled for this organization."
                }, status=403)

            org_id = target_org.get('OrgID')

            # 3. Extract punches list (Supports single punch object or array of punches)
            punches = data.get('punches') or data.get('logs') or data.get('data')
            if not punches:
                punches = [data]
            elif not isinstance(punches, list):
                punches = [punches]

            success_count = 0
            errors = []

            for idx, item in enumerate(punches):
                if not isinstance(item, dict):
                    continue

                # Universal ID extraction: employee_id, user_id, badge_id, emp_code, pin
                emp_identifier = (
                    item.get('employee_id') or item.get('EmployeeID') or 
                    item.get('user_id') or item.get('UserID') or 
                    item.get('badge_id') or item.get('emp_code') or item.get('pin')
                )

                if not emp_identifier:
                    errors.append(f"Punch #{idx+1}: Missing employee identifier (employee_id, user_id, badge_id, etc.).")
                    continue

                emp_identifier_str = str(emp_identifier).strip()

                # Find employee in DynamoDB under target organization
                all_employees = EmployeesTable.scan()
                employee = None
                for emp in all_employees:
                    if emp.get('OrgID') == org_id:
                        if (emp.get('EmployeeID') == emp_identifier_str or 
                            emp.get('BiometricID') == emp_identifier_str or 
                            emp.get('EmployeeCode') == emp_identifier_str):
                            employee = emp
                            break

                if not employee:
                    errors.append(f"Punch #{idx+1}: No employee matched identifier '{emp_identifier_str}'.")
                    continue

                eid = employee.get('EmployeeID')

                # Universal Timestamp extraction: timestamp, time, datetime, punch_time
                raw_time = item.get('timestamp') or item.get('time') or item.get('datetime') or item.get('punch_time')
                punch_dt = get_local_now()

                if raw_time:
                    try:
                        raw_time_str = str(raw_time).replace('T', ' ')
                        if len(raw_time_str) >= 19:
                            punch_dt = datetime.datetime.strptime(raw_time_str[:19], "%Y-%m-%d %H:%M:%S")
                        elif len(raw_time_str) >= 10:
                            punch_dt = datetime.datetime.strptime(raw_time_str[:10], "%Y-%m-%d")
                    except Exception:
                        pass

                record_date = punch_dt.strftime("%Y-%m-%d")
                time_str = punch_dt.strftime("%H:%M")

                # Action punch type: punch_type, type, status, in_out
                punch_type = (str(item.get('punch_type') or item.get('type') or item.get('status') or item.get('in_out') or '')).upper()

                # Fetch existing attendance record
                att_record = AttendanceTable.get_item({'EmployeeID': eid, 'RecordDate': record_date}) or {
                    'EmployeeID': eid,
                    'RecordDate': record_date,
                    'ClockIn': None,
                    'ClockOut': None,
                    'Status': 'Present'
                }

                if 'OUT' in punch_type or 'EXIT' in punch_type or '2' in punch_type:
                    att_record['ClockOut'] = time_str
                elif 'IN' in punch_type or 'ENTRY' in punch_type or '1' in punch_type:
                    att_record['ClockIn'] = time_str
                else:
                    # Auto-detect: First punch of day is ClockIn, subsequent punch is ClockOut
                    if not att_record.get('ClockIn'):
                        att_record['ClockIn'] = time_str
                    else:
                        att_record['ClockOut'] = time_str

                att_record['Status'] = 'Present'
                att_record['OrgID'] = org_id  # no logged-in user here, so tag the org explicitly
                att_record['Source'] = 'Biometric'
                att_record['LastBiometricDeviceID'] = device_id or 'API'

                AttendanceTable.put_item(att_record)
                success_count += 1

            return JsonResponse({
                "status": "success",
                "message": f"Processed {success_count} punch record(s) successfully.",
                "success_count": success_count,
                "errors": errors
            }, status=200)

        except Exception as e:
            return JsonResponse({"status": "error", "message": f"Server error processing biometric punch: {str(e)}"}, status=500)


class ShiftRosterView(FeatureRequiredMixin, LoginRequiredMixin, View):
    required_feature = 'shift_roster'

    def get(self, request):
        from core.dynamodb_service import ShiftRostersTable, EmployeesTable
        org_id = getattr(request.user, 'org_id', None)
        
        try:
            rosters = [r for r in ShiftRostersTable.scan() if r.get('OrgID') == org_id]
        except Exception:
            rosters = []

        try:
            employees = [e for e in EmployeesTable.scan() if e.get('OrgID') == org_id]
        except Exception:
            employees = []

        from core.industry_templates import get_industry_profile
        industry_type = getattr(request, 'industry_type', 'SOFTWARE_IT')
        industry_profile = get_industry_profile(industry_type)

        return render(request, 'attendance/shift_roster.html', {
            'rosters': rosters,
            'employees': employees,
            'default_shifts': industry_profile.get('default_shifts', [])
        })

    def post(self, request):
        from core.dynamodb_service import ShiftRostersTable
        org_id = getattr(request.user, 'org_id', None)
        user_role = getattr(request.user, 'role', 'Employee')

        user_perms = getattr(request.user, 'permissions', []) or []
        if user_role not in ['HR ADMIN', 'HR', 'Manager', 'Super admin'] and 'leave_approve' not in user_perms and 'employee_write' not in user_perms:
            messages.error(request, "Permission denied. Only Managers, HR Admins, or authorized staff can schedule shift rosters.")
            return redirect('shift_roster')

        emp_id = request.POST.get('employee_id')
        shift_name = request.POST.get('shift_name')
        roster_date = request.POST.get('roster_date')

        if not emp_id or not shift_name or not roster_date:
            messages.error(request, "Employee, Shift Name, and Roster Date are required.")
            return redirect('shift_roster')

        roster_id = str(uuid.uuid4())
        item = {
            'RosterID': roster_id,
            'OrgID': org_id,
            'EmployeeID': emp_id,
            'ShiftName': shift_name,
            'RosterDate': roster_date,
            'CreatedBy': getattr(request.user, 'employee_id', 'HR'),
            'CreatedAt': get_local_now().isoformat()
        }
        try:
            ShiftRostersTable.put_item(item)
            messages.success(request, f"Shift roster scheduled successfully for {emp_id} on {roster_date}.")
        except Exception as e:
            messages.error(request, f"Error saving shift roster: {e}")

        return redirect('shift_roster')


class ShiftSwapView(FeatureRequiredMixin, LoginRequiredMixin, View):
    required_feature = 'shift_roster'

    def get(self, request):
        from core.dynamodb_service import ShiftSwapsTable, EmployeesTable
        user_emp_id = getattr(request.user, 'employee_id', None)
        org_id = getattr(request.user, 'org_id', None)

        try:
            all_swaps = [s for s in ShiftSwapsTable.scan() if s.get('OrgID') == org_id]
        except Exception:
            all_swaps = []

        my_swaps = [s for s in all_swaps if s.get('RequesterID') == user_emp_id or s.get('TargetID') == user_emp_id]

        try:
            colleagues = [e for e in EmployeesTable.scan() if e.get('OrgID') == org_id and e.get('EmployeeID') != user_emp_id]
        except Exception:
            colleagues = []

        return render(request, 'attendance/shift_swap.html', {
            'my_swaps': my_swaps,
            'all_swaps': all_swaps if getattr(request.user, 'role', '') in ['HR ADMIN', 'Manager'] else [],
            'colleagues': colleagues
        })

    def post(self, request):
        from core.dynamodb_service import ShiftSwapsTable
        user_emp_id = getattr(request.user, 'employee_id', None)
        org_id = getattr(request.user, 'org_id', None)

        target_emp_id = request.POST.get('target_employee_id')
        shift_date = request.POST.get('shift_date')
        reason = request.POST.get('reason', 'Shift swap request')

        if not target_emp_id or not shift_date:
            messages.error(request, "Target colleague and shift date are required.")
            return redirect('shift_swap')

        swap_id = str(uuid.uuid4())
        item = {
            'SwapID': swap_id,
            'OrgID': org_id,
            'RequesterID': user_emp_id,
            'TargetID': target_emp_id,
            'ShiftDate': shift_date,
            'Reason': reason,
            'Status': 'Pending Approval',
            'CreatedAt': get_local_now().isoformat()
        }
        try:
            ShiftSwapsTable.put_item(item)
            messages.success(request, f"Shift swap request submitted to colleague ({target_emp_id}).")
        except Exception as e:
            messages.error(request, f"Error requesting shift swap: {e}")

        return redirect('shift_swap')



@method_decorator(csrf_exempt, name='dispatch')
class SupermarketPOSPunchAPIView(View):
    """
    High-Throughput API Endpoint for Supermarket Cashier POS Terminals & Barcode Badge Scanners.
    Endpoint: /attendance/api/pos-punch/
    """
    def post(self, request):
        try:
            try:
                data = json.loads(request.body.decode('utf-8'))
            except Exception:
                data = request.POST.dict()

            cashier_id = data.get('cashier_employee_id') or data.get('employee_id') or data.get('barcode_id')
            till_id = data.get('till_id') or data.get('pos_terminal_id') or 'POS-01'
            action = (str(data.get('action') or data.get('punch_type') or 'CLOCK_IN')).upper()
            org_id = data.get('org_id')

            # POS terminals must authenticate with the organization's device API key
            target_org = find_device_org(_device_api_key(request, data)) if _device_api_key(request, data) else None
            if not target_org:
                return JsonResponse({"status": "error", "message": "Authentication failed. A valid API key is required."}, status=401)
            from core.features import get_org_features
            if 'supermarket_pos' not in get_org_features(target_org):
                return JsonResponse({"status": "error", "message": "Supermarket POS feature is not enabled for this organization."}, status=403)
            org_id = target_org.get('OrgID')

            if not cashier_id:
                return JsonResponse({"status": "error", "message": "Missing cashier_employee_id or barcode_id"}, status=400)

            # Match employee (only within the authenticated organization)
            employee = EmployeesTable.get_item({'EmployeeID': cashier_id})
            if employee and employee.get('OrgID') != org_id:
                employee = None
            if not employee:
                org_emps = [e for e in EmployeesTable.scan() if e.get('OrgID') == org_id]
                employee = next((e for e in org_emps if e.get('EmployeeID') == cashier_id or (e.get('CustomFields') or {}).get('cashier_till_id') == till_id), None)

            if not employee:
                return JsonResponse({"status": "error", "message": f"Cashier with ID/Till '{cashier_id}' not found."}, status=404)

            eid = employee.get('EmployeeID')
            now = get_local_now()
            today = now.date().isoformat()
            now_time = now.strftime("%H:%M")

            att_record = AttendanceTable.get_item({'EmployeeID': eid, 'RecordDate': today}) or {
                'EmployeeID': eid,
                'RecordDate': today,
                'OrgID': employee.get('OrgID'),
                'ClockIn': None,
                'ClockOut': None,
                'Status': 'Present'
            }

            if 'OUT' in action or 'LOGOUT' in action:
                att_record['ClockOut'] = now_time
            else:
                if not att_record.get('ClockIn'):
                    att_record['ClockIn'] = now_time
                else:
                    att_record['ClockOut'] = now_time

            att_record['Status'] = 'Present'
            att_record['Source'] = 'POS Cashier Kiosk'
            att_record['LastTillID'] = till_id

            AttendanceTable.put_item(att_record)

            return JsonResponse({
                "status": "success",
                "message": f"POS punch recorded for Cashier '{eid}' at Till '{till_id}'.",
                "cashier_id": eid,
                "till_id": till_id,
                "time": now_time
            }, status=200)

        except Exception as e:
            return JsonResponse({"status": "error", "message": f"POS punch failure: {str(e)}"}, status=500)


