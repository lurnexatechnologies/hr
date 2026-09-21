import getpass
import os
import re
import time
import uuid

import bcrypt
from boto3.dynamodb.conditions import Key
from django.core.management.base import BaseCommand, CommandError

from core.dynamodb_service import UsersTable, EmployeesTable

PASSWORD_RULE = r'^(?=.*[a-z])(?=.*[A-Z])(?=.*\d)(?=.*[@$!%*#?&])[A-Za-z\d@$!%*#?&]{12,}$'


class Command(BaseCommand):
    help = (
        "Set (or create) the Platform Admin account's password. Reads the password from the "
        "PLATFORM_ADMIN_PASSWORD environment variable, or prompts for it. Signs the admin out everywhere."
    )

    def add_arguments(self, parser):
        parser.add_argument('--email', default=os.getenv('PLATFORM_ADMIN_EMAIL', 'lurnexasolution@gmail.com'))

    def handle(self, *args, **options):
        email = options['email'].strip().lower()
        password = os.getenv('PLATFORM_ADMIN_PASSWORD')
        if not password:
            password = getpass.getpass('New Platform Admin password: ')
            if password != getpass.getpass('Confirm password: '):
                raise CommandError('Passwords do not match.')
        if not re.match(PASSWORD_RULE, password):
            raise CommandError(
                'Password must be at least 12 characters and include upper and lower case letters, '
                'a number and one of @$!%*#?&.'
            )

        hashed = bcrypt.hashpw(password.encode('utf-8')[:72], bcrypt.gensalt()).decode('utf-8')
        users = UsersTable.query(IndexName='EmailIndex', KeyConditionExpression=Key('Email').eq(email))

        if users:
            user_id = users[0]['UserID']
            UsersTable.update_item(
                Key={'UserID': user_id},
                UpdateExpression="SET PasswordHash = :p, IsActive = :a, ActiveSessions = :empty, SessionsInvalidBefore = :now",
                ExpressionAttributeValues={':p': hashed, ':a': True, ':empty': [], ':now': int(time.time())},
            )
            self.stdout.write(self.style.SUCCESS(f'Password updated for {email}; existing sessions were signed out.'))
            return

        user_id = str(uuid.uuid4())
        emp_id = 'LXP-PLAT-001'
        UsersTable.put_item({
            'UserID': user_id,
            'Email': email,
            'Role': 'Platform Admin',
            'PasswordHash': hashed,
            'EmployeeID': emp_id,
            'IsActive': True,
        })
        if not EmployeesTable.get_item({'EmployeeID': emp_id}):
            EmployeesTable.put_item({
                'EmployeeID': emp_id,
                'UserID': user_id,
                'Email': email,
                'FirstName': 'Lurnexa',
                'LastName': 'Technologies',
                'Department': 'Administration',
                'Designation': 'Platform Admin',
            })
        self.stdout.write(self.style.SUCCESS(f'Created Platform Admin {email}.'))
