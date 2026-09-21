from collections import defaultdict

from django.core.management.base import BaseCommand

from core.dynamodb_service import UsersTable, EmployeesTable, OrganizationsTable


class Command(BaseCommand):
    help = (
        "Read-only report of multi-tenant data problems: users whose employee record belongs to a "
        "different organization, emails shared by several accounts, and users without an organization. "
        "Nothing is changed."
    )

    def handle(self, *args, **options):
        # Run outside a request, so the TableService reads are not tenant-filtered
        users = UsersTable.scan()
        employees = {e['EmployeeID']: e for e in EmployeesTable.scan() if e.get('EmployeeID')}
        orgs = {o['OrgID'] for o in OrganizationsTable.scan() if o.get('OrgID')}
        problems = 0

        def platform(u):
            return (u.get('Role') or '').strip().upper() in ('PLATFORM ADMIN', 'PLATFORM SUPER ADMIN')

        self.stdout.write(self.style.MIGRATE_HEADING('Users whose EmployeeID points at another organization'))
        for u in users:
            emp = employees.get(u.get('EmployeeID'))
            if emp and u.get('OrgID') and emp.get('OrgID') and emp['OrgID'] != u['OrgID']:
                problems += 1
                self.stdout.write(f"  {u.get('Email')} (org {u['OrgID']}) -> EmployeeID {u['EmployeeID']} "
                                  f"is {emp.get('FirstName', '')} {emp.get('LastName', '')} of org {emp['OrgID']}")

        self.stdout.write(self.style.MIGRATE_HEADING('Emails used by more than one account'))
        by_email = defaultdict(list)
        for u in users:
            if u.get('Email'):
                by_email[u['Email'].strip().lower()].append(u)
        for email, accounts in by_email.items():
            if len(accounts) > 1:
                problems += 1
                listed = ', '.join(f"{a.get('UserID')} (org {a.get('OrgID')}, {a.get('Role')})" for a in accounts)
                self.stdout.write(f"  {email}: {listed}")

        self.stdout.write(self.style.MIGRATE_HEADING('Users with a missing or unknown organization'))
        for u in users:
            if platform(u):
                continue
            if not u.get('OrgID') or u['OrgID'] not in orgs:
                problems += 1
                self.stdout.write(f"  {u.get('Email')} ({u.get('UserID')}): OrgID={u.get('OrgID')!r}")

        if problems:
            self.stdout.write(self.style.WARNING(f"\n{problems} problem(s) found. Fix them from HR / Platform Admin screens."))
        else:
            self.stdout.write(self.style.SUCCESS('\nNo multi-tenant data problems found.'))
