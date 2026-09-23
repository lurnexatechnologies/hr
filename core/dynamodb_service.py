import boto3
from django.conf import settings
from botocore.exceptions import ClientError
import logging

logger = logging.getLogger(__name__)

# Tables already warned about unscoped access, so the log is not flooded.
_UNSCOPED_SCAN_WARNED = set()

def get_dynamodb_resource():
    """
    Always returns a fresh DynamoDB resource using current settings.
    This ensures that mock endpoints and credentials (dummy) are respected 
    even in multi-threaded/process environments.
    """
    endpoint = getattr(settings, 'DYNAMODB_ENDPOINT_URL', None)
    region = getattr(settings, 'AWS_DEFAULT_REGION', 'us-east-1')
    key = getattr(settings, 'AWS_ACCESS_KEY_ID', 'dummy')
    secret = getattr(settings, 'AWS_SECRET_ACCESS_KEY', 'dummy')

    if endpoint:
        return boto3.resource(
            'dynamodb',
            endpoint_url=endpoint,
            region_name=region,
            aws_access_key_id=key,
            aws_secret_access_key=secret
        )
    else:
        return boto3.resource('dynamodb', region_name=region)

def is_platform_admin_item(item):
    """Check if a DynamoDB item represents a Platform Admin or Platform Super Admin account."""
    if not item or not isinstance(item, dict):
        return False
    role = (str(item.get('Role') or item.get('role') or '')).strip().upper()
    designation = (str(item.get('Designation') or '')).strip().upper()
    email = (str(item.get('Email') or item.get('email') or '')).strip().lower()
    emp_id = (str(item.get('EmployeeID') or '')).strip().upper()
    
    if role in ['PLATFORM ADMIN', 'PLATFORM SUPER ADMIN', 'PLATFORM_ADMIN']:
        return True
    if designation in ['PLATFORM ADMIN', 'PLATFORM SUPER ADMIN', 'PLATFORM_ADMIN']:
        return True
    if email == 'lurnexasolution@gmail.com':
        return True
    if emp_id == 'LXP-PLAT-001' or emp_id.startswith('LXP-PLAT'):
        return True
    return False

def is_organization_context():
    """Returns True if the current request context belongs to an organization (not Platform Admin)."""
    try:
        from core.middleware import get_current_request
        request = get_current_request()
        if request:
            if hasattr(request, 'user') and getattr(request.user, 'is_authenticated', False):
                user_role = getattr(request.user, 'role', None)
                if user_role == 'Platform Admin':
                    return False
                return True
            if getattr(request, 'org_id', None) or (hasattr(request, 'org') and request.org):
                return True
    except Exception:
        pass
    return False

_KEY_ATTRS = {}  # table name -> key attribute names, filled lazily


