from .models import DynamoUser, DynamoAnonymousUser
from core.dynamodb_service import UsersTable, EmployeesTable
import logging
import time
import time as _time
import uuid
from django.shortcuts import redirect
from django.contrib import messages
from core.features import PLAN_FEATURES, DEFAULT_PLAN, normalize_plan, get_org_features, is_org_suspended

logger = logging.getLogger(__name__)

# Last copy of each org read successfully: {org_id: (org_data, timestamp)}.
# Production runs several gunicorn workers, and invalidating only reaches the worker
# that saved, so serving from this cache left the other workers on the old settings.
# The org is therefore read on every request, and this copy is used only when that read fails.
_org_cache = {}

def _get_org_cached(org_id):
    """Load the org from DynamoDB, falling back to the last good copy if DynamoDB errors."""
    cached = _org_cache.get(org_id)
    from core.dynamodb_service import OrganizationsTable
    try:
        org = OrganizationsTable.get_item({'OrgID': org_id})
        if org:
            _org_cache[org_id] = (org, _time.time())
            return org
        _org_cache.pop(org_id, None)
    except Exception as e:
        logger.error(f"Error fetching organization details: {e}")
        if cached:
            return cached[0]  # a stale copy beats dropping the user's org context
    return None


def invalidate_org_cache(org_id=None):
    """Drop the fallback copy of an org (or of every org when org_id is None)."""
    if org_id:
        _org_cache.pop(org_id, None)
    else:
        _org_cache.clear()


def _attach_org_context(request, user_data):
    """Load the user's org and set request.org, user.plan, user.features and user.role_policies from it."""
    org_id = request.user.org_id
    org = _get_org_cached(org_id) if org_id else None

    if not org and org_id:
        # Never substitute another tenant's org (e.g. after a transient
        # DynamoDB error); fall through to the default plan below instead
        logger.error(f"Organization {org_id} could not be loaded for user {user_data.get('UserID')}")

    if org:
        request.user.org = org
        request.org = org
        request.user.plan = normalize_plan(org.get('Plan'))
        org_features = get_org_features(org)
        custom_roles = org.get('CustomRoles', {}) or {}
        raw_role = (user_data.get('Role') or getattr(request.user, 'raw_role', '') or getattr(request.user, 'role', '')).strip()
        user_role = getattr(request.user, 'role', '')
        role_upper = (raw_role or user_role).strip().upper()

        # Super Admin always sees every feature enabled for the organization.
        # Other roles also inherit all org_features by default until HR / Super Admin
        # explicitly customizes that role's feature list (FeaturesCustomized=True).
        role_cfg = None
        if isinstance(custom_roles, dict):
            role_cfg = custom_roles.get(raw_role)
            if role_cfg is None and user_role:
                role_cfg = custom_roles.get(user_role)
        if (
            role_upper not in ['SUPER ADMIN', 'SUPERADMIN']
            and isinstance(role_cfg, dict)
            and role_cfg.get('FeaturesCustomized') is True
        ):
            role_feats = role_cfg.get('Features') or []
            effective_feats = set(role_feats) & org_features
        else:
            effective_feats = set(org_features)

        if isinstance(role_cfg, dict):
            request.user.role_policies = role_cfg.get('Policies', [])
        else:
            request.user.role_policies = []

        # Per-user feature overrides set by HR / Super Admin
        if user_data.get('FeaturesCustomized') is True:
            effective_feats = set(user_data.get('FeaturesOverride') or []) & org_features
        else:
            if user_data.get('FeaturesOverride'):
                effective_feats |= (set(user_data.get('FeaturesOverride') or []) & org_features)
            if user_data.get('FeaturesRevoked') and role_upper not in ['SUPER ADMIN', 'SUPERADMIN']:
                effective_feats -= set(user_data.get('FeaturesRevoked') or [])

        request.user.features = list(effective_feats)
    else:
        request.user.plan = DEFAULT_PLAN
        request.user.features = list(PLAN_FEATURES[DEFAULT_PLAN])
        request.user.role_policies = []
    return org


