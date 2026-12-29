import hashlib
import hmac
import json
import uuid

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.views.generic import CreateView, DetailView, FormView, ListView, UpdateView

from apps.core.audit import log_audit_event
from apps.core.models import AuditLog
from apps.departments.models import Laboratory
from apps.inventory.models import Resource
from apps.maintenance.models import MaintenanceTicket
from apps.maintenance.services import TERMINAL_TICKET_STATUSES
from apps.users.models import User
from apps.users.permissions import RoleRequiredMixin, user_can_manage_laboratory, user_has_role
from apps.workstations.forms import (
    SoftwareRequirementCreateForm,
    SoftwareRequirementLifecycleReasonForm,
    SoftwareRequirementNotesForm,
    SoftwareRequirementReplaceForm,
    WORKSTATION_MANAGER_ROLES,
    WorkstationRegistrationForm,
    WorkstationStatusForm,
    WorkstationUpdateForm,
    WorkstationVerificationHeaderForm,
    WorkstationVerificationItemForm,
    WorkstationVerificationOSForm,
    _permitted_desktop_resources_for_actor,
    _permitted_laboratories_for_actor,
)
from apps.workstations.models import (
    DESKTOP_CATEGORY_SLUG,
    SoftwareRequirement,
    Workstation,
    WorkstationVerification,
)
from apps.workstations.services import (
    ComplianceReason,
    ComplianceState,
    compute_workstation_compliance,
    compute_workstations_compliance_map,
    create_software_requirement,
    generate_verification_checklist,
    get_verifier_display_name,
    reactivate_software_requirement,
    record_workstation_verification,
    replace_software_requirement,
    retire_software_requirement,
    summarize_workstation_compliance,
    update_software_requirement_notes,
)

WORKSTATION_READ_ROLES = (User.Role.ADMIN, User.Role.LAB_INCHARGE, User.Role.FACULTY)

_CONSTRAINT_FIELD_MAP = {
    'unique_ws_lab_code_ci': (
        'code',
        "A workstation with this code already exists in the selected laboratory.",
    ),
    'unique_active_ws_hostname_lab': (
        'hostname',
        "An active workstation with this hostname already exists in this laboratory.",
    ),
    'chk_ws_code_nonempty': (
        'code',
        "Workstation code cannot be blank.",
    ),
}


def _is_admin_user(user):
    """Return True if user is authenticated and holds superuser or ADMIN role."""
    return bool(
        user is not None
        and getattr(user, 'is_authenticated', False)
        and (getattr(user, 'is_superuser', False) or getattr(user, 'role', None) == User.Role.ADMIN)
    )


def _parse_uuid(raw_value):
    """Parse a UUID string safely, returning None for empty or invalid input."""
    text = (raw_value or '').strip()
    if not text:
        return None
    try:
        return uuid.UUID(text)
    except (ValueError, TypeError, AttributeError):
        return None


def _readable_laboratories_for_user(user):
    """Return laboratories readable by user (strictly department-scoped for FACULTY, no fallback)."""
    if not user or not getattr(user, 'is_authenticated', False):
        return Laboratory.objects.none()
    if _is_admin_user(user):
        return Laboratory.objects.order_by('code')
    if user.role == User.Role.LAB_INCHARGE:
        return Laboratory.objects.filter(in_charge=user).order_by('code')
    if user.role == User.Role.FACULTY:
        if user.department_id is None:
            return Laboratory.objects.none()
        return Laboratory.objects.filter(department_id=user.department_id).order_by('code')
    return Laboratory.objects.none()


def _readable_desktop_resources_for_user(user):
    """Return desktop Resources readable by user (strictly department-scoped for FACULTY, no fallback)."""
    if not user or not getattr(user, 'is_authenticated', False):
        return Resource.objects.none()

    queryset = (
        Resource.objects.filter(
            category__is_consumable=False,
            category__slug=DESKTOP_CATEGORY_SLUG,
        )
        .select_related('laboratory', 'category')
        .order_by('laboratory__code', 'asset_tag')
    )
    if _is_admin_user(user):
        return queryset
    if user.role == User.Role.LAB_INCHARGE:
        return queryset.filter(laboratory__in_charge=user)
    if user.role == User.Role.FACULTY:
        if user.department_id is None:
            return Resource.objects.none()
        return queryset.filter(laboratory__department_id=user.department_id)
    return Resource.objects.none()


def _base_workstation_queryset():
    """Shared select_related base queryset to prevent N+1 lookups on list and detail pages."""
    return Workstation.objects.select_related(
        'laboratory',
        'laboratory__department',
        'laboratory__in_charge',
        'resource',
        'resource__category',
    )


def _readable_workstations_for_user(user):
    """Return workstations readable by user (strictly department-scoped for FACULTY, no fallback)."""
    base_qs = _base_workstation_queryset()
    if not user or not getattr(user, 'is_authenticated', False):
        return base_qs.none()
    if _is_admin_user(user):
        return base_qs
    if user.role == User.Role.LAB_INCHARGE:
        return base_qs.filter(laboratory__in_charge=user)
    if user.role == User.Role.FACULTY:
        if user.department_id is None:
            return base_qs.none()
        return base_qs.filter(laboratory__department_id=user.department_id)
    return base_qs.none()


def _manageable_workstations_for_user(user):
    """Return workstations manageable by user (ADMIN/superuser all labs; LAB_INCHARGE assigned labs)."""
    base_qs = _base_workstation_queryset()
    if not user or not getattr(user, 'is_authenticated', False):
        return base_qs.none()
    if _is_admin_user(user):
        return base_qs
    if user.role == User.Role.LAB_INCHARGE:
        return base_qs.filter(laboratory__in_charge=user)
    return base_qs.none()


def _attach_validation_error(form, exc):
    """Map a model or form ValidationError onto matching form fields or non-field errors."""
    if hasattr(exc, 'error_dict'):
        for field_name, error_list in exc.error_dict.items():
            target_field = field_name if field_name in form.fields else None
            for err in error_list:
                form.add_error(target_field, err)
        return
    form.add_error(None, exc)