class TableService:
    def __init__(self, table_name):
        self.table_name = table_name

    def _get_table(self):
        return get_dynamodb_resource().Table(self.table_name)

    def _execute_with_retry(self, operation):
        try:
            return operation()
        except ClientError as e:
            if e.response.get('Error', {}).get('Code') == 'ResourceNotFoundException':
                logger.warning(f"Table {self.table_name} does not exist. Auto-initializing DynamoDB tables...")
                try:
                    initialize_dynamodb_tables()
                except Exception as init_err:
                    logger.error(f"Error during auto-initialization of tables: {init_err}")
                return operation()
            raise e

    def put_item(self, item):
        from core.utils import convert_floats_to_decimals
        item = convert_floats_to_decimals(item)
        if self.table_name not in ['Lurnexa_Organizations', 'Lurnexa_Subscriptions']:
            org_id = None
            try:
                from core.middleware import get_current_request
                request = get_current_request()
                if request and hasattr(request, 'user') and getattr(request.user, 'is_authenticated', False):
                    if getattr(request.user, 'role', None) != 'Platform Admin':
                        org_id = getattr(request.user, 'org_id', None)
            except Exception:
                pass
            if org_id and 'OrgID' not in item:
                item['OrgID'] = org_id
            # Keys like EmployeeID are shared by every tenant: refuse to overwrite a record
            # that belongs to a different organization
            if org_id:
                existing = self.get_item_unscoped(self._key_of(item))
                if existing and existing.get('OrgID') and existing.get('OrgID') != item.get('OrgID'):
                    logger.error(f"Blocked cross-tenant overwrite in {self.table_name}: key {self._key_of(item)} belongs to {existing.get('OrgID')}")
                    raise ClientError(
                        {'Error': {'Code': 'ConditionalCheckFailedException', 'Message': 'Access Denied: Tenant Isolation Violation'}},
                        'PutItem'
                    )
        return self._execute_with_retry(lambda: self._get_table().put_item(Item=item))

    def _key_of(self, item):
        attrs = _KEY_ATTRS.get(self.table_name)
        if attrs is None:
            attrs = [k['AttributeName'] for k in self._get_table().key_schema]
            _KEY_ATTRS[self.table_name] = attrs
        return {a: item[a] for a in attrs if a in item}

    def get_item_unscoped(self, key):
        """Raw lookup that ignores tenant filtering. Use for global uniqueness checks
        (e.g. is this EmployeeID taken in *any* org?), never to show data to a user."""
        if not key or any(v is None or v == '' for v in key.values()):
            return None
        res = self._execute_with_retry(lambda: self._get_table().get_item(Key=key))
        return res.get('Item') if isinstance(res, dict) else None

    def get_item(self, key):
        if not key or any(v is None or v == '' for v in key.values()):
            return None
        res = self._execute_with_retry(lambda: self._get_table().get_item(Key=key))
        item = res.get('Item') if isinstance(res, dict) else None
        if item and self.table_name not in ['Lurnexa_Users', 'Lurnexa_Organizations', 'Lurnexa_Subscriptions']:
            org_id = None
            is_plat_admin = False
            try:
                from core.middleware import get_current_request
                request = get_current_request()
                if request and hasattr(request, 'user') and getattr(request.user, 'is_authenticated', False):
                    role = getattr(request.user, 'role', None)
                    if role == 'Platform Admin':
                        is_plat_admin = True
                    else:
                        org_id = getattr(request.user, 'org_id', None)
            except Exception:
                pass
            if not is_plat_admin:
                if is_platform_admin_item(item):
                    return None
                if org_id and item.get('OrgID') and item.get('OrgID') != org_id:
                    return None
        return item

    def delete_item(self, key):
        if not key or any(v is None or v == '' for v in key.values()):
            return None
        if self.table_name not in ['Lurnexa_Users', 'Lurnexa_Organizations', 'Lurnexa_Subscriptions']:
            item = self.get_item(key)
            if item is None:
                return None
        return self._execute_with_retry(lambda: self._get_table().delete_item(Key=key))
        
    def update_item(self, **kwargs):
        from core.utils import convert_floats_to_decimals
        if 'ExpressionAttributeValues' in kwargs and kwargs['ExpressionAttributeValues']:
            kwargs['ExpressionAttributeValues'] = convert_floats_to_decimals(kwargs['ExpressionAttributeValues'])
        if self.table_name not in ['Lurnexa_Users', 'Lurnexa_Organizations', 'Lurnexa_Subscriptions']:
            key = kwargs.get('Key')
            if key:
                item = self.get_item(key)
                if item is None:
                    raise ClientError(
                        {'Error': {'Code': 'ConditionalCheckFailedException', 'Message': 'Access Denied: Tenant Isolation Violation'}},
                        'UpdateItem'
                    )
        return self._execute_with_retry(lambda: self._get_table().update_item(**kwargs))

    def _apply_tenant_isolation(self, kwargs):
        if self.table_name in ['Lurnexa_Users', 'Lurnexa_Organizations', 'Lurnexa_Subscriptions']:
            return kwargs

        org_id = None
        try:
            from core.middleware import get_current_request
            request = get_current_request()
            if request and hasattr(request, 'user') and getattr(request.user, 'is_authenticated', False):
                if getattr(request.user, 'role', None) != 'Platform Admin':
                    org_id = getattr(request.user, 'org_id', None)
        except Exception:
            pass

        if not org_id:
            # No request context (management command, cron job, shell). Nothing is
            # filtered here, so the caller sees every tenant's rows. That is how the
            # holiday cron once emailed all organizations about one org's holiday.
            # Warn once per table so the next such caller is visible instead of silent.
            if self.table_name not in _UNSCOPED_SCAN_WARNED:
                _UNSCOPED_SCAN_WARNED.add(self.table_name)
                logger.warning(
                    "Unscoped access to %s: no request context, so no OrgID filter was "
                    "applied and this spans every tenant. Use scan_for_org(table, org_id) "
                    "if this runs outside a request.", self.table_name)
            return kwargs

        if org_id:
            from boto3.dynamodb.conditions import Attr
            org_filter = Attr('OrgID').eq(org_id)
            if 'FilterExpression' not in kwargs:
                kwargs['FilterExpression'] = org_filter
            else:
                expr = kwargs['FilterExpression']
                if isinstance(expr, str):
                    kwargs['FilterExpression'] = f"({expr}) AND OrgID = :autogen_org_id"
                    if 'ExpressionAttributeValues' not in kwargs:
                        kwargs['ExpressionAttributeValues'] = {}
                    kwargs['ExpressionAttributeValues'][':autogen_org_id'] = org_id
                else:
                    kwargs['FilterExpression'] = expr & org_filter
        return kwargs

    def query(self, **kwargs):
        kwargs = self._apply_tenant_isolation(kwargs)
        table = self._get_table()
        limit = kwargs.get('Limit')
        try:
            response = self._execute_with_retry(lambda: table.query(**kwargs))
        except ClientError as e:
            if e.response.get('Error', {}).get('Code') == 'ResourceNotFoundException':
                return []
            raise e
        items = response.get('Items', [])
        
        while 'LastEvaluatedKey' in response:
            if limit and len(items) >= limit:
                break
            kwargs['ExclusiveStartKey'] = response['LastEvaluatedKey']
            if limit:
                kwargs['Limit'] = limit - len(items)
            response = self._execute_with_retry(lambda: table.query(**kwargs))
            items.extend(response.get('Items', []))

        if self.table_name not in ['Lurnexa_Users', 'Lurnexa_Organizations', 'Lurnexa_Subscriptions']:
            if is_organization_context():
                items = [item for item in items if not is_platform_admin_item(item)]
        return items

    def scan(self, **kwargs):
        kwargs = self._apply_tenant_isolation(kwargs)
        table = self._get_table()
        limit = kwargs.get('Limit')
        try:
            response = self._execute_with_retry(lambda: table.scan(**kwargs))
        except ClientError as e:
            if e.response.get('Error', {}).get('Code') == 'ResourceNotFoundException':
                return []
            raise e
        items = response.get('Items', [])
        
        while 'LastEvaluatedKey' in response:
            if limit and len(items) >= limit:
                break
            kwargs['ExclusiveStartKey'] = response['LastEvaluatedKey']
            if limit:
                kwargs['Limit'] = limit - len(items)
            response = self._execute_with_retry(lambda: table.scan(**kwargs))
            items.extend(response.get('Items', []))

        if self.table_name not in ['Lurnexa_Users', 'Lurnexa_Organizations', 'Lurnexa_Subscriptions']:
            if is_organization_context():
                items = [item for item in items if not is_platform_admin_item(item)]
        return items

