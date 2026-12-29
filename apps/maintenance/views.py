from decimal import Decimal
import uuid

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Prefetch, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse_lazy
from django.utils import timezone
from django.views import View
from django.views.generic import DetailView, FormView, ListView

from apps.core.models import AuditLog
from apps.departments.models import Laboratory
from apps.inventory.models import Resource
from apps.maintenance.forms import (
    ComplaintStatusUpdateForm,
    RepairHistoryCreateForm,
    StudentProblemReportForm,
)
from apps.maintenance.models import MaintenanceTicket, RepairHistory
from apps.maintenance.services import (
    TERMINAL_TICKET_STATUSES,
    create_maintenance_ticket,
    get_ticket_laboratory,
    is_terminal_ticket_status,
    record_repair_history,
    update_maintenance_ticket_status,
)
from apps.users.models import User
from apps.users.permissions import RoleRequiredMixin, user_can_manage_laboratory
from apps.workstations.models import Workstation

_AUDIT_PANEL_LIMIT = 20
_LIST_PAGE_SIZE = 20


def _parse_uuid(raw_value):
    """Parse a UUID string safely, returning None for empty or malformed values."""
    text = (raw_value or '').strip()
    if not text:
        return None
    try:
        return uuid.UUID(text)
    except (ValueError, TypeError, AttributeError):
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


def _safe_actor_display(actor) -> str:
    """Return a privacy-safe display name without email or university ID."""
    if actor is None:
        return 'System'
    full_name = actor.get_full_name()
    return full_name if full_name else actor.username


def _status_label(value: str | None) -> str:
    if not value:
        return '—'
    try:
        return MaintenanceTicket.MaintenanceStatus(value).label
    except ValueError:
        return str(value)


def _severity_label(value: str | None) -> str:
    if not value:
        return '—'
    try:
        return MaintenanceTicket.Severity(value).label
    except ValueError:
        return str(value)


def _format_audit_summary(entry: AuditLog) -> str:
    """Format an AuditLog entry as a human-readable summary without raw JSON or PII."""
    changes = entry.changes if isinstance(entry.changes, dict) else {}
    event = changes.get('event') or ''
    if event == 'maintenance_ticket_created':
        return (
            f"Complaint reported ({_status_label(changes.get('status'))}"
            f"{', ' + str(changes['laboratory']) if changes.get('laboratory') else ''})"
        )
    if event == 'maintenance_ticket_admin_created':
        return f"Ticket created via Django Admin ({_status_label(changes.get('status'))})"
    if event in ('maintenance_ticket_updated', 'maintenance_ticket_admin_updated'):
        parts = []
        prev_status = changes.get('previous_status')
        new_status = changes.get('new_status')
        if prev_status and new_status and prev_status != new_status:
            parts.append(f"Status: {_status_label(prev_status)} → {_status_label(new_status)}")
        prev_sev = changes.get('previous_severity')
        new_sev = changes.get('new_severity')
        if prev_sev and new_sev and prev_sev != new_sev:
            parts.append(f"Severity: {_severity_label(prev_sev)} → {_severity_label(new_sev)}")
        if changes.get('remarks_changed'):
            parts.append('Resolution remarks updated')
        if event == 'maintenance_ticket_admin_updated':
            changed_fields = changes.get('changed_fields') or []
            if changed_fields:
                parts.append(f"Fields: {', '.join(str(f) for f in changed_fields)}")
            parts.append('via Django Admin')
        return '; '.join(parts) if parts else 'Ticket updated'
    if event == 'maintenance_ticket_admin_deleted':
        return 'Ticket deleted via Django Admin'
    if event == 'repair_history_recorded':
        return (
            f"Repair recorded ({changes.get('repair_type') or '—'}, "
            f"total: ₹{changes.get('total_cost') or '0.00'})"
        )
    if event == 'repair_history_admin_created':
        return (
            f"Repair created via Django Admin ({changes.get('repair_type') or '—'}, "
            f"total: ₹{changes.get('total_cost') or '0.00'})"
        )
    if event == 'repair_history_admin_updated':
        return (
            f"Repair updated via Django Admin ({changes.get('repair_type') or '—'}, "
            f"total: ₹{changes.get('total_cost') or '0.00'})"
        )
    if event == 'repair_history_admin_deleted':
        return (
            f"Repair deleted via Django Admin ({changes.get('repair_type') or '—'}, "
            f"total: ₹{changes.get('total_cost') or '0.00'})"
        )
    if event:
        return str(event).replace('_', ' ').capitalize()
    return entry.get_action_display()


