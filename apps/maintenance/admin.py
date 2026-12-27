from django import forms
from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models.deletion import ProtectedError
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone

from apps.core.audit import log_audit_event
from apps.core.models import AuditLog
from apps.maintenance.models import MaintenanceTicket, RepairHistory
from apps.maintenance.services import (
    ALLOWED_TICKET_TRANSITIONS,
    get_ticket_laboratory,
    is_terminal_ticket_status,
)
from apps.users.models import User


_STATUS = MaintenanceTicket.MaintenanceStatus
_REMARKS_REQUIRED_STATUSES = (_STATUS.RESOLVED, _STATUS.UNABLE_TO_RESOLVE)
_READONLY_METADATA_FIELDS = (
    'updated_by',
    'status_updated_at',
    'resolved_at',
    'created_at',
    'updated_at',
)


def _is_authorized_admin(user) -> bool:
    """Allow Django Admin maintenance access strictly to active ADMIN users and superusers."""
    return bool(
        user is not None
        and getattr(user, 'is_authenticated', False)
        and getattr(user, 'is_active', False)
        and (user.is_superuser or getattr(user, 'role', None) == User.Role.ADMIN)
    )


def _repair_history_audit_changes(repair: RepairHistory, *, event: str, **extra) -> dict:
    """Build a safe AuditLog payload for RepairHistory events without personal identifiers."""
    payload = {
        'event': event,
        'source': 'django_admin',
        'ticket_number': repair.ticket.ticket_number,
        'repair_type': repair.repair_type,
        'total_cost': str(repair.total_cost),
        'completion_date': repair.completion_date.isoformat() if repair.completion_date else None,
    }
    payload.update(extra)
    return payload


class _AdminOnlyMaintenanceMixin:
    """Fail-closed Django Admin access limited to active ADMIN users and superusers."""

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


class MaintenanceTicketAdminForm(forms.ModelForm):
    """Enforce laboratory/resource linkage, terminal status lock, and remarks rules in Admin."""

    class Meta:
        model = MaintenanceTicket
        fields = '__all__'

    def _get_original_status(self):
        if self.instance.pk and not self.instance._state.adding:
            return (
                MaintenanceTicket.objects.filter(pk=self.instance.pk)
                .values_list('status', flat=True)
                .first()
            )
        return None

    def clean_status(self):
        new_status = self.cleaned_data.get('status')
        original_status = self._get_original_status()
        if original_status is None:
            return new_status
        if is_terminal_ticket_status(original_status) and new_status != original_status:
            raise ValidationError(
                "Status cannot be changed once a maintenance ticket is in a terminal state "
                "(Resolved, Unable to Resolve, or Scrapped)."
            )
        allowed_next = ALLOWED_TICKET_TRANSITIONS.get(original_status, (original_status,))
        if new_status not in allowed_next:
            raise ValidationError(
                f"Cannot change ticket status from {_STATUS(original_status).label} "
                f"to {_STATUS(new_status).label}."
            )
        return new_status

    def clean(self):
        cleaned_data = super().clean()
        laboratory = cleaned_data.get('laboratory')
        resource = cleaned_data.get('resource')
        if laboratory is None and resource is None:
            self.add_error(
                'laboratory',
                'Select either a laboratory or an affected equipment item.',
            )

        clean_remarks = (cleaned_data.get('resolution_remarks') or '').strip()
        if 'resolution_remarks' in cleaned_data:
            cleaned_data['resolution_remarks'] = clean_remarks

        original_status = self._get_original_status()
        effective_status = cleaned_data.get('status')
        if effective_status is None and original_status is not None:
            effective_status = original_status

        if original_status is None:
            if effective_status in _REMARKS_REQUIRED_STATUSES and not clean_remarks:
                self.add_error(
                    'resolution_remarks',
                    f"Resolution remarks are required when marking a ticket as "
                    f"{_STATUS(effective_status).label}.",
                )
        else:
            status_changed = effective_status != original_status
            if (
                status_changed
                and effective_status in _REMARKS_REQUIRED_STATUSES
                and not clean_remarks
            ):
                self.add_error(
                    'resolution_remarks',
                    f"Resolution remarks are required when marking a ticket as "
                    f"{_STATUS(effective_status).label}.",
                )
            elif (
                not status_changed
                and is_terminal_ticket_status(original_status)
                and not clean_remarks
            ):
                self.add_error(
                    'resolution_remarks',
                    f"Resolution remarks cannot be cleared on a terminal ticket "
                    f"({_STATUS(original_status).label}).",
                )

        return cleaned_data