class OrgSettingsTableService(TableService):
    """Settings are keyed only by SettingKey (e.g. 'office_timings'), which every tenant used to
    share. Store each organization's copy under '<OrgID>::<SettingKey>' instead. Items written
    before this change keep working for the org that wrote them (they carry its OrgID)."""

    SEP = '::'

    def _current_org(self):
        try:
            from core.middleware import get_current_request
            request = get_current_request()
            user = getattr(request, 'user', None) if request else None
            if user is not None and getattr(user, 'is_authenticated', False) and getattr(user, 'role', None) != 'Platform Admin':
                return getattr(user, 'org_id', None)
        except Exception:
            pass
        return None

    def _scoped(self, key, org_id):
        return {'SettingKey': f"{org_id}{self.SEP}{key['SettingKey']}"}

    def get_item(self, key, org_id=None):
        org_id = org_id or self._current_org()
        if not org_id:
            return super().get_item(key)
        item = self.get_item_unscoped(self._scoped(key, org_id))
        if item:
            item['SettingKey'] = key['SettingKey']
            return item
        legacy = self.get_item_unscoped(key)
        if legacy and legacy.get('OrgID') == org_id:
            return legacy
        return None

    def put_item(self, item, org_id=None):
        org_id = org_id or self._current_org()
        if not org_id:
            return super().put_item(item)
        from core.utils import convert_floats_to_decimals
        scoped = convert_floats_to_decimals(dict(item))
        scoped.update(self._scoped(item, org_id))
        scoped['OrgID'] = org_id
        return self._execute_with_retry(lambda: self._get_table().put_item(Item=scoped))

    def delete_item(self, key, org_id=None):
        org_id = org_id or self._current_org()
        if not org_id:
            return super().delete_item(key)
        self._execute_with_retry(lambda: self._get_table().delete_item(Key=self._scoped(key, org_id)))
        legacy = self.get_item_unscoped(key)
        if legacy and legacy.get('OrgID') == org_id:
            self._execute_with_retry(lambda: self._get_table().delete_item(Key=key))


