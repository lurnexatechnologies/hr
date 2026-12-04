from django.shortcuts import redirect, render
from django.contrib import messages

class FeatureRequiredMixin:
    required_feature = None

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect('login')
        if getattr(request.user, 'role', '') == 'Platform Admin':
            return super().dispatch(request, *args, **kwargs)
        if self.required_feature:
            from core.features import user_has_feature
            if not user_has_feature(request.user, self.required_feature):
                from core.features import FEATURE_REGISTRY
                return render(request, 'errors/feature_locked.html', {
                    'feature_name': FEATURE_REGISTRY.get(self.required_feature, (self.required_feature,))[0],
                    'current_plan': getattr(request.user, 'plan', 'professional'),
                })
        return super().dispatch(request, *args, **kwargs)

class LoginRequiredMixin:
    """Verify that the current user is authenticated."""
    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect('login')
        return super().dispatch(request, *args, **kwargs)

class PermissionRequiredMixin:
    required_permission = None

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect('login')
        if getattr(request.user, 'role', '') == 'Platform Admin':
            return super().dispatch(request, *args, **kwargs)
        
        is_super_admin = getattr(request.user, 'role', '') == 'Super admin'
        if self.required_permission:
            user_permissions = getattr(request.user, 'permissions', [])
            if not is_super_admin and self.required_permission not in user_permissions:
                return redirect('forbidden_403')
                
        return super().dispatch(request, *args, **kwargs)

class RoleRequiredMixin:
    """Verify that the current user has one of the allowed roles or allowed permissions."""
    allowed_roles = []
    allowed_permissions = []

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect('login')
        user_role = (request.user.role or '').strip().upper()
        if user_role in ['PLATFORM ADMIN', 'PLATFORM SUPER ADMIN']:
            if 'PLATFORM ADMIN' in [r.strip().upper() for r in self.allowed_roles]:
                return super().dispatch(request, *args, **kwargs)
        allowed_roles_upper = [r.strip().upper() for r in self.allowed_roles]
        if user_role in allowed_roles_upper:
            return super().dispatch(request, *args, **kwargs)
        if self.allowed_permissions:
            user_perms = set(getattr(request.user, 'permissions', []) or [])
            if user_perms.intersection(self.allowed_permissions):
                return super().dispatch(request, *args, **kwargs)
        return redirect('forbidden_403')

class HRRequiredMixin(RoleRequiredMixin):
    allowed_roles = ['HR ADMIN', 'HR', 'Super admin']
    allowed_permissions = ['employee_write']

class EmployeeReadRequiredMixin(RoleRequiredMixin):
    allowed_roles = ['HR ADMIN', 'HR', 'Super admin']
    allowed_permissions = ['employee_read', 'employee_write']

class SuperAdminRequiredMixin(RoleRequiredMixin):
    allowed_roles = ['Super admin']

class HRAdminOnlyMixin(RoleRequiredMixin):
    allowed_roles = ['HR ADMIN', 'HR', 'Super admin']
    allowed_permissions = ['employee_write']

class ManagerRequiredMixin(RoleRequiredMixin):
    allowed_roles = ['HR ADMIN', 'HR', 'Super admin', 'Manager']
    allowed_permissions = ['leave_approve', 'expense_approve']

class AnyRoleRequiredMixin:
    """Allow any authenticated tenant user, including custom industry roles."""
    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect('login')
        return super().dispatch(request, *args, **kwargs)

class ApprovedOnboardingMixin:
    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect('login')
        user_role = (request.user.role or '').strip().upper()
        # Employees and custom-role staff serving notice keep access until their LWD;
        # pending/rejected self-onboarding candidates are redirected to onboarding_status
        if user_role not in ['PLATFORM ADMIN', 'PLATFORM SUPER ADMIN', 'SUPER ADMIN', 'SUPERADMIN', 'HR ADMIN', 'HR', 'MANAGER']:
            if request.user.onboarding_status not in ['Approved', 'Accepted Resignation', 'Terminated']:
                return redirect('onboarding_status')
        return super().dispatch(request, *args, **kwargs)