def _attach_integrity_error(form, exc):
    """Map known PostgreSQL constraint violations to clear form errors, or fallback cleanly."""
    error_text = str(exc)
    for constraint_name, (preferred_field, message) in _CONSTRAINT_FIELD_MAP.items():
        if constraint_name in error_text:
            if preferred_field in form.fields:
                target_field = preferred_field
            elif preferred_field == 'hostname' and 'status' in form.fields:
                target_field = 'status'
            else:
                target_field = None
            form.add_error(target_field, message)
            return

    form.add_error(
        None,
        "Unable to save workstation due to a database constraint conflict. Please review your input and try again.",
    )


class _WorkstationManageMixin(RoleRequiredMixin):
    """Shared authorization, IDOR scoping, atomic save, and exception handling for write views."""

    allowed_roles = WORKSTATION_MANAGER_ROLES
    model = Workstation
    context_object_name = 'workstation'

    def get_queryset(self):
        return _manageable_workstations_for_user(self.request.user)

    def get_object(self, queryset=None):
        obj = super().get_object(queryset=queryset)
        if not user_can_manage_laboratory(self.request.user, obj.laboratory):
            raise PermissionDenied("You are not authorized to manage workstations in this laboratory.")
        return obj

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['actor'] = self.request.user
        return kwargs

    def get_success_url(self):
        return reverse('workstations:workstation_detail', kwargs={'pk': self.object.pk})

    def _save_atomically_with_audit(self, form, *, is_update=False, audit_builder=None):
        """
        Persist form and audit log inside one transaction.atomic() block.

        Catches ValidationError and IntegrityError outside atomic() so PostgreSQL
        cleanly rolls back before errors are attached and form_invalid() renders.
        """
        try:
            with transaction.atomic():
                saved_obj = form.save()
                if audit_builder is not None:
                    audit_spec = audit_builder(saved_obj)
                    if audit_spec is not None:
                        log_audit_event(
                            actor=self.request.user,
                            action=audit_spec['action'],
                            target=saved_obj,
                            request=self.request,
                            changes=audit_spec.get('changes', {}),
                        )
        except ValidationError as exc:
            if is_update and getattr(self, 'object', None) is not None and self.object.pk:
                self.object.refresh_from_db()
            _attach_validation_error(form, exc)
            return None
        except IntegrityError as exc:
            if is_update and getattr(self, 'object', None) is not None and self.object.pk:
                self.object.refresh_from_db()
            _attach_integrity_error(form, exc)
            return None

        self.object = saved_obj
        return saved_obj


class WorkstationListView(RoleRequiredMixin, ListView):
    """Role-scoped workstation inventory directory with search and attribute filters."""

    allowed_roles = WORKSTATION_READ_ROLES
    model = Workstation
    template_name = 'workstations/workstation_list.html'
    context_object_name = 'workstations'

    def get_queryset(self):
        base_qs = _readable_workstations_for_user(self.request.user).order_by(
            'laboratory__code',
            'code',
        )
        self.base_scoped_queryset = base_qs

        queryset = base_qs
        raw_lab = (self.request.GET.get('laboratory') or '').strip()
        raw_resource = (self.request.GET.get('resource') or '').strip()
        status_filter = (self.request.GET.get('status') or '').strip()
        os_filter = (self.request.GET.get('os_family') or '').strip()
        query = (self.request.GET.get('q') or '').strip()

        if raw_lab:
            lab_uuid = _parse_uuid(raw_lab)
            if lab_uuid is None:
                return queryset.none()
            queryset = queryset.filter(laboratory_id=lab_uuid)

        if raw_resource:
            res_uuid = _parse_uuid(raw_resource)
            if res_uuid is None:
                return queryset.none()
            queryset = queryset.filter(resource_id=res_uuid)

        if status_filter in Workstation.OperationalStatus.values:
            queryset = queryset.filter(status=status_filter)

        if os_filter in Workstation.OSFamily.values:
            queryset = queryset.filter(os_family=os_filter)

        if query:
            search_filter = (
                Q(code__icontains=query)
                | Q(seat_location__icontains=query)
                | Q(resource__asset_tag__icontains=query)
                | Q(laboratory__code__icontains=query)
                | Q(laboratory__name__icontains=query)
            )
            if user_has_role(self.request.user, WORKSTATION_MANAGER_ROLES):
                search_filter |= Q(hostname__icontains=query)
            queryset = queryset.filter(search_filter)

        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        base_qs = getattr(self, 'base_scoped_queryset', _readable_workstations_for_user(user))
        compliance_filter = (self.request.GET.get('compliance') or '').strip()

        base_ws_list = list(base_qs)
        active_base_ws = [
            ws for ws in base_ws_list if ws.status != Workstation.OperationalStatus.DECOMMISSIONED
        ]
        compliance_map = compute_workstations_compliance_map(active_base_ws)
        compliance_summary = summarize_workstation_compliance(
            base_ws_list,
            compliance_map=compliance_map,
        )
        status_counts = compliance_summary['status_counts']

        filtered_ws_list = list(context['workstations'])
        if compliance_filter in ComplianceState.values:
            filtered_ws_list = [
                ws
                for ws in filtered_ws_list
                if ws.status != Workstation.OperationalStatus.DECOMMISSIONED
                and ws.pk in compliance_map
                and compliance_map[ws.pk].state == compliance_filter
            ]

        workstation_rows = [
            {
                'workstation': ws,
                'compliance': (
                    None
                    if ws.status == Workstation.OperationalStatus.DECOMMISSIONED
                    else compliance_map.get(ws.pk)
                ),
                'compliance_label': (
                    None
                    if ws.status == Workstation.OperationalStatus.DECOMMISSIONED
                    or ws.pk not in compliance_map
                    else ComplianceState(compliance_map[ws.pk].state).label
                ),
            }
            for ws in filtered_ws_list
        ]

        context.update({
            'workstations': filtered_ws_list,
            'workstation_rows': workstation_rows,
            'compliance_summary': compliance_summary,
            'compliance_counts': compliance_summary['compliance_counts'],
            'compliance_choices': ComplianceState.choices,
            'selected_compliance': (
                compliance_filter if compliance_filter in ComplianceState.values else ''
            ),
            'laboratories': _readable_laboratories_for_user(user),
            'resources': _readable_desktop_resources_for_user(user),
            'status_choices': Workstation.OperationalStatus.choices,
            'os_choices': Workstation.OSFamily.choices,
            'selected_laboratory': (self.request.GET.get('laboratory') or '').strip(),
            'selected_resource': (self.request.GET.get('resource') or '').strip(),
            'selected_status': (self.request.GET.get('status') or '').strip(),
            'selected_os_family': (self.request.GET.get('os_family') or '').strip(),
            'search_query': (self.request.GET.get('q') or '').strip(),
            'can_manage_workstations': user_has_role(user, WORKSTATION_MANAGER_ROLES),
            'total_workstations': compliance_summary['total_input_count'],
            'operational_count': status_counts[Workstation.OperationalStatus.OPERATIONAL],
            'maintenance_count': (
                status_counts[Workstation.OperationalStatus.UNDER_MAINTENANCE]
                + status_counts[Workstation.OperationalStatus.OUT_OF_SERVICE]
            ),
            'unknown_count': status_counts[Workstation.OperationalStatus.UNKNOWN],
            'decommissioned_count': status_counts[Workstation.OperationalStatus.DECOMMISSIONED],
        })
        return context


