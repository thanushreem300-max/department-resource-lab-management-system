import datetime

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.core.audit import log_audit_event
from apps.core.models import AuditLog
from apps.departments.models import LabReservation, Laboratory
from apps.users.models import User
from apps.users.permissions import user_can_manage_laboratory

RESERVATION_REQUESTER_ROLES = (User.Role.STUDENT, User.Role.FACULTY)
ACTIVE_RESERVATION_STATUSES = (
    LabReservation.ReservationStatus.PENDING,
    LabReservation.ReservationStatus.APPROVED,
)


def _is_active_authenticated_user(actor) -> bool:
    return bool(
        actor is not None
        and getattr(actor, 'is_authenticated', False)
        and getattr(actor, 'is_active', False)
    )


def _authorize_requester(actor):
    """Ensure actor is an active, non-superuser STUDENT or FACULTY requester."""
    if (
        not _is_active_authenticated_user(actor)
        or getattr(actor, 'is_superuser', False)
        or getattr(actor, 'role', None) not in RESERVATION_REQUESTER_ROLES
    ):
        raise PermissionDenied("Only active Student and Faculty accounts can submit lab reservations.")
    return actor


def _authorize_reservation_manager(
    actor,
    laboratory: Laboratory,
    *,
    error_message: str = "You are not authorized to manage reservations for this laboratory.",
):
    """Ensure actor is an active ADMIN/superuser or assigned LAB_INCHARGE for the laboratory."""
    if (
        not _is_active_authenticated_user(actor)
        or laboratory is None
        or not user_can_manage_laboratory(actor, laboratory)
    ):
        raise PermissionDenied(error_message)
    return actor


def _lock_reservation(reservation: LabReservation) -> LabReservation:
    """Lock a saved LabReservation row and load its laboratory relation."""
    if reservation is None or not getattr(reservation, 'pk', None):
        raise ValidationError("A saved lab reservation is required.")
    return (
        LabReservation.objects.select_for_update(of=('self',))
        .select_related('laboratory', 'requested_by', 'approved_by')
        .get(pk=reservation.pk)
    )


def _reservation_audit_snapshot(reservation: LabReservation, *, event: str, **extra) -> dict:
    """Build a safe, privacy-preserving AuditLog changes payload for a LabReservation event."""
    payload = {
        'event': event,
        'laboratory': reservation.laboratory.code,
        'title': reservation.title,
        'reservation_date': reservation.reservation_date.isoformat(),
        'start_time': reservation.start_time.strftime('%H:%M'),
        'end_time': reservation.end_time.strftime('%H:%M'),
        'expected_attendees': reservation.expected_attendees,
        'status': reservation.status,
    }
    payload.update(extra)
    return payload


def _convert_reservation_integrity_error(exc: IntegrityError) -> ValidationError:
    """Convert PostgreSQL reservation overlap constraint violations into a clear ValidationError."""
    if 'exclude_overlapping_lab_reservations' in str(exc):
        return ValidationError(
            "The selected laboratory already has an overlapping pending or approved reservation "
            "for this time slot."
        )
    return ValidationError(
        "Unable to save the lab reservation due to a database constraint conflict."
    )


def _sync_reservation_fields(target: LabReservation, source: LabReservation, fields):
    for field_name in fields:
        setattr(target, field_name, getattr(source, field_name))