def _user_can_manage_ticket(user, ticket: MaintenanceTicket) -> bool:
    """Return True when an active user can manage the given ticket's effective laboratory."""
    if not (
        user is not None
        and getattr(user, 'is_authenticated', False)
        and getattr(user, 'is_active', False)
    ):
        return False
    lab = get_ticket_laboratory(ticket)
    if lab is None:
        return bool(
            getattr(user, 'is_superuser', False)
            or getattr(user, 'role', None) == User.Role.ADMIN
        )
    return user_can_manage_laboratory(user, lab)


def _build_ticket_manage_context(
    ticket: MaintenanceTicket,
    user,
    *,
    form=None,
    repair_form=None,
    open_repair_form: bool = False,
) -> dict:
    """Build consistent context for MaintenanceTicketManageView and RepairHistoryCreateView."""
    is_manager = _user_can_manage_ticket(user, ticket)
    is_scrapped = ticket.status == MaintenanceTicket.MaintenanceStatus.SCRAPPED
    if form is None:
        form = ComplaintStatusUpdateForm(
            current_status=ticket.status,
            initial={
                'status': ticket.status,
                'severity': ticket.severity,
                'resolution_remarks': ticket.resolution_remarks,
            },
        )
    if is_manager:
        repairs = list(ticket.repair_history.all())
        repair_total_cost = sum((r.total_cost for r in repairs), Decimal('0.00'))
        repair_ids = [str(r.pk) for r in repairs]
        if is_scrapped:
            if repair_form is None:
                open_repair_form = False
        elif repair_form is None:
            repair_form = RepairHistoryCreateForm(
                initial={'completion_date': timezone.localdate()}
            )
        audit_filter = Q(
            target_model='MaintenanceTicket',
            target_object_id=str(ticket.pk),
        ) | Q(
            target_model='RepairHistory',
            changes__ticket_number=ticket.ticket_number,
        )
        if repair_ids:
            audit_filter |= Q(
                target_model='RepairHistory',
                target_object_id__in=repair_ids,
            )
        audit_qs = (
            AuditLog.objects.filter(audit_filter)
            .select_related('actor')
            .order_by('-timestamp', '-id')
        )
        audit_total_count = audit_qs.count()
        recent_audit_entries = [
            {
                'timestamp': entry.timestamp,
                'actor_display': _safe_actor_display(entry.actor),
                'action_display': entry.get_action_display(),
                'summary': _format_audit_summary(entry),
            }
            for entry in audit_qs[:_AUDIT_PANEL_LIMIT]
        ]
    else:
        repairs = []
        repair_total_cost = Decimal('0.00')
        repair_form = None
        open_repair_form = False
        audit_total_count = 0
        recent_audit_entries = []

    return {
        'ticket': ticket,
        'form': form,
        'can_manage_ticket': is_manager,
        'is_terminal_status': is_terminal_ticket_status(ticket.status),
        'is_scrapped_ticket': is_scrapped,
        'repair_history_entries': repairs,
        'repair_total_cost': repair_total_cost,
        'repair_form': repair_form,
        'open_repair_form': open_repair_form,
        'recent_audit_entries': recent_audit_entries,
        'audit_total_count': audit_total_count,
    }


