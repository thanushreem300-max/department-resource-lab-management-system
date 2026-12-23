import datetime
import uuid

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Count, Q
from django.shortcuts import redirect
from django.urls import reverse_lazy
from django.utils import timezone
from django.views.generic import DetailView, FormView, ListView, TemplateView, UpdateView

from apps.core.audit import log_audit_event
from apps.core.models import AuditLog
from apps.departments.forms import (
    LabReservationCreateForm,
    LabReservationDecisionForm,
    LaboratoryOperationalForm,
    _permitted_reservation_laboratories_for_actor,
)
from apps.departments.models import Department, LabReservation, Laboratory
from apps.departments.services import (
    ACTIVE_RESERVATION_STATUSES,
    RESERVATION_REQUESTER_ROLES,
    approve_lab_reservation,
    cancel_lab_reservation,
    create_lab_reservation,
    get_laboratory_day_schedule,
    reject_lab_reservation,
)
from apps.users.models import User
from apps.users.permissions import RoleRequiredMixin, user_can_manage_laboratory
from apps.workstations.services import get_verifier_display_name

RESERVATION_MANAGER_ROLES = (User.Role.LAB_INCHARGE, User.Role.ADMIN)
RESERVATION_READ_ROLES = (
    User.Role.STUDENT,
    User.Role.FACULTY,
    User.Role.LAB_INCHARGE,
    User.Role.ADMIN,
)


def _is_active_authenticated_user(user) -> bool:
    """Return True when user is authenticated and active."""
    return bool(
        user is not None
        and getattr(user, 'is_authenticated', False)
        and getattr(user, 'is_active', False)
    )


def _is_reservation_admin(user) -> bool:
    """Return True for active ADMIN or superuser accounts."""
    return bool(
        _is_active_authenticated_user(user)
        and (getattr(user, 'is_superuser', False) or getattr(user, 'role', None) == User.Role.ADMIN)
    )


def _is_reservation_requester(user) -> bool:
    """Return True for active, non-superuser STUDENT or FACULTY accounts."""
    return bool(
        _is_active_authenticated_user(user)
        and not getattr(user, 'is_superuser', False)
        and getattr(user, 'role', None) in RESERVATION_REQUESTER_ROLES
    )


def _parse_uuid(raw_value):
    """Parse a UUID string safely, returning None for empty or malformed values."""
    text = (raw_value or '').strip()
    if not text:
        return None
    try:
        return uuid.UUID(text)
    except (ValueError, TypeError, AttributeError):
        return None


def _parse_iso_date(raw_value):
    """Parse an ISO YYYY-MM-DD date string, returning None for empty or malformed values."""
    text = (raw_value or '').strip()
    if not text:
        return None
    try:
        return datetime.date.fromisoformat(text)
    except (ValueError, TypeError):
        return None


def _attach_validation_error(form, exc):
    """Map Django ValidationError field errors onto matching form fields or non-field errors."""
    if hasattr(exc, 'error_dict'):
        for field_name, error_list in exc.error_dict.items():
            target_field = field_name if field_name in form.fields else None
            for err in error_list:
                form.add_error(target_field, err)
        return
    form.add_error(None, exc)


def _base_reservation_queryset():
    """Shared select_related queryset for LabReservation views to avoid N+1 lookups."""
    return LabReservation.objects.select_related(
        'laboratory',
        'laboratory__department',
        'laboratory__in_charge',
        'requested_by',
        'approved_by',
    )


def _readable_reservations_for_user(user):
    """Scope LabReservation queryset strictly by role (no HOD privilege escalation)."""
    base_qs = _base_reservation_queryset()
    if not _is_active_authenticated_user(user):
        return base_qs.none()
    if _is_reservation_admin(user):
        return base_qs
    if getattr(user, 'role', None) == User.Role.LAB_INCHARGE:
        return base_qs.filter(laboratory__in_charge=user)
    if _is_reservation_requester(user):
        return base_qs.filter(requested_by=user)
    return base_qs.none()


