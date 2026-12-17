import uuid

from django import forms
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError

from apps.departments.models import Laboratory
from apps.inventory.models import Resource
from apps.users.models import User
from apps.users.permissions import user_can_manage_laboratory, user_has_role
from apps.workstations.models import (
    DESKTOP_CATEGORY_SLUG,
    Workstation,
    normalize_whitespace,
)

WORKSTATION_MANAGER_ROLES = (User.Role.ADMIN, User.Role.LAB_INCHARGE)


def _is_valid_workstation_actor(actor):
    """Return True when actor is an active, authenticated Admin or Lab In-Charge."""
    return bool(
        actor is not None
        and getattr(actor, 'is_authenticated', False)
        and getattr(actor, 'is_active', False)
        and user_has_role(actor, WORKSTATION_MANAGER_ROLES)
    )


def _is_admin_actor(actor):
    """Return True when actor holds superuser or ADMIN privileges."""
    return bool(
        actor is not None
        and getattr(actor, 'is_authenticated', False)
        and getattr(actor, 'is_active', False)
        and (getattr(actor, 'is_superuser', False) or getattr(actor, 'role', None) == User.Role.ADMIN)
    )


def _permitted_laboratories_for_actor(actor):
    """Return Laboratory queryset scoped to the actor's server-side permissions."""
    if not _is_valid_workstation_actor(actor):
        return Laboratory.objects.none()
    if _is_admin_actor(actor):
        return Laboratory.objects.order_by('code')
    return Laboratory.objects.filter(in_charge=actor).order_by('code')


def _permitted_desktop_resources_for_actor(actor, laboratory=None):
    """Return non-consumable computer-equipment Resources scoped by actor and optional lab."""
    if not _is_valid_workstation_actor(actor):
        return Resource.objects.none()

    queryset = (
        Resource.objects.filter(
            category__is_consumable=False,
            category__slug=DESKTOP_CATEGORY_SLUG,
        )
        .select_related('laboratory', 'category')
        .order_by('laboratory__code', 'asset_tag')
    )
    if not _is_admin_actor(actor):
        queryset = queryset.filter(laboratory__in_charge=actor)
    if laboratory is not None:
        queryset = queryset.filter(laboratory=laboratory)
    return queryset


def _resolve_selected_laboratory(raw_value, permitted_labs):
    """Safely resolve a candidate Laboratory PK/instance within permitted_labs."""
    if raw_value is None or raw_value == '':
        return None
    if isinstance(raw_value, Laboratory):
        return permitted_labs.filter(pk=raw_value.pk).first()
    try:
        lab_uuid = uuid.UUID(str(raw_value).strip())
    except (ValueError, TypeError, AttributeError):
        return None
    return permitted_labs.filter(pk=lab_uuid).first()


def _validate_uniqueness_for_workstation(
    *,
    laboratory_id,
    code,
    hostname,
    status,
    exclude_pk=None,
):
    """Validate case-insensitive workstation code and active hostname uniqueness within a lab."""
    if not laboratory_id:
        return {}

    errors = {}
    if code:
        code_qs = Workstation.objects.filter(
            laboratory_id=laboratory_id,
            code__iexact=code,
        )
        if exclude_pk is not None:
            code_qs = code_qs.exclude(pk=exclude_pk)
        if code_qs.exists():
            errors['code'] = (
                f"A workstation with code '{code}' already exists in this laboratory."
            )

    if hostname and status != Workstation.OperationalStatus.DECOMMISSIONED:
        hostname_qs = Workstation.objects.filter(
            laboratory_id=laboratory_id,
            hostname__iexact=hostname,
        ).exclude(status=Workstation.OperationalStatus.DECOMMISSIONED)
        if exclude_pk is not None:
            hostname_qs = hostname_qs.exclude(pk=exclude_pk)
        if hostname_qs.exists():
            errors['hostname'] = (
                f"An active workstation with hostname '{hostname}' already exists in this laboratory."
            )

    return errors


def _validate_existing_workstation_actor(actor, instance, *, error_message):
    """Fail closed unless actor is authorized to manage an existing saved Workstation."""
    if not _is_valid_workstation_actor(actor):
        raise ValidationError(error_message)
    if (
        instance is None
        or not instance.pk
        or not instance.laboratory_id
    ):
        raise ValidationError("A saved workstation instance is required.")
    if not user_can_manage_laboratory(actor, instance.laboratory):
        raise ValidationError(error_message)