class WorkstationCreateView(_WorkstationManageMixin, CreateView):
    """Register a new physical workstation linked to an eligible desktop Resource."""

    form_class = WorkstationRegistrationForm
    template_name = 'workstations/workstation_register_form.html'

    def _get_preselected_laboratory(self):
        lab_uuid = _parse_uuid(self.request.GET.get('laboratory'))
        if lab_uuid is None:
            return None
        return _permitted_laboratories_for_actor(self.request.user).filter(pk=lab_uuid).first()

    def get_initial(self):
        initial = super().get_initial()
        if self.request.method == 'GET':
            preselected_lab = self._get_preselected_laboratory()
            if preselected_lab is not None:
                initial['laboratory'] = preselected_lab
        return initial

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        if self.request.method == 'GET':
            preselected_lab = self._get_preselected_laboratory()
            if preselected_lab is not None:
                kwargs['laboratory'] = preselected_lab
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        permitted_resources = _permitted_desktop_resources_for_actor(self.request.user).annotate(
            active_ws_count=Count(
                'workstations',
                filter=Q(workstations__isnull=False)
                & ~Q(workstations__status=Workstation.OperationalStatus.DECOMMISSIONED),
            )
        )
        resources_data = [
            {
                'id': str(res.pk),
                'laboratory_id': str(res.laboratory_id),
                'label': (
                    f"{res.name} [{res.asset_tag}] - {res.laboratory.code} "
                    f"({res.active_ws_count}/{res.quantity} active)"
                ),
            }
            for res in permitted_resources
        ]
        context['resources_data'] = resources_data
        return context

    def form_valid(self, form):
        def _build_create_audit(ws):
            return {
                'action': AuditLog.AuditAction.CREATE,
                'changes': {
                    'event': 'workstation_registered',
                    'workstation_code': ws.code,
                    'laboratory': ws.laboratory.code,
                    'resource_asset_tag': ws.resource.asset_tag,
                    'status': ws.status,
                    'os_family': ws.os_family,
                    'hostname': ws.hostname,
                    'ip_address': str(ws.ip_address) if ws.ip_address else None,
                    'seat_location': ws.seat_location,
                },
            }

        saved = self._save_atomically_with_audit(
            form,
            is_update=False,
            audit_builder=_build_create_audit,
        )
        if saved is None:
            return self.form_invalid(form)

        messages.success(
            self.request,
            f"Workstation {saved.code} registered in {saved.laboratory.code}.",
        )
        return redirect(self.get_success_url())


class WorkstationDetailView(RoleRequiredMixin, DetailView):
    """Display workstation details, resource slot utilization, and manager-only audit history."""

    allowed_roles = WORKSTATION_READ_ROLES
    model = Workstation
    template_name = 'workstations/workstation_detail.html'
    context_object_name = 'workstation'

    def get_queryset(self):
        return _readable_workstations_for_user(self.request.user)

    def get_object(self, queryset=None):
        obj = super().get_object(queryset=queryset)
        user = self.request.user
        if not _is_admin_user(user):
            if user.role == User.Role.LAB_INCHARGE:
                if not user_can_manage_laboratory(user, obj.laboratory):
                    raise PermissionDenied("You are not authorized to view workstations in this laboratory.")
            elif user.role == User.Role.FACULTY:
                if user.department_id is None or obj.laboratory.department_id != user.department_id:
                    raise PermissionDenied("You are not authorized to view workstations outside your department.")
            else:
                raise PermissionDenied("You do not have permission to view this workstation.")
        return obj

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        workstation = self.object
        active_resource_ws_count = (
            Workstation.objects.filter(resource_id=workstation.resource_id)
            .exclude(status=Workstation.OperationalStatus.DECOMMISSIONED)
            .count()
        )
        can_manage = user_can_manage_laboratory(self.request.user, workstation.laboratory)
        recent_audit_logs = (
            AuditLog.objects.filter(
                target_model=Workstation.__name__,
                target_object_id=str(workstation.pk),
            )
            .select_related('actor')[:10]
            if can_manage
            else AuditLog.objects.none()
        )

        compliance_result = compute_workstation_compliance(workstation)
        raw_verifications = (
            WorkstationVerification.objects.filter(workstation=workstation)
            .select_related('verified_by')
            .order_by('-verified_at', '-created_at', '-pk')[:10]
        )
        verifier_map = {}
        recent_verifications = []
        for verif in raw_verifications:
            display_name = get_verifier_display_name(verif.verified_by)
            verifier_map[verif.pk] = display_name
            recent_verifications.append({
                'verification': verif,
                'verifier_display': display_name,
            })

        latest_verif = compliance_result.latest_verification
        latest_verifier_display = None
        if latest_verif is not None:
            latest_verifier_display = verifier_map.get(latest_verif.pk)
            if latest_verifier_display is None:
                latest_verifier_display = get_verifier_display_name(latest_verif.verified_by)

        is_decommissioned = workstation.status == Workstation.OperationalStatus.DECOMMISSIONED

        can_view_tickets = can_manage
        if can_view_tickets:
            ws_tickets_qs = (
                MaintenanceTicket.objects.filter(workstation=workstation)
                .select_related(
                    'laboratory',
                    'resource',
                    'workstation',
                    'workstation__laboratory',
                    'updated_by',
                )
                .order_by('-created_at', '-pk')
            )
            if not _is_admin_user(self.request.user):
                ws_tickets_qs = ws_tickets_qs.filter(
                    Q(laboratory_id=workstation.laboratory_id)
                    | Q(laboratory__isnull=True, resource__laboratory_id=workstation.laboratory_id)
                    | Q(
                        laboratory__isnull=True,
                        resource__isnull=True,
                        workstation__laboratory_id=workstation.laboratory_id,
                    )
                )
            all_ws_tickets = list(ws_tickets_qs)
            active_ws_tickets = [
                ticket for ticket in all_ws_tickets if ticket.status not in TERMINAL_TICKET_STATUSES
            ]
            historical_ws_tickets = [
                ticket for ticket in all_ws_tickets if ticket.status in TERMINAL_TICKET_STATUSES
            ]
        else:
            all_ws_tickets = []
            active_ws_tickets = []
            historical_ws_tickets = []

        context.update({
            'active_resource_workstations_count': active_resource_ws_count,
            'remaining_resource_capacity': max(
                workstation.resource.quantity - active_resource_ws_count,
                0,
            ),
            'can_manage_workstation': can_manage,
            'can_verify_workstation': can_manage and not is_decommissioned,
            'can_view_workstation_tickets': can_view_tickets,
            'is_decommissioned': is_decommissioned,
            'compliance_result': compliance_result,
            'compliance_state_label': ComplianceState(compliance_result.state).label,
            'compliance_reason_label': ComplianceReason(compliance_result.reason_code).label,
            'latest_verifier_display': latest_verifier_display,
            'recent_verifications': recent_verifications,
            'recent_audit_logs': recent_audit_logs,
            'workstation_tickets': all_ws_tickets,
            'active_workstation_tickets': active_ws_tickets,
            'historical_workstation_tickets': historical_ws_tickets,
            'active_tickets_count': len(active_ws_tickets),
            'historical_tickets_count': len(historical_ws_tickets),
        })
        return context


