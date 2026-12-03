from django.contrib import admin

from apps.maintenance.models import MaintenanceTicket, RepairHistory


class RepairHistoryInline(admin.TabularInline):
    model = RepairHistory
    extra = 0


@admin.register(MaintenanceTicket)
class MaintenanceTicketAdmin(admin.ModelAdmin):
    list_display = (
        'ticket_number',
        'laboratory',
        'category',
        'resource',
        'status',
        'reported_by',
        'updated_by',
        'created_at',
    )
    list_filter = ('status', 'category', 'laboratory', 'severity', 'created_at')
    search_fields = ('ticket_number', 'title', 'resource__name', 'resource__asset_tag', 'laboratory__name')
    inlines = [RepairHistoryInline]


@admin.register(RepairHistory)
class RepairHistoryAdmin(admin.ModelAdmin):
    list_display = ('ticket', 'repair_type', 'technician_name', 'total_cost', 'completion_date', 'verified_by')
    list_filter = ('repair_type', 'completion_date')
