"""Automatic clock-out when an employee's shift has ended.

Employees regularly forget to punch out, which leaves attendance records open
forever and breaks payroll / working-hour reports. This module closes any open
record once the employee's shift end time has passed (plus a grace period) and
stamps it as an automatic close so HR can tell it apart from a manual punch.

The shift end time is resolved, in order of precedence:
  1. the shift roster entry scheduled for that employee on that date
  2. the employee's 'Shift' field (Night Shift -> night window)
  3. the organization's office_timings day window

Entry points:
  * ``run_auto_clock_out()`` - used by the ``auto_clock_out`` management
    command (cron), covering every organization.
  * ``maybe_run_auto_clock_out(request)`` - throttled in-request fallback so the
    feature keeps working even if the cron job is not installed.
"""

import datetime

from boto3.dynamodb.conditions import Attr

from core.dynamodb_service import (
    AttendanceTable, EmployeesTable, OrganizationsTable,
    SettingsTable, ShiftRostersTable,
)
from core.utils import get_local_now, send_notification

DEFAULT_TIMINGS = {
    'StartTime': '09:00',
    'EndTime': '18:00',
    'NightStartTime': '22:00',
    'NightEndTime': '06:00',
}

# Minutes to wait after the shift ends before closing the record, so employees
# who are simply a few minutes late punching out still record their own time.
DEFAULT_GRACE_MINUTES = 30

# How far back open records are looked at. Anything older is left to HR.
DEFAULT_LOOKBACK_DAYS = 7

# Throttle for the in-request fallback (per organization).
REQUEST_RUN_INTERVAL_MINUTES = 15


def _parse_time(value, fallback):
    for candidate in (value, fallback):
        if not candidate:
            continue
        for fmt in ('%H:%M', '%H:%M:%S'):
            try:
                return datetime.datetime.strptime(str(candidate).strip(), fmt).time()
            except ValueError:
                continue
    return None


def _parse_date(value):
    try:
        return datetime.datetime.strptime(str(value), '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return None


def _to_int(value, fallback):
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError, AttributeError):
        return fallback


def is_enabled(timings):
    """Auto clock-out is on unless an organization explicitly turns it off."""
    return str(timings.get('AutoClockOutEnabled', True)).lower() not in ('false', '0', 'none', 'off')


def get_grace_minutes(timings):
    return max(0, _to_int(timings.get('AutoClockOutGrace'), DEFAULT_GRACE_MINUTES))


def get_org_timings(org_id):
    timings = SettingsTable.get_item({'SettingKey': 'office_timings'}, org_id=org_id) or {}
    merged = dict(DEFAULT_TIMINGS)
    merged.update({k: v for k, v in timings.items() if v not in (None, '')})
    return merged


def build_roster_lookup(since_date, org_id=None):
    """Map (EmployeeID, RosterDate) -> (start_time, end_time) for rostered shifts.

    Loaded once per run: the roster table is scanned a single time rather than
    once per open attendance record.
    """
    try:
        rosters = ShiftRostersTable.scan(FilterExpression=Attr('RosterDate').gte(since_date))
    except Exception as e:
        print(f"Auto clock-out: error loading shift rosters: {e}")
        return {}

    shift_times_by_org = {}
    lookup = {}
    for roster in rosters:
        roster_org = roster.get('OrgID')
        if org_id and roster_org != org_id:
            continue
        shift_name = roster.get('ShiftName')
        employee_id = roster.get('EmployeeID')
        roster_date = roster.get('RosterDate')
        if not shift_name or not employee_id or not roster_date:
            continue

        if roster_org not in shift_times_by_org:
            shift_times_by_org[roster_org] = _org_shift_times(roster_org)
        times = shift_times_by_org[roster_org].get(shift_name)
        if times:
            lookup[(employee_id, roster_date)] = times
    return lookup


def _org_shift_times(org_id):
    """Map shift name -> (start_time, end_time) from the organization's industry preset."""
    industry_type = 'SOFTWARE_IT'
    try:
        org = OrganizationsTable.get_item({'OrgID': org_id}) if org_id else None
        if org:
            industry_type = org.get('IndustryType', industry_type)
    except Exception:
        pass

    from core.industry_templates import get_industry_profile
    return {
        shift.get('name'): (shift.get('start_time'), shift.get('end_time'))
        for shift in get_industry_profile(industry_type).get('default_shifts', [])
        if shift.get('name')
    }


def resolve_shift_window(record, employee, timings, roster_lookup=None):
    """Return (start_time, end_time) for the shift the record belongs to."""
    rostered = (roster_lookup or {}).get((record.get('EmployeeID'), record.get('RecordDate')))
    if rostered:
        start = _parse_time(rostered[0], DEFAULT_TIMINGS['StartTime'])
        end = _parse_time(rostered[1], DEFAULT_TIMINGS['EndTime'])
        if start and end:
            return start, end

    shift = (employee or {}).get('Shift', 'Day Shift')
    if shift == 'Night Shift':
        start = _parse_time(timings.get('NightStartTime'), DEFAULT_TIMINGS['NightStartTime'])
        end = _parse_time(timings.get('NightEndTime'), DEFAULT_TIMINGS['NightEndTime'])
    else:
        start = _parse_time(timings.get('StartTime'), DEFAULT_TIMINGS['StartTime'])
        end = _parse_time(timings.get('EndTime'), DEFAULT_TIMINGS['EndTime'])
    return start, end