class RepairHistoryInline(admin.TabularInline):
    model = RepairHistory
    extra = 0
    readonly_fields = ('total_cost',)

    def has_view_permission(self, request, obj=None):
        return _is_authorized_admin(request.user)

    def has_add_permission(self, request, obj=None):
        return _is_authorized_admin(request.user)

    def has_change_permission(self, request, obj=None):
        return _is_authorized_admin(request.user)

    def has_delete_permission(self, request, obj=None):
        return _is_authorized_admin(request.user)


@admin.register(MaintenanceTicket)
class MaintenanceTicketAdmin(_AdminOnlyMaintenanceMixin, admin.ModelAdmin):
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
        for field_name in _READONLY_METADATA_FIELDS:
            if field_name not in readonly:
                readonly.append(field_name)
        if obj is not None:
            if 'ticket_number' not in readonly:
                readonly.append('ticket_number')
            if is_terminal_ticket_status(obj.status) and 'status' not in readonly:
                readonly.append('status')
        return readonly

    def save_model(self, request, obj, form, change):
        now = timezone.now()
        if not change:
            if obj.status != _STATUS.OPEN:
                obj.updated_by = request.user
                obj.status_updated_at = now
                if obj.status == _STATUS.RESOLVED:
                    obj.resolved_at = now
            with transaction.atomic():
                super().save_model(request, obj, form, change)
                lab = get_ticket_laboratory(obj)
                log_audit_event(
                    actor=request.user,
                    action=AuditLog.AuditAction.DEFECT_LOGGED,
                    target=obj,
                    request=request,
                    changes={
                        'event': 'maintenance_ticket_admin_created',
                        'source': 'django_admin',
                        'ticket_number': obj.ticket_number,
                        'laboratory': lab.code if lab else None,
                        'category': obj.category,
                        'status': obj.status,
                    },
                )
            return

        with transaction.atomic():
            original = (
                MaintenanceTicket.objects.select_for_update(of=('self',))
                .filter(pk=obj.pk)
                .first()
            )
            if original is None:
                super().save_model(request, obj, form, change)
                return

            status_changed = obj.status != original.status
            remarks_changed = (obj.resolution_remarks or '').strip() != (original.resolution_remarks or '').strip()
            severity_changed = obj.severity != original.severity
            changed_fields = list(form.changed_data or ())
            if 'resolution_remarks' in changed_fields and not remarks_changed:
                changed_fields.remove('resolution_remarks')
            if 'severity' in changed_fields and not severity_changed:
                changed_fields.remove('severity')
            if not changed_fields and not status_changed and not remarks_changed and not severity_changed:
                return

            obj.updated_by = request.user
            if status_changed:
                obj.status_updated_at = now
                if obj.status == _STATUS.RESOLVED:
                    obj.resolved_at = now

            super().save_model(request, obj, form, change)
            changes = {
                'event': 'maintenance_ticket_admin_updated',
                'source': 'django_admin',
                'ticket_number': obj.ticket_number,
                'previous_status': original.status,
                'new_status': obj.status,
                'changed_fields': sorted(changed_fields),
                'remarks_changed': remarks_changed,
            }
            if severity_changed:
                changes['previous_severity'] = original.severity
                changes['new_severity'] = obj.severity
            log_audit_event(
                actor=request.user,
                action=AuditLog.AuditAction.UPDATE,
                target=obj,
                request=request,
                changes=changes,
            )

    def save_formset(self, request, form, formset, change):
        if formset.model is not RepairHistory:
            super().save_formset(request, form, formset, change)
            return

        with transaction.atomic():
            deleted_targets = [
                f.instance
                for f in formset.forms
                if (
                    formset.can_delete
                    and formset._should_delete_form(f)
                    and f.instance.pk is not None
                )
            ]
            deleted_pks = {obj.pk for obj in deleted_targets}
            for obj in deleted_targets:
                log_audit_event(
                    actor=request.user,
                    action=AuditLog.AuditAction.DELETE,
                    target=obj,
                    request=request,
                    changes=_repair_history_audit_changes(
                        obj,
                        event='repair_history_admin_deleted',
                        inline=True,
                    ),
                )

            super().save_formset(request, form, formset, change)

            for obj in formset.new_objects:
                log_audit_event(
                    actor=request.user,
                    action=AuditLog.AuditAction.CREATE,
                    target=obj,
                    request=request,
                    changes=_repair_history_audit_changes(
                        obj,
                        event='repair_history_admin_created',
                        inline=True,
                    ),
                )
            for obj, changed_fields in formset.changed_objects:
                if obj.pk in deleted_pks:
                    continue
                log_audit_event(
                    actor=request.user,
                    action=AuditLog.AuditAction.UPDATE,
                    target=obj,
                    request=request,
                    changes=_repair_history_audit_changes(
                        obj,
                        event='repair_history_admin_updated',
                        inline=True,
                        changed_fields=sorted(changed_fields),
                    ),
                )

    def delete_model(self, request, obj):
        lab = get_ticket_laboratory(obj)
        with transaction.atomic():
            log_audit_event(
                actor=request.user,
                action=AuditLog.AuditAction.DELETE,
                target=obj,
                request=request,
                changes={
                    'event': 'maintenance_ticket_admin_deleted',
                    'source': 'django_admin',
                    'ticket_number': obj.ticket_number,
                    'laboratory': lab.code if lab else None,
                    'status': obj.status,
                },
            )
            super().delete_model(request, obj)

    def delete_view(self, request, object_id, extra_context=None):
        try:
            return super().delete_view(request, object_id, extra_context=extra_context)
        except ProtectedError:
            self.message_user(
                request,
                "Cannot delete this maintenance ticket because protected repair history records exist.",
                level=messages.ERROR,
            )
            return redirect(reverse('admin:maintenance_maintenanceticket_change', args=[object_id]))

    def delete_queryset(self, request, queryset):
        with transaction.atomic():
            tickets = list(queryset.select_related('laboratory', 'resource__laboratory'))
            if not tickets:
                return
            for ticket in tickets:
                lab = get_ticket_laboratory(ticket)
                log_audit_event(
                    actor=request.user,
                    action=AuditLog.AuditAction.DELETE,
                    target=ticket,
                    request=request,
                    changes={
                        'event': 'maintenance_ticket_admin_deleted',
                        'source': 'django_admin',
                        'bulk': True,
                        'ticket_number': ticket.ticket_number,
                        'laboratory': lab.code if lab else None,
                        'status': ticket.status,
                    },
                )
            MaintenanceTicket.objects.filter(pk__in=[ticket.pk for ticket in tickets]).delete()

    def response_action(self, request, queryset):
        try:
            return super().response_action(request, queryset)
        except ProtectedError:
            self.message_user(
                request,
                "No maintenance tickets were deleted because one or more selected tickets have "
                "protected repair history records.",
                level=messages.ERROR,
            )
            return redirect(reverse('admin:maintenance_maintenanceticket_changelist'))


