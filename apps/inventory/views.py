from collections import defaultdict
import uuid

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.db.models import Count, Q, Sum
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from django.urls import reverse_lazy
from django.views.generic import ListView, UpdateView

from apps.core.audit import log_audit_event
from apps.core.models import AuditLog
from apps.departments.models import Laboratory
from apps.inventory.forms import ResourceOperationalForm
from apps.inventory.models import InstalledSoftware, Resource, ResourceCategory
from apps.users.models import User
from apps.users.permissions import RoleRequiredMixin, user_can_manage_laboratory

_CATEGORY_ICON_MAP = {
    'computer-equipment': 'bi-pc-display',
    'audio-visual-equipment': 'bi-speaker',
    'networking-equipment': 'bi-router',
    'printers-peripherals': 'bi-printer',
    'power-cooling-infrastructure': 'bi-lightning-charge',
    'electronics-embedded-equipment': 'bi-cpu',
}
_DEFAULT_CATEGORY_ICON = 'bi-box-seam'


def _parse_uuid(raw_value):
    """Parse a UUID string safely, returning None for empty or malformed values."""
    text = (raw_value or '').strip()
    if not text:
        return None
    try:
        return uuid.UUID(text)
    except (ValueError, TypeError, AttributeError):
        return None


def _is_admin_user(user) -> bool:
    """Return True when actor is an authenticated ADMIN or superuser."""
    return bool(
        user is not None
        and user.is_authenticated
        and (user.is_superuser or user.role == User.Role.ADMIN)
    )


def _category_icon(slug: str) -> str:
    """Return a Bootstrap Icon class for a category slug."""
    return _CATEGORY_ICON_MAP.get(slug, _DEFAULT_CATEGORY_ICON)


def _build_installed_software_context(user, *, lab_uuid=None, invalid_lab: bool = False) -> dict:
    """Return privacy-safe installed software context, stripping licensing for non-Admins."""
    can_view_software_licensing = _is_admin_user(user)
    if invalid_lab:
        return {
            'can_view_software_licensing': can_view_software_licensing,
            'installed_software_list': [],
        }

    software_qs = InstalledSoftware.objects.select_related('laboratory').order_by(
        'laboratory__room_number', 'name'
    )
    if lab_uuid is not None:
        software_qs = software_qs.filter(laboratory_id=lab_uuid)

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
    return {
        'can_view_software_licensing': can_view_software_licensing,
        'installed_software_list': installed_software_list,
    }


def _build_student_category_summaries(*, lab_uuid=None, invalid_lab: bool = False) -> list[dict]:
    """Build database-driven category summaries in two queries (zero N+1)."""
    if invalid_lab:
        return []

    resource_filter = Q(resources__isnull=False)
    if lab_uuid is not None:
        resource_filter &= Q(resources__laboratory_id=lab_uuid)

    available_filter = (
        resource_filter
        & Q(
            resources__status=Resource.ResourceStatus.AVAILABLE,
            resources__laboratory__is_active=True,
        )
    )

    categories_qs = (
        ResourceCategory.objects.filter(is_consumable=False)
        .annotate(
            record_count=Count('resources', filter=resource_filter, distinct=True),
            total_units=Coalesce(Sum('resources__quantity', filter=resource_filter), 0),
            available_units=Coalesce(
                Sum('resources__available_quantity', filter=available_filter),
                0,
            ),
        )
        .order_by('name')
    )
    if lab_uuid is not None:
        categories_qs = categories_qs.filter(record_count__gt=0)

    categories = list(categories_qs)
    if not categories:
        return []

    # Single query to collect laboratory locations and up to 2 sample item names per category.
    meta_qs = Resource.objects.filter(category__in=categories)
    if lab_uuid is not None:
        meta_qs = meta_qs.filter(laboratory_id=lab_uuid)
    meta_rows = meta_qs.values(
        'category_id',
        'name',
        'laboratory__name',
        'laboratory__room_number',
        'laboratory__is_active',
    ).order_by('laboratory__room_number', 'name')

    labs_by_cat = defaultdict(list)
    seen_labs_by_cat = defaultdict(set)
    samples_by_cat = defaultdict(list)
    seen_samples_by_cat = defaultdict(set)

    for row in meta_rows:
        cat_id = row['category_id']
        lab_key = (row['laboratory__name'], row['laboratory__room_number'])
        if lab_key not in seen_labs_by_cat[cat_id]:
            seen_labs_by_cat[cat_id].add(lab_key)
            labs_by_cat[cat_id].append({
                'name': row['laboratory__name'],
                'room_number': row['laboratory__room_number'],
                'is_active': row['laboratory__is_active'],
            })
        item_name = row['name']
        if item_name not in seen_samples_by_cat[cat_id] and len(samples_by_cat[cat_id]) < 2:
            seen_samples_by_cat[cat_id].add(item_name)
            samples_by_cat[cat_id].append(item_name)

    return [
        {
            'category': cat,
            'name': cat.name,
            'slug': cat.slug,
            'description': cat.description or '',
            'icon': _category_icon(cat.slug),
            'record_count': cat.record_count,
            'total_units': cat.total_units,
            'available_units': cat.available_units,
            'laboratories': labs_by_cat[cat.pk],
            'sample_items': samples_by_cat[cat.pk],
        }
        for cat in categories
    ]


