from decimal import Decimal

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DataError, IntegrityError, transaction
from django.utils import timezone

from apps.core.audit import log_audit_event
from apps.core.models import AuditLog
from apps.departments.models import Laboratory
from apps.inventory.models import Resource
from apps.maintenance.models import MaintenanceTicket, RepairHistory
from apps.users.models import User
from apps.users.permissions import user_can_manage_laboratory
from apps.workstations.models import Workstation

_STATUS = MaintenanceTicket.MaintenanceStatus
_SEVERITY = MaintenanceTicket.Severity
_MAX_TICKET_NUMBER_RETRIES = 3

TERMINAL_TICKET_STATUSES = (
    _STATUS.RESOLVED,
    _STATUS.UNABLE_TO_RESOLVE,
    _STATUS.SCRAPPED,
)

# Preserves the four existing UI statuses while allowing legacy non-terminal statuses
# to progress forward and keeping terminal statuses closed (no reopen action).
ALLOWED_TICKET_TRANSITIONS = {
    _STATUS.OPEN: (
        _STATUS.OPEN,
        _STATUS.IN_PROGRESS,
        _STATUS.RESOLVED,
        _STATUS.UNABLE_TO_RESOLVE,
    ),
    _STATUS.IN_PROGRESS: (
        _STATUS.IN_PROGRESS,
        _STATUS.OPEN,
        _STATUS.RESOLVED,
        _STATUS.UNABLE_TO_RESOLVE,
        _STATUS.SCRAPPED,
    ),
    _STATUS.UNDER_DIAGNOSIS: (
        _STATUS.UNDER_DIAGNOSIS,
        _STATUS.IN_PROGRESS,
        _STATUS.RESOLVED,
        _STATUS.UNABLE_TO_RESOLVE,
    ),
    _STATUS.UNDER_REPAIR: (
        _STATUS.UNDER_REPAIR,
        _STATUS.IN_PROGRESS,
        _STATUS.RESOLVED,
        _STATUS.UNABLE_TO_RESOLVE,
    ),
    _STATUS.WAITING_PARTS: (
        _STATUS.WAITING_PARTS,
        _STATUS.IN_PROGRESS,
        _STATUS.RESOLVED,
        _STATUS.UNABLE_TO_RESOLVE,
    ),
    _STATUS.RESOLVED: (_STATUS.RESOLVED,),
    _STATUS.UNABLE_TO_RESOLVE: (_STATUS.UNABLE_TO_RESOLVE,),
    _STATUS.SCRAPPED: (_STATUS.SCRAPPED,),
}


def get_allowed_next_statuses(current_status: str) -> tuple[str, ...]:
    """Return allowed destination statuses for the given MaintenanceTicket status."""
    if current_status in ALLOWED_TICKET_TRANSITIONS:
        return ALLOWED_TICKET_TRANSITIONS[current_status]
    return (current_status,)


def is_terminal_ticket_status(status: str) -> bool:
    """Return True when the ticket status is terminal (no status transitions allowed)."""
    return status in TERMINAL_TICKET_STATUSES


def _is_active_authenticated_user(actor) -> bool:
    return bool(
        actor is not None
        and getattr(actor, 'is_authenticated', False)
        and getattr(actor, 'is_active', False)
    )


def _authorize_student_reporter(actor):
    """Ensure actor is an active, non-superuser STUDENT account (Stage 6A scope)."""
    if (
        not _is_active_authenticated_user(actor)
        or getattr(actor, 'is_superuser', False)
        or getattr(actor, 'role', None) != User.Role.STUDENT
    ):
        raise PermissionDenied("Only active Student accounts can submit lab problem reports.")
    return actor


def get_ticket_laboratory(ticket: MaintenanceTicket) -> Laboratory | None:
    """Return the effective laboratory for a ticket (direct lab, or resource/workstation lab fallback)."""
    if ticket is None:
        return None
    if ticket.laboratory_id is not None:
        return ticket.laboratory
    if ticket.resource_id is not None:
        return ticket.resource.laboratory
    if getattr(ticket, 'workstation_id', None) is not None:
        return ticket.workstation.laboratory
    return None


def _authorize_ticket_manager(actor, ticket: MaintenanceTicket):
    """Ensure actor is an active ADMIN/superuser or assigned LAB_INCHARGE for the ticket's lab."""
    if not _is_active_authenticated_user(actor):
        raise PermissionDenied("Authentication is required to manage maintenance tickets.")

    lab = get_ticket_laboratory(ticket)
    if lab is None:
        if not (getattr(actor, 'is_superuser', False) or getattr(actor, 'role', None) == User.Role.ADMIN):
            raise PermissionDenied("You do not have permission to manage this complaint.")
        return actor

    if not user_can_manage_laboratory(actor, lab):
        raise PermissionDenied("You are not assigned as the In-Charge for this laboratory.")
    return actor


