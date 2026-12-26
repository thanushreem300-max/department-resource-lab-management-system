import uuid

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q
from django.shortcuts import redirect
from django.urls import reverse_lazy
from django.views.generic import DetailView, FormView, ListView

from apps.departments.models import Laboratory
from apps.inventory.models import Resource
from apps.maintenance.forms import ComplaintStatusUpdateForm, StudentProblemReportForm
from apps.maintenance.models import MaintenanceTicket
from apps.maintenance.services import (
    TERMINAL_TICKET_STATUSES,
    create_maintenance_ticket,
    get_ticket_laboratory,
    is_terminal_ticket_status,
    update_maintenance_ticket_status,
)
from apps.users.models import User
from apps.users.permissions import RoleRequiredMixin, user_can_manage_laboratory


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


class StudentProblemReportCreateView(RoleRequiredMixin, FormView):
    """Allows students to report a laboratory equipment or facility problem."""

    allowed_roles = (User.Role.STUDENT,)
    form_class = StudentProblemReportForm
    template_name = 'maintenance/student_report_form.html'
    success_url = reverse_lazy('maintenance:student_list')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        resources = (
            Resource.objects.filter(laboratory__is_active=True)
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
        context['resources_data'] = payload
        return context

    def form_valid(self, form):
        cleaned = form.cleaned_data
        try:
            ticket = create_maintenance_ticket(
                actor=self.request.user,
                laboratory=cleaned['laboratory'],
                category=cleaned['category'],
                resource=cleaned.get('resource'),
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


class StudentComplaintListView(RoleRequiredMixin, ListView):
    """Lists only the logged-in student's own lab problem reports."""

    allowed_roles = (User.Role.STUDENT,)
    model = MaintenanceTicket
    template_name = 'maintenance/student_complaint_list.html'
    context_object_name = 'complaints'

    def get_queryset(self):
        return (
            MaintenanceTicket.objects.filter(reported_by=self.request.user)
            .select_related('laboratory', 'resource', 'resource__laboratory', 'updated_by')
            .order_by('-created_at')
        )


class StudentComplaintDetailView(RoleRequiredMixin, DetailView):
    """Displays details of a student's own complaint; blocks other students."""

    allowed_roles = (User.Role.STUDENT,)
    model = MaintenanceTicket
    template_name = 'maintenance/student_complaint_detail.html'
    context_object_name = 'complaint'

    def get_queryset(self):
        return MaintenanceTicket.objects.select_related(
            'laboratory', 'resource', 'resource__laboratory', 'reported_by', 'updated_by'
        )

    def get_object(self, queryset=None):
        obj = super().get_object(queryset=queryset)
        if obj.reported_by_id != self.request.user.id:
            raise PermissionDenied('You do not have permission to view another student’s complaint.')
        return obj


class MaintenanceTicketListView(RoleRequiredMixin, ListView):
    """Unified lab complaint & maintenance monitoring list for Lab In-Charge and Admin."""

    allowed_roles = (User.Role.LAB_INCHARGE, User.Role.ADMIN)
    model = MaintenanceTicket
    template_name = 'maintenance/ticket_list.html'
    context_object_name = 'tickets'

    def get_queryset(self):
        queryset = MaintenanceTicket.objects.select_related(
            'laboratory', 'resource', 'resource__laboratory', 'reported_by', 'updated_by'
        ).order_by('-created_at')
        user = self.request.user
        if not (user.is_superuser or user.role == User.Role.ADMIN):
            queryset = queryset.filter(
                Q(laboratory__in_charge=user)
                | Q(laboratory__isnull=True, resource__laboratory__in_charge=user)
            )

        raw_lab = (self.request.GET.get('laboratory') or '').strip()
        status_filter = (self.request.GET.get('status') or '').strip()
        category_filter = (self.request.GET.get('category') or '').strip()
        severity_filter = (self.request.GET.get('severity') or '').strip()
        self._invalid_lab_filter = False

        if raw_lab:
            lab_uuid = _parse_uuid(raw_lab)
            if lab_uuid is None:
                self._invalid_lab_filter = True
                return queryset.none()
            queryset = queryset.filter(
                Q(laboratory_id=lab_uuid)
                | Q(laboratory__isnull=True, resource__laboratory_id=lab_uuid)
            )
        if status_filter in MaintenanceTicket.MaintenanceStatus.values:
            queryset = queryset.filter(status=status_filter)
        if category_filter in MaintenanceTicket.ProblemCategory.values:
            queryset = queryset.filter(category=category_filter)
        if severity_filter in MaintenanceTicket.Severity.values:
            queryset = queryset.filter(severity=severity_filter)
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
            'invalid_laboratory': getattr(self, '_invalid_lab_filter', False),
        })
        return context