def _check_ticket_manage_permission(user, ticket: MaintenanceTicket):
    if not _user_can_manage_ticket(user, ticket):
        lab = get_ticket_laboratory(ticket)
        if lab is None:
            raise PermissionDenied('You do not have permission to manage this complaint.')
        raise PermissionDenied('You are not assigned as the In-Charge for this laboratory.')


class _SafePaginationMixin:
    """Use Paginator.get_page() so invalid or out-of-range ?page= values return HTTP 200."""

    def paginate_queryset(self, queryset, page_size):
        paginator = self.get_paginator(
            queryset,
            page_size,
            orphans=self.get_paginate_orphans(),
            allow_empty_first_page=self.get_allow_empty(),
        )
        page_number = self.request.GET.get(self.page_kwarg) or 1
        page = paginator.get_page(page_number)
        return paginator, page, page.object_list, page.has_other_pages()


class StudentProblemReportCreateView(RoleRequiredMixin, FormView):
    """Allows students to report a laboratory equipment or facility problem."""

    allowed_roles = (User.Role.STUDENT,)
    form_class = StudentProblemReportForm
    template_name = 'maintenance/student_report_form.html'
    success_url = reverse_lazy('maintenance:student_list')

    def get_initial(self):
        initial = super().get_initial()
        if self.request.method != 'GET':
            return initial

        ws_uuid = _parse_uuid(self.request.GET.get('workstation'))
        if ws_uuid is not None:
            workstation = (
                Workstation.objects.filter(
                    pk=ws_uuid,
                    laboratory__is_active=True,
                )
                .exclude(status=Workstation.OperationalStatus.DECOMMISSIONED)
                .exclude(resource__status=Resource.ResourceStatus.DECOMMISSIONED)
                .select_related('laboratory', 'resource')
                .first()
            )
            if workstation is not None:
                initial['workstation'] = workstation
                initial['laboratory'] = workstation.laboratory
                initial['resource'] = workstation.resource
                return initial

        lab_uuid = _parse_uuid(self.request.GET.get('laboratory'))
        if lab_uuid is not None:
            lab = Laboratory.objects.filter(pk=lab_uuid, is_active=True).first()
            if lab is not None:
                initial['laboratory'] = lab
        return initial

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        resources = (
            Resource.objects.filter(laboratory__is_active=True)
            .exclude(status=Resource.ResourceStatus.DECOMMISSIONED)
            .select_related('laboratory')
            .order_by('laboratory__room_number', 'name')
        )
        # Student-safe labels: omit internal asset_tag codes.
        payload = [
            {
                'id': str(res.pk),
                'laboratory_id': str(res.laboratory_id),
                'label': (
                    f"{res.name} — {res.brand_model}"
                    if res.brand_model
                    else res.name
                ),
            }
            for res in resources
        ]
        workstations = (
            Workstation.objects.filter(laboratory__is_active=True)
            .exclude(status=Workstation.OperationalStatus.DECOMMISSIONED)
            .exclude(resource__status=Resource.ResourceStatus.DECOMMISSIONED)
            .select_related('laboratory', 'resource')
            .order_by('laboratory__room_number', 'code')
        )
        # Student-safe labels: code and seat location only; omit hostname, IP, asset_tag.
        ws_payload = [
            {
                'id': str(ws.pk),
                'laboratory_id': str(ws.laboratory_id),
                'resource_id': str(ws.resource_id),
                'label': (
                    f"{ws.code} — {ws.seat_location}"
                    if ws.seat_location
                    else ws.code
                ),
            }
            for ws in workstations
        ]
        context['resources_data'] = payload
        context['workstations_data'] = ws_payload
        return context

    def form_valid(self, form):
        cleaned = form.cleaned_data
        try:
            ticket = create_maintenance_ticket(
                actor=self.request.user,
                laboratory=cleaned['laboratory'],
                category=cleaned['category'],
                resource=cleaned.get('resource'),
                workstation=cleaned.get('workstation'),
                title=cleaned['title'],
                description=cleaned['description'],
                request=self.request,
            )
        except ValidationError as exc:
            _attach_validation_error(form, exc)
            return self.form_invalid(form)

        messages.success(
            self.request,
            f'Lab problem report {ticket.ticket_number} submitted successfully.',
        )
        return super().form_valid(form)