def _manageable_reservations_for_user(user):
    """Scope LabReservation queryset to ADMIN/superuser or assigned LAB_INCHARGE labs."""
    base_qs = _base_reservation_queryset()
    if not _is_active_authenticated_user(user):
        return base_qs.none()
    if _is_reservation_admin(user):
        return base_qs
    if getattr(user, 'role', None) == User.Role.LAB_INCHARGE:
        return base_qs.filter(laboratory__in_charge=user)
    return base_qs.none()


def _schedule_laboratories_for_user(user):
    """Scope laboratories visible in reservation filters and schedules by role."""
    if not _is_active_authenticated_user(user):
        return Laboratory.objects.none()
    if _is_reservation_admin(user):
        return Laboratory.objects.select_related('department', 'in_charge').order_by('code')
    if getattr(user, 'role', None) == User.Role.LAB_INCHARGE:
        return (
            Laboratory.objects.filter(in_charge=user)
            .select_related('department', 'in_charge')
            .order_by('code')
        )
    if _is_reservation_requester(user):
        return _permitted_reservation_laboratories_for_actor(user)
    return Laboratory.objects.none()


def _build_schedule_entry(reservation, user, *, is_manager: bool) -> dict:
    """Build a privacy-safe schedule row dict without exposing email or university_id."""
    if is_manager:
        return {
            'id': reservation.pk,
            'start_time': reservation.start_time,
            'end_time': reservation.end_time,
            'status': reservation.status,
            'status_display': reservation.get_status_display(),
            'title': reservation.title,
            'purpose': reservation.purpose,
            'expected_attendees': reservation.expected_attendees,
            'requester_display': get_verifier_display_name(reservation.requested_by),
            'approver_display': (
                get_verifier_display_name(reservation.approved_by)
                if reservation.approved_by_id
                else ''
            ),
            'decision_notes': reservation.decision_notes or '',
            'is_own': reservation.requested_by_id == user.id,
            'slot_label': reservation.title,
            'can_open_detail': True,
        }

    is_own = reservation.requested_by_id == user.id
    return {
        'id': reservation.pk if is_own else None,
        'start_time': reservation.start_time,
        'end_time': reservation.end_time,
        'status': reservation.status,
        'status_display': reservation.get_status_display(),
        'is_own': is_own,
        'slot_label': 'Your Request' if is_own else 'Reserved',
        'can_open_detail': is_own,
    }


def _build_reservation_list_row(reservation, user, *, is_manager: bool) -> dict:
    """Build a safe reservation summary row for list templates without email or USN."""
    return {
        'reservation': reservation,
        'id': reservation.pk,
        'laboratory': reservation.laboratory,
        'title': reservation.title,
        'reservation_date': reservation.reservation_date,
        'start_time': reservation.start_time,
        'end_time': reservation.end_time,
        'expected_attendees': reservation.expected_attendees,
        'status': reservation.status,
        'status_display': reservation.get_status_display(),
        'requester_display': get_verifier_display_name(reservation.requested_by),
        'approver_display': (
            get_verifier_display_name(reservation.approved_by)
            if reservation.approved_by_id
            else ''
        ),
        'is_own': reservation.requested_by_id == user.id,
        'is_manager': is_manager,
    }


class ManagedLabListView(RoleRequiredMixin, ListView):
    """Lists laboratories assigned to the logged-in Lab In-Charge (or all labs for Admin)."""

    allowed_roles = (User.Role.LAB_INCHARGE, User.Role.ADMIN)
    model = Laboratory
    template_name = 'departments/managed_labs.html'
    context_object_name = 'laboratories'

    def get_queryset(self):
        queryset = Laboratory.objects.select_related('department', 'in_charge').order_by('code')
        user = self.request.user
        if user.is_superuser or user.role == User.Role.ADMIN:
            return queryset
        return queryset.filter(in_charge=user)


