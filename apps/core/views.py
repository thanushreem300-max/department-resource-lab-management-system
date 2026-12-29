from django.contrib.auth.decorators import login_required
from django.db.models import Count, F, Q, Sum
from django.shortcuts import redirect, render
from django.views.generic import TemplateView

from apps.core.models import AuditLog
from apps.departments.models import Department, LabReservation, Laboratory
from apps.inventory.models import ConsumableItem, Resource
from apps.maintenance.models import MaintenanceTicket
from apps.maintenance.services import TERMINAL_TICKET_STATUSES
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
        my_complaints = (
            MaintenanceTicket.objects.filter(reported_by=user)
            .select_related(
                'laboratory',
                'resource',
                'resource__laboratory',
                'workstation',
                'workstation__laboratory',
                'updated_by',
            )
            .order_by('-created_at')
        )
        my_reservations = LabReservation.objects.filter(requested_by=user).select_related('laboratory')

        total_units = Resource.objects.aggregate(total=Sum('quantity'))['total'] or 0
        available_units = (
            Resource.objects.filter(
                status=Resource.ResourceStatus.AVAILABLE,
                available_quantity__gt=0,
                laboratory__is_active=True,
            ).aggregate(total=Sum('available_quantity'))['total']
            or 0
        )
        unavailable_units = max(0, total_units - available_units)

        context.update({
            'recent_complaints': my_complaints[:5],
            'total_complaints_count': my_complaints.count(),
            'open_complaints_count': my_complaints.exclude(status__in=TERMINAL_TICKET_STATUSES).count(),
            'resolved_complaints_count': my_complaints.filter(
                status=MaintenanceTicket.MaintenanceStatus.RESOLVED
            ).count(),
            'recent_reservations': my_reservations[:5],
            'reservations_count': my_reservations.count(),
            'available_resources_count': available_units,
            'unavailable_resources_count': unavailable_units,
            'software_installation_guides': [
                {
                    'title': 'Jupyter Notebook Installation',
                    'description': 'Watch this demonstration to learn how to install Jupyter Notebook.',
                    'video_path': 'videos/jupyter-notebook-installation.mp4',
                },
            ],
        })
        return context


class FacultyDashboardView(RoleRequiredMixin, TemplateView):
    """Dashboard restricted to FACULTY users (read-only lab info and problem reports)."""

    allowed_roles = (User.Role.FACULTY,)
    template_name = 'dashboards/faculty_dashboard.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        target_dept = user.department
        department_labs = (
            Laboratory.objects.filter(department=target_dept, is_active=True)
            .select_related('in_charge')
            .order_by('room_number', 'code')
            if target_dept
            else Laboratory.objects.none()
        )
        relevant_complaints = (
            MaintenanceTicket.objects.filter(
                Q(laboratory__in=department_labs)
                | Q(laboratory__isnull=True, resource__laboratory__in=department_labs)
                | Q(
                    laboratory__isnull=True,
                    resource__isnull=True,
                    workstation__laboratory__in=department_labs,
                )
            )
            .select_related(
                'laboratory',
                'resource',
                'resource__laboratory',
                'workstation',
                'workstation__laboratory',
                'reported_by',
            )
            .order_by('-created_at')
        )

        context.update({
            'has_department': bool(target_dept),
            'department_labs': department_labs,
            'department_labs_count': department_labs.count(),
            'relevant_complaints': relevant_complaints[:10],
            'open_complaints_count': relevant_complaints.exclude(
                status__in=TERMINAL_TICKET_STATUSES
            ).count(),
            'total_complaints_count': relevant_complaints.count(),
            'my_reservations_count': LabReservation.objects.filter(requested_by=user).count(),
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
        open_tickets = (
            MaintenanceTicket.objects.filter(
                Q(laboratory__in=managed_labs)
                | Q(laboratory__isnull=True, resource__laboratory__in=managed_labs)
                | Q(
                    laboratory__isnull=True,
                    resource__isnull=True,
                    workstation__laboratory__in=managed_labs,
                )
            )
            .exclude(status__in=TERMINAL_TICKET_STATUSES)
            .select_related(
                'laboratory',
                'resource',
                'resource__laboratory',
                'workstation',
                'workstation__laboratory',
                'reported_by',
            )
            .order_by('-created_at')
        )

        context.update({
            'managed_labs': managed_labs,
            'managed_labs_count': managed_labs.count(),
            'lab_resources_count': lab_resources.aggregate(total=Sum('quantity'))['total'] or 0,
            'available_lab_resources_count': (
                lab_resources.filter(status=Resource.ResourceStatus.AVAILABLE)
                .aggregate(total=Sum('available_quantity'))['total']
                or 0
            ),
            'low_stock_consumables': low_stock_consumables[:10],
            'low_stock_count': low_stock_consumables.count(),
            'pending_reservations': pending_reservations[:10],
            'pending_reservations_count': pending_reservations.count(),
            'open_tickets': open_tickets[:10],
            'open_tickets_count': open_tickets.count(),
        })
        return context


class AdminDashboardView(RoleRequiredMixin, TemplateView):
    """Command center dashboard restricted to ADMIN users."""

    allowed_roles = (User.Role.ADMIN,)
    template_name = 'dashboards/admin_dashboard.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        role_counts = {
            row['role']: row['total']
            for row in User.objects.values('role').annotate(total=Count('id'))
        }
        all_tickets = MaintenanceTicket.objects.all()
        context.update({
            'total_users_count': User.objects.count(),
            'total_departments_count': Department.objects.count(),
            'total_labs_count': Laboratory.objects.count(),
            'total_resources_count': Resource.objects.aggregate(total=Sum('quantity'))['total'] or 0,
            'open_tickets_count': all_tickets.exclude(status__in=TERMINAL_TICKET_STATUSES).count(),
            'total_tickets_count': all_tickets.count(),
            'pending_reservations_count': LabReservation.objects.filter(
                status=LabReservation.ReservationStatus.PENDING,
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
