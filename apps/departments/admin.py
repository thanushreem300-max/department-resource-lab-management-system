from django.contrib import admin

from apps.departments.models import Department, LabReservation, Laboratory
from apps.users.models import User


def _is_active_authenticated(user) -> bool:
    """Return True only for authenticated, active users."""
    return bool(
        user is not None
        and getattr(user, 'is_authenticated', False)
        and getattr(user, 'is_active', False)
    )


def _is_authorized_admin(user) -> bool:
    """Allow full Admin access strictly to active ADMIN users and active superusers."""
    return bool(
        _is_active_authenticated(user)
        and (
            getattr(user, 'is_superuser', False)
            or getattr(user, 'role', None) == User.Role.ADMIN
        )
    )


def _is_assigned_lab_incharge(user) -> bool:
    """Return True only for active LAB_INCHARGE users assigned to at least one laboratory."""
    return bool(
        _is_active_authenticated(user)
        and getattr(user, 'role', None) == User.Role.LAB_INCHARGE
        and Laboratory.objects.filter(in_charge=user).exists()
    )


class ActiveAdminOnlyMixin:
    """Fail-closed Django Admin access limited to active ADMIN users and active superusers."""

    def has_module_permission(self, request):
        return _is_authorized_admin(request.user)

    def has_view_permission(self, request, obj=None):
        return _is_authorized_admin(request.user)

    def has_add_permission(self, request):
        return _is_authorized_admin(request.user)

    def has_change_permission(self, request, obj=None):
        return _is_authorized_admin(request.user)

    def has_delete_permission(self, request, obj=None):
        return _is_authorized_admin(request.user)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not _is_authorized_admin(request.user):
            return qs.none()
        return qs


@admin.register(Department)
class DepartmentAdmin(ActiveAdminOnlyMixin, admin.ModelAdmin):
    list_display = ('code', 'name', 'hod', 'created_at')
    search_fields = ('code', 'name', 'hod__username', 'hod__university_id')


@admin.register(Laboratory)
class LaboratoryAdmin(ActiveAdminOnlyMixin, admin.ModelAdmin):
    list_display = ('code', 'name', 'department', 'building', 'room_number', 'in_charge', 'is_active')
    list_filter = ('department', 'is_active', 'building')
    search_fields = ('code', 'name', 'room_number', 'in_charge__university_id')


@admin.register(LabReservation)
class LabReservationAdmin(admin.ModelAdmin):
    list_display = ('title', 'laboratory', 'requested_by', 'reservation_date', 'start_time', 'end_time', 'status')
    list_filter = ('status', ('laboratory', admin.RelatedOnlyFieldListFilter), 'reservation_date')
    search_fields = ('title', 'requested_by__university_id', 'laboratory__code')

    def has_module_permission(self, request):
        return _is_authorized_admin(request.user) or _is_assigned_lab_incharge(request.user)

    def has_view_permission(self, request, obj=None):
        user = request.user
        if _is_authorized_admin(user):
            return True
        if not _is_assigned_lab_incharge(user):
            return False
        if obj is None:
            return True
        return bool(obj.laboratory_id and obj.laboratory.in_charge_id == user.pk)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop('delete_selected', None)
        return actions

    def get_queryset(self, request):
        qs = super().get_queryset(request).select_related(
            'laboratory',
            'requested_by',
            'approved_by',
        )
        user = request.user
        if _is_authorized_admin(user):
            return qs
        if _is_assigned_lab_incharge(user):
            return qs.filter(laboratory__in_charge=user)
        return qs.none()
