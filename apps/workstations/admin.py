import uuid

from django.contrib import admin

from apps.departments.models import Laboratory
from apps.inventory.models import Resource
from apps.users.models import User
from apps.users.permissions import user_can_manage_laboratory
from apps.workstations.models import (
    DESKTOP_CATEGORY_SLUG,
    SoftwareRequirement,
    SoftwareVerificationItem,
    Workstation,
    WorkstationVerification,
)


class _ScopedLaboratoryListFilter(admin.SimpleListFilter):
    """Scope Admin laboratory sidebar filter choices to assigned labs for LAB_INCHARGE."""

    title = 'laboratory'
    parameter_name = 'laboratory'

    def lookups(self, request, model_admin):
        user = request.user
        if user.is_authenticated and (
            user.is_superuser or getattr(user, 'role', None) == User.Role.ADMIN
        ):
            labs = Laboratory.objects.order_by('code')
        elif user.is_authenticated and getattr(user, 'role', None) == User.Role.LAB_INCHARGE:
            labs = Laboratory.objects.filter(in_charge=user).order_by('code')
        else:
            labs = Laboratory.objects.none()
        return [(str(lab.pk), str(lab)) for lab in labs]

    def queryset(self, request, queryset):
        if self.value():
            try:
                lab_uuid = uuid.UUID(str(self.value()))
            except ValueError:
                return queryset.none()
            return queryset.filter(laboratory_id=lab_uuid)
        return queryset


class _LabScopedAdminMixin:
    """Shared Django Admin scoping for ADMIN (all labs) and LAB_INCHARGE (assigned labs only)."""

    @staticmethod
    def _is_admin(user):
        return bool(
            user.is_authenticated and (user.is_superuser or getattr(user, 'role', None) == User.Role.ADMIN)
        )

    @staticmethod
    def _is_lab_incharge(user):
        return bool(
            user.is_authenticated and getattr(user, 'role', None) == User.Role.LAB_INCHARGE
        )

    def _can_access_lab_admin(self, user):
        return self._is_admin(user) or self._is_lab_incharge(user)

    def _get_target_laboratory(self, obj):
        return getattr(obj, 'laboratory', None)

    def has_module_permission(self, request):
        return self._can_access_lab_admin(request.user)

    def has_view_permission(self, request, obj=None):
        if self._is_admin(request.user):
            return True
        if not self._is_lab_incharge(request.user):
            return False
        if obj is None:
            return True
        lab = self._get_target_laboratory(obj)
        return lab is not None and user_can_manage_laboratory(request.user, lab)

    def has_add_permission(self, request):
        return self._can_access_lab_admin(request.user)

    def has_change_permission(self, request, obj=None):
        if self._is_admin(request.user):
            return True
        if not self._is_lab_incharge(request.user):
            return False
        if obj is None:
            return True
        lab = self._get_target_laboratory(obj)
        return lab is not None and user_can_manage_laboratory(request.user, lab)

    def has_delete_permission(self, request, obj=None):
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        if actions and 'delete_selected' in actions:
            actions.pop('delete_selected', None)
        return actions

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if self._is_admin(request.user):
            return qs
        if self._is_lab_incharge(request.user):
            return qs.filter(laboratory__in_charge=request.user)
        return qs.none()

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == 'laboratory' and not self._is_admin(request.user):
            kwargs['queryset'] = (
                Laboratory.objects.filter(in_charge=request.user)
                if self._is_lab_incharge(request.user)
                else Laboratory.objects.none()
            )
        elif db_field.name in ('resource', 'applicable_resource'):
            base_qs = Resource.objects.filter(
                category__is_consumable=False,
                category__slug=DESKTOP_CATEGORY_SLUG,
            ).select_related('laboratory', 'category')
            if not self._is_admin(request.user):
                base_qs = (
                    base_qs.filter(laboratory__in_charge=request.user)
                    if self._is_lab_incharge(request.user)
                    else base_qs.none()
                )
            kwargs['queryset'] = base_qs
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


@admin.register(Workstation)
class WorkstationAdmin(_LabScopedAdminMixin, admin.ModelAdmin):
    list_display = ('code', 'laboratory', 'resource', 'os_family', 'status', 'hostname', 'ip_address')
    list_filter = (_ScopedLaboratoryListFilter, 'os_family', 'status')
    search_fields = ('code', 'hostname', 'seat_location', 'resource__asset_tag')

    def get_readonly_fields(self, request, obj=None):
        readonly = ['created_at', 'updated_at']
        if obj is not None:
            readonly.extend(['laboratory', 'resource'])
        return tuple(readonly)


@admin.register(SoftwareRequirement)
class SoftwareRequirementAdmin(_LabScopedAdminMixin, admin.ModelAdmin):
    list_display = (
        'software_name',
        'expected_version',
        'laboratory',
        'applicable_resource',
        'applicable_os_family',
        'is_mandatory',
        'is_active',
    )
    list_filter = (_ScopedLaboratoryListFilter, 'applicable_os_family', 'is_mandatory', 'is_active')
    search_fields = ('software_name', 'expected_version', 'notes')


class SoftwareVerificationItemInline(admin.TabularInline):
    model = SoftwareVerificationItem
    extra = 0
    can_delete = False
    readonly_fields = (
        'requirement',
        'software_name_snapshot',
        'expected_version_snapshot',
        'is_mandatory_snapshot',
        'installed_version',
        'result',
        'remarks',
    )

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(WorkstationVerification)
class WorkstationVerificationAdmin(_LabScopedAdminMixin, admin.ModelAdmin):
    list_display = ('workstation', 'verified_by', 'verified_at', 'os_family_snapshot', 'overall_result')
    list_filter = ('overall_result', 'os_family_snapshot', 'verified_at')
    search_fields = ('workstation__code', 'verified_by__username', 'verified_by__university_id', 'remarks')
    readonly_fields = (
        'id',
        'workstation',
        'verified_by',
        'verified_at',
        'os_family_snapshot',
        'overall_result',
        'remarks',
        'created_at',
    )
    inlines = [SoftwareVerificationItemInline]
    actions = None

    def _get_target_laboratory(self, obj):
        return obj.workstation.laboratory

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        qs = super(_LabScopedAdminMixin, self).get_queryset(request)
        if self._is_admin(request.user):
            return qs
        if self._is_lab_incharge(request.user):
            return qs.filter(workstation__laboratory__in_charge=request.user)
        return qs.none()


@admin.register(SoftwareVerificationItem)
class SoftwareVerificationItemAdmin(_LabScopedAdminMixin, admin.ModelAdmin):
    list_display = (
        'verification',
        'software_name_snapshot',
        'expected_version_snapshot',
        'is_mandatory_snapshot',
        'installed_version',
        'result',
    )
    list_filter = ('result', 'is_mandatory_snapshot')
    search_fields = ('software_name_snapshot', 'verification__workstation__code')
    readonly_fields = (
        'id',
        'verification',
        'requirement',
        'software_name_snapshot',
        'expected_version_snapshot',
        'is_mandatory_snapshot',
        'installed_version',
        'result',
        'remarks',
    )
    actions = None

    def _get_target_laboratory(self, obj):
        return obj.verification.workstation.laboratory

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        qs = super(_LabScopedAdminMixin, self).get_queryset(request)
        if self._is_admin(request.user):
            return qs
        if self._is_lab_incharge(request.user):
            return qs.filter(verification__workstation__laboratory__in_charge=request.user)
        return qs.none()