class ManagedLabUpdateView(RoleRequiredMixin, UpdateView):
    """Allows a Lab In-Charge to manage only laboratories assigned to them (or Admin)."""

    allowed_roles = (User.Role.LAB_INCHARGE, User.Role.ADMIN)
    model = Laboratory
    form_class = LaboratoryOperationalForm
    template_name = 'departments/lab_manage_form.html'
    success_url = reverse_lazy('departments:managed_labs')

    def get_object(self, queryset=None):
        lab = super().get_object(queryset=queryset)
        if not user_can_manage_laboratory(self.request.user, lab):
            raise PermissionDenied('You are not assigned as the In-Charge for this laboratory.')
        return lab

    def form_valid(self, form):
        response = super().form_valid(form)
        log_audit_event(
            actor=self.request.user,
            action=AuditLog.AuditAction.UPDATE,
            target=self.object,
            request=self.request,
            changes={
                'lab_code': self.object.code,
                'is_active': self.object.is_active,
                'seating_capacity': self.object.seating_capacity,
                'total_workstations': self.object.total_workstations,
            },
        )
        messages.success(self.request, f'Laboratory {self.object.code} updated successfully.')
        return response


class DepartmentAdminListView(RoleRequiredMixin, ListView):
    """Admin-only overview of all academic departments and laboratories."""

    allowed_roles = (User.Role.ADMIN,)
    model = Department
    template_name = 'departments/department_list.html'
    context_object_name = 'departments'

    def get_queryset(self):
        return Department.objects.select_related('hod').prefetch_related('laboratories__in_charge').order_by('name')


class LabReservationListView(RoleRequiredMixin, ListView):
    """Role-scoped list of whole-laboratory reservations with safe filtering and summaries."""

    allowed_roles = RESERVATION_READ_ROLES
    model = LabReservation
    template_name = 'departments/reservation_list.html'
    context_object_name = 'reservations'
    paginate_by = 25

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and not getattr(request.user, 'is_active', False):
            raise PermissionDenied("Your account is inactive.")
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        user = self.request.user
        base_qs = _readable_reservations_for_user(user).order_by(
            '-reservation_date',
            'start_time',
            'end_time',
            'pk',
        )
        self.base_scoped_queryset = base_qs

        queryset = base_qs
        status_filter = (self.request.GET.get('status') or '').strip().upper()
        raw_lab = (self.request.GET.get('laboratory') or '').strip()
        raw_date = (self.request.GET.get('date') or '').strip()
        query = (self.request.GET.get('q') or '').strip()

        if status_filter and status_filter in LabReservation.ReservationStatus.values:
            queryset = queryset.filter(status=status_filter)

        if raw_lab:
            lab_uuid = _parse_uuid(raw_lab)
            if lab_uuid is None:
                return queryset.none()
            queryset = queryset.filter(laboratory_id=lab_uuid)

        if raw_date:
            parsed_date = _parse_iso_date(raw_date)
            if parsed_date is None:
                return queryset.none()
            queryset = queryset.filter(reservation_date=parsed_date)

        if query:
            search_q = (
                Q(title__icontains=query)
                | Q(purpose__icontains=query)
                | Q(laboratory__code__icontains=query)
                | Q(laboratory__name__icontains=query)
            )
            is_manager = _is_reservation_admin(user) or (
                getattr(user, 'role', None) == User.Role.LAB_INCHARGE
            )
            if is_manager:
                # Never allow searching by email or university_id (USN).
                search_q |= (
                    Q(requested_by__first_name__icontains=query)
                    | Q(requested_by__last_name__icontains=query)
                    | Q(requested_by__username__icontains=query)
                )
            queryset = queryset.filter(search_q)

        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        base_qs = getattr(self, 'base_scoped_queryset', _readable_reservations_for_user(user))

        summary_counts = base_qs.aggregate(
            total_reservations=Count('id'),
            pending_reservations=Count('id', filter=Q(status=LabReservation.ReservationStatus.PENDING)),
            approved_reservations=Count('id', filter=Q(status=LabReservation.ReservationStatus.APPROVED)),
            rejected_reservations=Count('id', filter=Q(status=LabReservation.ReservationStatus.REJECTED)),
            cancelled_reservations=Count('id', filter=Q(status=LabReservation.ReservationStatus.CANCELLED)),
        )

        is_manager = _is_reservation_admin(user) or (
            getattr(user, 'role', None) == User.Role.LAB_INCHARGE
        )
        is_requester = _is_reservation_requester(user)
        has_department = bool(getattr(user, 'department_id', None))
        selected_status = (self.request.GET.get('status') or '').strip().upper()
        if selected_status not in LabReservation.ReservationStatus.values:
            selected_status = ''

        page_reservations = context.get('reservations', ())
        reservation_rows = [
            _build_reservation_list_row(res, user, is_manager=is_manager)
            for res in page_reservations
        ]

        context.update({
            'reservation_rows': reservation_rows,
            'available_labs': _schedule_laboratories_for_user(user),
            'status_choices': LabReservation.ReservationStatus.choices,
            'selected_status': selected_status,
            'selected_laboratory': (self.request.GET.get('laboratory') or '').strip(),
            'selected_date': (self.request.GET.get('date') or '').strip(),
            'search_query': (self.request.GET.get('q') or '').strip(),
            'is_reservation_manager': is_manager,
            'can_create_reservation': is_requester and has_department,
            'has_department': has_department,
            'reservation_summary': summary_counts,
            **summary_counts,
        })
        return context