class _WorkstationTextFieldsMixin:
    """Shared whitespace normalization and uniqueness validation for code/hostname/seat."""

    def clean_code(self):
        code = normalize_whitespace(self.cleaned_data.get('code'))
        if not code:
            raise ValidationError("Workstation code cannot be blank.")
        return code

    def clean_hostname(self):
        return normalize_whitespace(self.cleaned_data.get('hostname'))

    def clean_seat_location(self):
        return normalize_whitespace(self.cleaned_data.get('seat_location'))


class WorkstationRegistrationForm(_WorkstationTextFieldsMixin, forms.ModelForm):
    """Register a physical workstation linked to an eligible desktop Resource in a permitted lab."""

    class Meta:
        model = Workstation
        fields = [
            'laboratory',
            'resource',
            'code',
            'hostname',
            'ip_address',
            'status',
            'seat_location',
        ]
        widgets = {
            'code': forms.TextInput(attrs={'placeholder': 'e.g. WS-721A-01'}),
            'hostname': forms.TextInput(attrs={'placeholder': 'e.g. aiml-721a-ws01 (optional)'}),
            'ip_address': forms.TextInput(attrs={'placeholder': 'e.g. 10.10.21.101 (optional)'}),
            'seat_location': forms.TextInput(attrs={'placeholder': 'e.g. Row 1, Seat 4 (optional)'}),
        }

    def __init__(self, *args, actor=None, laboratory=None, **kwargs):
        self.actor = actor
        super().__init__(*args, **kwargs)

        permitted_labs = _permitted_laboratories_for_actor(self.actor)
        self.fields['laboratory'].queryset = permitted_labs
        self.fields['laboratory'].empty_label = 'Select a laboratory...'
        self.fields['resource'].empty_label = 'Select a desktop resource group...'

        if self.is_bound:
            raw_lab = self.data.get(self.add_prefix('laboratory'))
            selected_lab = _resolve_selected_laboratory(raw_lab, permitted_labs)
            if raw_lab and selected_lab is None:
                # Reject tampered or invalid laboratory selection at the resource field too.
                self.fields['resource'].queryset = Resource.objects.none()
            else:
                self.fields['resource'].queryset = _permitted_desktop_resources_for_actor(
                    self.actor,
                    laboratory=selected_lab,
                )
        else:
            candidate_lab = laboratory if laboratory is not None else self.initial.get('laboratory')
            selected_lab = _resolve_selected_laboratory(candidate_lab, permitted_labs)
            self.fields['resource'].queryset = _permitted_desktop_resources_for_actor(
                self.actor,
                laboratory=selected_lab,
            )

    def clean(self):
        cleaned_data = super().clean()
        if not _is_valid_workstation_actor(self.actor):
            raise ValidationError("You are not authorized to register workstations.")

        laboratory = cleaned_data.get('laboratory')
        resource = cleaned_data.get('resource')

        if laboratory and not user_can_manage_laboratory(self.actor, laboratory):
            self.add_error('laboratory', "You are not authorized to manage the selected laboratory.")

        if resource:
            if not user_can_manage_laboratory(self.actor, resource.laboratory):
                self.add_error(
                    'resource',
                    "You are not authorized to use a desktop resource from that laboratory.",
                )
            elif resource.category.is_consumable or resource.category.slug != DESKTOP_CATEGORY_SLUG:
                self.add_error(
                    'resource',
                    "Selected resource must belong to the non-consumable computer-equipment category.",
                )
            elif laboratory and resource.laboratory_id != laboratory.id:
                self.add_error(
                    'resource',
                    "Selected desktop resource does not belong to the chosen laboratory.",
                )

        if laboratory:
            dup_errors = _validate_uniqueness_for_workstation(
                laboratory_id=laboratory.id,
                code=cleaned_data.get('code', ''),
                hostname=cleaned_data.get('hostname', ''),
                status=cleaned_data.get('status') or Workstation.OperationalStatus.UNKNOWN,
            )
            for field_name, message in dup_errors.items():
                self.add_error(field_name, message)

        # Ensure initial registration never assigns an OS family via form tampering.
        self.instance.os_family = Workstation.OSFamily.UNSPECIFIED
        return cleaned_data

    def save(self, commit=True):
        if not _is_valid_workstation_actor(self.actor):
            raise ValidationError("You are not authorized to register workstations.")
        self.instance.os_family = Workstation.OSFamily.UNSPECIFIED
        return super().save(commit=commit)


class _RemapExcludedFieldErrorsMixin:
    """Safely map model ValidationError keys for excluded fields onto NON_FIELD_ERRORS."""

    def _update_errors(self, errors):
        if hasattr(errors, 'error_dict'):
            remapped = {}
            for field_name, error_list in errors.error_dict.items():
                target_key = (
                    field_name
                    if field_name == NON_FIELD_ERRORS or field_name in self.fields
                    else NON_FIELD_ERRORS
                )
                remapped.setdefault(target_key, []).extend(error_list)
            errors = ValidationError(remapped)
        return super()._update_errors(errors)