class StudentComplaintListView(RoleRequiredMixin, _SafePaginationMixin, ListView):
    """Lists only the logged-in student's own lab problem reports."""

    allowed_roles = (User.Role.STUDENT,)
    model = MaintenanceTicket
    template_name = 'maintenance/student_complaint_list.html'
    context_object_name = 'complaints'
    paginate_by = _LIST_PAGE_SIZE

    def get_queryset(self):
        queryset = (
            MaintenanceTicket.objects.filter(reported_by=self.request.user)
            .select_related(
                'laboratory',
                'resource',
                'resource__laboratory',
                'workstation',
                'workstation__laboratory',
                'updated_by',
            )
            .order_by('-created_at', '-pk')
        )
        query = (self.request.GET.get('q') or '').strip()
        if query:
            # Never search by asset_tag or reported_by PII for students.
            queryset = queryset.filter(
                Q(ticket_number__icontains=query)
                | Q(title__icontains=query)
                | Q(description__icontains=query)
                | Q(resource__name__icontains=query)
                | Q(workstation__code__icontains=query)
                | Q(laboratory__name__icontains=query)
                | Q(laboratory__isnull=True, resource__laboratory__name__icontains=query)
                | Q(
                    laboratory__isnull=True,
                    resource__isnull=True,
                    workstation__laboratory__name__icontains=query,
                )
            )
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['search_query'] = (self.request.GET.get('q') or '').strip()
        return context


class StudentComplaintDetailView(RoleRequiredMixin, DetailView):
    """Displays details of a student's own complaint; blocks other students."""

    allowed_roles = (User.Role.STUDENT,)
    model = MaintenanceTicket
    template_name = 'maintenance/student_complaint_detail.html'
    context_object_name = 'complaint'

    def get_queryset(self):
        return MaintenanceTicket.objects.select_related(
            'laboratory',
            'resource',
            'resource__laboratory',
            'workstation',
            'workstation__laboratory',
            'reported_by',
            'updated_by',
        )

    def get_object(self, queryset=None):
        obj = super().get_object(queryset=queryset)
        if obj.reported_by_id != self.request.user.id:
            raise PermissionDenied('You do not have permission to view another student’s complaint.')
        return obj