class WorkstationUpdateView(_WorkstationManageMixin, UpdateView):
    """Edit permitted operational attributes without altering identity, OS, or status."""

    form_class = WorkstationUpdateForm
    template_name = 'workstations/workstation_edit_form.html'

    def get_object(self, queryset=None):
        obj = super().get_object(queryset=queryset)
        self._persisted_before = {
            'code': obj.code,
            'hostname': obj.hostname,
            'ip_address': str(obj.ip_address) if obj.ip_address else None,
            'seat_location': obj.seat_location,
        }
        return obj

    def form_valid(self, form):
        before = getattr(self, '_persisted_before', None)
        if before is None:
            before = (
                Workstation.objects.filter(pk=self.object.pk)
                .values('code', 'hostname', 'ip_address', 'seat_location')
                .first()
                or {}
            )
            if before.get('ip_address') is not None:
                before['ip_address'] = str(before['ip_address'])

        def _build_update_audit(ws):
            after = {
                'code': ws.code,
                'hostname': ws.hostname,
                'ip_address': str(ws.ip_address) if ws.ip_address else None,
                'seat_location': ws.seat_location,
            }
            diff = {
                field_name: {'old': before.get(field_name), 'new': new_val}
                for field_name, new_val in after.items()
                if before.get(field_name) != new_val
            }
            if not diff:
                return None
            return {
                'action': AuditLog.AuditAction.UPDATE,
                'changes': {
                    'event': 'workstation_updated',
                    'workstation_code': ws.code,
                    'fields': diff,
                },
            }

        saved = self._save_atomically_with_audit(
            form,
            is_update=True,
            audit_builder=_build_update_audit,
        )
        if saved is None:
            return self.form_invalid(form)

        if any(
            before.get(k) != (
                str(getattr(saved, k)) if k == 'ip_address' and getattr(saved, k) else getattr(saved, k)
            )
            for k in ('code', 'hostname', 'ip_address', 'seat_location')
        ):
            messages.success(self.request, f"Workstation {saved.code} updated successfully.")
        else:
            messages.info(self.request, f"No changes detected for workstation {saved.code}.")
        return redirect(self.get_success_url())


class WorkstationStatusView(_WorkstationManageMixin, UpdateView):
    """Change operational status, decommission, or reactivate a workstation with audit logging."""

    form_class = WorkstationStatusForm
    template_name = 'workstations/workstation_status_form.html'

    def get_object(self, queryset=None):
        obj = super().get_object(queryset=queryset)
        self._previous_status = obj.status
        return obj

    def form_valid(self, form):
        previous_status = getattr(self, '_previous_status', None)
        if previous_status is None:
            previous_status = (
                Workstation.objects.filter(pk=self.object.pk)
                .values_list('status', flat=True)
                .first()
            )
        new_status = form.cleaned_data['status']
        audit_reason = form.cleaned_data.get('audit_reason', '')

        if new_status == previous_status:
            messages.info(
                self.request,
                f"Workstation {self.object.code} is already {self.object.get_status_display()}.",
            )
            return redirect(self.get_success_url())

        def _build_status_audit(ws):
            changes = {
                'event': 'workstation_status_changed',
                'workstation_code': ws.code,
                'previous_status': previous_status,
                'new_status': ws.status,
            }
            if audit_reason:
                changes['reason'] = audit_reason
            return {
                'action': AuditLog.AuditAction.UPDATE,
                'changes': changes,
            }

        saved = self._save_atomically_with_audit(
            form,
            is_update=True,
            audit_builder=_build_status_audit,
        )
        if saved is None:
            return self.form_invalid(form)

        messages.success(
            self.request,
            f"Workstation {saved.code} status updated to {saved.get_status_display()}.",
        )
        return redirect(self.get_success_url())