def _is_ticket_number_collision(exc: IntegrityError) -> bool:
    """Return True only when IntegrityError represents a ticket_number uniqueness collision."""
    cause = getattr(exc, '__cause__', None)
    diag = getattr(cause, 'diag', None)
    constraint_name = (getattr(diag, 'constraint_name', '') or '').lower()
    pgcode = getattr(cause, 'pgcode', None)
    if pgcode == '23505' and 'ticket_number' in constraint_name:
        return True
    error_text = str(exc).lower()
    return 'ticket_number' in error_text and (
        'unique' in error_text or 'duplicate key' in error_text
    )


def create_maintenance_ticket(
    *,
    actor,
    laboratory: Laboratory | None,
    category: str,
    title: str,
    description: str,
    resource: Resource | None = None,
    workstation: Workstation | None = None,
    request=None,
) -> MaintenanceTicket:
    """
    Atomically create an OPEN maintenance ticket and its DEFECT_LOGGED audit entry.

    Revalidates active laboratory, optional resource/workstation parity, and active
    workstation state inside the transaction so ticket rows and audit entries stay consistent.
    """
    _authorize_student_reporter(actor)

    if workstation is None and (laboratory is None or not getattr(laboratory, 'pk', None)):
        raise ValidationError({'laboratory': "A valid laboratory is required."})
    if laboratory is not None and not getattr(laboratory, 'pk', None):
        raise ValidationError({'laboratory': "A valid laboratory is required."})
    if workstation is not None and not getattr(workstation, 'pk', None):
        raise ValidationError({'workstation': "Selected workstation is invalid."})

    clean_title = (title or '').strip()
    clean_description = (description or '').strip()
    field_errors = {}

    if not clean_title:
        field_errors['title'] = "Please enter a problem title."
    elif len(clean_title) > 200:
        field_errors['title'] = "Problem title cannot exceed 200 characters."
    if not clean_description:
        field_errors['description'] = "Please describe the laboratory issue."
    if category not in MaintenanceTicket.ProblemCategory.values:
        field_errors['category'] = "Select a valid problem category."
    if field_errors:
        raise ValidationError(field_errors)

    for attempt in range(1, _MAX_TICKET_NUMBER_RETRIES + 1):
        try:
            with transaction.atomic():
                fresh_workstation = None
                if workstation is not None:
                    fresh_workstation = (
                        Workstation.objects.select_related('laboratory', 'resource')
                        .filter(pk=workstation.pk)
                        .first()
                    )
                    if fresh_workstation is None:
                        raise ValidationError({'workstation': "Selected workstation could not be found."})
                    if fresh_workstation.status == Workstation.OperationalStatus.DECOMMISSIONED:
                        raise ValidationError({
                            'workstation': "Cannot report a problem against a decommissioned workstation."
                        })

                target_lab_pk = laboratory.pk if laboratory is not None else fresh_workstation.laboratory_id
                fresh_lab = Laboratory.objects.filter(pk=target_lab_pk).first()
                if fresh_lab is None or not fresh_lab.is_active:
                    raise ValidationError({'laboratory': "Selected laboratory is currently inactive."})

                if fresh_workstation is not None and fresh_workstation.laboratory_id != fresh_lab.pk:
                    raise ValidationError({
                        'workstation': "Selected workstation does not belong to the chosen laboratory."
                    })

                fresh_resource = None
                if resource is not None:
                    if not getattr(resource, 'pk', None):
                        raise ValidationError({'resource': "Selected equipment is invalid."})
                    fresh_resource = Resource.objects.filter(pk=resource.pk).first()
                    if fresh_resource is None:
                        raise ValidationError({'resource': "Selected equipment could not be found."})
                    if fresh_resource.laboratory_id != fresh_lab.pk:
                        raise ValidationError({
                            'resource': "Selected equipment does not belong to the chosen laboratory."
                        })
                    if fresh_workstation is not None and fresh_resource.pk != fresh_workstation.resource_id:
                        raise ValidationError({
                            'resource': "Selected equipment does not match the selected workstation."
                        })
                elif fresh_workstation is not None:
                    fresh_resource = fresh_workstation.resource

                ticket = MaintenanceTicket(
                    laboratory=fresh_lab,
                    category=category,
                    resource=fresh_resource,
                    workstation=fresh_workstation,
                    reported_by=actor,
                    title=clean_title,
                    description=clean_description,
                    status=_STATUS.OPEN,
                )
                ticket.full_clean(exclude=['ticket_number'])
                ticket.save()

                audit_changes = {
                    'event': 'maintenance_ticket_created',
                    'ticket_number': ticket.ticket_number,
                    'laboratory': fresh_lab.code,
                    'category': ticket.category,
                    'status': ticket.status,
                }
                if fresh_workstation is not None:
                    audit_changes['workstation_code'] = fresh_workstation.code

                log_audit_event(
                    actor=actor,
                    action=AuditLog.AuditAction.DEFECT_LOGGED,
                    target=ticket,
                    request=request,
                    changes=audit_changes,
                )
            return ticket
        except IntegrityError as exc:
            if _is_ticket_number_collision(exc) and attempt < _MAX_TICKET_NUMBER_RETRIES:
                continue
            raise ValidationError(
                "Unable to submit the complaint due to a database constraint conflict. Please try again."
            ) from exc