# Pre-defined Table Services
UsersTable = TableService('Lurnexa_Users')
EmployeesTable = TableService('Lurnexa_Employees')
ReportingHierarchyTable = TableService('Lurnexa_ReportingHierarchy')
LeaveRequestsTable = TableService('Lurnexa_LeaveRequests')
AttendanceTable = TableService('Lurnexa_AttendanceRecords')
PayslipsTable = TableService('Lurnexa_Payslips')
ExpensesTable = TableService('Lurnexa_Expenses')
ResignationsTable = TableService('Lurnexa_Resignations')
HolidaysTable = TableService('Lurnexa_Holidays')
PoliciesTable = TableService('Lurnexa_Policies')
OnboardingTokensTable = TableService('Lurnexa_OnboardingTokens')
LoginHistoryTable = TableService('Lurnexa_LoginHistory')
PasswordResetTokensTable = TableService('Lurnexa_PasswordResetTokens')
NotificationsTable = TableService('Lurnexa_Notifications')
SettingsTable = OrgSettingsTableService('Lurnexa_Settings')
WFHRequestsTable = TableService('Lurnexa_WFHRequests')
PFSettingsTable = TableService('Lurnexa_PFSettings')
PFTransactionsTable = TableService('Lurnexa_PFTransactions')
PayrollApprovalsTable = TableService('Lurnexa_PayrollApprovals')
EmployeeLettersTable = TableService('Lurnexa_EmployeeLetters')
AssetsTable = TableService('Lurnexa_Assets')
OKRsTable = TableService('Lurnexa_OKRs')
AssetRequestsTable = TableService('Lurnexa_AssetRequests')
AppraisalCyclesTable = TableService('Lurnexa_AppraisalCycles')
AppraisalsTable = TableService('Lurnexa_Appraisals')
DeviceTokensTable = TableService('Lurnexa_DeviceTokens')
OrganizationsTable = TableService('Lurnexa_Organizations')
SubscriptionsTable = TableService('Lurnexa_Subscriptions')
RolesTable = TableService('Lurnexa_Roles')
DepartmentsTable = TableService('Lurnexa_Departments')
PolicyAcknowledgementsTable = TableService('Lurnexa_PolicyAcknowledgements')
Feedback360Table = TableService('Lurnexa_Feedback360')
FeedbackCyclesTable = TableService('Lurnexa_FeedbackCycles')
FeedbackTemplatesTable = TableService('Lurnexa_FeedbackTemplates')
FeedbackCompetenciesTable = TableService('Lurnexa_FeedbackCompetencies')
FeedbackQuestionsTable = TableService('Lurnexa_FeedbackQuestions')
FeedbackReviewAssignmentsTable = TableService('Lurnexa_FeedbackReviewAssignments')
FeedbackReviewResponsesTable = TableService('Lurnexa_FeedbackReviewResponses')
FeedbackDevelopmentPlansTable = TableService('Lurnexa_FeedbackDevelopmentPlans')
FeedbackAuditLogsTable = TableService('Lurnexa_FeedbackAuditLogs')
SalesLiveLocationTable = TableService('Lurnexa_SalesLiveLocation')
SalesLocationHistoryTable = TableService('Lurnexa_SalesLocationHistory')
ShiftRostersTable = TableService('Lurnexa_ShiftRosters')
ShiftSwapsTable = TableService('Lurnexa_ShiftSwaps')
TicketsTable = TableService('Lurnexa_Tickets')
TicketCommentsTable = TableService('Lurnexa_TicketComments')