def _base_requirement_queryset():
    """Shared select_related base queryset for SoftwareRequirement list and detail views."""
    return SoftwareRequirement.objects.select_related(
        'laboratory',
        'laboratory__department',
        'laboratory__in_charge',
        'applicable_resource',
        'applicable_resource__category',
    )


def _readable_requirements_for_user(user):
    """Return requirements readable by user (strictly department-scoped for FACULTY, no fallback)."""
    base_qs = _base_requirement_queryset()
    if not user or not getattr(user, 'is_authenticated', False):
        return base_qs.none()
    if _is_admin_user(user):
        return base_qs
    if user.role == User.Role.LAB_INCHARGE:
        return base_qs.filter(laboratory__in_charge=user)
    if user.role == User.Role.FACULTY:
        if user.department_id is None:
            return base_qs.none()
        return base_qs.filter(laboratory__department_id=user.department_id)
    return base_qs.none()


def _manageable_requirements_for_user(user):
    """Return requirements manageable by user (ADMIN/superuser all labs; LAB_INCHARGE assigned labs)."""
    base_qs = _base_requirement_queryset()
    if not user or not getattr(user, 'is_authenticated', False):
        return base_qs.none()
    if _is_admin_user(user):
        return base_qs
    if user.role == User.Role.LAB_INCHARGE:
        return base_qs.filter(laboratory__in_charge=user)
    return base_qs.none()


class _RequirementManageMixin(RoleRequiredMixin):
    """Shared authorization and lab-scoped queryset mixin for requirement lifecycle views."""

    allowed_roles = WORKSTATION_MANAGER_ROLES
    model = SoftwareRequirement
    context_object_name = 'requirement'

    def get_queryset(self):
        return _manageable_requirements_for_user(self.request.user)

    def get_object(self, queryset=None):
        obj = super().get_object(queryset=queryset)
        if not user_can_manage_laboratory(self.request.user, obj.laboratory):
            raise PermissionDenied(
                "You are not authorized to manage software requirements in this laboratory."
            )
        return obj


class SoftwareRequirementListView(RoleRequiredMixin, ListView):
    """Role-scoped software requirements directory with search, OS, lifecycle, and level filters."""

    allowed_roles = WORKSTATION_READ_ROLES
    model = SoftwareRequirement
    template_name = 'workstations/requirement_list.html'
    context_object_name = 'requirements'

    def get_queryset(self):
        base_qs = _readable_requirements_for_user(self.request.user).order_by(
            'laboratory__code',
            '-is_active',
            '-is_mandatory',
            'software_name',
        )
        self.base_scoped_queryset = base_qs

        queryset = base_qs
        raw_lab = (self.request.GET.get('laboratory') or '').strip()
        os_filter = (self.request.GET.get('os_family') or '').strip()
        lifecycle_filter = (self.request.GET.get('lifecycle') or 'all').strip().lower()
        level_filter = (self.request.GET.get('requirement_level') or 'all').strip().lower()
        query = (self.request.GET.get('q') or '').strip()

        if raw_lab:
            lab_uuid = _parse_uuid(raw_lab)
            if lab_uuid is None:
                return queryset.none()
            queryset = queryset.filter(laboratory_id=lab_uuid)

        if os_filter in SoftwareRequirement.ApplicableOS.values:
            queryset = queryset.filter(applicable_os_family=os_filter)

        if lifecycle_filter == 'active':
            queryset = queryset.filter(is_active=True)
        elif lifecycle_filter == 'retired':
            queryset = queryset.filter(is_active=False)

        if level_filter == 'mandatory':
            queryset = queryset.filter(is_mandatory=True)
        elif level_filter == 'optional':
            queryset = queryset.filter(is_mandatory=False)

        if query:
            queryset = queryset.filter(
                Q(software_name__icontains=query)
                | Q(expected_version__icontains=query)
                | Q(laboratory__code__icontains=query)
                | Q(laboratory__name__icontains=query)
                | Q(applicable_resource__asset_tag__icontains=query)
            )

        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        base_qs = getattr(self, 'base_scoped_queryset', _readable_requirements_for_user(user))

        summary_counts = base_qs.aggregate(
            total_requirements=Count('id'),
            active_requirements=Count('id', filter=Q(is_active=True)),
            mandatory_requirements=Count(
                'id',
                filter=Q(is_active=True, is_mandatory=True),
            ),
            optional_requirements=Count(
                'id',
                filter=Q(is_active=True, is_mandatory=False),
            ),
            retired_requirements=Count('id', filter=Q(is_active=False)),
        )

        lifecycle_val = (self.request.GET.get('lifecycle') or 'all').strip().lower()
        if lifecycle_val not in ('all', 'active', 'retired'):
            lifecycle_val = 'all'
        level_val = (self.request.GET.get('requirement_level') or 'all').strip().lower()
        if level_val not in ('all', 'mandatory', 'optional'):
            level_val = 'all'

        context.update({
            'laboratories': _readable_laboratories_for_user(user),
            'os_choices': SoftwareRequirement.ApplicableOS.choices,
            'selected_laboratory': (self.request.GET.get('laboratory') or '').strip(),
            'selected_os_family': (self.request.GET.get('os_family') or '').strip(),
            'selected_lifecycle': lifecycle_val,
            'selected_requirement_level': level_val,
            'search_query': (self.request.GET.get('q') or '').strip(),
            'can_manage_requirements': user_has_role(user, WORKSTATION_MANAGER_ROLES),
            **summary_counts,
        })
        return context