def create_lab_reservation(
    *,
    laboratory: Laboratory,
    actor,
    title: str,
    purpose: str,
    reservation_date: datetime.date,
    start_time: datetime.time,
    end_time: datetime.time,
    expected_attendees: int,
    request=None,
) -> LabReservation:
    """
    Atomically create a PENDING whole-laboratory reservation for a Student or Faculty requester.

    Validates actor role, laboratory activity, temporal rules (local date/time), attendee bounds,
    and non-blank text. PostgreSQL's `exclude_overlapping_lab_reservations` constraint remains
    authoritative for conflict prevention under concurrency.
    """
    _authorize_requester(actor)

    if laboratory is None or not getattr(laboratory, 'pk', None):
        raise ValidationError({'laboratory': "A saved laboratory is required."})

    clean_title = (title or '').strip()
    clean_purpose = (purpose or '').strip()
    field_errors = {}
    if not clean_title:
        field_errors['title'] = "Reservation title cannot be blank."
    if not clean_purpose:
        field_errors['purpose'] = "Reservation purpose cannot be blank."
    if not isinstance(reservation_date, datetime.date) or isinstance(reservation_date, datetime.datetime):
        field_errors['reservation_date'] = "A valid reservation date is required."
    if not isinstance(start_time, datetime.time):
        field_errors['start_time'] = "A valid start time is required."
    if not isinstance(end_time, datetime.time):
        field_errors['end_time'] = "A valid end time is required."
    if isinstance(expected_attendees, bool) or not isinstance(expected_attendees, int):
        field_errors['expected_attendees'] = "Expected attendees must be a whole number."
    if field_errors:
        raise ValidationError(field_errors)

    try:
        with transaction.atomic():
            fresh_lab = Laboratory.objects.select_for_update(of=('self',)).get(pk=laboratory.pk)
            if not fresh_lab.is_active:
                raise ValidationError({
                    'laboratory': "Cannot create a reservation for an inactive laboratory."
                })

            reservation = LabReservation(
                laboratory=fresh_lab,
                requested_by=actor,
                title=clean_title,
                purpose=clean_purpose,
                reservation_date=reservation_date,
                start_time=start_time,
                end_time=end_time,
                expected_attendees=expected_attendees,
                status=LabReservation.ReservationStatus.PENDING,
            )
            reservation.full_clean(exclude=['timespan'])
            reservation.save()

            log_audit_event(
                actor=actor,
                action=AuditLog.AuditAction.CREATE,
                target=reservation,
                request=request,
                changes=_reservation_audit_snapshot(
                    reservation,
                    event='lab_reservation_created',
                ),
            )
    except IntegrityError as exc:
        raise _convert_reservation_integrity_error(exc) from exc

    return reservation


def approve_lab_reservation(
    *,
    reservation: LabReservation,
    actor,
    decision_notes: str = '',
    request=None,
) -> LabReservation:
    """Atomically approve a PENDING reservation within the manager's authorized laboratory scope."""
    try:
        with transaction.atomic():
            locked_res = _lock_reservation(reservation)
            _authorize_reservation_manager(actor, locked_res.laboratory)

            if locked_res.status != LabReservation.ReservationStatus.PENDING:
                raise ValidationError({
                    'status': (
                        f"Only pending reservations can be approved "
                        f"(current status: {locked_res.get_status_display()})."
                    )
                })

            today = timezone.localdate()
            now_time = timezone.localtime().time()
            if locked_res.reservation_date < today or (
                locked_res.reservation_date == today and locked_res.start_time <= now_time
            ):
                raise ValidationError({
                    'reservation_date': "Cannot approve a reservation whose time slot has already passed."
                })

            previous_status = locked_res.status
            clean_notes = (decision_notes or '').strip()
            locked_res.status = LabReservation.ReservationStatus.APPROVED
            locked_res.approved_by = actor
            locked_res.decision_notes = clean_notes
            locked_res.save(update_fields=['status', 'approved_by', 'decision_notes'])

            changes = _reservation_audit_snapshot(
                locked_res,
                event='lab_reservation_approved',
                previous_status=previous_status,
                new_status=locked_res.status,
            )
            if clean_notes:
                changes['decision_notes'] = clean_notes

            log_audit_event(
                actor=actor,
                action=AuditLog.AuditAction.UPDATE,
                target=locked_res,
                request=request,
                changes=changes,
            )
    except IntegrityError as exc:
        raise _convert_reservation_integrity_error(exc) from exc

    _sync_reservation_fields(reservation, locked_res, ('status', 'approved_by', 'decision_notes'))
    return locked_res


def reject_lab_reservation(
    *,
    reservation: LabReservation,
    actor,
    decision_notes: str = '',
    request=None,
) -> LabReservation:
    """
    Atomically reject a PENDING reservation within the manager's authorized laboratory scope.

    Permits rejecting past-dated PENDING reservations so stale requests can be closed out cleanly.
    """
    with transaction.atomic():
        locked_res = _lock_reservation(reservation)
        _authorize_reservation_manager(actor, locked_res.laboratory)

        if locked_res.status != LabReservation.ReservationStatus.PENDING:
            raise ValidationError({
                'status': (
                    f"Only pending reservations can be rejected "
                    f"(current status: {locked_res.get_status_display()})."
                )
            })

        previous_status = locked_res.status
        clean_notes = (decision_notes or '').strip()
        locked_res.status = LabReservation.ReservationStatus.REJECTED
        locked_res.approved_by = actor
        locked_res.decision_notes = clean_notes
        locked_res.save(update_fields=['status', 'approved_by', 'decision_notes'])

        changes = _reservation_audit_snapshot(
            locked_res,
            event='lab_reservation_rejected',
            previous_status=previous_status,
            new_status=locked_res.status,
        )
        if clean_notes:
            changes['decision_notes'] = clean_notes

        log_audit_event(
            actor=actor,
            action=AuditLog.AuditAction.UPDATE,
            target=locked_res,
            request=request,
            changes=changes,
        )

    _sync_reservation_fields(reservation, locked_res, ('status', 'approved_by', 'decision_notes'))
    return locked_res


