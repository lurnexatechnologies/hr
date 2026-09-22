from django.core.management.base import BaseCommand
import datetime
from core.dynamodb_service import HolidaysTable, EmployeesTable
from core.utils import send_notification, get_local_date, get_org_name

class Command(BaseCommand):
    help = 'Send notifications to all employees about upcoming holidays (runs daily)'

    def handle(self, *args, **options):
        # We check for holidays occurring tomorrow
        tomorrow_date = get_local_date() + datetime.timedelta(days=1)
        tomorrow_str = tomorrow_date.isoformat()
        
        self.stdout.write(f"Checking for holidays on {tomorrow_str}...")
        
        holidays = HolidaysTable.scan()
        tomorrow_holidays = [h for h in holidays if h.get('HolidayDate') == tomorrow_str]
        
        if not tomorrow_holidays:
            self.stdout.write("No holidays tomorrow. Skipping reminders.")
            return

        all_employees = EmployeesTable.scan()

        # Management commands run without a request, so TableService applies no
        # tenant filter and the scans above span every organization. Group the
        # recipients by org so one tenant's holiday is never announced to another.
        by_org = {}
        for emp in all_employees:
            by_org.setdefault(emp.get('OrgID'), []).append(emp)

        for holiday in tomorrow_holidays:
            h_name = holiday.get('Name', 'Holiday')
            h_type = holiday.get('Type', 'National')
            h_org = holiday.get('OrgID')
            recipients = by_org.get(h_org, [])

            self.stdout.write(f"Found Holiday: {h_name} (org={h_org}). Sending reminders to {len(recipients)} employees...")

            for emp in recipients:
                emp_id = emp.get('EmployeeID')
                if not emp_id:
                    continue
                    
                emp_first_name = emp.get('FirstName', 'Team Member')
                org_name = get_org_name(org_id=emp.get('OrgID'))
                
                # Send both In-App and Email notifications
                send_notification(
                    employee_id=emp_id,
                    title="Upcoming Holiday! 🏖️",
                    message=f"Reminder: Tomorrow ({tomorrow_str}) is a {h_type} Holiday for '{h_name}'. Enjoy your day off!",
                    n_type='Holiday',
                    icon='fa-umbrella-beach',
                    color='primary',
                    email_subject=f"Upcoming Holiday Reminder: {h_name}",
                    email_body=f"Hi {emp_first_name},\n\nJust a friendly reminder that tomorrow, {tomorrow_str}, is a scheduled holiday for '{h_name}'.\n\nThe office will be closed. We wish you a wonderful and relaxing day off!\n\nBest regards,\n{org_name} HR Admin"
                )
        
        self.stdout.write(self.style.SUCCESS(f'Successfully sent holiday reminders for {len(tomorrow_holidays)} holidays.'))