def _serialize_student_resource_card(resource: Resource) -> dict:
    """Return a student-safe resource card dict without asset tags, costs, or admin fields."""
    if resource.brand or resource.model_number:
        brand_model = f'{resource.brand} {resource.model_number}'.strip()
    else:
        brand_model = (resource.brand_model or '').strip()

    is_available = resource.is_available
    if is_available:
        status_label = 'Available'
    elif not resource.laboratory.is_active:
        status_label = 'Lab Inactive'
    elif resource.status == Resource.ResourceStatus.AVAILABLE:
        status_label = 'Unavailable'
    else:
        status_label = resource.get_status_display()

    return {
        'name': resource.name,
        'category_name': resource.category.name,
        'category_slug': resource.category.slug,
        'brand_model': brand_model,
        'specifications_display': resource.specifications_display,
        'laboratory_name': resource.laboratory.name,
        'laboratory_room': resource.laboratory.room_number,
        'laboratory_is_active': resource.laboratory.is_active,
        'available_quantity': resource.available_quantity if is_available else 0,
        'total_quantity': resource.quantity,
        'is_available': is_available,
        'status_label': status_label,
    }


def _aggregate_resource_totals(queryset) -> dict:
    """Compute total and active-lab available physical units in one aggregate query."""
    return queryset.aggregate(
        total_physical_units=Coalesce(Sum('quantity'), 0),
        available_physical_units=Coalesce(
            Sum(
                'available_quantity',
                filter=Q(
                    status=Resource.ResourceStatus.AVAILABLE,
                    laboratory__is_active=True,
                ),
            ),
            0,
        ),
    )


class InventoryCatalogView(LoginRequiredMixin, ListView):
    """Displays category-based catalog for Students and full operational table for staff."""

    model = Resource
    context_object_name = 'resources'

    def get_template_names(self):
        if self.request.user.is_student:
            return ['inventory/student_catalog.html']
        return ['inventory/resource_list.html']

    def get_paginate_by(self, queryset):
        if self.request.user.is_student:
            return 12
        return None

    def get_queryset(self):
        user = self.request.user
        queryset = Resource.objects.select_related('category', 'laboratory').order_by(
            'laboratory__room_number', 'name', 'asset_tag'
        )
        raw_lab = (self.request.GET.get('laboratory') or '').strip()
        raw_category = (self.request.GET.get('category') or '').strip()
        raw_availability = (self.request.GET.get('availability') or '').strip().lower()
        status_filter = (self.request.GET.get('status') or '').strip()
        query = (self.request.GET.get('q') or '').strip()

        self._selected_lab_uuid = None
        self._invalid_lab_filter = False
        self._selected_category_value = raw_category
        self._selected_availability = raw_availability if raw_availability in ('all', 'available', 'unavailable') else ''
        self._selected_status = status_filter
        self._search_query = query
        self._invalid_category_filter = False

        if raw_lab:
            lab_uuid = _parse_uuid(raw_lab)
            if lab_uuid is None:
                self._invalid_lab_filter = True
                return queryset.none()
            self._selected_lab_uuid = lab_uuid
            queryset = queryset.filter(laboratory_id=lab_uuid)

        if raw_category:
            category_uuid = _parse_uuid(raw_category)
            if category_uuid is not None:
                queryset = queryset.filter(category_id=category_uuid)
            elif user.is_student:
                # Allow friendly slug filtering for Student catalog URLs.
                queryset = queryset.filter(category__slug=raw_category, category__is_consumable=False)
            else:
                self._invalid_category_filter = True
                return queryset.none()

        if user.is_student and self._selected_availability == 'available':
            queryset = queryset.filter(
                status=Resource.ResourceStatus.AVAILABLE,
                available_quantity__gt=0,
                laboratory__is_active=True,
            )
        elif user.is_student and self._selected_availability == 'unavailable':
            queryset = queryset.exclude(
                status=Resource.ResourceStatus.AVAILABLE,
                available_quantity__gt=0,
                laboratory__is_active=True,
            )
        elif status_filter in Resource.ResourceStatus.values:
            queryset = queryset.filter(status=status_filter)
            if user.is_student and status_filter == Resource.ResourceStatus.AVAILABLE:
                queryset = queryset.filter(laboratory__is_active=True, available_quantity__gt=0)

        if query:
            search_q = (
                Q(name__icontains=query)
                | Q(brand__icontains=query)
                | Q(model_number__icontains=query)
            )
            if user.is_student:
                search_q |= Q(category__name__icontains=query)
            else:
                # Never allow Students to probe internal asset tags via search.
                search_q |= Q(asset_tag__icontains=query)
            queryset = queryset.filter(search_q)

        self._filtered_queryset = queryset
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        filtered_qs = getattr(self, '_filtered_queryset', context['object_list'])
        lab_uuid = getattr(self, '_selected_lab_uuid', None)
        invalid_lab = getattr(self, '_invalid_lab_filter', False)
        invalid_category = getattr(self, '_invalid_category_filter', False)
        raw_category = getattr(self, '_selected_category_value', '')
        status_filter = getattr(self, '_selected_status', '')
        query = getattr(self, '_search_query', '')

        totals = _aggregate_resource_totals(filtered_qs)
        software_context = _build_installed_software_context(
            user,
            lab_uuid=lab_uuid,
            invalid_lab=invalid_lab,
        )

        context.update({
            'laboratories': Laboratory.objects.filter(is_active=True).order_by('room_number', 'name'),
            'categories': ResourceCategory.objects.filter(is_consumable=False).order_by('name'),
            'status_choices': Resource.ResourceStatus.choices,
            'selected_laboratory': (self.request.GET.get('laboratory') or '').strip(),
            'selected_category': raw_category,
            'selected_availability': getattr(self, '_selected_availability', ''),
            'selected_status': status_filter,
            'search_query': query,
            'invalid_laboratory': invalid_lab,
            'invalid_category': invalid_category,
            **totals,
            **software_context,
        })

        if user.is_student:
            selected_availability = getattr(self, '_selected_availability', '')
            is_student_filtered = bool(
                query
                or raw_category
                or selected_availability in ('all', 'available', 'unavailable')
                or status_filter in Resource.ResourceStatus.values
                or invalid_category
            )
            category_summaries = (
                []
                if is_student_filtered
                else _build_student_category_summaries(
                    lab_uuid=lab_uuid,
                    invalid_lab=invalid_lab,
                )
            )
            categories_count = (
                len(category_summaries)
                if not is_student_filtered
                else filtered_qs.values('category_id').distinct().count()
            )
            context.update({
                'is_student_filtered': is_student_filtered,
                'category_summaries': category_summaries,
                'categories_count': categories_count,
                'resource_cards': (
                    [_serialize_student_resource_card(item) for item in context['resources']]
                    if is_student_filtered
                    else []
                ),
            })

        return context


