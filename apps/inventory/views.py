from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.db.models import Q, Sum
from django.urls import reverse_lazy
from django.views.generic import ListView, UpdateView

from apps.core.audit import log_audit_event
from apps.core.models import AuditLog
from apps.departments.models import Laboratory
from apps.inventory.forms import ResourceOperationalForm
from apps.inventory.models import InstalledSoftware, Resource, ResourceCategory
from apps.users.models import User
from apps.users.permissions import RoleRequiredMixin, user_can_manage_laboratory


class InventoryCatalogView(LoginRequiredMixin, ListView):
    """Displays physical laboratory resources and separately tracked installed software."""

    model = Resource
    template_name = 'inventory/resource_list.html'
    context_object_name = 'resources'

    def get_queryset(self):
        queryset = Resource.objects.select_related('category', 'laboratory').order_by(
            'laboratory__room_number', 'name', 'asset_tag'
        )
        lab_id = (self.request.GET.get('laboratory') or '').strip()
        category_id = (self.request.GET.get('category') or '').strip()
        status_filter = (self.request.GET.get('status') or '').strip()
        query = (self.request.GET.get('q') or '').strip()

        if lab_id:
            queryset = queryset.filter(laboratory_id=lab_id)
        if category_id:
            queryset = queryset.filter(category_id=category_id)
        if status_filter in Resource.ResourceStatus.values:
            queryset = queryset.filter(status=status_filter)
        if query:
            queryset = queryset.filter(
                Q(name__icontains=query)
                | Q(brand__icontains=query)
                | Q(model_number__icontains=query)
                | Q(asset_tag__icontains=query)
            )
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        filtered_qs = context['resources']
        user = self.request.user
        can_view_software_licensing = bool(
            user.is_authenticated and (user.is_superuser or user.role == User.Role.ADMIN)
        )

        software_qs = InstalledSoftware.objects.select_related('laboratory').order_by(
            'laboratory__room_number', 'name'
        )
        lab_id = (self.request.GET.get('laboratory') or '').strip()
        if lab_id:
            software_qs = software_qs.filter(laboratory_id=lab_id)

        selected_fields = ['name', 'version', 'laboratory__name', 'laboratory__room_number', 'notes']
        if can_view_software_licensing:
            selected_fields.append('license_type')

        installed_software_list = [
            {
                'name': item['name'],
                'version': item['version'],
                'laboratory_name': item['laboratory__name'],
                'laboratory_room': item['laboratory__room_number'],
                'notes': item['notes'],
                **({'license_type': item['license_type']} if can_view_software_licensing else {}),
            }
            for item in software_qs.values(*selected_fields)
        ]

        context.update({
            'laboratories': Laboratory.objects.filter(is_active=True).order_by('room_number', 'name'),
            'categories': ResourceCategory.objects.filter(is_consumable=False).order_by('name'),
            'status_choices': Resource.ResourceStatus.choices,
            'selected_laboratory': lab_id,
            'selected_category': (self.request.GET.get('category') or '').strip(),
            'selected_status': (self.request.GET.get('status') or '').strip(),
            'search_query': (self.request.GET.get('q') or '').strip(),
            'total_physical_units': filtered_qs.aggregate(total=Sum('quantity'))['total'] or 0,
            'available_physical_units': filtered_qs.filter(
                status=Resource.ResourceStatus.AVAILABLE
            ).aggregate(total=Sum('available_quantity'))['total'] or 0,
            'can_view_software_licensing': can_view_software_licensing,
            'installed_software_list': installed_software_list,
        })
        return context


class ResourceManageView(RoleRequiredMixin, UpdateView):
    """Allows Admin or assigned Lab In-Charge to manage inventory status and condition."""

    allowed_roles = (User.Role.LAB_INCHARGE, User.Role.ADMIN)
    model = Resource
    form_class = ResourceOperationalForm
    template_name = 'inventory/resource_manage_form.html'
    success_url = reverse_lazy('inventory:resource_list')

    def get_object(self, queryset=None):
        resource = super().get_object(queryset=queryset)
        if not user_can_manage_laboratory(self.request.user, resource.laboratory):
            raise PermissionDenied('You are not assigned as the In-Charge for this resource’s laboratory.')
        return resource

    def form_valid(self, form):
        response = super().form_valid(form)
        log_audit_event(
            actor=self.request.user,
            action=AuditLog.AuditAction.UPDATE,
            target=self.object,
            request=self.request,
            changes={
                'asset_tag': self.object.asset_tag,
                'status': self.object.status,
                'condition': self.object.condition,
                'available_quantity': self.object.available_quantity,
            },
        )
        messages.success(self.request, f'Updated resource {self.object.name} ({self.object.asset_tag}).')
        return response