def initialize_dynamodb_tables():
    """
    Helper function to create all required DynamoDB tables.
    """
    tables_to_create = [
        {
            'TableName': 'Lurnexa_SalesLiveLocation',
            'KeySchema': [{'AttributeName': 'EmployeeID', 'KeyType': 'HASH'}],
            'AttributeDefinitions': [{'AttributeName': 'EmployeeID', 'AttributeType': 'S'}],
        },
        {
            'TableName': 'Lurnexa_SalesLocationHistory',
            'KeySchema': [{'AttributeName': 'EmployeeID', 'KeyType': 'HASH'}, {'AttributeName': 'Timestamp', 'KeyType': 'RANGE'}],
            'AttributeDefinitions': [
                {'AttributeName': 'EmployeeID', 'AttributeType': 'S'},
                {'AttributeName': 'Timestamp', 'AttributeType': 'S'}
            ],
        },
        {
            'TableName': 'Lurnexa_Roles',
            'KeySchema': [{'AttributeName': 'OrgID', 'KeyType': 'HASH'}, {'AttributeName': 'RoleID', 'KeyType': 'RANGE'}],
            'AttributeDefinitions': [
                {'AttributeName': 'OrgID', 'AttributeType': 'S'},
                {'AttributeName': 'RoleID', 'AttributeType': 'S'}
            ],
        },
        {
            'TableName': 'Lurnexa_Departments',
            'KeySchema': [{'AttributeName': 'OrgID', 'KeyType': 'HASH'}, {'AttributeName': 'DepartmentID', 'KeyType': 'RANGE'}],
            'AttributeDefinitions': [
                {'AttributeName': 'OrgID', 'AttributeType': 'S'},
                {'AttributeName': 'DepartmentID', 'AttributeType': 'S'}
            ],
        },
        {
            'TableName': 'Lurnexa_Organizations',
            'KeySchema': [{'AttributeName': 'OrgID', 'KeyType': 'HASH'}],
            'AttributeDefinitions': [{'AttributeName': 'OrgID', 'AttributeType': 'S'}],
        },
        {
            'TableName': 'Lurnexa_Subscriptions',
            'KeySchema': [{'AttributeName': 'OrgID', 'KeyType': 'HASH'}, {'AttributeName': 'PeriodStart', 'KeyType': 'RANGE'}],
            'AttributeDefinitions': [
                {'AttributeName': 'OrgID', 'AttributeType': 'S'},
                {'AttributeName': 'PeriodStart', 'AttributeType': 'S'}
            ],
        },
        {
            'TableName': 'Lurnexa_Users',
            'KeySchema': [{'AttributeName': 'UserID', 'KeyType': 'HASH'}],
            'AttributeDefinitions': [
                {'AttributeName': 'UserID', 'AttributeType': 'S'},
                {'AttributeName': 'Email', 'AttributeType': 'S'},
                {'AttributeName': 'Role', 'AttributeType': 'S'}
            ],
            'GlobalSecondaryIndexes': [
                {
                    'IndexName': 'EmailIndex',
                    'KeySchema': [{'AttributeName': 'Email', 'KeyType': 'HASH'}],
                    'Projection': {'ProjectionType': 'ALL'}
                },
                {
                    'IndexName': 'RoleIndex',
                    'KeySchema': [{'AttributeName': 'Role', 'KeyType': 'HASH'}],
                    'Projection': {'ProjectionType': 'ALL'}
                }
            ],
        },
        {
            'TableName': 'Lurnexa_Employees',
            'KeySchema': [{'AttributeName': 'EmployeeID', 'KeyType': 'HASH'}],
            'AttributeDefinitions': [{'AttributeName': 'EmployeeID', 'AttributeType': 'S'}],
        },
        {
            'TableName': 'Lurnexa_ReportingHierarchy',
            'KeySchema': [{'AttributeName': 'ManagerID', 'KeyType': 'HASH'}, {'AttributeName': 'EmployeeID', 'KeyType': 'RANGE'}],
            'AttributeDefinitions': [
                {'AttributeName': 'ManagerID', 'AttributeType': 'S'},
                {'AttributeName': 'EmployeeID', 'AttributeType': 'S'}
            ],
        },
        {
            'TableName': 'Lurnexa_LeaveRequests',
            'KeySchema': [{'AttributeName': 'EmployeeID', 'KeyType': 'HASH'}, {'AttributeName': 'LeaveDate', 'KeyType': 'RANGE'}],
            'AttributeDefinitions': [
                {'AttributeName': 'EmployeeID', 'AttributeType': 'S'},
                {'AttributeName': 'LeaveDate', 'AttributeType': 'S'}
            ],
        },
        {
            'TableName': 'Lurnexa_AttendanceRecords',
            'KeySchema': [{'AttributeName': 'EmployeeID', 'KeyType': 'HASH'}, {'AttributeName': 'RecordDate', 'KeyType': 'RANGE'}],
            'AttributeDefinitions': [
                {'AttributeName': 'EmployeeID', 'AttributeType': 'S'},
                {'AttributeName': 'RecordDate', 'AttributeType': 'S'}
            ],
        },
        {
            'TableName': 'Lurnexa_Payslips',
            'KeySchema': [{'AttributeName': 'EmployeeID', 'KeyType': 'HASH'}, {'AttributeName': 'MonthYear', 'KeyType': 'RANGE'}],
            'AttributeDefinitions': [
                {'AttributeName': 'EmployeeID', 'AttributeType': 'S'},
                {'AttributeName': 'MonthYear', 'AttributeType': 'S'}
            ],
        },
        {
            'TableName': 'Lurnexa_Expenses',
            'KeySchema': [{'AttributeName': 'EmployeeID', 'KeyType': 'HASH'}, {'AttributeName': 'RequestID', 'KeyType': 'RANGE'}],
            'AttributeDefinitions': [
                {'AttributeName': 'EmployeeID', 'AttributeType': 'S'},
                {'AttributeName': 'RequestID', 'AttributeType': 'S'}
            ],
        },

        {
            'TableName': 'Lurnexa_Resignations',
            'KeySchema': [{'AttributeName': 'EmployeeID', 'KeyType': 'HASH'}],
            'AttributeDefinitions': [{'AttributeName': 'EmployeeID', 'AttributeType': 'S'}],
        },
        {
            'TableName': 'Lurnexa_Holidays',
            'KeySchema': [{'AttributeName': 'HolidayID', 'KeyType': 'HASH'}],
            'AttributeDefinitions': [{'AttributeName': 'HolidayID', 'AttributeType': 'S'}],
        },
        {
            'TableName': 'Lurnexa_Policies',
            'KeySchema': [{'AttributeName': 'PolicyID', 'KeyType': 'HASH'}],
            'AttributeDefinitions': [{'AttributeName': 'PolicyID', 'AttributeType': 'S'}],
        },
        {
            'TableName': 'Lurnexa_OnboardingTokens',
            'KeySchema': [{'AttributeName': 'Token', 'KeyType': 'HASH'}],
            'AttributeDefinitions': [{'AttributeName': 'Token', 'AttributeType': 'S'}],
        },
        {
            'TableName': 'Lurnexa_LoginHistory',
            'KeySchema': [{'AttributeName': 'UserID', 'KeyType': 'HASH'}, {'AttributeName': 'LoginTime', 'KeyType': 'RANGE'}],
            'AttributeDefinitions': [
                {'AttributeName': 'UserID', 'AttributeType': 'S'},
                {'AttributeName': 'LoginTime', 'AttributeType': 'S'}
            ],
        },
        {
            'TableName': 'Lurnexa_PasswordResetTokens',
            'KeySchema': [{'AttributeName': 'Token', 'KeyType': 'HASH'}],
            'AttributeDefinitions': [
                {'AttributeName': 'Token', 'AttributeType': 'S'},
                {'AttributeName': 'Email', 'AttributeType': 'S'}
            ],
            'GlobalSecondaryIndexes': [
                {
                    'IndexName': 'EmailIndex',
                    'KeySchema': [{'AttributeName': 'Email', 'KeyType': 'HASH'}],
                    'Projection': {'ProjectionType': 'ALL'}
                }
            ],
        },
        {
            'TableName': 'Lurnexa_Notifications',
            'KeySchema': [{'AttributeName': 'EmployeeID', 'KeyType': 'HASH'}, {'AttributeName': 'Timestamp', 'KeyType': 'RANGE'}],
            'AttributeDefinitions': [
                {'AttributeName': 'EmployeeID', 'AttributeType': 'S'},
                {'AttributeName': 'Timestamp', 'AttributeType': 'S'}
            ],
        },
        {
            'TableName': 'Lurnexa_Settings',
            'KeySchema': [{'AttributeName': 'SettingKey', 'KeyType': 'HASH'}],
            'AttributeDefinitions': [{'AttributeName': 'SettingKey', 'AttributeType': 'S'}],
        },
        {
            'TableName': 'Lurnexa_WFHRequests',
            'KeySchema': [{'AttributeName': 'EmployeeID', 'KeyType': 'HASH'}, {'AttributeName': 'RequestID', 'KeyType': 'RANGE'}],
            'AttributeDefinitions': [
                {'AttributeName': 'EmployeeID', 'AttributeType': 'S'},
                {'AttributeName': 'RequestID', 'AttributeType': 'S'}
            ],
        },
        {
            'TableName': 'Lurnexa_PFSettings',
            'KeySchema': [{'AttributeName': 'SettingKey', 'KeyType': 'HASH'}],
            'AttributeDefinitions': [{'AttributeName': 'SettingKey', 'AttributeType': 'S'}],
        },
        {
            'TableName': 'Lurnexa_PFTransactions',
            'KeySchema': [{'AttributeName': 'EmployeeID', 'KeyType': 'HASH'}, {'AttributeName': 'MonthYear', 'KeyType': 'RANGE'}],
            'AttributeDefinitions': [
                {'AttributeName': 'EmployeeID', 'AttributeType': 'S'},
                {'AttributeName': 'MonthYear', 'AttributeType': 'S'}
            ],
        },
        {
            'TableName': 'Lurnexa_PayrollApprovals',
            'KeySchema': [{'AttributeName': 'RequestID', 'KeyType': 'HASH'}],
            'AttributeDefinitions': [{'AttributeName': 'RequestID', 'AttributeType': 'S'}],
        },
        {
            'TableName': 'Lurnexa_EmployeeLetters',
            'KeySchema': [{'AttributeName': 'EmployeeID', 'KeyType': 'HASH'}, {'AttributeName': 'LetterID', 'KeyType': 'RANGE'}],
            'AttributeDefinitions': [
                {'AttributeName': 'EmployeeID', 'AttributeType': 'S'},
                {'AttributeName': 'LetterID', 'AttributeType': 'S'}
            ],
        },
        {
            'TableName': 'Lurnexa_Assets',
            'KeySchema': [{'AttributeName': 'AssetID', 'KeyType': 'HASH'}],
            'AttributeDefinitions': [{'AttributeName': 'AssetID', 'AttributeType': 'S'}],
        },
        {
            'TableName': 'Lurnexa_OKRs',
            'KeySchema': [{'AttributeName': 'EmployeeID', 'KeyType': 'HASH'}, {'AttributeName': 'GoalID', 'KeyType': 'RANGE'}],
            'AttributeDefinitions': [
                {'AttributeName': 'EmployeeID', 'AttributeType': 'S'},
                {'AttributeName': 'GoalID', 'AttributeType': 'S'}
            ],
        },
        {
            'TableName': 'Lurnexa_AssetRequests',
            'KeySchema': [{'AttributeName': 'EmployeeID', 'KeyType': 'HASH'}, {'AttributeName': 'RequestID', 'KeyType': 'RANGE'}],
            'AttributeDefinitions': [
                {'AttributeName': 'EmployeeID', 'AttributeType': 'S'},
                {'AttributeName': 'RequestID', 'AttributeType': 'S'}
            ],
        },
        {
            'TableName': 'Lurnexa_AppraisalCycles',
            'KeySchema': [{'AttributeName': 'CycleID', 'KeyType': 'HASH'}],
            'AttributeDefinitions': [
                {'AttributeName': 'CycleID', 'AttributeType': 'S'}
            ],
        },
        {
            'TableName': 'Lurnexa_Appraisals',
            'KeySchema': [{'AttributeName': 'EmployeeID', 'KeyType': 'HASH'}, {'AttributeName': 'CycleID', 'KeyType': 'RANGE'}],
            'AttributeDefinitions': [
                {'AttributeName': 'EmployeeID', 'AttributeType': 'S'},
                {'AttributeName': 'CycleID', 'AttributeType': 'S'}
            ],
        },
        {
            'TableName': 'Lurnexa_DeviceTokens',
            'KeySchema': [{'AttributeName': 'EmployeeID', 'KeyType': 'HASH'}, {'AttributeName': 'DeviceToken', 'KeyType': 'RANGE'}],
            'AttributeDefinitions': [
                {'AttributeName': 'EmployeeID', 'AttributeType': 'S'},
                {'AttributeName': 'DeviceToken', 'AttributeType': 'S'}
            ],
        },
        {
            'TableName': 'Lurnexa_PolicyAcknowledgements',
            'KeySchema': [{'AttributeName': 'PolicyID', 'KeyType': 'HASH'}, {'AttributeName': 'EmployeeID', 'KeyType': 'RANGE'}],
            'AttributeDefinitions': [
                {'AttributeName': 'PolicyID', 'AttributeType': 'S'},
                {'AttributeName': 'EmployeeID', 'AttributeType': 'S'}
            ],
        },
        {
            'TableName': 'Lurnexa_Feedback360',
            'KeySchema': [{'AttributeName': 'FeedbackID', 'KeyType': 'HASH'}],
            'AttributeDefinitions': [
                {'AttributeName': 'FeedbackID', 'AttributeType': 'S'}
            ],
        },
        {
            'TableName': 'Lurnexa_FeedbackCycles',
            'KeySchema': [{'AttributeName': 'CycleID', 'KeyType': 'HASH'}],
            'AttributeDefinitions': [{'AttributeName': 'CycleID', 'AttributeType': 'S'}],
        },
        {
            'TableName': 'Lurnexa_FeedbackTemplates',
            'KeySchema': [{'AttributeName': 'TemplateID', 'KeyType': 'HASH'}],
            'AttributeDefinitions': [{'AttributeName': 'TemplateID', 'AttributeType': 'S'}],
        },
        {
            'TableName': 'Lurnexa_FeedbackCompetencies',
            'KeySchema': [{'AttributeName': 'CompetencyID', 'KeyType': 'HASH'}],
            'AttributeDefinitions': [{'AttributeName': 'CompetencyID', 'AttributeType': 'S'}],
        },
        {
            'TableName': 'Lurnexa_FeedbackQuestions',
            'KeySchema': [{'AttributeName': 'QuestionID', 'KeyType': 'HASH'}],
            'AttributeDefinitions': [{'AttributeName': 'QuestionID', 'AttributeType': 'S'}],
        },
        {
            'TableName': 'Lurnexa_FeedbackReviewAssignments',
            'KeySchema': [{'AttributeName': 'AssignmentID', 'KeyType': 'HASH'}],
            'AttributeDefinitions': [{'AttributeName': 'AssignmentID', 'AttributeType': 'S'}],
        },
        {
            'TableName': 'Lurnexa_FeedbackReviewResponses',
            'KeySchema': [{'AttributeName': 'ResponseID', 'KeyType': 'HASH'}],
            'AttributeDefinitions': [{'AttributeName': 'ResponseID', 'AttributeType': 'S'}],
        },
        {
            'TableName': 'Lurnexa_FeedbackDevelopmentPlans',
            'KeySchema': [{'AttributeName': 'PlanID', 'KeyType': 'HASH'}],
            'AttributeDefinitions': [{'AttributeName': 'PlanID', 'AttributeType': 'S'}],
        },
        {
            'TableName': 'Lurnexa_FeedbackAuditLogs',
            'KeySchema': [{'AttributeName': 'LogID', 'KeyType': 'HASH'}],
            'AttributeDefinitions': [{'AttributeName': 'LogID', 'AttributeType': 'S'}],
        },
        {
            'TableName': 'Lurnexa_ShiftRosters',
            'KeySchema': [{'AttributeName': 'RosterID', 'KeyType': 'HASH'}],
            'AttributeDefinitions': [{'AttributeName': 'RosterID', 'AttributeType': 'S'}],
        },
        {
            'TableName': 'Lurnexa_ShiftSwaps',
            'KeySchema': [{'AttributeName': 'SwapID', 'KeyType': 'HASH'}],
            'AttributeDefinitions': [{'AttributeName': 'SwapID', 'AttributeType': 'S'}],
        },
        {
            'TableName': 'Lurnexa_Tickets',
            'KeySchema': [{'AttributeName': 'TicketID', 'KeyType': 'HASH'}],
            'AttributeDefinitions': [{'AttributeName': 'TicketID', 'AttributeType': 'S'}],
        },
        {
            'TableName': 'Lurnexa_TicketComments',
            'KeySchema': [{'AttributeName': 'CommentID', 'KeyType': 'HASH'}],
            'AttributeDefinitions': [{'AttributeName': 'CommentID', 'AttributeType': 'S'}],
        }
    ]

    dynamodb = get_dynamodb_resource()
    for table_def in tables_to_create:
        try:
            if getattr(settings, 'DYNAMODB_ENDPOINT_URL', None):
                table_def['BillingMode'] = 'PROVISIONED'
                table_def['ProvisionedThroughput'] = {'ReadCapacityUnits': 5, 'WriteCapacityUnits': 5}
                if 'GlobalSecondaryIndexes' in table_def:
                    for gsi in table_def['GlobalSecondaryIndexes']:
                        gsi['ProvisionedThroughput'] = {'ReadCapacityUnits': 5, 'WriteCapacityUnits': 5}
            else:
                table_def['BillingMode'] = 'PAY_PER_REQUEST'

            client = dynamodb.meta.client
            client.create_table(**table_def)
            print(f"Table {table_def['TableName']} creation requested...")
            # Skip waiter for local dev as it's often instantaneous but can hang
            if not getattr(settings, 'DYNAMODB_ENDPOINT_URL', None):
                client.get_waiter('table_exists').wait(TableName=table_def['TableName'])
            print(f"Table {table_def['TableName']} initialized!")
        except ClientError as e:
            if e.response['Error']['Code'] == 'ResourceInUseException':
                print(f"Table {table_def['TableName']} already exists.")
            else:
                raise e