class MaintenanceTicketManageView(RoleRequiredMixin, DetailView):
    """Detail and status/remarks update view for Lab In-Charge (assigned labs) and Admin."""

    allowed_roles = (User.Role.LAB_INCHARGE, User.Role.ADMIN)
    model = MaintenanceTicket
    template_name = 'maintenance/ticket_detail.html'
    context_object_name = 'ticket'

    def get_queryset(self):
        return MaintenanceTicket.objects.select_related(
            'laboratory', 'resource', 'resource__laboratory', 'reported_by', 'updated_by'
        ).prefetch_related('repair_history')

    def _check_lab_permission(self, ticket):
        lab = get_ticket_laboratory(ticket)
        if lab is None:
            if not (self.request.user.is_superuser or self.request.user.role == User.Role.ADMIN):
                raise PermissionDenied('You do not have permission to manage this complaint.')
            return
        if not user_can_manage_laboratory(self.request.user, lab):
            raise PermissionDenied('You are not assigned as the In-Charge for this laboratory.')

    def get_object(self, queryset=None):
        obj = super().get_object(queryset=queryset)
        self._check_lab_permission(obj)
        return obj

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if 'form' not in context:
            context['form'] = ComplaintStatusUpdateForm(
                current_status=self.object.status,
                initial={
                    'status': self.object.status,
                    'severity': self.object.severity,
                    'resolution_remarks': self.object.resolution_remarks,
                },
            )
        context['is_terminal_status'] = is_terminal_ticket_status(self.object.status)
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


class FacultyComplaintListView(RoleRequiredMixin, ListView):
    """Read-only view for Faculty to inspect department labs and problem reports."""

    allowed_roles = (User.Role.FACULTY,)
    model = MaintenanceTicket
    template_name = 'maintenance/faculty_lab_reports.html'
    context_object_name = 'complaints'

    def _get_department_labs(self):
        dept = self.request.user.department
        if not dept:
            return Laboratory.objects.none()
        return Laboratory.objects.filter(department=dept, is_active=True).select_related('in_charge')

    def get_queryset(self):
        labs = self._get_department_labs()
        return (
            MaintenanceTicket.objects.filter(
                Q(laboratory__in=labs)
                | Q(laboratory__isnull=True, resource__laboratory__in=labs)
            )
            .select_related('laboratory', 'resource', 'resource__laboratory', 'reported_by', 'updated_by')
            .order_by('-created_at')
        )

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
                )
                .exclude(status__in=TERMINAL_TICKET_STATUSES)
                .values_list('id', 'laboratory_id', 'resource__laboratory_id')
                .distinct()
            )
            for _ticket_id, direct_lab_id, resource_lab_id in open_ticket_labs:
                target_lab_id = direct_lab_id or resource_lab_id
                if target_lab_id in lab_id_set:
                    open_counts[target_lab_id] = open_counts.get(target_lab_id, 0) + 1
        for lab in labs:
            lab.open_tickets_count = open_counts.get(lab.pk, 0)
        context['department_labs'] = labs
        return context