class SoftwareRequirementCreateView(RoleRequiredMixin, FormView):
    """Create a new active software requirement via the Step 2B service layer."""

    allowed_roles = WORKSTATION_MANAGER_ROLES
    form_class = SoftwareRequirementCreateForm
    template_name = 'workstations/requirement_create_form.html'

    def _get_preselected_laboratory(self):
        lab_uuid = _parse_uuid(self.request.GET.get('laboratory'))
        if lab_uuid is None:
            return None
        return _permitted_laboratories_for_actor(self.request.user).filter(pk=lab_uuid).first()

    def get_initial(self):
        initial = super().get_initial()
        if self.request.method == 'GET':
            preselected_lab = self._get_preselected_laboratory()
            if preselected_lab is not None:
                initial['laboratory'] = preselected_lab
        return initial

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['actor'] = self.request.user
        if self.request.method == 'GET':
            preselected_lab = self._get_preselected_laboratory()
            if preselected_lab is not None:
                kwargs['laboratory'] = preselected_lab
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        permitted_resources = _permitted_desktop_resources_for_actor(self.request.user)
        context['resources_data'] = [
            {
                'id': str(res.pk),
                'laboratory_id': str(res.laboratory_id),
                'label': f"{res.name} [{res.asset_tag}] - {res.laboratory.code}",
            }
            for res in permitted_resources
        ]
        return context

    def form_valid(self, form):
        try:
            requirement = create_software_requirement(
                laboratory=form.cleaned_data['laboratory'],
                actor=self.request.user,
                software_name=form.cleaned_data['software_name'],
                expected_version=form.cleaned_data['expected_version'],
                applicable_resource=form.cleaned_data['applicable_resource'],
                applicable_os_family=form.cleaned_data['applicable_os_family'],
                is_mandatory=form.cleaned_data['is_mandatory'],
                notes=form.cleaned_data['notes'],
                request=self.request,
            )
        except ValidationError as exc:
            _attach_validation_error(form, exc)
            return self.form_invalid(form)

        messages.success(
            self.request,
            f"Software requirement '{requirement.software_name}' created for {requirement.laboratory.code}.",
        )
        return redirect('workstations:requirement_detail', pk=requirement.pk)


class SoftwareRequirementDetailView(RoleRequiredMixin, DetailView):
    """Display software requirement policy details, verification usage count, and manager-only history."""

    allowed_roles = WORKSTATION_READ_ROLES
    model = SoftwareRequirement
    template_name = 'workstations/requirement_detail.html'
    context_object_name = 'requirement'

    def get_queryset(self):
        return _readable_requirements_for_user(self.request.user)

    def get_object(self, queryset=None):
        obj = super().get_object(queryset=queryset)
        user = self.request.user
        if not _is_admin_user(user):
            if user.role == User.Role.LAB_INCHARGE:
                if not user_can_manage_laboratory(user, obj.laboratory):
                    raise PermissionDenied(
                        "You are not authorized to view software requirements in this laboratory."
                    )
            elif user.role == User.Role.FACULTY:
                if user.department_id is None or obj.laboratory.department_id != user.department_id:
                    raise PermissionDenied(
                        "You are not authorized to view software requirements outside your department."
                    )
            else:
                raise PermissionDenied("You do not have permission to view this software requirement.")
        return obj

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        requirement = self.object
        can_manage = user_can_manage_laboratory(self.request.user, requirement.laboratory)

        context.update({
            'verification_usage_count': requirement.verification_items.count(),
            'can_manage_requirement': can_manage,
        })

        if can_manage:
            raw_logs = (
                AuditLog.objects.filter(
                    target_model=SoftwareRequirement.__name__,
                    target_object_id=str(requirement.pk),
                )
                .select_related('actor')
                .order_by('-timestamp', '-id')[:10]
            )
            audit_entries = [
                {
                    'timestamp': entry.timestamp,
                    'actor_display': get_verifier_display_name(entry.actor),
                    'action_display': entry.get_action_display(),
                    'changes': entry.changes,
                }
                for entry in raw_logs
            ]
            context['recent_audit_entries'] = audit_entries

            if not requirement.is_active:
                replacement_audit = (
                    AuditLog.objects.filter(
                        target_model=SoftwareRequirement.__name__,
                        changes__event='software_requirement_replaced',
                        changes__retired_requirement_id=str(requirement.pk),
                    )
                    .order_by('-timestamp', '-id')
                    .first()
                )
                if replacement_audit is not None:
                    rep_uuid = _parse_uuid(
                        replacement_audit.changes.get('replacement_requirement_id')
                    )
                    if rep_uuid is not None:
                        replacement_req = SoftwareRequirement.objects.filter(
                            pk=rep_uuid,
                            laboratory_id=requirement.laboratory_id,
                        ).first()
                        if replacement_req is not None:
                            context['replacement_requirement'] = replacement_req

        return context


class SoftwareRequirementNotesView(_RequirementManageMixin, DetailView):
    """Update technical notes in place on an active or retired software requirement."""

    template_name = 'workstations/requirement_notes_form.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if 'form' not in context:
            context['form'] = SoftwareRequirementNotesForm(
                initial={'notes': self.object.notes}
            )
        return context

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        form = SoftwareRequirementNotesForm(request.POST)
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(form=form))

        previous_notes = self.object.notes
        new_notes = form.cleaned_data['notes']

        try:
            updated = update_software_requirement_notes(
                requirement=self.object,
                actor=request.user,
                notes=new_notes,
                request=request,
            )
        except ValidationError as exc:
            _attach_validation_error(form, exc)
            return self.render_to_response(self.get_context_data(form=form))

        if previous_notes == updated.notes:
            messages.info(
                request,
                f"No changes detected in notes for '{updated.software_name}'.",
            )
        else:
            messages.success(
                request,
                f"Notes updated for '{updated.software_name}'.",
            )
        return redirect('workstations:requirement_detail', pk=updated.pk)


class SoftwareRequirementRetireView(_RequirementManageMixin, DetailView):
    """Confirmation page and POST handler to retire an active software requirement."""

    template_name = 'workstations/requirement_retire_form.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if 'form' not in context:
            context['form'] = SoftwareRequirementLifecycleReasonForm()
        return context

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        form = SoftwareRequirementLifecycleReasonForm(request.POST)
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(form=form))

        was_active = self.object.is_active
        try:
            retired = retire_software_requirement(
                requirement=self.object,
                actor=request.user,
                reason=form.cleaned_data['reason'],
                request=request,
            )
        except ValidationError as exc:
            _attach_validation_error(form, exc)
            return self.render_to_response(self.get_context_data(form=form))

        if not was_active:
            messages.info(
                request,
                f"Software requirement '{retired.software_name}' is already retired.",
            )
        else:
            messages.success(
                request,
                f"Software requirement '{retired.software_name}' retired successfully.",
            )
        return redirect('workstations:requirement_detail', pk=retired.pk)


