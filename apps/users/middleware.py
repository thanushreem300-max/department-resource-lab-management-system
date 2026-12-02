from django.conf import settings
from django.shortcuts import redirect
from django.urls import reverse


class ForcePasswordChangeMiddleware:
    """Redirect authenticated users with must_change_password=True to password change."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, 'user', None)
        if user and user.is_authenticated and getattr(user, 'must_change_password', False):
            exempt_paths = {
                reverse('users:password_change'),
                reverse('users:password_change_done'),
                reverse('users:logout'),
            }
            static_prefix = settings.STATIC_URL or '/static/'
            media_prefix = settings.MEDIA_URL or '/media/'
            path = request.path_info
            if (
                path not in exempt_paths
                and not path.startswith(static_prefix)
                and not path.startswith(media_prefix)
            ):
                return redirect('users:password_change')

        return self.get_response(request)
