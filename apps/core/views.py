from django.contrib.auth.decorators import login_required
from django.db.models import Count, F
from django.shortcuts import redirect, render
from django.views.generic import TemplateView

from apps.core.models import AuditLog
from apps.departments.models import Department, LabReservation, Laboratory
from apps.inventory.models import ConsumableItem, Resource
from apps.maintenance.models import MaintenanceTicket
from apps.requests.models import BorrowingRequest
from apps.users.models import User
from apps.users.permissions import RoleRequiredMixin


def home_view(request):
    """Landing view: redirect authenticated users to their role dashboard."""
    if request.user.is_authenticated:
        return redirect('dashboard')
    return render(request, 'core/home.html')


@login_required
def dashboard_router(request):
    """Route each authenticated user to their role-specific dashboard."""
    user = request.user
    if user.is_superuser or user.is_admin_or_hod:
        return redirect('core:admin_dashboard')
    if user.is_lab_incharge:
        return redirect('core:lab_incharge_dashboard')
    if user.is_faculty:
        return redirect('core:faculty_dashboard')
    return redirect('core:student_dashboard')


class StudentDashboardView(RoleRequiredMixin, TemplateView):
    """Dashboard restricted to STUDENT users."""

    allowed_roles = (User.Role.STUDENT,)
    template_name = 'dashboards/student_dashboard.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        my_requests = BorrowingRequest.objects.filter(requester=user).select_related('project_guide')
        my_reservations = LabReservation.objects.filter(requested_by=user).select_related('laboratory')

        context.update({
            'recent_requests': my_requests[:5],
            'total_requests_count': my_requests.count(),
            'active_requests_count': my_requests.filter(
                status__in=[
                    BorrowingRequest.RequestStatus.SUBMITTED,
                    BorrowingRequest.RequestStatus.FACULTY_ENDORSED,
                    BorrowingRequest.RequestStatus.DISPATCHED,
                ]
            ).count(),
            'overdue_requests_count': my_requests.filter(
                status=BorrowingRequest.RequestStatus.OVERDUE
            ).count(),
            'recent_reservations': my_reservations[:5],
            'reservations_count': my_reservations.count(),
            'available_resources_count': Resource.objects.filter(
                status=Resource.ResourceStatus.AVAILABLE
            ).count(),
        })
        return context


class FacultyDashboardView(RoleRequiredMixin, TemplateView):
    """Dashboard restricted to FACULTY users."""

    allowed_roles = (User.Role.FACULTY,)
    template_name = 'dashboards/faculty_dashboard.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        guided_requests = BorrowingRequest.objects.filter(project_guide=user).select_related('requester')
        pending_endorsements = guided_requests.filter(status=BorrowingRequest.RequestStatus.SUBMITTED)
        department_labs = (
            Laboratory.objects.filter(department=user.department, is_active=True)
            if user.department
            else Laboratory.objects.none()
        )

        context.update({
            'pending_endorsements': pending_endorsements[:10],
            'pending_endorsements_count': pending_endorsements.count(),
            'total_guided_count': guided_requests.count(),
            'my_reservations_count': LabReservation.objects.filter(requested_by=user).count(),
            'department_labs': department_labs,
        })
        return context


class LabInChargeDashboardView(RoleRequiredMixin, TemplateView):
    """Dashboard restricted to LAB_INCHARGE users, scoped to assigned labs."""

    allowed_roles = (User.Role.LAB_INCHARGE,)
    template_name = 'dashboards/lab_incharge_dashboard.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        managed_labs = Laboratory.objects.filter(in_charge=user).select_related('department')
        lab_resources = Resource.objects.filter(laboratory__in=managed_labs)
        low_stock_consumables = ConsumableItem.objects.filter(
            laboratory__in=managed_labs,
            quantity_on_hand__lte=F('minimum_threshold'),
        ).select_related('laboratory')
        pending_reservations = LabReservation.objects.filter(
            laboratory__in=managed_labs,
            status=LabReservation.ReservationStatus.PENDING,
        ).select_related('laboratory', 'requested_by')
        open_tickets = MaintenanceTicket.objects.filter(
            resource__laboratory__in=managed_labs,
        ).exclude(
            status__in=[
                MaintenanceTicket.MaintenanceStatus.RESOLVED,
                MaintenanceTicket.MaintenanceStatus.SCRAPPED,
            ]
        ).select_related('resource')

        context.update({
            'managed_labs': managed_labs,
            'managed_labs_count': managed_labs.count(),
            'lab_resources_count': lab_resources.count(),
            'available_lab_resources_count': lab_resources.filter(
                status=Resource.ResourceStatus.AVAILABLE
            ).count(),
            'low_stock_consumables': low_stock_consumables[:10],
            'low_stock_count': low_stock_consumables.count(),
            'pending_reservations': pending_reservations[:10],
            'pending_reservations_count': pending_reservations.count(),
            'open_tickets': open_tickets[:10],
            'open_tickets_count': open_tickets.count(),
        })
        return context


class AdminDashboardView(RoleRequiredMixin, TemplateView):
    """Command center dashboard restricted to ADMIN / HOD users."""

    allowed_roles = (User.Role.ADMIN,)
    template_name = 'dashboards/admin_dashboard.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        role_counts = {
            row['role']: row['total']
            for row in User.objects.values('role').annotate(total=Count('id'))
        }
        context.update({
            'total_users_count': User.objects.count(),
            'total_departments_count': Department.objects.count(),
            'total_labs_count': Laboratory.objects.count(),
            'total_resources_count': Resource.objects.count(),
            'pending_requests_count': BorrowingRequest.objects.filter(
                status__in=[
                    BorrowingRequest.RequestStatus.SUBMITTED,
                    BorrowingRequest.RequestStatus.FACULTY_ENDORSED,
                ]
            ).count(),
            'open_tickets_count': MaintenanceTicket.objects.exclude(
                status__in=[
                    MaintenanceTicket.MaintenanceStatus.RESOLVED,
                    MaintenanceTicket.MaintenanceStatus.SCRAPPED,
                ]
            ).count(),
            'role_counts': {
                'STUDENT': role_counts.get(User.Role.STUDENT, 0),
                'FACULTY': role_counts.get(User.Role.FACULTY, 0),
                'LAB_INCHARGE': role_counts.get(User.Role.LAB_INCHARGE, 0),
                'ADMIN': role_counts.get(User.Role.ADMIN, 0),
            },
            'recent_audit_logs': AuditLog.objects.select_related('actor')[:10],
        })
        return context