class LabReservationCreateView(LoginRequiredMixin, FormView):
    """Submit a new whole-laboratory reservation via create_lab_reservation()."""

    form_class = LabReservationCreateForm
    template_name = 'departments/reservation_create_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        # Explicitly reject superusers, ADMIN, LAB_INCHARGE, and inactive users
        # to match create_lab_reservation() requester rules.
        if not _is_reservation_requester(request.user):
            raise PermissionDenied(
                "Only active Student and Faculty accounts can submit lab reservations."
            )
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['actor'] = self.request.user
        return kwargs

    def get_initial(self):
        initial = super().get_initial()
        raw_lab = (self.request.GET.get('laboratory') or '').strip()
        if raw_lab:
            lab_uuid = _parse_uuid(raw_lab)
            if lab_uuid is not None:
                permitted_lab = (
                    _permitted_reservation_laboratories_for_actor(self.request.user)
                    .filter(pk=lab_uuid)
                    .first()
                )
                if permitted_lab is not None:
                    initial['laboratory'] = permitted_lab

        parsed_date = _parse_iso_date(self.request.GET.get('date'))
        if parsed_date is not None:
            initial['reservation_date'] = parsed_date
        return initial

    def form_valid(self, form):
        try:
            reservation = create_lab_reservation(
                laboratory=form.cleaned_data['laboratory'],
                actor=self.request.user,
                title=form.cleaned_data['title'],
                purpose=form.cleaned_data['purpose'],
                reservation_date=form.cleaned_data['reservation_date'],
                start_time=form.cleaned_data['start_time'],
                end_time=form.cleaned_data['end_time'],
                expected_attendees=form.cleaned_data['expected_attendees'],
                request=self.request,
            )
        except ValidationError as exc:
            _attach_validation_error(form, exc)
            return self.form_invalid(form)

        messages.success(
            self.request,
            f"Reservation request '{reservation.title}' submitted for {reservation.laboratory.code} "
            f"on {reservation.reservation_date.isoformat()} and is pending review.",
        )
        return redirect('departments:reservation_list')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        available_labs = list(_permitted_reservation_laboratories_for_actor(self.request.user))
        context.update({
            'available_labs': available_labs,
            'has_available_labs': bool(available_labs),
            'has_department': bool(getattr(self.request.user, 'department_id', None)),
        })
        return context