def cancel_lab_reservation(
    *,
    reservation: LabReservation,
    actor,
    decision_notes: str = '',
    request=None,
) -> LabReservation:
    """
    Atomically cancel a reservation.

    - Requesters (STUDENT/FACULTY) may cancel only their own PENDING reservation.
    - Authorized managers (assigned LAB_INCHARGE or ADMIN/superuser) may cancel PENDING or
      APPROVED reservations within their laboratory scope.
    - Permits cancelling past-dated reservations so stale bookings can be cleared cleanly.
    """
    with transaction.atomic():
        locked_res = _lock_reservation(reservation)

        if not _is_active_authenticated_user(actor):
            raise PermissionDenied("You are not authorized to cancel this reservation.")

        is_manager = user_can_manage_laboratory(actor, locked_res.laboratory)
        is_requester_owner = (
            not getattr(actor, 'is_superuser', False)
            and getattr(actor, 'role', None) in RESERVATION_REQUESTER_ROLES
            and locked_res.requested_by_id == actor.id
        )

        if not is_manager and not is_requester_owner:
            raise PermissionDenied("You are not authorized to cancel this reservation.")

        if locked_res.status not in ACTIVE_RESERVATION_STATUSES:
            raise ValidationError({
                'status': (
                    f"Only pending or approved reservations can be cancelled "
                    f"(current status: {locked_res.get_status_display()})."
                )
            })

        if not is_manager and locked_res.status != LabReservation.ReservationStatus.PENDING:
            raise ValidationError({
                'status': (
                    "Requesters can only cancel their own pending reservations. "
                    "Contact the Lab In-Charge or Admin to cancel an approved reservation."
                )
            })

        previous_status = locked_res.status
        clean_notes = (decision_notes or '').strip()
        locked_res.status = LabReservation.ReservationStatus.CANCELLED
        update_fields = ['status']
        if clean_notes:
            locked_res.decision_notes = clean_notes
            update_fields.append('decision_notes')
        locked_res.save(update_fields=update_fields)

        changes = _reservation_audit_snapshot(
            locked_res,
            event='lab_reservation_cancelled',
            previous_status=previous_status,
            new_status=locked_res.status,
        )
        if clean_notes:
            changes['decision_notes'] = clean_notes

        log_audit_event(
            actor=actor,
            action=AuditLog.AuditAction.UPDATE,
            target=locked_res,
            request=request,
            changes=changes,
        )

    _sync_reservation_fields(reservation, locked_res, update_fields)
    return locked_res


def get_laboratory_day_schedule(
    *,
    laboratory: Laboratory,
    reservation_date: datetime.date,
    actor=None,
    include_inactive_statuses: bool = False,
) -> list[LabReservation]:
    """
    Return reservations for a single laboratory and date in deterministic chronological order.

    By default returns only active (PENDING/APPROVED) slots that occupy the schedule.
    """
    if actor is not None and not _is_active_authenticated_user(actor):
        raise PermissionDenied("Authentication is required to view laboratory schedules.")

    if laboratory is None or not getattr(laboratory, 'pk', None):
        raise ValidationError({'laboratory': "A saved laboratory is required."})

    if not isinstance(reservation_date, datetime.date) or isinstance(reservation_date, datetime.datetime):
        raise ValidationError({'reservation_date': "A valid reservation date is required."})

    queryset = (
        LabReservation.objects.filter(
            laboratory_id=laboratory.pk,
            reservation_date=reservation_date,
        )
        .select_related('laboratory', 'requested_by', 'approved_by')
        .order_by('start_time', 'end_time', 'pk')
    )
    if not include_inactive_statuses:
        queryset = queryset.filter(status__in=ACTIVE_RESERVATION_STATUSES)
    return list(queryset)
