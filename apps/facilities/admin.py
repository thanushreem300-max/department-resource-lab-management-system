from django.contrib import admin

from apps.facilities.models import (
    DepartmentFacilityRequest,
    DepartmentFacilityRequestHistory,
)
from apps.users.models import User


class ActiveAdminOnlyMixin:
    @staticmethod
    def _is_authorized_admin(user):
        return bool(
            user is not None
            and getattr(user, 'is_authenticated', False)
            and getattr(user, 'is_active', False)
            and (getattr(user, 'is_superuser', False) or getattr(user, 'role', None) == User.Role.ADMIN)
        )

    def has_module_permission(self, request):
        return self._is_authorized_admin(request.user)

    def has_view_permission(self, request, obj=None):
        return self._is_authorized_admin(request.user)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(DepartmentFacilityRequest)
class DepartmentFacilityRequestAdmin(ActiveAdminOnlyMixin, admin.ModelAdmin):
    list_display = ('item_name', 'category', 'quantity', 'location_type', 'requested_by', 'status', 'created_at')
    list_filter = ('status', 'category', 'location_type', 'department')
    search_fields = ('item_name', 'requested_by__university_id', 'location_detail')


@admin.register(DepartmentFacilityRequestHistory)
class DepartmentFacilityRequestHistoryAdmin(ActiveAdminOnlyMixin, admin.ModelAdmin):
    list_display = ('request', 'actor', 'from_status', 'to_status', 'created_at')
    list_filter = ('to_status',)