class LabReservationScheduleView(RoleRequiredMixin, TemplateView):
    """Privacy-safe day schedule view scoped strictly to the actor's permitted laboratories."""

    allowed_roles = RESERVATION_READ_ROLES
    template_name = 'departments/reservation_schedule.html'

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and not getattr(request.user, 'is_active', False):
            raise PermissionDenied("Your account is inactive.")
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user

        allowed_labs_qs = _schedule_laboratories_for_user(user)
        available_labs = list(allowed_labs_qs)

        raw_lab = (self.request.GET.get('laboratory') or '').strip()
        selected_lab = None
        invalid_laboratory = False

        if raw_lab:
            lab_uuid = _parse_uuid(raw_lab)
            if lab_uuid is None:
                invalid_laboratory = True
            else:
                selected_lab = next((lab for lab in available_labs if lab.pk == lab_uuid), None)
                if selected_lab is None:
                    invalid_laboratory = True
        elif available_labs:
            selected_lab = available_labs[0]

        raw_date = (self.request.GET.get('date') or '').strip()
        invalid_date = False
        if raw_date:
            selected_date = _parse_iso_date(raw_date)
            if selected_date is None:
                selected_date = timezone.localdate()
                invalid_date = True
        else:
            selected_date = timezone.localdate()

        is_manager = bool(
            selected_lab is not None and user_can_manage_laboratory(user, selected_lab)
        )
        include_inactive = is_manager and (
            (self.request.GET.get('include_inactive') or '').strip() in ('1', 'true', 'yes', 'on')
        )

        schedule_entries = []
        if selected_lab is not None and not invalid_date:
            raw_schedule = get_laboratory_day_schedule(
                laboratory=selected_lab,
                reservation_date=selected_date,
                actor=user,
                include_inactive_statuses=include_inactive,
            )
            schedule_entries = [
                _build_schedule_entry(entry, user, is_manager=is_manager)
                for entry in raw_schedule
            ]

        is_requester = _is_reservation_requester(user)
        has_department = bool(getattr(user, 'department_id', None))

        context.update({
            'available_labs': available_labs,
            'selected_laboratory': selected_lab,
            'selected_laboratory_id': str(selected_lab.pk) if selected_lab else '',
            'selected_date': selected_date,
            'schedule_entries': schedule_entries,
            'invalid_laboratory': invalid_laboratory,
            'invalid_date': invalid_date,
            'is_schedule_manager': is_manager,
            'include_inactive': include_inactive,
            'can_create_reservation': is_requester and has_department and bool(available_labs),
            'has_department': has_department,
        })
        return context


class LabReservationDetailView(RoleRequiredMixin, DetailView):
    """Role-scoped reservation detail view with manager-only audit history."""

    allowed_roles = RESERVATION_READ_ROLES
    model = LabReservation
    template_name = 'departments/reservation_detail.html'
    context_object_name = 'reservation'

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and not getattr(request.user, 'is_active', False):
            raise PermissionDenied("Your account is inactive.")
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        return _readable_reservations_for_user(self.request.user)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        reservation = self.object
        user = self.request.user
        is_manager = (
            _is_active_authenticated_user(user)
            and user_can_manage_laboratory(user, reservation.laboratory)
        )
        is_owner = (
            _is_reservation_requester(user)
            and reservation.requested_by_id == user.id
        )
        is_pending = reservation.status == LabReservation.ReservationStatus.PENDING
        is_active_status = reservation.status in ACTIVE_RESERVATION_STATUSES

        context.update({
            'is_reservation_manager': is_manager,
            'is_reservation_owner': is_owner,
            'can_approve': is_manager and is_pending,
            'can_reject': is_manager and is_pending,
            'can_cancel': (is_manager and is_active_status) or (is_owner and is_pending),
            'requester_display': get_verifier_display_name(reservation.requested_by),
            'approver_display': (
                get_verifier_display_name(reservation.approved_by)
                if reservation.approved_by_id
                else ''
            ),
        })

        if is_manager:
            raw_logs = (
                AuditLog.objects.filter(
                    target_model=LabReservation.__name__,
                    target_object_id=str(reservation.pk),
                )
                .select_related('actor')
                .order_by('-timestamp', '-id')[:20]
            )
            context['recent_audit_entries'] = [
                {
                    'timestamp': entry.timestamp,
                    'actor_display': get_verifier_display_name(entry.actor),
                    'action_display': entry.get_action_display(),
                    'changes': entry.changes,
                }
                for entry in raw_logs
            ]

        return context