def get_shift_end_datetime(record, employee, timings, roster_lookup=None):
    """Datetime at which the record's shift ends, or None if it cannot be resolved."""
    record_date = _parse_date(record.get('RecordDate'))
    if not record_date:
        return None

    start_time, end_time = resolve_shift_window(record, employee, timings, roster_lookup=roster_lookup)
    if not end_time:
        return None

    shift_end = datetime.datetime.combine(record_date, end_time)
    if start_time and end_time <= start_time:
        # Overnight shift: it ends on the following calendar day.
        shift_end += datetime.timedelta(days=1)

    # Never clock somebody out before they clocked in (late / irregular punches).
    clock_in = _parse_time(record.get('ClockIn'), None)
    if clock_in:
        clock_in_dt = datetime.datetime.combine(record_date, clock_in)
        if clock_in_dt > shift_end:
            shift_end = clock_in_dt

    return shift_end


def close_record(record, shift_end, now):
    """Write the automatic clock-out onto one attendance record."""
    eid = record.get('EmployeeID')
    record_date = record.get('RecordDate')
    clock_out = shift_end.strftime('%H:%M')

    AttendanceTable.update_item(
        Key={'EmployeeID': eid, 'RecordDate': record_date},
        UpdateExpression=(
            "SET ClockOut = :co, AutoClockOut = :auto, AutoClockOutAt = :at, "
            "FaceVerifiedOut = :fv"
        ),
        ExpressionAttributeValues={
            ':co': clock_out,
            ':auto': True,
            ':at': now.isoformat(),
            ':fv': False,
        }
    )

    try:
        from attendance.utils import check_and_credit_compoff
        check_and_credit_compoff(eid, record_date)
    except Exception as e:
        print(f"Auto clock-out: error crediting comp-off for {eid} on {record_date}: {e}")

    try:
        send_notification(
            employee_id=eid,
            title="Auto Clocked Out",
            message=(
                f"You did not clock out on {record_date}. Your shift ended at "
                f"{clock_out}, so the system clocked you out automatically. "
                f"Contact HR if this needs correcting."
            ),
            n_type='Attendance',
            icon='fa-clock',
            color='warning',
            org_id=record.get('OrgID')
        )
    except Exception as e:
        print(f"Auto clock-out: error notifying {eid}: {e}")

    return clock_out


def run_auto_clock_out(org_id=None, now=None, lookback_days=DEFAULT_LOOKBACK_DAYS, dry_run=False):
    """Close every open attendance record whose shift has already ended.

    With ``org_id`` omitted the scan is unscoped, so a cron run covers all
    organizations; inside a request the table service scopes it to the caller's
    organization automatically.

    Returns a list of ``(EmployeeID, RecordDate, ClockOut)`` tuples.
    """
    now = now or get_local_now().replace(tzinfo=None)
    cutoff = (now.date() - datetime.timedelta(days=lookback_days)).isoformat()

    try:
        open_records = AttendanceTable.scan(
            FilterExpression=(
                Attr('RecordDate').gte(cutoff)
                & Attr('ClockIn').exists()
                & (Attr('ClockOut').not_exists() | Attr('ClockOut').eq(None))
            )
        )
    except Exception as e:
        print(f"Auto clock-out: error scanning attendance records: {e}")
        return []

    if org_id:
        open_records = [r for r in open_records if r.get('OrgID') == org_id]

    roster_lookup = build_roster_lookup(cutoff, org_id=org_id) if open_records else {}

    employees = {}
    timings_by_org = {}
    closed = []

    for record in open_records:
        eid = record.get('EmployeeID')
        if not eid or not record.get('ClockIn'):
            continue

        record_org = record.get('OrgID') or org_id
        if record_org not in timings_by_org:
            timings_by_org[record_org] = get_org_timings(record_org)
        timings = timings_by_org[record_org]
        if not is_enabled(timings):
            continue

        if eid not in employees:
            employees[eid] = EmployeesTable.get_item({'EmployeeID': eid}) or {}

        shift_end = get_shift_end_datetime(record, employees[eid], timings, roster_lookup=roster_lookup)
        if not shift_end:
            continue

        if now < shift_end + datetime.timedelta(minutes=get_grace_minutes(timings)):
            continue

        if dry_run:
            closed.append((eid, record.get('RecordDate'), shift_end.strftime('%H:%M')))
            continue

        try:
            clock_out = close_record(record, shift_end, now)
            closed.append((eid, record.get('RecordDate'), clock_out))
        except Exception as e:
            print(f"Auto clock-out: error closing {eid} on {record.get('RecordDate')}: {e}")

    return closed


def maybe_run_auto_clock_out(request):
    """Throttled in-request fallback, so the feature works without a cron job."""
    org_id = getattr(getattr(request, 'user', None), 'org_id', None)
    if not org_id:
        return []

    now = get_local_now().replace(tzinfo=None)
    try:
        marker = SettingsTable.get_item({'SettingKey': 'auto_clockout_state'}, org_id=org_id) or {}
        last_run = marker.get('LastRunAt')
        if last_run:
            try:
                previous = datetime.datetime.fromisoformat(last_run).replace(tzinfo=None)
                if now - previous < datetime.timedelta(minutes=REQUEST_RUN_INTERVAL_MINUTES):
                    return []
            except ValueError:
                pass
        SettingsTable.put_item(
            {'SettingKey': 'auto_clockout_state', 'LastRunAt': now.isoformat()},
            org_id=org_id
        )
    except Exception as e:
        print(f"Auto clock-out: error reading throttle marker: {e}")
        return []

    return run_auto_clock_out(org_id=org_id, now=now)