class MaintenanceTicketListView(RoleRequiredMixin, _SafePaginationMixin, ListView):
    """Unified lab complaint & maintenance monitoring list for Lab In-Charge and Admin."""

    allowed_roles = (User.Role.LAB_INCHARGE, User.Role.ADMIN)
    model = MaintenanceTicket
    template_name = 'maintenance/ticket_list.html'
    context_object_name = 'tickets'
    paginate_by = _LIST_PAGE_SIZE

    def get_queryset(self):
        queryset = MaintenanceTicket.objects.select_related(
            'laboratory',
            'resource',
            'resource__laboratory',
            'workstation',
            'workstation__laboratory',
            'reported_by',
            'updated_by',
        ).order_by('-created_at', '-pk')
        user = self.request.user
        if not (user.is_superuser or user.role == User.Role.ADMIN):
            queryset = queryset.filter(
                Q(laboratory__in_charge=user)
                | Q(laboratory__isnull=True, resource__laboratory__in_charge=user)
                | Q(
                    laboratory__isnull=True,
                    resource__isnull=True,
                    workstation__laboratory__in_charge=user,
                )
            )

        raw_lab = (self.request.GET.get('laboratory') or '').strip()
        status_filter = (self.request.GET.get('status') or '').strip()
        category_filter = (self.request.GET.get('category') or '').strip()
        severity_filter = (self.request.GET.get('severity') or '').strip()
        query = (self.request.GET.get('q') or '').strip()
        self._invalid_lab_filter = False

        if raw_lab:
            lab_uuid = _parse_uuid(raw_lab)
            if lab_uuid is None:
                self._invalid_lab_filter = True
                return queryset.none()
            queryset = queryset.filter(
                Q(laboratory_id=lab_uuid)
                | Q(laboratory__isnull=True, resource__laboratory_id=lab_uuid)
                | Q(
                    laboratory__isnull=True,
                    resource__isnull=True,
                    workstation__laboratory_id=lab_uuid,
                )
            )
        if status_filter in MaintenanceTicket.MaintenanceStatus.values:
            queryset = queryset.filter(status=status_filter)
        if category_filter in MaintenanceTicket.ProblemCategory.values:
            queryset = queryset.filter(category=category_filter)
        if severity_filter in MaintenanceTicket.Severity.values:
            queryset = queryset.filter(severity=severity_filter)
        if query:
            # Never allow searching by reporter email or university_id (USN).
            queryset = queryset.filter(
                Q(ticket_number__icontains=query)
                | Q(title__icontains=query)
                | Q(description__icontains=query)
                | Q(resource__name__icontains=query)
                | Q(workstation__code__icontains=query)
                | Q(laboratory__name__icontains=query)
                | Q(laboratory__code__icontains=query)
                | Q(laboratory__isnull=True, resource__laboratory__name__icontains=query)
                | Q(laboratory__isnull=True, resource__laboratory__code__icontains=query)
                | Q(
                    laboratory__isnull=True,
                    resource__isnull=True,
                    workstation__laboratory__name__icontains=query,
                )
                | Q(
                    laboratory__isnull=True,
                    resource__isnull=True,
                    workstation__laboratory__code__icontains=query,
                )
            )
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        labs = (
            Laboratory.objects.all().order_by('room_number', 'name')
            if (user.is_superuser or user.role == User.Role.ADMIN)
            else Laboratory.objects.filter(in_charge=user).order_by('room_number', 'name')
        )
        context.update({
            'laboratories': labs,
            'status_choices': MaintenanceTicket.MaintenanceStatus.choices,
            'category_choices': MaintenanceTicket.ProblemCategory.choices,
            'severity_choices': MaintenanceTicket.Severity.choices,
            'selected_laboratory': (self.request.GET.get('laboratory') or '').strip(),
            'selected_status': (self.request.GET.get('status') or '').strip(),
            'selected_category': (self.request.GET.get('category') or '').strip(),
            'selected_severity': (self.request.GET.get('severity') or '').strip(),
            'search_query': (self.request.GET.get('q') or '').strip(),
            'invalid_laboratory': getattr(self, '_invalid_lab_filter', False),
        })
        return context


