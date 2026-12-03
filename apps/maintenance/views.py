import json

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse_lazy
from django.utils import timezone
from django.views.generic import DetailView, FormView, ListView

from apps.core.audit import log_audit_event
from apps.core.models import AuditLog
from apps.departments.models import Department, Laboratory
from apps.inventory.models import Resource
from apps.maintenance.forms import ComplaintStatusUpdateForm, StudentProblemReportForm
from apps.maintenance.models import MaintenanceTicket
from apps.users.models import User
from apps.users.permissions import RoleRequiredMixin, user_can_manage_laboratory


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
        payload = [
            {
                'id': str(res.pk),
                'laboratory_id': str(res.laboratory_id),
                'label': (
                    f"{res.name}"
                    f"{' - ' + res.brand_model if res.brand_model else ''}"
                    f" [{res.asset_tag}]"
                ),
            }
            for res in resources
        ]
        context['resources_json'] = json.dumps(payload)
        return context

    def form_valid(self, form):
        cleaned = form.cleaned_data
        ticket = MaintenanceTicket.objects.create(
            laboratory=cleaned['laboratory'],
            category=cleaned['category'],
            resource=cleaned.get('resource'),
            reported_by=self.request.user,
            title=cleaned['title'],
            description=cleaned['description'],
            status=MaintenanceTicket.MaintenanceStatus.OPEN,
        )
        log_audit_event(
            actor=self.request.user,
            action=AuditLog.AuditAction.DEFECT_LOGGED,
            target=ticket,
            request=self.request,
            changes={
                'ticket_number': ticket.ticket_number,
                'laboratory': ticket.laboratory.code if ticket.laboratory else None,
                'category': ticket.category,
            },
        )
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
            .select_related('laboratory', 'resource', 'updated_by')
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
            'laboratory', 'resource', 'reported_by', 'updated_by'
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
                Q(laboratory__in_charge=user) | Q(resource__laboratory__in_charge=user)
            )

        lab_id = (self.request.GET.get('laboratory') or '').strip()
        status_filter = (self.request.GET.get('status') or '').strip()
        category_filter = (self.request.GET.get('category') or '').strip()
        if lab_id:
            queryset = queryset.filter(Q(laboratory_id=lab_id) | Q(resource__laboratory_id=lab_id))
        if status_filter in MaintenanceTicket.MaintenanceStatus.values:
            queryset = queryset.filter(status=status_filter)
        if category_filter in MaintenanceTicket.ProblemCategory.values:
            queryset = queryset.filter(category=category_filter)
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
            'selected_laboratory': (self.request.GET.get('laboratory') or '').strip(),
            'selected_status': (self.request.GET.get('status') or '').strip(),
            'selected_category': (self.request.GET.get('category') or '').strip(),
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
        lab = ticket.laboratory or (ticket.resource.laboratory if ticket.resource else None)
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
                initial={
                    'status': self.object.status,
                    'resolution_remarks': self.object.resolution_remarks,
                }
            )
        return context

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        form = ComplaintStatusUpdateForm(request.POST)
        if not form.is_valid():
            context = self.get_context_data(form=form)
            return self.render_to_response(context)

        new_status = form.cleaned_data['status']
        remarks = form.cleaned_data['resolution_remarks']
        now = timezone.now()

        self.object.status = new_status
        self.object.resolution_remarks = remarks
        self.object.updated_by = request.user
        self.object.status_updated_at = now
        if new_status == MaintenanceTicket.MaintenanceStatus.RESOLVED:
            self.object.resolved_at = now
        elif self.object.resolved_at is not None and new_status in (
            MaintenanceTicket.MaintenanceStatus.OPEN,
            MaintenanceTicket.MaintenanceStatus.IN_PROGRESS,
        ):
            self.object.resolved_at = None
        self.object.save()

        log_audit_event(
            actor=request.user,
            action=AuditLog.AuditAction.UPDATE,
            target=self.object,
            request=request,
            changes={
                'ticket_number': self.object.ticket_number,
                'status': new_status,
                'resolution_remarks': remarks,
            },
        )
        messages.success(
            request,
            f'Complaint {self.object.ticket_number} updated to {self.object.get_status_display()}.',
        )
        return redirect('maintenance:ticket_detail', pk=self.object.pk)


class FacultyComplaintListView(RoleRequiredMixin, ListView):
    """Read-only view for Faculty to inspect department labs and problem reports."""

    allowed_roles = (User.Role.FACULTY,)
    model = MaintenanceTicket
    template_name = 'maintenance/faculty_lab_reports.html'
    context_object_name = 'complaints'

    def _get_department_labs(self):
        dept = self.request.user.department or Department.objects.filter(code__iexact='AIML').first()
        if not dept:
            return Laboratory.objects.none()
        return Laboratory.objects.filter(department=dept, is_active=True).select_related('in_charge')

    def get_queryset(self):
        labs = self._get_department_labs()
        return (
            MaintenanceTicket.objects.filter(
                Q(laboratory__in=labs) | Q(resource__laboratory__in=labs)
            )
            .select_related('laboratory', 'resource', 'reported_by', 'updated_by')
            .order_by('-created_at')
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['department_labs'] = self._get_department_labs().order_by('room_number', 'code')
        return context