class _ReservationDecisionBaseView(RoleRequiredMixin, DetailView):
    """Shared confirmation-GET / service-POST flow for reservation lifecycle actions."""

    model = LabReservation
    context_object_name = 'reservation'
    action_label = ''
    success_verb = ''
    service_function = None

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and not getattr(request.user, 'is_active', False):
            raise PermissionDenied("Your account is inactive.")
        return super().dispatch(request, *args, **kwargs)

    def can_confirm_action(self, reservation, user) -> bool:
        return False

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        reservation = self.object
        user = self.request.user
        is_manager = (
            _is_active_authenticated_user(user)
            and user_can_manage_laboratory(user, reservation.laboratory)
        )
        if 'form' not in context:
            context['form'] = LabReservationDecisionForm()
        context.update({
            'action_label': self.action_label,
            'is_reservation_manager': is_manager,
            'can_confirm_action': self.can_confirm_action(reservation, user),
            'requester_display': get_verifier_display_name(reservation.requested_by),
            'approver_display': (
                get_verifier_display_name(reservation.approved_by)
                if reservation.approved_by_id
                else ''
            ),
        })
        return context

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        form = LabReservationDecisionForm(request.POST)
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(form=form))

        try:
            updated = self.__class__.service_function(
                reservation=self.object,
                actor=request.user,
                decision_notes=form.cleaned_data['decision_notes'],
                request=request,
            )
        except ValidationError as exc:
            _attach_validation_error(form, exc)
            if exc.messages:
                messages.error(request, ' '.join(exc.messages))
            return self.render_to_response(self.get_context_data(form=form))

        messages.success(
            request,
            f"Reservation '{updated.title}' for {updated.laboratory.code} "
            f"was {self.success_verb}.",
        )
        return redirect('departments:reservation_detail', pk=updated.pk)


class LabReservationApproveView(_ReservationDecisionBaseView):
    """Manager-only confirmation and approval of a pending lab reservation."""

    allowed_roles = RESERVATION_MANAGER_ROLES
    template_name = 'departments/reservation_approve_confirm.html'
    action_label = 'Approve Reservation'
    success_verb = 'approved'
    service_function = staticmethod(approve_lab_reservation)

    def get_queryset(self):
        return _manageable_reservations_for_user(self.request.user)

    def can_confirm_action(self, reservation, user) -> bool:
        return (
            _is_active_authenticated_user(user)
            and user_can_manage_laboratory(user, reservation.laboratory)
            and reservation.status == LabReservation.ReservationStatus.PENDING
        )


class LabReservationRejectView(_ReservationDecisionBaseView):
    """Manager-only confirmation and rejection of a pending lab reservation."""

    allowed_roles = RESERVATION_MANAGER_ROLES
    template_name = 'departments/reservation_reject_confirm.html'
    action_label = 'Reject Reservation'
    success_verb = 'rejected'
    service_function = staticmethod(reject_lab_reservation)

    def get_queryset(self):
        return _manageable_reservations_for_user(self.request.user)

    def can_confirm_action(self, reservation, user) -> bool:
        return (
            _is_active_authenticated_user(user)
            and user_can_manage_laboratory(user, reservation.laboratory)
            and reservation.status == LabReservation.ReservationStatus.PENDING
        )


class LabReservationCancelView(_ReservationDecisionBaseView):
    """Confirmation and cancellation by the owning requester (PENDING) or scoped manager."""

    allowed_roles = RESERVATION_READ_ROLES
    template_name = 'departments/reservation_cancel_confirm.html'
    action_label = 'Cancel Reservation'
    success_verb = 'cancelled'
    service_function = staticmethod(cancel_lab_reservation)

    def get_queryset(self):
        return _readable_reservations_for_user(self.request.user)

    def can_confirm_action(self, reservation, user) -> bool:
        is_manager = (
            _is_active_authenticated_user(user)
            and user_can_manage_laboratory(user, reservation.laboratory)
        )
        is_owner = (
            _is_reservation_requester(user)
            and reservation.requested_by_id == user.id
        )
        return (
            (is_manager and reservation.status in ACTIVE_RESERVATION_STATUSES)
            or (is_owner and reservation.status == LabReservation.ReservationStatus.PENDING)
        )