class MaintenanceTicketManageView(RoleRequiredMixin, DetailView):
    """Detail and status/severity/remarks update view for Lab In-Charge and Admin."""

    allowed_roles = (User.Role.LAB_INCHARGE, User.Role.ADMIN)
    model = MaintenanceTicket
    template_name = 'maintenance/ticket_detail.html'
    context_object_name = 'ticket'

    def get_queryset(self):
        return MaintenanceTicket.objects.select_related(
            'laboratory',
            'resource',
            'resource__laboratory',
            'workstation',
            'workstation__laboratory',
            'reported_by',
            'updated_by',
        ).prefetch_related(
            Prefetch(
                'repair_history',
                queryset=RepairHistory.objects.select_related('verified_by').order_by(
                    '-completion_date', '-pk'
                ),
            )
        )

    def _check_lab_permission(self, ticket):
        _check_ticket_manage_permission(self.request.user, ticket)

    def get_object(self, queryset=None):
        obj = super().get_object(queryset=queryset)
        self._check_lab_permission(obj)
        return obj

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            _build_ticket_manage_context(
                self.object,
                self.request.user,
                form=kwargs.get('form'),
                repair_form=kwargs.get('repair_form'),
                open_repair_form=kwargs.get('open_repair_form', False),
            )
        )
        return context

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        previous_status = self.object.status
        previous_remarks = (self.object.resolution_remarks or '').strip()
        previous_severity = self.object.severity

        form = ComplaintStatusUpdateForm(request.POST, current_status=previous_status)
        if not form.is_valid():
            context = self.get_context_data(form=form)
            return self.render_to_response(context)

        new_status = form.cleaned_data['status']
        new_severity = form.cleaned_data.get('severity') or None
        remarks = form.cleaned_data['resolution_remarks']

        try:
            updated = update_maintenance_ticket_status(
                ticket=self.object,
                actor=request.user,
                status=new_status,
                resolution_remarks=remarks,
                severity=new_severity,
                request=request,
            )
        except ValidationError as exc:
            _attach_validation_error(form, exc)
            return self.render_to_response(self.get_context_data(form=form))

        status_changed = updated.status != previous_status
        remarks_changed = (updated.resolution_remarks or '').strip() != previous_remarks
        severity_changed = updated.severity != previous_severity

        if not status_changed and not remarks_changed and not severity_changed:
            messages.info(request, f'No changes were made to complaint {updated.ticket_number}.')
        elif status_changed:
            messages.success(
                request,
                f'Complaint {updated.ticket_number} updated to {updated.get_status_display()}.',
            )
        elif severity_changed and not remarks_changed:
            messages.success(
                request,
                f'Severity updated to {updated.get_severity_display()} for complaint {updated.ticket_number}.',
            )
        elif remarks_changed and not severity_changed:
            messages.success(
                request,
                f'Resolution remarks updated for complaint {updated.ticket_number}.',
            )
        else:
            messages.success(
                request,
                f'Complaint {updated.ticket_number} updated successfully.',
            )
        return redirect('maintenance:ticket_detail', pk=updated.pk)


class RepairHistoryCreateView(RoleRequiredMixin, View):
    """Append-only endpoint for Lab In-Charge / Admin to log a repair history entry."""

    allowed_roles = (User.Role.LAB_INCHARGE, User.Role.ADMIN)

    def _get_ticket(self, pk):
        ticket = get_object_or_404(
            MaintenanceTicket.objects.select_related(
                'laboratory',
                'resource',
                'resource__laboratory',
                'workstation',
                'workstation__laboratory',
                'reported_by',
                'updated_by',
            ).prefetch_related(
                Prefetch(
                    'repair_history',
                    queryset=RepairHistory.objects.select_related('verified_by').order_by(
                        '-completion_date', '-pk'
                    ),
                )
            ),
            pk=pk,
        )
        _check_ticket_manage_permission(self.request.user, ticket)
        return ticket

    def get(self, request, pk, *args, **kwargs):
        ticket = self._get_ticket(pk)
        is_scrapped = ticket.status == MaintenanceTicket.MaintenanceStatus.SCRAPPED
        return render(
            request,
            'maintenance/ticket_detail.html',
            _build_ticket_manage_context(
                ticket,
                request.user,
                open_repair_form=not is_scrapped,
            ),
        )

    def post(self, request, pk, *args, **kwargs):
        ticket = self._get_ticket(pk)
        repair_form = RepairHistoryCreateForm(request.POST)
        if not repair_form.is_valid():
            return render(
                request,
                'maintenance/ticket_detail.html',
                _build_ticket_manage_context(
                    ticket,
                    request.user,
                    repair_form=repair_form,
                    open_repair_form=True,
                ),
            )

        cleaned = repair_form.cleaned_data
        try:
            repair = record_repair_history(
                ticket=ticket,
                actor=request.user,
                action_taken=cleaned['action_taken'],
                parts_replaced=cleaned.get('parts_replaced', ''),
                repair_type=cleaned['repair_type'],
                technician_name=cleaned['technician_name'],
                labor_cost=cleaned['labor_cost'],
                parts_cost=cleaned['parts_cost'],
                invoice_number=cleaned.get('invoice_number', ''),
                completion_date=cleaned['completion_date'],
                post_repair_condition=cleaned['post_repair_condition'],
                request=request,
            )
        except ValidationError as exc:
            _attach_validation_error(repair_form, exc)
            return render(
                request,
                'maintenance/ticket_detail.html',
                _build_ticket_manage_context(
                    ticket,
                    request.user,
                    repair_form=repair_form,
                    open_repair_form=True,
                ),
            )

        messages.success(
            request,
            f'Repair history entry recorded for complaint {ticket.ticket_number} '
            f'(Total: ₹{repair.total_cost:.2f}).',
        )
        return redirect('maintenance:ticket_detail', pk=ticket.pk)


