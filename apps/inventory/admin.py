from django.contrib import admin

from apps.inventory.models import (
    ConsumableDisbursement,
    ConsumableItem,
    InstalledSoftware,
    Resource,
    ResourceCategory,
)
from apps.users.models import User


class ActiveAdminOnlyMixin:
    """Restrict inventory administration to active Admins and superusers."""

    @staticmethod
    def _is_authorized_admin(user):
        return bool(
            user is not None
            and getattr(user, 'is_authenticated', False)
            and getattr(user, 'is_active', False)
            and (
                getattr(user, 'is_superuser', False)
                or getattr(user, 'role', None) == User.Role.ADMIN
            )
        )

    def has_module_permission(self, request):
        return self._is_authorized_admin(request.user)

    def has_view_permission(self, request, obj=None):
        return self._is_authorized_admin(request.user)

    def has_add_permission(self, request):
        return self._is_authorized_admin(request.user)

    def has_change_permission(self, request, obj=None):
        return self._is_authorized_admin(request.user)

    def has_delete_permission(self, request, obj=None):
        return self._is_authorized_admin(request.user)


@admin.register(ResourceCategory)
class ResourceCategoryAdmin(ActiveAdminOnlyMixin, admin.ModelAdmin):
    list_display = ('name', 'slug', 'is_consumable', 'created_at')
    list_filter = ('is_consumable',)
    prepopulated_fields = {'slug': ('name',)}
    search_fields = ('name',)


@admin.register(Resource)
class ResourceAdmin(ActiveAdminOnlyMixin, admin.ModelAdmin):
    list_display = (
        'asset_tag',
        'name',
        'brand',
        'model_number',
        'laboratory',
        'category',
        'quantity',
        'available_quantity',
        'status',
        'condition',
    )
    list_filter = ('laboratory', 'category', 'status', 'condition')
    search_fields = ('asset_tag', 'name', 'brand', 'model_number', 'serial_number')


@admin.register(InstalledSoftware)
class InstalledSoftwareAdmin(ActiveAdminOnlyMixin, admin.ModelAdmin):
    list_display = ('name', 'version', 'laboratory', 'license_type')
    list_filter = ('laboratory',)
    search_fields = ('name', 'version', 'laboratory__name', 'laboratory__code')

    def get_list_display(self, request):
        if self._is_authorized_admin(request.user):
            return self.list_display
        return ('name', 'version', 'laboratory')

    def get_fields(self, request, obj=None):
        fields = list(super().get_fields(request, obj))
        if not self._is_authorized_admin(request.user) and 'license_type' in fields:
            fields.remove('license_type')
        return fields


@admin.register(ConsumableItem)
class ConsumableItemAdmin(ActiveAdminOnlyMixin, admin.ModelAdmin):
    list_display = ('item_code', 'name', 'laboratory', 'quantity_on_hand', 'minimum_threshold')
    list_filter = ('laboratory', 'category')
    search_fields = ('item_code', 'name')


@admin.register(ConsumableDisbursement)
class ConsumableDisbursementAdmin(ActiveAdminOnlyMixin, admin.ModelAdmin):
    list_display = ('consumable', 'quantity', 'disbursed_to', 'disbursed_by', 'disbursed_at')
    list_filter = ('disbursed_at',)
    search_fields = ('consumable__name', 'disbursed_to__university_id')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
