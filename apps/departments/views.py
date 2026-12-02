from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.urls import reverse_lazy
from django.views.generic import ListView, UpdateView

from apps.core.audit import log_audit_event
from apps.core.models import AuditLog
from apps.departments.forms import LaboratoryOperationalForm
from apps.departments.models import Department, Laboratory
from apps.users.models import User
from apps.users.permissions import RoleRequiredMixin, user_can_manage_laboratory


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
