from django.contrib import admin

from apps.core.models import AuditLog


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = ('timestamp', 'actor', 'action', 'target_model', 'target_object_id', 'ip_address')
    list_filter = ('action', 'target_model', 'timestamp')
    search_fields = ('actor__username', 'actor__university_id', 'target_repr', 'target_object_id')
    readonly_fields = (
        'id',
        'timestamp',
        'actor',
        'action',
        'target_model',
        'target_object_id',
        'target_repr',
        'ip_address',
        'changes',
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
