from functools import wraps

from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied

from apps.users.models import User


def user_has_role(user, allowed_roles):
    """Return True if authenticated user is a superuser or holds one of allowed_roles."""
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    return user.role in allowed_roles


def user_can_manage_laboratory(user, laboratory):
    """Server-side authorization check for managing a specific Laboratory."""
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser or user.role == User.Role.ADMIN:
        return True
    if user.role == User.Role.LAB_INCHARGE:
        return laboratory.in_charge_id == user.id
    return False


def role_required(*allowed_roles):
    """Decorator enforcing authentication followed by strict server-side role authorization."""

    def decorator(view_func):
        @login_required
        @wraps(view_func)
        def _wrapped_view(request, *args, **kwargs):
            if not user_has_role(request.user, allowed_roles):
                raise PermissionDenied("You do not have permission to access this page.")
            return view_func(request, *args, **kwargs)

        return _wrapped_view

    return decorator


class RoleRequiredMixin(LoginRequiredMixin):
    """CBV mixin enforcing authentication first, then HTTP 403 on unauthorized roles."""

    allowed_roles = ()

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if not user_has_role(request.user, self.allowed_roles):
            raise PermissionDenied("You do not have permission to access this page.")
        return super().dispatch(request, *args, **kwargs)