class SoftwareRequirementReactivateView(_RequirementManageMixin, DetailView):
    """Confirmation page and POST handler to reactivate a retired software requirement."""

    template_name = 'workstations/requirement_reactivate_form.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if 'form' not in context:
            context['form'] = SoftwareRequirementLifecycleReasonForm()
        return context

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        form = SoftwareRequirementLifecycleReasonForm(request.POST)
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(form=form))

        was_active = self.object.is_active
        try:
            reactivated = reactivate_software_requirement(
                requirement=self.object,
                actor=request.user,
                reason=form.cleaned_data['reason'],
                request=request,
            )
        except ValidationError as exc:
            _attach_validation_error(form, exc)
            return self.render_to_response(self.get_context_data(form=form))

        if was_active:
            messages.info(
                request,
                f"Software requirement '{reactivated.software_name}' is already active.",
            )
        else:
            messages.success(
                request,
                f"Software requirement '{reactivated.software_name}' reactivated successfully.",
            )
        return redirect('workstations:requirement_detail', pk=reactivated.pk)


class SoftwareRequirementReplaceView(_RequirementManageMixin, DetailView):
    """Atomically retire an active requirement and create a replacement policy via service layer."""

    template_name = 'workstations/requirement_replace_form.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if 'form' not in context and self.object.is_active:
            context['form'] = SoftwareRequirementReplaceForm(
                actor=self.request.user,
                requirement=self.object,
                initial={
                    'software_name': self.object.software_name,
                    'expected_version': self.object.expected_version,
                    'applicable_resource': self.object.applicable_resource_id,
                    'applicable_os_family': self.object.applicable_os_family,
                    'is_mandatory': self.object.is_mandatory,
                    'notes': self.object.notes,
                },
            )
        return context

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        form = SoftwareRequirementReplaceForm(
            request.POST,
            actor=request.user,
            requirement=self.object,
        )
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(form=form))

        try:
            result = replace_software_requirement(
                requirement=self.object,
                actor=request.user,
                software_name=form.cleaned_data['software_name'],
                expected_version=form.cleaned_data['expected_version'],
                applicable_resource=form.cleaned_data['applicable_resource'],
                applicable_os_family=form.cleaned_data['applicable_os_family'],
                is_mandatory=form.cleaned_data['is_mandatory'],
                notes=form.cleaned_data['notes'],
                reason=form.cleaned_data['reason'],
                request=request,
            )
        except ValidationError as exc:
            _attach_validation_error(form, exc)
            return self.render_to_response(self.get_context_data(form=form))

        if result.pk == self.object.pk:
            messages.info(
                request,
                f"No changes detected for software requirement '{self.object.software_name}'.",
            )
            return redirect('workstations:requirement_detail', pk=self.object.pk)

        messages.success(
            request,
            f"Software requirement '{self.object.software_name}' retired and replaced with '{result.software_name}'.",
        )
        return redirect('workstations:requirement_detail', pk=result.pk)


def _build_checklist_token(confirmed_os: str, checklist: list[SoftwareRequirement]) -> str:
    """Compute a deterministic digest of the authoritative server checklist for stale-policy checks."""
    payload = {
        'os': confirmed_os,
        'items': [
            [str(req.pk), req.software_name, req.expected_version, req.is_mandatory]
            for req in checklist
        ],
    }
    encoded = json.dumps(payload, separators=(',', ':'), sort_keys=False).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