def scan_for_org(table, org_id, **kwargs):
    """Scan `table` restricted to one organization.

    TableService._apply_tenant_isolation takes the OrgID from the *current request*.
    Management commands, cron jobs and scripts run without a request, so a plain
    table.scan() there returns every tenant's rows - which is how holiday
    reminders once emailed every organization about one org's holiday.

    Use this anywhere there is no request context. Passing a falsy org_id is a
    programming error and raises rather than silently scanning everything.
    """
    if not org_id:
        raise ValueError(
            "scan_for_org requires an org_id; without one the scan would span every tenant"
        )
    from boto3.dynamodb.conditions import Attr
    org_filter = Attr('OrgID').eq(org_id)
    existing = kwargs.get('FilterExpression')
    if existing is None:
        kwargs['FilterExpression'] = org_filter
    elif isinstance(existing, str):
        kwargs['FilterExpression'] = f"({existing}) AND OrgID = :scan_for_org_id"
        kwargs.setdefault('ExpressionAttributeValues', {})[':scan_for_org_id'] = org_id
    else:
        kwargs['FilterExpression'] = existing & org_filter
    return table.scan(**kwargs)


def iter_org_ids():
    """Every organization id, for commands that must fan out tenant by tenant."""
    return [o.get('OrgID') for o in OrganizationsTable.scan() if o.get('OrgID')]