def get_user_permissions(user_data, org):
    """
    Resolves the list of fine-grained permissions for a user.
    """
    role_raw = user_data.get('Role', 'Employee').strip()
    role_upper = role_raw.upper()
    
    # 1. Start with default permissions based on the role
    effective_permissions = set()
    
    if role_upper in ['PLATFORM ADMIN', 'PLATFORM SUPER ADMIN']:
        # Platform admins get everything
        return [
            'payroll_access', 'pf_access', 'historical_payroll_access',
            'employee_write', 'employee_read', 'leave_approve', 'expense_approve'
        ]
    elif role_upper in ['SUPER ADMIN', 'SUPERADMIN']:
        # Super admin gets all tenant privileges except payroll/PF (unless designated)
        effective_permissions.update([
            'employee_write', 'employee_read', 'leave_approve', 'expense_approve', 'historical_payroll_access'
        ])
    elif role_upper in ['HR ADMIN', 'HRADMIN', 'HR']:
        effective_permissions.update(['employee_write', 'employee_read', 'leave_approve', 'expense_approve'])
    elif role_upper == 'MANAGER':
        effective_permissions.update(['employee_read', 'leave_approve'])

    # 2. Check CustomRoles defined in the organization
    custom_roles = {}
    if org and isinstance(org.get('CustomRoles'), dict):
        custom_roles = org.get('CustomRoles', {})

    role_key = role_raw if role_raw in custom_roles else ('HR ADMIN' if role_upper in ['HR ADMIN', 'HRADMIN', 'HR'] and 'HR ADMIN' in custom_roles else None)
    if role_key and role_upper not in ['SUPER ADMIN', 'SUPERADMIN']:
        role_cfg = custom_roles[role_key] or {}
        if role_cfg.get('PermissionsCustomized') is True:
            # Explicit save in Role & Permissions replaces the role's baseline permissions
            effective_permissions = set(role_cfg.get('Permissions') or [])
        else:
            # Default/seeded role entry supplements standard defaults without wiping them
            effective_permissions.update(role_cfg.get('Permissions') or [])

    # 3. Add individual user-specific overrides stored in UserData
    if user_data.get('Permissions'):
        effective_permissions.update(user_data.get('Permissions', []))
    if user_data.get('PermissionsOverride'):
        effective_permissions.update(user_data.get('PermissionsOverride', []))
    if user_data.get('PermissionsRevoked') and role_upper not in ['SUPER ADMIN', 'SUPERADMIN']:
        effective_permissions.difference_update(user_data.get('PermissionsRevoked', []))

    # 4. Check if this specific user is marked as designated Payroll/PF/Historical Payroll Officer on the organization.
    #    - If an officer IS designated on the org, restrict that permission exclusively to them.
    #    - If NO officer is designated, fall back to HR admins AND preserve explicit role/user permission grants.
    user_id = user_data.get('UserID')
    revoked_user_perms = set(user_data.get('PermissionsRevoked') or [])
    if org:
        ADMIN_FALLBACK_ROLES = ['HR ADMIN', 'HRADMIN', 'HR']

        if org.get('PayrollManagerUserID'):
            if org.get('PayrollManagerUserID') == user_id:
                effective_permissions.add('payroll_access')
            elif role_upper not in ['PLATFORM ADMIN', 'PLATFORM SUPER ADMIN']:
                effective_permissions.discard('payroll_access')
        elif role_upper in ADMIN_FALLBACK_ROLES and 'payroll_access' not in revoked_user_perms:
            effective_permissions.add('payroll_access')

        if org.get('PFManagerUserID'):
            if org.get('PFManagerUserID') == user_id:
                effective_permissions.add('pf_access')
            elif role_upper not in ['PLATFORM ADMIN', 'PLATFORM SUPER ADMIN']:
                effective_permissions.discard('pf_access')
        elif role_upper in ADMIN_FALLBACK_ROLES and 'pf_access' not in revoked_user_perms:
            effective_permissions.add('pf_access')

        if org.get('HistoricalPayrollManagerUserID'):
            if org.get('HistoricalPayrollManagerUserID') == user_id or role_upper in ['SUPER ADMIN', 'SUPERADMIN']:
                effective_permissions.add('historical_payroll_access')
            elif role_upper not in ['PLATFORM ADMIN', 'PLATFORM SUPER ADMIN']:
                effective_permissions.discard('historical_payroll_access')

    # Explicitly ensure Super Admin never gets payroll_access or pf_access unless designated
    if role_upper in ['SUPER ADMIN', 'SUPERADMIN']:
        if not org or org.get('PayrollManagerUserID') != user_id:
            effective_permissions.discard('payroll_access')
        if not org or org.get('PFManagerUserID') != user_id:
            effective_permissions.discard('pf_access')
        
    return list(effective_permissions)




class DynamoDBAuthMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    @staticmethod
    def _reject_suspended_org(request):
        """Sign the user out because the platform admin suspended their organization."""
        for key in ('user_id', 'session_token', 'last_activity', 'login_time'):
            request.session.pop(key, None)
        request.user = DynamoAnonymousUser()
        path = request.path
        if path.endswith('/notifications/poll/') or path.endswith('/api/register-device/') or path.endswith('/api/unregister-device/'):
            from django.http import HttpResponse
            return HttpResponse(status=401)
        messages.error(request, "Your organization's access has been suspended. Please contact your administrator.")
        return redirect('login')

    def __call__(self, request):
        user_id = request.session.get('user_id')
        if user_id:
            try:
                user_data = UsersTable.get_item({'UserID': user_id})
                if user_data:
                    role_upper = (user_data.get('Role') or '').strip().upper()
                    session_token = request.session.get('session_token')
                    
                    active_sessions = user_data.get('ActiveSessions', [])
                    valid_tokens = []
                    if isinstance(active_sessions, list) and len(active_sessions) > 0:
                        valid_tokens = [s.get('session_token') for s in active_sessions if isinstance(s, dict) and s.get('session_token')]
                    elif user_data.get('ActiveSessionToken'):
                        valid_tokens = [user_data.get('ActiveSessionToken')]

                    from core.utils import is_mobile_app
                    is_mobile = (
                        request.session.get('is_mobile', False) or 
                        is_mobile_app(request) or 
                        request.COOKIES.get('kyro_mobile_app') == 'true'
                    )

                    # Sessions ended by logout or a password reset must stay dead, even for the
                    # mobile app (whose unknown tokens are otherwise auto-healed below)
                    revoked_tokens = user_data.get('RevokedSessionTokens') or []
                    invalid_before = int(user_data.get('SessionsInvalidBefore') or 0)
                    is_revoked = bool(
                        (session_token and isinstance(revoked_tokens, list) and session_token in revoked_tokens) or
                        (invalid_before and int(request.session.get('login_time') or 0) < invalid_before)
                    )

                    if is_revoked:
                        for key in ('user_id', 'session_token', 'last_activity', 'login_time'):
                            request.session.pop(key, None)
                        request.user = DynamoAnonymousUser()
                    elif valid_tokens and session_token not in valid_tokens:
                        if is_mobile:
                            # MOBILE APP SESSION AUTO-HEALING & PROTECTION
                            # Mobile app sessions are persistent — automatically restore token to DB ActiveSessions
                            try:
                                new_mobile_entry = {
                                    'session_token': session_token,
                                    'device_id': request.COOKIES.get('device_id', str(uuid.uuid4())),
                                    'login_time': int(time.time()),
                                    'last_activity': int(time.time()),
                                    'user_agent': request.META.get('HTTP_USER_AGENT', '')[:150],
                                    'is_mobile': True
                                }
                                if not isinstance(active_sessions, list):
                                    active_sessions = []
                                active_sessions.append(new_mobile_entry)
                                UsersTable._get_table().update_item(
                                    Key={'UserID': user_id},
                                    UpdateExpression="SET ActiveSessions = :sessions",
                                    ExpressionAttributeValues={":sessions": active_sessions}
                                )
                                logger.info(f"Auto-healed mobile session {session_token} for user {user_id}")
                            except Exception as err:
                                logger.error(f"Failed to auto-heal mobile session: {err}")

                            # Maintain active authenticated user object for mobile request
                            emp_id = user_data.get('EmployeeID')
                            emp_data = None
                            if emp_id:
                                emp_data = EmployeesTable.get_item({'EmployeeID': emp_id})
                                if emp_data:
                                    user_data['FirstName'] = emp_data.get('FirstName', '')
                                    user_data['LastName'] = emp_data.get('LastName', '')
                                    user_data['PassportPhoto'] = emp_data.get('PassportPhoto')
                                    user_data['OnboardingStatus'] = emp_data.get('OnboardingStatus', 'Approved')
                                    user_data['RejectionReason'] = emp_data.get('RejectionReason', '')
                            if not user_data.get('OrgID') and emp_data and emp_data.get('OrgID'):
                                user_data['OrgID'] = emp_data.get('OrgID')
                            request.user = DynamoUser(user_data)
                            org = _attach_org_context(request, user_data)
                            if role_upper not in ['PLATFORM ADMIN', 'PLATFORM SUPER ADMIN'] and is_org_suspended(org):
                                return self._reject_suspended_org(request)
                            request.user.permissions = get_user_permissions(user_data, org)
                        else:
                            if 'user_id' in request.session:
                                del request.session['user_id']
                            if 'session_token' in request.session:
                                del request.session['session_token']
                            
                            path = request.path
                            if not (path.endswith('/notifications/poll/') or 
                                    path.endswith('/api/register-device/') or 
                                    path.endswith('/api/unregister-device/')):
                                messages.warning(request, "Your session has been terminated because your account reached the device login limit.")
                                return redirect('login')
                            
                            request.user = DynamoAnonymousUser()
                    else:
                        # optionally fetch employee details to enrich user object
                        emp_id = user_data.get('EmployeeID')
                        emp_data = None
                        if emp_id:
                            emp_data = EmployeesTable.get_item({'EmployeeID': emp_id})
                            # Employee IDs are shared across tenants; never borrow another org's record
                            if emp_data and user_data.get('OrgID') and emp_data.get('OrgID') and emp_data.get('OrgID') != user_data.get('OrgID'):
                                logger.error(f"EmployeeID {emp_id} belongs to org {emp_data.get('OrgID')}, but user {user_id} is in org {user_data.get('OrgID')}")
                                emp_data = None
                            if emp_data:
                                user_data['FirstName'] = emp_data.get('FirstName', '')
                                user_data['LastName'] = emp_data.get('LastName', '')
                                user_data['PassportPhoto'] = emp_data.get('PassportPhoto')
                                user_data['OnboardingStatus'] = emp_data.get('OnboardingStatus', 'Approved')
                                user_data['RejectionReason'] = emp_data.get('RejectionReason', '')

                        # Ensure OrgID resolution
                        if not user_data.get('OrgID') and emp_data and emp_data.get('OrgID'):
                            user_data['OrgID'] = emp_data.get('OrgID')

                        role_upper = (user_data.get('Role') or '').strip().upper()
                        if role_upper not in ['PLATFORM ADMIN', 'PLATFORM SUPER ADMIN'] and not user_data.get('OrgID'):
                            from core.dynamodb_service import OrganizationsTable
                            try:
                                all_orgs = OrganizationsTable.scan()
                                # Only safe for single-tenant legacy data: with several orgs we
                                # can't know which one this user belongs to, so don't guess
                                if len(all_orgs) == 1:
                                    fallback_org = all_orgs[0]
                                    fallback_org_id = fallback_org.get('OrgID')
                                    if fallback_org_id:
                                        user_data['OrgID'] = fallback_org_id
                                        # Auto-persist OrgID to DB for this user
                                        try:
                                            UsersTable._get_table().update_item(
                                                Key={'UserID': user_id},
                                                UpdateExpression="SET OrgID = :oid",
                                                ExpressionAttributeValues={":oid": fallback_org_id}
                                            )
                                            if emp_id:
                                                EmployeesTable._get_table().update_item(
                                                    Key={'EmployeeID': emp_id},
                                                    UpdateExpression="SET OrgID = :oid",
                                                    ExpressionAttributeValues={":oid": fallback_org_id}
                                                )
                                        except Exception as err:
                                            logger.error(f"Failed to auto-update OrgID on DB: {err}")
                            except Exception as err:
                                logger.error(f"Error resolving fallback OrgID: {err}")

                        if role_upper not in ['PLATFORM ADMIN', 'PLATFORM SUPER ADMIN'] and not user_data.get('IsActive', True):
                            if 'user_id' in request.session:
                                del request.session['user_id']
                            messages.error(request, "This profile is deactivated. Please contact HR to reactivate.")
                            request.user = DynamoAnonymousUser()
                        else:
                            request.user = DynamoUser(user_data)

                            # Load organization context
                            org = _attach_org_context(request, user_data)
                            if role_upper not in ['PLATFORM ADMIN', 'PLATFORM SUPER ADMIN'] and is_org_suspended(org):
                                return self._reject_suspended_org(request)

                            # Resolve and assign user permissions
                            request.user.permissions = get_user_permissions(user_data, org)
                            
                            # Update LastActivityTime in the database for non-polling page requests
                            path = request.path
                            if not (path.endswith('/notifications/poll/') or 
                                    path.endswith('/api/register-device/') or 
                                    path.endswith('/api/unregister-device/')):
                                try:
                                    UsersTable.update_item(
                                        Key={'UserID': user_id},
                                        UpdateExpression="SET LastActivityTime = :act_time",
                                        ExpressionAttributeValues={":act_time": int(time.time())}
                                    )
                                except Exception as e:
                                    logger.error(f"Error updating LastActivityTime: {e}")
                else:
                    request.user = DynamoAnonymousUser()
            except Exception as e:
                logger.error(f"Error fetching user from dynamodb: {e}")
                request.user = DynamoAnonymousUser()
        else:
            request.user = DynamoAnonymousUser()
        
        # Enforce Platform Admin route restrictions: they can only access dashboard, organizations, and billing.
        if hasattr(request, 'user') and request.user.is_authenticated and request.user.role == 'Platform Admin':
            from django.urls import resolve, Resolver404
            try:
                match = resolve(request.path_info)
                url_name = match.url_name
            except Resolver404:
                url_name = None

            is_static_or_media = (
                request.path.startswith('/static/') or 
                request.path.startswith('/media/') or 
                request.path_info.startswith('/static/') or 
                request.path_info.startswith('/media/')
            )
            
            allowed_url_names = {
                'login',
                'logout',
                'forgot_password',
                'reset_password',
                'forbidden_403',
                'index',
                'dashboard_redirect',
                'platform_dashboard',
                'platform_org_list',
                'platform_create_org',
                'platform_edit_org',
                'platform_org_workflows',
                'platform_renew_org',
                'platform_create_org_admin',
                'platform_billing',
                'platform_reset_database',
                'billing_invoice_detail',
                'settings',
                'sitemap',
                'robots_txt',
                'favicon',
                'manifest_json',
                'service_worker_js',
                'offline',
            }

            if not is_static_or_media and url_name and url_name not in allowed_url_names:
                return redirect('forbidden_403')

        response = self.get_response(request)
        
        # Prevent caching of all pages to secure browser history (Back/Forward)
        # This ensures that 'Back' clicks always hit the server to trigger session checks.
        response['Cache-Control'] = 'no-cache, no-store, must-revalidate, max-age=0'
        response['Pragma'] = 'no-cache'
        response['Expires'] = '0'
            
        return response


class SessionTimeoutMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if hasattr(request, 'user') and request.user.is_authenticated:
            from core.utils import is_mobile_app
            is_mobile = (
                request.session.get('is_mobile', False) or 
                is_mobile_app(request) or 
                request.COOKIES.get('kyro_mobile_app') == 'true'
            )
            if is_mobile:
                # A session that wasn't recognised as the mobile app at login (e.g. the WebView
                # User-Agent didn't match) got the 14-day web expiry. Upgrade it to the permanent
                # mobile login as soon as we know it's the app.
                if not request.session.get('is_mobile'):
                    from django.conf import settings
                    request.session['is_mobile'] = True
                    request.session.set_expiry(settings.MOBILE_SESSION_AGE)
            else:
                # Skip checking for programmatic background/polling requests and explicit logouts
                path = request.path
                if not (path.endswith('/notifications/poll/') or 
                        path.endswith('/api/register-device/') or 
                        path.endswith('/api/unregister-device/') or
                        '/logout/' in path or
                        '/login/' in path or
                        path.startswith('/auth/')):
                    
                    last_activity = request.session.get('last_activity')
                    now = time.time()
                    TIMEOUT_SECONDS = 3600  # 1 hour
                    
                    if last_activity:
                        elapsed = now - last_activity
                        if elapsed > TIMEOUT_SECONDS:
                            user_id = request.session.get('user_id')
                            curr_token = request.session.get('session_token')
                            if user_id:
                                try:
                                    u_item = UsersTable.get_item({'UserID': user_id})
                                    if u_item:
                                        a_sessions = u_item.get('ActiveSessions', [])
                                        if isinstance(a_sessions, list):
                                            updated_sessions = [s for s in a_sessions if isinstance(s, dict) and s.get('session_token') != curr_token]
                                            UsersTable.update_item(
                                                Key={'UserID': user_id},
                                                UpdateExpression="SET ActiveSessions = :sessions",
                                                ExpressionAttributeValues={":sessions": updated_sessions}
                                            )
                                except Exception as e:
                                    logger.error(f"Error clearing active session on timeout: {e}")
                            
                            # Flush all session auth keys
                            request.session.pop('user_id', None)
                            request.session.pop('session_token', None)
                            request.session.pop('last_activity', None)
                            
                            messages.warning(request, "Your session has expired due to inactivity. Please log in again.")
                            return redirect('login')
                    
                    request.session['last_activity'] = now
                
        response = self.get_response(request)
        return response


class PolicyAcknowledgmentMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if hasattr(request, 'user') and request.user.is_authenticated:
            user = request.user
            role = (getattr(user, 'role', '') or '').strip().upper()
            
            # Super admin and Platform Admin are exempt
            if role not in ['SUPER ADMIN', 'SUPERADMIN', 'PLATFORM ADMIN', 'PLATFORM SUPER ADMIN']:
                from django.urls import resolve, Resolver404
                try:
                    match = resolve(request.path_info)
                    url_name = match.url_name
                except Resolver404:
                    url_name = None

                path = request.path
                is_static_or_media = (
                    path.startswith('/static/') or 
                    path.startswith('/media/') or 
                    path.startswith('/sitemap.xml') or 
                    path.startswith('/robots.txt') or 
                    path.startswith('/favicon.ico') or 
                    path.startswith('/manifest.json') or 
                    path.startswith('/service-worker.js')
                )

                allowed_url_names = {
                    'policies',
                    'add_policy',
                    'edit_policy',
                    'delete_policy',
                    'approve_policy',
                    'reject_policy',
                    'acknowledge_policy',
                    'notification_poll',
                    'register_device',
                    'unregister_device',
                    'login',
                    'logout',
                    'forgot_password',
                    'reset_password',
                    'hr_dashboard',
                    'manager_dashboard',
                    'employee_dashboard',
                    'index',
                    'dashboard_redirect',
                    'offline',
                    'forbidden_403',
                }

                if not is_static_or_media and url_name and url_name not in allowed_url_names:
                    try:
                        from core.dynamodb_service import PoliciesTable, PolicyAcknowledgementsTable
                        
                        # Fetch all approved policies for this organization
                        all_policies = PoliciesTable.scan(
                            FilterExpression="OrgID = :oid AND ApprovalStatus = :status",
                            ExpressionAttributeValues={':oid': user.org_id, ':status': 'Approved'}
                        )
                        
                        if all_policies:
                            emp_id = getattr(user, 'employee_id', None) or user.user_id
                            
                            # Fetch all acknowledgments by this employee
                            user_acks = PolicyAcknowledgementsTable.scan(
                                FilterExpression="EmployeeID = :eid AND OrgID = :oid",
                                ExpressionAttributeValues={':eid': emp_id, ':oid': user.org_id}
                            )
                            
                            acked_policy_ids = {ack.get('PolicyID') for ack in user_acks if ack.get('PolicyID')}
                            
                            # Check if there is any policy not yet acknowledged
                            pending_policies = [p for p in all_policies if p.get('PolicyID') not in acked_policy_ids]
                            
                            if pending_policies:
                                from django.shortcuts import render
                                return render(request, 'core/please_acknowledge.html', {
                                    'pending_policies': pending_policies
                                })
                    except Exception as e:
                        logger.error(f"Error checking pending policies in middleware: {e}")

        response = self.get_response(request)
        return response