class WorkstationVerifyView(_WorkstationManageMixin, DetailView):
    """Manual workstation verification using an authoritative server-generated checklist."""

    template_name = 'workstations/workstation_verify_form.html'

    def _resolve_selected_os(self, workstation: Workstation):
        raw_os = (self.request.GET.get('os_family') or '').strip()
        if raw_os in WorkstationVerification.VALID_SNAPSHOT_OS_FAMILIES:
            return raw_os
        if workstation.os_family in WorkstationVerification.VALID_SNAPSHOT_OS_FAMILIES:
            return workstation.os_family
        return None

    def _build_verification_context(
        self,
        *,
        workstation: Workstation,
        selected_os: str | None,
        os_form=None,
        header_form=None,
        checklist=None,
        checklist_rows=None,
        checklist_token: str = '',
        stale_warning: str = '',
    ):
        is_decommissioned = workstation.status == Workstation.OperationalStatus.DECOMMISSIONED
        context = {
            'workstation': workstation,
            'is_decommissioned': is_decommissioned,
            'selected_os': selected_os,
            'selected_os_label': (
                Workstation.OSFamily(selected_os).label if selected_os else ''
            ),
            'os_form': os_form or WorkstationVerificationOSForm(
                initial={'confirmed_os_family': selected_os or ''}
            ),
            'header_form': header_form,
            'checklist_rows': checklist_rows if checklist_rows is not None else [],
            'checklist_token': checklist_token,
            'stale_warning': stale_warning,
            'checklist_empty': bool(selected_os and checklist is not None and len(checklist) == 0),
        }
        return context

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if 'is_decommissioned' in context:
            return context

        workstation = self.object
        is_decommissioned = workstation.status == Workstation.OperationalStatus.DECOMMISSIONED
        if is_decommissioned:
            context.update(self._build_verification_context(
                workstation=workstation,
                selected_os=None,
            ))
            return context

        selected_os = self._resolve_selected_os(workstation)
        if selected_os is None:
            context.update(self._build_verification_context(
                workstation=workstation,
                selected_os=None,
            ))
            return context

        checklist = generate_verification_checklist(
            workstation,
            confirmed_os_family=selected_os,
        )
        checklist_rows = [
            {
                'requirement': req,
                'form': WorkstationVerificationItemForm(prefix=f'item_{req.pk}'),
            }
            for req in checklist
        ]
        context.update(self._build_verification_context(
            workstation=workstation,
            selected_os=selected_os,
            header_form=WorkstationVerificationHeaderForm(
                initial={'confirmed_os_family': selected_os}
            ),
            checklist=checklist,
            checklist_rows=checklist_rows,
            checklist_token=_build_checklist_token(selected_os, checklist),
        ))
        return context

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        workstation = self.object

        if workstation.status == Workstation.OperationalStatus.DECOMMISSIONED:
            messages.error(
                request,
                "Decommissioned workstations cannot be verified.",
            )
            return self.render_to_response(self._build_verification_context(
                workstation=workstation,
                selected_os=None,
            ))

        header_form = WorkstationVerificationHeaderForm(request.POST)
        if not header_form.is_valid():
            os_form = WorkstationVerificationOSForm(request.POST)
            os_form.is_valid()
            return self.render_to_response(self._build_verification_context(
                workstation=workstation,
                selected_os=None,
                os_form=os_form,
            ))

        confirmed_os = header_form.cleaned_data['confirmed_os_family']
        checklist = generate_verification_checklist(
            workstation,
            confirmed_os_family=confirmed_os,
        )
        expected_token = _build_checklist_token(confirmed_os, checklist)
        submitted_token = (request.POST.get('checklist_token') or '').strip()

        if not submitted_token or not hmac.compare_digest(submitted_token, expected_token):
            warning_msg = (
                "Software requirements changed since this checklist was loaded. "
                "Please review the refreshed checklist and submit again."
            )
            messages.warning(request, warning_msg)
            fresh_rows = [
                {
                    'requirement': req,
                    'form': WorkstationVerificationItemForm(prefix=f'item_{req.pk}'),
                }
                for req in checklist
            ]
            fresh_header = WorkstationVerificationHeaderForm(
                initial={
                    'confirmed_os_family': confirmed_os,
                    'remarks': header_form.cleaned_data['remarks'],
                }
            )
            return self.render_to_response(self._build_verification_context(
                workstation=workstation,
                selected_os=confirmed_os,
                header_form=fresh_header,
                checklist=checklist,
                checklist_rows=fresh_rows,
                checklist_token=expected_token,
                stale_warning=warning_msg,
            ))

        checklist_rows = []
        all_items_valid = True
        validated_pairs = []
        for req in checklist:
            item_form = WorkstationVerificationItemForm(request.POST, prefix=f'item_{req.pk}')
            if item_form.is_valid():
                validated_pairs.append((req, item_form))
            else:
                all_items_valid = False
            checklist_rows.append({'requirement': req, 'form': item_form})

        if not all_items_valid:
            return self.render_to_response(self._build_verification_context(
                workstation=workstation,
                selected_os=confirmed_os,
                header_form=header_form,
                checklist=checklist,
                checklist_rows=checklist_rows,
                checklist_token=expected_token,
            ))

        # Build submitted_items strictly from the authoritative server-generated checklist.
        submitted_items = [
            {
                'software_name': req.software_name,
                'installed_version': item_form.cleaned_data['installed_version'],
                'result': item_form.cleaned_data['result'],
                'remarks': item_form.cleaned_data['remarks'],
            }
            for req, item_form in validated_pairs
        ]

        try:
            verification = record_workstation_verification(
                workstation=workstation,
                actor=request.user,
                confirmed_os_family=confirmed_os,
                submitted_items=submitted_items,
                remarks=header_form.cleaned_data['remarks'],
                request=request,
            )
        except ValidationError as exc:
            error_dict = exc.error_dict if hasattr(exc, 'error_dict') else {}
            if 'items' in error_dict:
                refreshed_checklist = generate_verification_checklist(
                    workstation,
                    confirmed_os_family=confirmed_os,
                )
                refreshed_rows = [
                    {
                        'requirement': req,
                        'form': WorkstationVerificationItemForm(prefix=f'item_{req.pk}'),
                    }
                    for req in refreshed_checklist
                ]
                warning_msg = (
                    "Software requirements changed during submission. "
                    "Please review the refreshed checklist and submit again."
                )
                messages.warning(request, warning_msg)
                return self.render_to_response(self._build_verification_context(
                    workstation=workstation,
                    selected_os=confirmed_os,
                    header_form=WorkstationVerificationHeaderForm(
                        initial={
                            'confirmed_os_family': confirmed_os,
                            'remarks': header_form.cleaned_data['remarks'],
                        }
                    ),
                    checklist=refreshed_checklist,
                    checklist_rows=refreshed_rows,
                    checklist_token=_build_checklist_token(confirmed_os, refreshed_checklist),
                    stale_warning=warning_msg,
                ))

            _attach_validation_error(header_form, exc)
            return self.render_to_response(self._build_verification_context(
                workstation=workstation,
                selected_os=confirmed_os,
                header_form=header_form,
                checklist=checklist,
                checklist_rows=checklist_rows,
                checklist_token=expected_token,
            ))

        messages.success(
            request,
            f"Verification recorded for {workstation.code}: {verification.get_overall_result_display()}.",
        )
        return redirect('workstations:workstation_detail', pk=workstation.pk)


class WorkstationVerificationDetailView(RoleRequiredMixin, DetailView):
    """Read-only detail view for an immutable historical WorkstationVerification snapshot."""

    allowed_roles = WORKSTATION_READ_ROLES
    model = WorkstationVerification
    template_name = 'workstations/verification_detail.html'
    context_object_name = 'verification'

    def get_object(self, queryset=None):
        workstation = get_object_or_404(
            _readable_workstations_for_user(self.request.user),
            pk=self.kwargs['pk'],
        )
        user = self.request.user
        if not _is_admin_user(user):
            if user.role == User.Role.LAB_INCHARGE:
                if not user_can_manage_laboratory(user, workstation.laboratory):
                    raise PermissionDenied(
                        "You are not authorized to view verifications in this laboratory."
                    )
            elif user.role == User.Role.FACULTY:
                if user.department_id is None or workstation.laboratory.department_id != user.department_id:
                    raise PermissionDenied(
                        "You are not authorized to view verifications outside your department."
                    )
            else:
                raise PermissionDenied("You do not have permission to view this verification.")

        verification = get_object_or_404(
            WorkstationVerification.objects.select_related('verified_by', 'workstation'),
            pk=self.kwargs['verif_pk'],
            workstation=workstation,
        )
        self.workstation = workstation
        return verification

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        verification = self.object
        workstation = getattr(self, 'workstation', verification.workstation)
        context.update({
            'workstation': workstation,
            'verifier_display': get_verifier_display_name(verification.verified_by),
            'snapshot_items': verification.items.all(),
        })
        return context
