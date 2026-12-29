from datetime import date

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Count, Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse, reverse_lazy
from django.views import View
from django.views.generic import DetailView, FormView, TemplateView

from apps.facilities.forms import (
    FacilityRequestAdminRemarksForm,
    FacilityRequestCreateForm,
    FacilityRequestRejectForm,
)
from apps.facilities.models import DepartmentFacilityRequest
from apps.facilities.services import (
    ALLOWED_STATUS_TRANSITIONS,
    FACILITY_REQUESTER_ROLES,
    add_facility_admin_remarks,
    create_facility_request,
    get_scoped_facility_requests,
    transition_facility_request,
)
from apps.users.models import User
from apps.users.permissions import RoleRequiredMixin

_CATEGORY_ICON_MAP = {
    DepartmentFacilityRequest.Category.FURNITURE: 'bi-lamp',
    DepartmentFacilityRequest.Category.WATER_FACILITIES: 'bi-droplet-fill',
    DepartmentFacilityRequest.Category.STATIONERY: 'bi-journal-bookmark-fill',
    DepartmentFacilityRequest.Category.ELECTRICAL_FACILITIES: 'bi-plug-fill',
    DepartmentFacilityRequest.Category.OTHER_ESSENTIALS: 'bi-box2-heart-fill',
}

_STATUS_BADGE_MAP = {
    DepartmentFacilityRequest.Status.PENDING: 'bg-warning text-dark',
    DepartmentFacilityRequest.Status.APPROVED: 'bg-info text-dark',
    DepartmentFacilityRequest.Status.IN_PROGRESS: 'bg-primary',
    DepartmentFacilityRequest.Status.REJECTED: 'bg-danger',
    DepartmentFacilityRequest.Status.FULFILLED: 'bg-success',
}


def _compute_status_counts(qs) -> dict:
    agg = qs.aggregate(
        total_count=Count('id'),
        pending_count=Count('id', filter=Q(status=DepartmentFacilityRequest.Status.PENDING)),
        approved_count=Count('id', filter=Q(status=DepartmentFacilityRequest.Status.APPROVED)),
        in_progress_count=Count('id', filter=Q(status=DepartmentFacilityRequest.Status.IN_PROGRESS)),
        rejected_count=Count('id', filter=Q(status=DepartmentFacilityRequest.Status.REJECTED)),
        fulfilled_count=Count('id', filter=Q(status=DepartmentFacilityRequest.Status.FULFILLED)),
    )
    return agg


def _apply_common_filters(qs, request):
    category = (request.GET.get('category') or '').strip()
    status = (request.GET.get('status') or '').strip()
    query = (request.GET.get('q') or '').strip()

    if category in DepartmentFacilityRequest.Category.values:
        qs = qs.filter(category=category)
    if status in DepartmentFacilityRequest.Status.values:
        qs = qs.filter(status=status)
    if query:
        qs = qs.filter(
            Q(item_name__icontains=query)
            | Q(location_detail__icontains=query)
            | Q(reason__icontains=query)
            | Q(requested_by__university_id__icontains=query)
            | Q(requested_by__first_name__icontains=query)
            | Q(requested_by__last_name__icontains=query)
        )
    return qs, category, status, query


class FacilityRequesterDashboardView(RoleRequiredMixin, TemplateView):
    allowed_roles = FACILITY_REQUESTER_ROLES
    template_name = 'facilities/requester_dashboard.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        base_qs = get_scoped_facility_requests(self.request.user)
        counts = _compute_status_counts(base_qs)
        filtered_qs, category, status, query = _apply_common_filters(base_qs, self.request)
        context.update({
            **counts,
            'requests_list': filtered_qs,
            'recent_requests': base_qs[:5],
            'category_choices': DepartmentFacilityRequest.Category.choices,
            'status_choices': DepartmentFacilityRequest.Status.choices,
            'selected_category': category,
            'selected_status': status,
            'search_query': query,
            'category_icons': _CATEGORY_ICON_MAP,
            'status_badges': _STATUS_BADGE_MAP,
        })
        return context


class FacilityRequestCreateView(RoleRequiredMixin, FormView):
    allowed_roles = FACILITY_REQUESTER_ROLES
    form_class = FacilityRequestCreateForm
    template_name = 'facilities/request_form.html'
    success_url = reverse_lazy('facilities:requester_dashboard')

    def form_valid(self, form):
        try:
            obj = create_facility_request(
                actor=self.request.user,
                category=form.cleaned_data['category'],
                item_name=form.cleaned_data['item_name'],
                quantity=form.cleaned_data['quantity'],
                location_type=form.cleaned_data['location_type'],
                location_detail=form.cleaned_data['location_detail'],
                reason=form.cleaned_data['reason'],
                request=self.request,
            )
        except (ValidationError, PermissionDenied) as exc:
            form.add_error(None, str(exc))
            return self.form_invalid(form)
        messages.success(self.request, f'Submitted facility requirement request for {obj.item_name} (x{obj.quantity}).')
        return redirect('facilities:request_detail', pk=obj.pk)


