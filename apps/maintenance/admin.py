from django import forms
from django.contrib import admin
from django.core.exceptions import ValidationError

from apps.maintenance.models import MaintenanceTicket, RepairHistory
from apps.maintenance.services import is_terminal_ticket_status


class MaintenanceTicketAdminForm(forms.ModelForm):
    """Prevent changing status once a ticket has reached a terminal state."""

    class Meta:
        model = MaintenanceTicket
        fields = '__all__'

    def clean_status(self):
        new_status = self.cleaned_data.get('status')
        if self.instance.pk and not self.instance._state.adding:
            original_status = (
                MaintenanceTicket.objects.filter(pk=self.instance.pk)
                .values_list('status', flat=True)
                .first()
            )
            if (
                original_status is not None
                and is_terminal_ticket_status(original_status)
                and new_status != original_status
            ):
                raise ValidationError(
                    "Status cannot be changed once a maintenance ticket is in a terminal state "
                    "(Resolved, Unable to Resolve, or Scrapped)."
                )
        return new_status


class RepairHistoryInline(admin.TabularInline):
    model = RepairHistory
    extra = 0


@admin.register(MaintenanceTicket)
class MaintenanceTicketAdmin(admin.ModelAdmin):
    form = MaintenanceTicketAdminForm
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

    def get_readonly_fields(self, request, obj=None):
        readonly = list(super().get_readonly_fields(request, obj=obj))
        if obj is not None and is_terminal_ticket_status(obj.status) and 'status' not in readonly:
            readonly.append('status')
        return readonly


@admin.register(RepairHistory)
class RepairHistoryAdmin(admin.ModelAdmin):
    list_display = ('ticket', 'repair_type', 'technician_name', 'total_cost', 'completion_date', 'verified_by')
    list_filter = ('repair_type', 'completion_date')