def update_maintenance_ticket_status(
    *,
    ticket: MaintenanceTicket,
    actor,
    status: str,
    resolution_remarks: str | None = None,
    severity: str | None = None,
    request=None,
) -> MaintenanceTicket:
    """
    Atomically update a maintenance ticket's status, severity, and/or resolution remarks
    with audit logging.

    - Locks the ticket row with select_for_update(of=('self',)).
    - Enforces ALLOWED_TICKET_TRANSITIONS (terminal statuses allow remarks/severity-only updates).
    - Passing resolution_remarks=None preserves existing remarks; explicit ''/whitespace clears
      (still rejected when prohibited on terminal statuses or transitions into terminal statuses).
    - Remarks-only and severity-only updates do not alter status_updated_at or resolved_at.
    - Identical no-op updates perform no database write and create no audit entry.
    """
    if ticket is None or not getattr(ticket, 'pk', None):
        raise ValidationError("A saved maintenance ticket is required.")
    if not _is_active_authenticated_user(actor):
        raise PermissionDenied("Authentication is required to manage maintenance tickets.")
    if status not in _STATUS.values:
        raise ValidationError({'status': "Select a valid maintenance ticket status."})
    if severity is not None and severity not in _SEVERITY.values:
        raise ValidationError({'severity': "Select a valid severity level."})

    with transaction.atomic():
        locked = (
            MaintenanceTicket.objects.select_for_update(of=('self',))
            .select_related(
                'laboratory',
                'resource',
                'resource__laboratory',
                'workstation',
                'workstation__laboratory',
            )
            .get(pk=ticket.pk)
        )
        _authorize_ticket_manager(actor, locked)

        previous_status = locked.status
        previous_remarks = (locked.resolution_remarks or '').strip()
        previous_severity = locked.severity
        clean_remarks = previous_remarks if resolution_remarks is None else resolution_remarks.strip()
        allowed_next = get_allowed_next_statuses(previous_status)
        if status not in allowed_next:
            raise ValidationError({
                'status': (
                    f"Cannot change ticket status from {locked.get_status_display()} "
                    f"to {_STATUS(status).label}."
                )
            })

        status_changed = status != previous_status
        remarks_changed = clean_remarks != previous_remarks
        severity_changed = severity is not None and severity != previous_severity
        if not status_changed and not remarks_changed and not severity_changed:
            return locked

        if (
            status_changed
            and status in TERMINAL_TICKET_STATUSES
            and not clean_remarks
        ):
            raise ValidationError({
                'resolution_remarks': (
                    f"Resolution remarks are required when marking a ticket as "
                    f"{_STATUS(status).label}."
                )
            })

        if (
            remarks_changed
            and not status_changed
            and is_terminal_ticket_status(previous_status)
            and not clean_remarks
        ):
            raise ValidationError({
                'resolution_remarks': (
                    f"Resolution remarks cannot be cleared on a terminal ticket "
                    f"({locked.get_status_display()})."
                )
            })

        update_fields = ['updated_by', 'updated_at']
        locked.updated_by = actor
        if remarks_changed:
            locked.resolution_remarks = clean_remarks
            update_fields.append('resolution_remarks')
        if severity_changed:
            locked.severity = severity
            update_fields.append('severity')
        if status_changed:
            now = timezone.now()
            locked.status = status
            locked.status_updated_at = now
            update_fields.extend(['status', 'status_updated_at'])
            if status == _STATUS.RESOLVED:
                locked.resolved_at = now
                update_fields.append('resolved_at')

        locked.save(update_fields=update_fields)

        changes = {
            'event': 'maintenance_ticket_updated',
            'ticket_number': locked.ticket_number,
            'previous_status': previous_status,
            'new_status': locked.status,
            'remarks_changed': remarks_changed,
        }
        if severity_changed:
            changes['previous_severity'] = previous_severity
            changes['new_severity'] = locked.severity
        if remarks_changed:
            changes['resolution_remarks'] = clean_remarks

        log_audit_event(
            actor=actor,
            action=AuditLog.AuditAction.UPDATE,
            target=locked,
            request=request,
            changes=changes,
        )

    for field_name in (
        'status',
        'severity',
        'resolution_remarks',
        'updated_by',
        'updated_at',
        'status_updated_at',
        'resolved_at',
    ):
        setattr(ticket, field_name, getattr(locked, field_name))
    return locked


