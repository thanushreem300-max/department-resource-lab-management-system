from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from apps.core.audit import log_audit_event
from apps.core.models import AuditLog
from apps.departments.models import Department
from apps.facilities.models import (
    DepartmentFacilityRequest,
    DepartmentFacilityRequestHistory,
)
from apps.users.models import User

FACILITY_REQUESTER_ROLES = (User.Role.FACULTY, User.Role.LAB_INCHARGE)
FACILITY_ADMIN_ROLES = (User.Role.ADMIN,)

ALLOWED_STATUS_TRANSITIONS = {
    DepartmentFacilityRequest.Status.PENDING: {
        DepartmentFacilityRequest.Status.APPROVED,
        DepartmentFacilityRequest.Status.REJECTED,
    },
    DepartmentFacilityRequest.Status.APPROVED: {
        DepartmentFacilityRequest.Status.IN_PROGRESS,
        DepartmentFacilityRequest.Status.FULFILLED,
    },
    DepartmentFacilityRequest.Status.IN_PROGRESS: {
        DepartmentFacilityRequest.Status.FULFILLED,
    },
    DepartmentFacilityRequest.Status.REJECTED: set(),
    DepartmentFacilityRequest.Status.FULFILLED: set(),
}


def _is_active_authenticated(user) -> bool:
    return bool(
        user is not None
        and getattr(user, 'is_authenticated', False)
        and getattr(user, 'is_active', False)
    )


def _is_facility_admin(user) -> bool:
    return bool(
        _is_active_authenticated(user)
        and (getattr(user, 'is_superuser', False) or getattr(user, 'role', None) == User.Role.ADMIN)
    )


def _is_facility_requester(user) -> bool:
    return bool(
        _is_active_authenticated(user)
        and not getattr(user, 'is_superuser', False)
        and getattr(user, 'role', None) in FACILITY_REQUESTER_ROLES
    )


def _resolve_actor_department(actor) -> Department:
    dept = getattr(actor, 'department', None)
    if dept is not None:
        return dept
    dept = Department.objects.order_by('code').first()
    if dept is None:
        raise ValidationError('No department is configured in the system.')
    return dept


def get_scoped_facility_requests(actor):
    """Return DepartmentFacilityRequest queryset strictly scoped by role and department."""
    if not _is_active_authenticated(actor):
        return DepartmentFacilityRequest.objects.none()
    qs = DepartmentFacilityRequest.objects.select_related(
        'department',
        'requested_by',
        'reviewed_by',
    )
    if _is_facility_admin(actor):
        if not getattr(actor, 'is_superuser', False) and getattr(actor, 'department_id', None):
            qs = qs.filter(department_id=actor.department_id)
        return qs
    if _is_facility_requester(actor):
        qs = qs.filter(requested_by=actor)
        if getattr(actor, 'department_id', None):
            qs = qs.filter(department_id=actor.department_id)
        return qs
    return DepartmentFacilityRequest.objects.none()


def _lock_request_for_admin(actor, req_id) -> DepartmentFacilityRequest:
    if not _is_facility_admin(actor):
        raise PermissionDenied('Only active administrators can manage department facility requests.')
    qs = DepartmentFacilityRequest.objects.select_for_update(of=('self',)).select_related(
        'department',
        'requested_by',
        'reviewed_by',
    )
    req_obj = qs.filter(pk=req_id).first()
    if req_obj is None:
        raise ValidationError('Department facility request not found.')
    if (
        not getattr(actor, 'is_superuser', False)
        and getattr(actor, 'department_id', None)
        and req_obj.department_id != actor.department_id
    ):
        raise PermissionDenied('You cannot manage facility requests outside your department.')
    if req_obj.requested_by_id == getattr(actor, 'id', None):
        raise PermissionDenied('Requesters cannot approve or reject their own requests.')
    return req_obj