@admin.register(RepairHistory)
class RepairHistoryAdmin(_AdminOnlyMaintenanceMixin, admin.ModelAdmin):
    list_display = ('ticket', 'repair_type', 'technician_name', 'total_cost', 'completion_date', 'verified_by')
    list_filter = ('repair_type', 'completion_date')
    readonly_fields = ('total_cost',)

    def save_model(self, request, obj, form, change):
        if change and not form.changed_data:
            return
        with transaction.atomic():
            super().save_model(request, obj, form, change)
            if not change:
                log_audit_event(
                    actor=request.user,
                    action=AuditLog.AuditAction.CREATE,
                    target=obj,
                    request=request,
                    changes=_repair_history_audit_changes(
                        obj,
                        event='repair_history_admin_created',
                    ),
                )
            else:
                log_audit_event(
                    actor=request.user,
                    action=AuditLog.AuditAction.UPDATE,
                    target=obj,
                    request=request,
                    changes=_repair_history_audit_changes(
                        obj,
                        event='repair_history_admin_updated',
                        changed_fields=sorted(form.changed_data),
                    ),
                )

    def delete_model(self, request, obj):
        with transaction.atomic():
            log_audit_event(
                actor=request.user,
                action=AuditLog.AuditAction.DELETE,
                target=obj,
                request=request,
                changes=_repair_history_audit_changes(
                    obj,
                    event='repair_history_admin_deleted',
                ),
            )
            super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        with transaction.atomic():
            repairs = list(queryset.select_related('ticket'))
            if not repairs:
                return
            for repair in repairs:
                log_audit_event(
                    actor=request.user,
                    action=AuditLog.AuditAction.DELETE,
                    target=repair,
                    request=request,
                    changes=_repair_history_audit_changes(
                        repair,
                        event='repair_history_admin_deleted',
                        bulk=True,
                    ),
                )
            RepairHistory.objects.filter(pk__in=[repair.pk for repair in repairs]).delete()