class InventoryCategoryDetailView(LoginRequiredMixin, ListView):
    """Student-friendly paginated resource card explorer for a single non-consumable category."""

    model = Resource
    template_name = 'inventory/category_detail.html'
    context_object_name = 'resources'
    paginate_by = 12

    def get_queryset(self):
        self.category = get_object_or_404(
            ResourceCategory,
            slug=self.kwargs['slug'],
            is_consumable=False,
        )
        queryset = (
            Resource.objects.filter(category=self.category)
            .select_related('category', 'laboratory')
            .order_by('laboratory__room_number', 'name', 'brand', 'model_number', 'pk')
        )

        raw_lab = (self.request.GET.get('laboratory') or '').strip()
        availability = (self.request.GET.get('availability') or 'all').strip().lower()
        query = (self.request.GET.get('q') or '').strip()

        self._invalid_lab_filter = False
        self._selected_availability = availability if availability in ('all', 'available', 'unavailable') else 'all'
        self._search_query = query

        if raw_lab:
            lab_uuid = _parse_uuid(raw_lab)
            if lab_uuid is None:
                self._invalid_lab_filter = True
                self._filtered_queryset = queryset.none()
                return queryset.none()
            queryset = queryset.filter(laboratory_id=lab_uuid)

        if self._selected_availability == 'available':
            queryset = queryset.filter(
                status=Resource.ResourceStatus.AVAILABLE,
                available_quantity__gt=0,
                laboratory__is_active=True,
            )
        elif self._selected_availability == 'unavailable':
            queryset = queryset.exclude(
                status=Resource.ResourceStatus.AVAILABLE,
                available_quantity__gt=0,
                laboratory__is_active=True,
            )

        if query:
            queryset = queryset.filter(
                Q(name__icontains=query)
                | Q(brand__icontains=query)
                | Q(model_number__icontains=query)
            )

        self._filtered_queryset = queryset
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        filtered_qs = getattr(self, '_filtered_queryset', context['object_list'])
        totals = _aggregate_resource_totals(filtered_qs)
        context.update({
            'category': self.category,
            'category_icon': _category_icon(self.category.slug),
            'resource_cards': [
                _serialize_student_resource_card(item) for item in context['resources']
            ],
            'laboratories': Laboratory.objects.filter(is_active=True).order_by('room_number', 'name'),
            'selected_laboratory': (self.request.GET.get('laboratory') or '').strip(),
            'selected_availability': self._selected_availability,
            'search_query': self._search_query,
            'invalid_laboratory': self._invalid_lab_filter,
            'matching_records_count': context['paginator'].count if context.get('is_paginated') else len(context['resources']),
            **totals,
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