class FacilityAdminDashboardView(RoleRequiredMixin, TemplateView):
    allowed_roles = (User.Role.ADMIN,)
    template_name = 'facilities/admin_dashboard.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        base_qs = get_scoped_facility_requests(self.request.user)
        counts = _compute_status_counts(base_qs)
        filtered_qs, category, status, query = _apply_common_filters(base_qs, self.request)

        requester_id = (self.request.GET.get('requester') or '').strip()
        date_from = (self.request.GET.get('date_from') or '').strip()
        date_to = (self.request.GET.get('date_to') or '').strip()

        if requester_id:
            filtered_qs = filtered_qs.filter(requested_by_id=requester_id)
        if date_from:
            try:
                filtered_qs = filtered_qs.filter(created_at__date__gte=date.fromisoformat(date_from))
            except ValueError:
                pass
        if date_to:
            try:
                filtered_qs = filtered_qs.filter(created_at__date__lte=date.fromisoformat(date_to))
            except ValueError:
                pass

        attention_qs = base_qs.filter(
            status__in=[
                DepartmentFacilityRequest.Status.PENDING,
                DepartmentFacilityRequest.Status.APPROVED,
                DepartmentFacilityRequest.Status.IN_PROGRESS,
            ]
        )[:6]

        requesters = (
            User.objects.filter(facility_requests__in=base_qs)
            .distinct()
            .order_by('university_id')
        )

        context.update({
            **counts,
            'requests_list': filtered_qs,
            'attention_requests': attention_qs,
            'requesters': requesters,
            'category_choices': DepartmentFacilityRequest.Category.choices,
            'status_choices': DepartmentFacilityRequest.Status.choices,
            'selected_category': category,
            'selected_status': status,
            'selected_requester': requester_id,
            'date_from': date_from,
            'date_to': date_to,
            'search_query': query,
            'category_icons': _CATEGORY_ICON_MAP,
            'status_badges': _STATUS_BADGE_MAP,
        })
        return context


class FacilityRequestDetailView(RoleRequiredMixin, DetailView):
    allowed_roles = (User.Role.FACULTY, User.Role.LAB_INCHARGE, User.Role.ADMIN)
    model = DepartmentFacilityRequest
    template_name = 'facilities/request_detail.html'
    context_object_name = 'facility_request'

    def get_object(self, queryset=None):
        scoped_qs = get_scoped_facility_requests(self.request.user)
        obj = scoped_qs.filter(pk=self.kwargs['pk']).first()
        if obj is None:
            raise Http404('Department facility request not found.')
        return obj

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        obj = self.object
        allowed_next = ALLOWED_STATUS_TRANSITIONS.get(obj.status, set())
        is_admin = bool(
            self.request.user.is_superuser or self.request.user.role == User.Role.ADMIN
        )
        can_admin_act = is_admin and obj.requested_by_id != self.request.user.id
        context.update({
            'history_entries': obj.history_entries.select_related('actor').order_by('created_at'),
            'is_facility_admin': is_admin,
            'can_admin_act': can_admin_act,
            'can_approve': can_admin_act and DepartmentFacilityRequest.Status.APPROVED in allowed_next,
            'can_reject': can_admin_act and DepartmentFacilityRequest.Status.REJECTED in allowed_next,
            'can_in_progress': can_admin_act and DepartmentFacilityRequest.Status.IN_PROGRESS in allowed_next,
            'can_fulfill': can_admin_act and DepartmentFacilityRequest.Status.FULFILLED in allowed_next,
            'remarks_form': FacilityRequestAdminRemarksForm(initial={'admin_remarks': obj.admin_remarks}),
            'reject_form': FacilityRequestRejectForm(),
            'category_icon': _CATEGORY_ICON_MAP.get(obj.category, 'bi-box2-heart-fill'),
            'status_badge': _STATUS_BADGE_MAP.get(obj.status, 'bg-secondary'),
        })
        return context


class _BaseFacilityAdminTransitionView(RoleRequiredMixin, View):
    allowed_roles = (User.Role.ADMIN,)
    target_status = None

    def post(self, request, pk):
        remarks = (request.POST.get('admin_remarks') or '').strip()
        rejection_reason = (request.POST.get('rejection_reason') or '').strip()
        try:
            obj = transition_facility_request(
                actor=request.user,
                request_id=pk,
                target_status=self.target_status,
                admin_remarks=remarks,
                rejection_reason=rejection_reason,
                http_request=request,
            )
            messages.success(request, f'Request updated to {obj.get_status_display()}.')
        except (ValidationError, PermissionDenied) as exc:
            messages.error(request, str(exc))
        return redirect(reverse('facilities:request_detail', args=[pk]))


class FacilityApproveView(_BaseFacilityAdminTransitionView):
    target_status = DepartmentFacilityRequest.Status.APPROVED


class FacilityRejectView(_BaseFacilityAdminTransitionView):
    target_status = DepartmentFacilityRequest.Status.REJECTED


class FacilityInProgressView(_BaseFacilityAdminTransitionView):
    target_status = DepartmentFacilityRequest.Status.IN_PROGRESS


class FacilityFulfillView(_BaseFacilityAdminTransitionView):
    target_status = DepartmentFacilityRequest.Status.FULFILLED


class FacilityRemarksView(RoleRequiredMixin, View):
    allowed_roles = (User.Role.ADMIN,)

    def post(self, request, pk):
        form = FacilityRequestAdminRemarksForm(request.POST)
        if not form.is_valid():
            messages.error(request, 'Please enter valid administrative remarks.')
            return redirect(reverse('facilities:request_detail', args=[pk]))
        try:
            add_facility_admin_remarks(
                actor=request.user,
                request_id=pk,
                admin_remarks=form.cleaned_data['admin_remarks'],
                http_request=request,
            )
            messages.success(request, 'Administrative remarks saved.')
        except (ValidationError, PermissionDenied) as exc:
            messages.error(request, str(exc))
        return redirect(reverse('facilities:request_detail', args=[pk]))