class FacultyComplaintListView(RoleRequiredMixin, _SafePaginationMixin, ListView):
    """Read-only view for Faculty to inspect department labs and problem reports."""

    allowed_roles = (User.Role.FACULTY,)
    model = MaintenanceTicket
    template_name = 'maintenance/faculty_lab_reports.html'
    context_object_name = 'complaints'
    paginate_by = _LIST_PAGE_SIZE

    def _get_department_labs(self):
        dept = self.request.user.department
        if not dept:
            return Laboratory.objects.none()
        return Laboratory.objects.filter(department=dept, is_active=True).select_related('in_charge')

    def get_queryset(self):
        labs = self._get_department_labs()
        queryset = (
            MaintenanceTicket.objects.filter(
                Q(laboratory__in=labs)
                | Q(laboratory__isnull=True, resource__laboratory__in=labs)
                | Q(
                    laboratory__isnull=True,
                    resource__isnull=True,
                    workstation__laboratory__in=labs,
                )
            )
            .select_related(
                'laboratory',
                'resource',
                'resource__laboratory',
                'workstation',
                'workstation__laboratory',
                'reported_by',
                'updated_by',
            )
            .order_by('-created_at', '-pk')
        )
        query = (self.request.GET.get('q') or '').strip()
        if query:
            # Never search by reporter PII or asset_tag for faculty.
            queryset = queryset.filter(
                Q(ticket_number__icontains=query)
                | Q(title__icontains=query)
                | Q(description__icontains=query)
                | Q(resource__name__icontains=query)
                | Q(workstation__code__icontains=query)
                | Q(laboratory__name__icontains=query)
                | Q(laboratory__isnull=True, resource__laboratory__name__icontains=query)
                | Q(
                    laboratory__isnull=True,
                    resource__isnull=True,
                    workstation__laboratory__name__icontains=query,
                )
            )
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        labs = list(self._get_department_labs().order_by('room_number', 'code'))
        open_counts = {}
        if labs:
            lab_ids = [lab.pk for lab in labs]
            lab_id_set = set(lab_ids)
            open_ticket_labs = (
                MaintenanceTicket.objects.filter(
                    Q(laboratory_id__in=lab_ids)
                    | Q(laboratory__isnull=True, resource__laboratory_id__in=lab_ids)
                    | Q(
                        laboratory__isnull=True,
                        resource__isnull=True,
                        workstation__laboratory_id__in=lab_ids,
                    )
                )
                .exclude(status__in=TERMINAL_TICKET_STATUSES)
                .values_list(
                    'id',
                    'laboratory_id',
                    'resource__laboratory_id',
                    'workstation__laboratory_id',
                )
                .distinct()
            )
            for _ticket_id, direct_lab_id, resource_lab_id, ws_lab_id in open_ticket_labs:
                target_lab_id = direct_lab_id or resource_lab_id or ws_lab_id
                if target_lab_id in lab_id_set:
                    open_counts[target_lab_id] = open_counts.get(target_lab_id, 0) + 1
        for lab in labs:
            lab.open_tickets_count = open_counts.get(lab.pk, 0)
        context['department_labs'] = labs
        context['has_department'] = bool(self.request.user.department_id)
        context['search_query'] = (self.request.GET.get('q') or '').strip()
        return context