def record_repair_history(
    *,
    ticket: MaintenanceTicket,
    actor,
    action_taken: str,
    repair_type: str,
    technician_name: str,
    completion_date,
    labor_cost=Decimal('0.00'),
    parts_cost=Decimal('0.00'),
    parts_replaced: str = '',
    invoice_number: str = '',
    post_repair_condition: str = 'GOOD',
    request=None,
) -> RepairHistory:
    """
    Atomically append a RepairHistory record for a maintenance ticket and log its AuditLog entry.

    - Locks the parent MaintenanceTicket row with select_for_update(of=('self',)).
    - Enforces manager authorization (active ADMIN/superuser or assigned LAB_INCHARGE).
    - Blocks recording repairs against SCRAPPED tickets.
    - Assigns verified_by=actor strictly server-side.
    - Delegates decimal/cost validation (including max total <= 99999999.99) to RepairHistory.full_clean().
    """
    if ticket is None or not getattr(ticket, 'pk', None):
        raise ValidationError("A saved maintenance ticket is required.")
    if not _is_active_authenticated_user(actor):
        raise PermissionDenied("Authentication is required to record repair history.")

    clean_action = (action_taken or '').strip()
    clean_technician = (technician_name or '').strip()
    clean_parts = (parts_replaced or '').strip()
    clean_invoice = (invoice_number or '').strip()

    field_errors = {}
    if not clean_action:
        field_errors['action_taken'] = "Describe the corrective action taken."
    if not clean_technician:
        field_errors['technician_name'] = "Enter the technician or service agency name."
    if repair_type not in RepairHistory.RepairType.values:
        field_errors['repair_type'] = "Select a valid repair source."
    if completion_date is None:
        field_errors['completion_date'] = "Select a service completion date."
    valid_conditions = {
        choice[0] for choice in RepairHistory._meta.get_field('post_repair_condition').choices
    }
    if post_repair_condition not in valid_conditions:
        field_errors['post_repair_condition'] = "Select a valid post-repair condition."
    if field_errors:
        raise ValidationError(field_errors)

    try:
        with transaction.atomic():
            locked = (
                MaintenanceTicket.objects.select_for_update(of=('self',))
                .select_related(
                    'laboratory',
                    'resource',
                    'resource__laboratory',
                    'workstation',
                    'workstation__laboratory',
                )
                .filter(pk=ticket.pk)
                .first()
            )
            if locked is None:
                raise ValidationError("Selected maintenance ticket could not be found.")
            _authorize_ticket_manager(actor, locked)
            if locked.status == _STATUS.SCRAPPED:
                raise ValidationError(
                    "Cannot record repair history for a scrapped maintenance ticket."
                )

            repair = RepairHistory(
                ticket=locked,
                action_taken=clean_action,
                parts_replaced=clean_parts or None,
                repair_type=repair_type,
                technician_name=clean_technician,
                labor_cost=labor_cost,
                parts_cost=parts_cost,
                invoice_number=clean_invoice or None,
                completion_date=completion_date,
                post_repair_condition=post_repair_condition,
                verified_by=actor,
            )
            repair.full_clean()
            repair.save()

            log_audit_event(
                actor=actor,
                action=AuditLog.AuditAction.CREATE,
                target=repair,
                request=request,
                changes={
                    'event': 'repair_history_recorded',
                    'source': 'portal',
                    'ticket_number': locked.ticket_number,
                    'repair_type': repair.repair_type,
                    'total_cost': str(repair.total_cost),
                    'completion_date': repair.completion_date.isoformat(),
                },
            )
        return repair
    except (IntegrityError, DataError) as exc:
        raise ValidationError(
            "Unable to record the repair history entry due to a database constraint conflict. Please try again."
        ) from exc