@transaction.atomic
def create_facility_request(
    *,
    actor,
    category: str,
    item_name: str,
    quantity: int,
    location_type: str,
    location_detail: str = '',
    reason: str,
    request=None,
) -> DepartmentFacilityRequest:
    """Create a new PENDING department facility request with full history and audit log."""
    if not _is_facility_requester(actor):
        raise PermissionDenied('Only active Faculty and Lab In-Charge accounts can submit department facility requests.')

    clean_item = (item_name or '').strip()
    clean_reason = (reason or '').strip()
    clean_detail = (location_detail or '').strip()
    if quantity is None or int(quantity) < 1:
        raise ValidationError('Quantity must be at least 1.')
    if not clean_item:
        raise ValidationError('Item name is required.')
    if not clean_reason:
        raise ValidationError('Reason or description is required.')

    department = _resolve_actor_department(actor)
    obj = DepartmentFacilityRequest(
        department=department,
        requested_by=actor,
        category=category,
        item_name=clean_item,
        quantity=int(quantity),
        location_type=location_type,
        location_detail=clean_detail,
        reason=clean_reason,
        status=DepartmentFacilityRequest.Status.PENDING,
    )
    obj.full_clean()
    obj.save()

    DepartmentFacilityRequestHistory.objects.create(
        request=obj,
        actor=actor,
        from_status='',
        to_status=DepartmentFacilityRequest.Status.PENDING,
        note=f'Submitted request for {obj.item_name} (x{obj.quantity}) at {obj.location_display}.',
    )
    log_audit_event(
        actor=actor,
        action=AuditLog.AuditAction.CREATE,
        target=obj,
        request=request,
        changes={
            'category': obj.category,
            'item_name': obj.item_name,
            'quantity': obj.quantity,
            'location': obj.location_display,
            'status': obj.status,
        },
    )
    return obj


@transaction.atomic
def transition_facility_request(
    *,
    actor,
    request_id,
    target_status: str,
    admin_remarks: str = '',
    rejection_reason: str = '',
    http_request=None,
) -> DepartmentFacilityRequest:
    """Validate and apply an Admin workflow status transition with history and audit logging."""
    obj = _lock_request_for_admin(actor, request_id)
    prev_status = obj.status
    allowed = ALLOWED_STATUS_TRANSITIONS.get(prev_status, set())
    if target_status not in allowed:
        raise ValidationError(
            f'Invalid status transition from {obj.get_status_display()} to {DepartmentFacilityRequest.Status(target_status).label}.'
        )

    clean_remarks = (admin_remarks or '').strip()
    clean_rejection = (rejection_reason or '').strip()
    if target_status == DepartmentFacilityRequest.Status.REJECTED and not clean_rejection:
        raise ValidationError('A rejection reason is required when rejecting a request.')

    now = timezone.now()
    obj.status = target_status
    obj.reviewed_by = actor
    obj.reviewed_at = now
    if clean_remarks:
        obj.admin_remarks = clean_remarks
    if target_status == DepartmentFacilityRequest.Status.REJECTED:
        obj.rejection_reason = clean_rejection
    if target_status == DepartmentFacilityRequest.Status.FULFILLED:
        obj.fulfilled_at = now
    obj.save()

    note_parts = [f'Status changed from {DepartmentFacilityRequest.Status(prev_status).label} to {obj.get_status_display()}.']
    if clean_rejection:
        note_parts.append(f'Rejection reason: {clean_rejection}')
    if clean_remarks:
        note_parts.append(f'Admin remarks: {clean_remarks}')

    DepartmentFacilityRequestHistory.objects.create(
        request=obj,
        actor=actor,
        from_status=prev_status,
        to_status=target_status,
        note=' '.join(note_parts),
    )
    log_audit_event(
        actor=actor,
        action=AuditLog.AuditAction.UPDATE,
        target=obj,
        request=http_request,
        changes={
            'from_status': prev_status,
            'to_status': target_status,
            'admin_remarks': clean_remarks,
            'rejection_reason': clean_rejection,
        },
    )
    return obj


@transaction.atomic
def add_facility_admin_remarks(
    *,
    actor,
    request_id,
    admin_remarks: str,
    http_request=None,
) -> DepartmentFacilityRequest:
    """Update administrative remarks without changing workflow status."""
    obj = _lock_request_for_admin(actor, request_id)
    clean_remarks = (admin_remarks or '').strip()
    if not clean_remarks:
        raise ValidationError('Please enter administrative remarks.')

    obj.admin_remarks = clean_remarks
    obj.reviewed_by = actor
    obj.reviewed_at = timezone.now()
    obj.save(update_fields=['admin_remarks', 'reviewed_by', 'reviewed_at', 'updated_at'])

    DepartmentFacilityRequestHistory.objects.create(
        request=obj,
        actor=actor,
        from_status=obj.status,
        to_status=obj.status,
        note=f'Admin remarks updated: {clean_remarks}',
    )
    log_audit_event(
        actor=actor,
        action=AuditLog.AuditAction.UPDATE,
        target=obj,
        request=http_request,
        changes={'admin_remarks': clean_remarks, 'status': obj.status},
    )
    return obj