class WorkstationUpdateForm(_RemapExcludedFieldErrorsMixin, _WorkstationTextFieldsMixin, forms.ModelForm):
    """Edit permitted operational attributes without altering identity, OS, or status."""

    class Meta:
        model = Workstation
        fields = [
            'code',
            'hostname',
            'ip_address',
            'seat_location',
        ]
        widgets = {
            'code': forms.TextInput(attrs={'placeholder': 'e.g. WS-721A-01'}),
            'hostname': forms.TextInput(attrs={'placeholder': 'e.g. aiml-721a-ws01 (optional)'}),
            'ip_address': forms.TextInput(attrs={'placeholder': 'e.g. 10.10.21.101 (optional)'}),
            'seat_location': forms.TextInput(attrs={'placeholder': 'e.g. Row 1, Seat 4 (optional)'}),
        }

    def __init__(self, *args, actor=None, **kwargs):
        self.actor = actor
        super().__init__(*args, **kwargs)

    def clean(self):
        cleaned_data = super().clean()
        _validate_existing_workstation_actor(
            self.actor,
            self.instance,
            error_message="You are not authorized to edit this workstation.",
        )

        dup_errors = _validate_uniqueness_for_workstation(
            laboratory_id=self.instance.laboratory_id,
            code=cleaned_data.get('code', ''),
            hostname=cleaned_data.get('hostname', ''),
            status=self.instance.status,
            exclude_pk=self.instance.pk,
        )
        for field_name, message in dup_errors.items():
            self.add_error(field_name, message)

        return cleaned_data

    def save(self, commit=True):
        _validate_existing_workstation_actor(
            self.actor,
            self.instance,
            error_message="You are not authorized to edit this workstation.",
        )
        return super().save(commit=commit)


class WorkstationStatusForm(_RemapExcludedFieldErrorsMixin, forms.ModelForm):
    """Dedicated status transition form preserving capacity checks and required critical reasons."""

    CRITICAL_REASON_REQUIRED_STATUSES = (
        Workstation.OperationalStatus.DECOMMISSIONED,
        Workstation.OperationalStatus.OUT_OF_SERVICE,
    )

    audit_reason = forms.CharField(
        required=False,
        max_length=500,
        label='Reason / Remarks',
        help_text='Required when setting status to Out of Service or Decommissioned / Retired; optional for other statuses.',
        widget=forms.Textarea(
            attrs={
                'rows': 3,
                'placeholder': 'Explain the status change (required for Out of Service or Decommissioned)...',
            }
        ),
    )

    class Meta:
        model = Workstation
        fields = ['status']

    def __init__(self, *args, actor=None, **kwargs):
        self.actor = actor
        super().__init__(*args, **kwargs)
        self._current_status = self.instance.status if getattr(self.instance, 'pk', None) else None

    def clean_audit_reason(self):
        return (self.cleaned_data.get('audit_reason') or '').strip()

    def clean(self):
        cleaned_data = super().clean()
        _validate_existing_workstation_actor(
            self.actor,
            self.instance,
            error_message="You are not authorized to change this workstation's status.",
        )

        new_status = cleaned_data.get('status')
        audit_reason = cleaned_data.get('audit_reason', '')

        if (
            new_status != self._current_status
            and new_status in self.CRITICAL_REASON_REQUIRED_STATUSES
            and not audit_reason
        ):
            self.add_error(
                'audit_reason',
                "A reason is required when marking a workstation Out of Service or Decommissioned / Retired.",
            )

        if (
            new_status
            and new_status != Workstation.OperationalStatus.DECOMMISSIONED
            and self.instance.hostname
        ):
            dup_errors = _validate_uniqueness_for_workstation(
                laboratory_id=self.instance.laboratory_id,
                code='',
                hostname=self.instance.hostname,
                status=new_status,
                exclude_pk=self.instance.pk,
            )
            if 'hostname' in dup_errors:
                self.add_error(
                    'status',
                    f"Cannot reactivate workstation because hostname '{self.instance.hostname}' "
                    f"is already assigned to another active workstation in this laboratory.",
                )

        return cleaned_data

    def save(self, commit=True):
        _validate_existing_workstation_actor(
            self.actor,
            self.instance,
            error_message="You are not authorized to change this workstation's status.",
        )
        return super().save(commit=commit)
