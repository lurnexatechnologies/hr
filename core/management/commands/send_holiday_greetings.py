import datetime
from core.utils import get_local_date
from django.core.management.base import BaseCommand
from django.core.mail import send_mail
from django.conf import settings
from core.dynamodb_service import HolidaysTable, EmployeesTable
import threading

class Command(BaseCommand):
    help = 'Sends holiday greetings to all active employees at 12 AM on the day of a holiday.'

    def handle(self, *args, **options):
        today = get_local_date().isoformat()
        
        # 1. Fetch all holidays. Management commands run without a request, so
        # TableService applies no tenant filter - these scans span every
        # organization and must be grouped by org before anything is sent.
        holidays = HolidaysTable.scan()
        todays_holidays = [h for h in holidays if h.get('HolidayDate') == today]

        if not todays_holidays:
            self.stdout.write(self.style.SUCCESS(f"No holiday scheduled for today ({today})."))
            return

        # 2. Fetch all active employees, bucketed by organization
        employees = EmployeesTable.scan()
        active_employees = [e for e in employees if e.get('OnboardingStatus') == 'Approved' and e.get('IsActive', True) != False]
        by_org = {}
        for e in active_employees:
            by_org.setdefault(e.get('OrgID'), []).append(e)

        # 3. Send emails, one org's holiday only to that org's employees
        success_count = 0
        error_count = 0

        recipients = []
        for holiday in todays_holidays:
            h_org = holiday.get('OrgID')
            h_name = holiday.get('Name', 'Holiday')
            org_staff = by_org.get(h_org, [])
            self.stdout.write(self.style.NOTICE(
                f"Today is {h_name} for org={h_org}! Greeting {len(org_staff)} employees..."))
            recipients.extend((emp, h_name) for emp in org_staff)

        for emp, holiday_name in recipients:
            recipient = emp.get('Email')
            if not recipient:
                continue

            emp_name = f"{emp.get('FirstName', '')} {emp.get('LastName', '')}"
            subject = f"Happy {holiday_name}! - Lurnexa HR Admin"
            body = f"Hi {emp_name},\n\nLurnexa wishes you a very happy and joyful {holiday_name}!\n\nEnjoy your day off with your family and friends.\n\nBest regards,\nLurnexa HR Admin"

            try:
                send_mail(
                    subject,
                    body,
                    settings.DEFAULT_FROM_EMAIL,
                    [recipient],
                    fail_silently=False
                )
                success_count += 1
            except Exception as e:
                self.stderr.write(self.style.ERROR(f"Failed to send email to {recipient}: {str(e)}"))
                error_count += 1

        self.stdout.write(self.style.SUCCESS(f"Successfully sent {success_count} holiday greetings. Errors: {error_count}"))
