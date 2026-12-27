from functools import wraps

from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied

from apps.users.models import User


def _is_active_authenticated(user) -> bool:
    """Return True when user is authenticated and marked active."""
    return bool(
        user is not None
        and getattr(user, 'is_authenticated', False)
        and getattr(user, 'is_active', False)
    )


def user_has_role(user, allowed_roles):
    """Return True if an active authenticated user is a superuser or holds one of allowed_roles."""
    if not _is_active_authenticated(user):
        return False
    if getattr(user, 'is_superuser', False):
        return True
    return getattr(user, 'role', None) in allowed_roles


def user_can_manage_laboratory(user, laboratory):
    """Server-side authorization check for an active user managing a non-null Laboratory."""
    if not _is_active_authenticated(user) or laboratory is None:
        return False
    if getattr(user, 'is_superuser', False) or getattr(user, 'role', None) == User.Role.ADMIN:
        return True
    if getattr(user, 'role', None) == User.Role.LAB_INCHARGE:
        user_id = getattr(user, 'id', None)
        lab_incharge_id = getattr(laboratory, 'in_charge_id', None)
        return user_id is not None and lab_incharge_id == user_id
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
        user = getattr(request, 'user', None)
        if user is None:
            if self.raise_exception:
                raise PermissionDenied(self.get_permission_denied_message())
            return redirect_to_login(
                request.get_full_path(),
                self.get_login_url(),
                self.get_redirect_field_name(),
            )
        if not getattr(user, 'is_authenticated', False):
            return self.handle_no_permission()
        if not user_has_role(user, self.allowed_roles):
            raise PermissionDenied("You do not have permission to access this page.")
        return super().dispatch(request, *args, **kwargs)
