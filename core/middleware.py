from django.shortcuts import redirect
from django.contrib import messages
import threading

_thread_locals = threading.local()

class CurrentRequestMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        _thread_locals.request = request
        try:
            response = self.get_response(request)
        finally:
            if hasattr(_thread_locals, 'request'):
                del _thread_locals.request
        return response

def get_current_request():
    return getattr(_thread_locals, 'request', None)

class TenantIsolationErrorMiddleware:
    """TableService raises 'Tenant Isolation Violation' when a request touches another
    organization's record (e.g. a hand-edited approve/reject URL). Show the 403 page
    instead of a server error."""
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_exception(self, request, exception):
        from botocore.exceptions import ClientError
        if isinstance(exception, ClientError) and 'Tenant Isolation Violation' in str(exception):
            from django.shortcuts import render
            import logging
            logging.getLogger(__name__).warning(
                f"Blocked cross-tenant access by {getattr(request.user, 'user_id', None)} on {request.path}")
            return render(request, 'auth_custom/403.html', status=403)
        return None


class MaxUploadSizeMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.method == 'POST' and request.FILES:
            for file_name, file_obj in request.FILES.items():
                if file_obj.size > 10 * 1024 * 1024:  # 10MB
                    messages.error(request, f"Upload rejected. The file '{file_obj.name}' exceeds the maximum allowed size of 10MB.")
                    referer = request.META.get('HTTP_REFERER')
                    if referer:
                        return redirect(referer)
                    else:
                        return redirect('/')  # Fallback to root if referer is missing
        return self.get_response(request)
