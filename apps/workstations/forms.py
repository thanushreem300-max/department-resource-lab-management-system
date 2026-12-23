import uuid

from django import forms
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError

from apps.departments.models import Laboratory
from apps.inventory.models import Resource
from apps.users.models import User
from apps.users.permissions import user_can_manage_laboratory, user_has_role
from apps.workstations.models import (
    DESKTOP_CATEGORY_SLUG,
    SoftwareRequirement,
    SoftwareVerificationItem,
    Workstation,
    WorkstationVerification,
    normalize_software_name,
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
                # Adding an error on 'status' removes it from cleaned_data, so _post_clean()
                # keeps self.instance.status as DECOMMISSIONED and skips model capacity validation.
                # Check capacity explicitly here so reactivation capacity blockers are still reported.
                if (
                    self.instance.resource_id
                    and self._current_status == Workstation.OperationalStatus.DECOMMISSIONED
                ):
                    previous_instance_status = self.instance.status
                    try:
                        self.instance.status = new_status
                        self.instance._validate_capacity(self.instance.resource)
                    except ValidationError as exc:
                        for message in exc.messages:
                            self.add_error(None, message)
                    finally:
                        self.instance.status = previous_instance_status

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


NOTES_PRIVACY_HELP_TEXT = (
    'Do not enter passwords, licence keys, or personal contact details in technical notes.'
)


class _RequirementPolicyCleanMixin:
    """Shared whitespace normalization for SoftwareRequirement policy forms."""

    def clean_software_name(self):
        name = normalize_software_name(self.cleaned_data.get('software_name'))
        if not name:
            raise ValidationError("Software name cannot be blank.")
        return name

    def clean_expected_version(self):
        return normalize_whitespace(self.cleaned_data.get('expected_version'))

    def clean_notes(self):
        return (self.cleaned_data.get('notes') or '').strip()


class SoftwareRequirementCreateForm(_RequirementPolicyCleanMixin, forms.Form):
    """Plain form to collect validated input for create_software_requirement()."""

    laboratory = forms.ModelChoiceField(
        queryset=Laboratory.objects.none(),
        empty_label='Select a laboratory...',
        label='Laboratory',
    )
    software_name = forms.CharField(
        max_length=150,
        label='Software Name',
        widget=forms.TextInput(attrs={'placeholder': 'e.g. Anaconda 3'}),
    )
    expected_version = forms.CharField(
        max_length=50,
        required=False,
        label='Expected Version',
        widget=forms.TextInput(attrs={'placeholder': 'e.g. 5.2.0 (optional)'}),
    )
    applicable_resource = forms.ModelChoiceField(
        queryset=Resource.objects.none(),
        required=False,
        empty_label='All desktop groups in this laboratory',
        label='Applicable Desktop Group (Optional)',
        help_text='Leave blank to apply this requirement to all desktop workstations in the selected laboratory.',
    )
    applicable_os_family = forms.ChoiceField(
        choices=SoftwareRequirement.ApplicableOS.choices,
        initial=SoftwareRequirement.ApplicableOS.ANY,
        label='Applicable OS Family',
    )
    is_mandatory = forms.BooleanField(
        required=False,
        initial=True,
        label='Mandatory Requirement',
        help_text='Uncheck if this software is optional for compliance.',
    )
    notes = forms.CharField(
        required=False,
        label='Technical Notes',
        help_text=NOTES_PRIVACY_HELP_TEXT,
        widget=forms.Textarea(
            attrs={
                'rows': 3,
                'placeholder': 'Installation notes or lab-specific guidance (optional)...',
            }
        ),
    )

    def __init__(self, *args, actor=None, laboratory=None, **kwargs):
        self.actor = actor
        super().__init__(*args, **kwargs)

        permitted_labs = _permitted_laboratories_for_actor(self.actor)
        self.fields['laboratory'].queryset = permitted_labs

        if self.is_bound:
            raw_lab = self.data.get(self.add_prefix('laboratory'))
            selected_lab = _resolve_selected_laboratory(raw_lab, permitted_labs)
            if raw_lab and selected_lab is None:
                self.fields['applicable_resource'].queryset = Resource.objects.none()
            else:
                self.fields['applicable_resource'].queryset = _permitted_desktop_resources_for_actor(
                    self.actor,
                    laboratory=selected_lab,
                )
        else:
            candidate_lab = laboratory if laboratory is not None else self.initial.get('laboratory')
            selected_lab = _resolve_selected_laboratory(candidate_lab, permitted_labs)
            self.fields['applicable_resource'].queryset = _permitted_desktop_resources_for_actor(
                self.actor,
                laboratory=selected_lab,
            )

    def clean(self):
        cleaned_data = super().clean()
        if not _is_valid_workstation_actor(self.actor):
            raise ValidationError("You are not authorized to create software requirements.")

        laboratory = cleaned_data.get('laboratory')
        resource = cleaned_data.get('applicable_resource')

        if laboratory and not user_can_manage_laboratory(self.actor, laboratory):
            self.add_error('laboratory', "You are not authorized to manage the selected laboratory.")

        if resource:
            if not user_can_manage_laboratory(self.actor, resource.laboratory):
                self.add_error(
                    'applicable_resource',
                    "You are not authorized to use a desktop resource from that laboratory.",
                )
            elif resource.category.is_consumable or resource.category.slug != DESKTOP_CATEGORY_SLUG:
                self.add_error(
                    'applicable_resource',
                    "Selected resource must belong to the non-consumable computer-equipment category.",
                )
            elif laboratory and resource.laboratory_id != laboratory.id:
                self.add_error(
                    'applicable_resource',
                    "Selected desktop resource does not belong to the chosen laboratory.",
                )

        return cleaned_data


class SoftwareRequirementNotesForm(forms.Form):
    """Plain form to collect updated notes for update_software_requirement_notes()."""

    notes = forms.CharField(
        required=False,
        label='Technical Notes',
        help_text=NOTES_PRIVACY_HELP_TEXT,
        widget=forms.Textarea(
            attrs={
                'rows': 4,
                'placeholder': 'Update technical notes (optional)...',
            }
        ),
    )

    def clean_notes(self):
        return (self.cleaned_data.get('notes') or '').strip()


class SoftwareRequirementLifecycleReasonForm(forms.Form):
    """Plain confirmation form capturing an optional reason for retire/reactivate actions."""

    reason = forms.CharField(
        required=False,
        max_length=500,
        label='Reason / Remarks',
        widget=forms.Textarea(
            attrs={
                'rows': 3,
                'placeholder': 'Optional reason for this status change...',
            }
        ),
    )

    def clean_reason(self):
        return (self.cleaned_data.get('reason') or '').strip()


class SoftwareRequirementReplaceForm(_RequirementPolicyCleanMixin, forms.Form):
    """Plain form to replace an active requirement's policy without changing its laboratory."""

    software_name = forms.CharField(
        max_length=150,
        label='Software Name',
        widget=forms.TextInput(attrs={'placeholder': 'e.g. Anaconda 3'}),
    )
    expected_version = forms.CharField(
        max_length=50,
        required=False,
        label='Expected Version',
        widget=forms.TextInput(attrs={'placeholder': 'e.g. 2024.10 (optional)'}),
    )
    applicable_resource = forms.ModelChoiceField(
        queryset=Resource.objects.none(),
        required=False,
        empty_label='All desktop groups in this laboratory',
        label='Applicable Desktop Group (Optional)',
        help_text='Clear to widen scope to all desktop workstations in this laboratory.',
    )
    applicable_os_family = forms.ChoiceField(
        choices=SoftwareRequirement.ApplicableOS.choices,
        label='Applicable OS Family',
    )
    is_mandatory = forms.BooleanField(
        required=False,
        label='Mandatory Requirement',
        help_text='Uncheck if this software is optional for compliance.',
    )
    notes = forms.CharField(
        required=False,
        label='Technical Notes',
        help_text=NOTES_PRIVACY_HELP_TEXT,
        widget=forms.Textarea(
            attrs={
                'rows': 3,
                'placeholder': 'Technical notes for the replacement policy (optional)...',
            }
        ),
    )
    reason = forms.CharField(
        required=False,
        max_length=500,
        label='Replacement Reason / Remarks',
        widget=forms.Textarea(
            attrs={
                'rows': 2,
                'placeholder': 'Optional reason for replacing this policy...',
            }
        ),
    )

    def __init__(self, *args, actor=None, requirement=None, **kwargs):
        self.actor = actor
        self.requirement = requirement
        super().__init__(*args, **kwargs)

        if (
            _is_valid_workstation_actor(self.actor)
            and self.requirement is not None
            and self.requirement.laboratory_id
            and user_can_manage_laboratory(self.actor, self.requirement.laboratory)
        ):
            self.fields['applicable_resource'].queryset = _permitted_desktop_resources_for_actor(
                self.actor,
                laboratory=self.requirement.laboratory,
            )
        else:
            self.fields['applicable_resource'].queryset = Resource.objects.none()

    def clean_reason(self):
        return (self.cleaned_data.get('reason') or '').strip()

    def clean(self):
        cleaned_data = super().clean()
        if (
            not _is_valid_workstation_actor(self.actor)
            or self.requirement is None
            or not getattr(self.requirement, 'pk', None)
            or not self.requirement.laboratory_id
            or not user_can_manage_laboratory(self.actor, self.requirement.laboratory)
        ):
            raise ValidationError("You are not authorized to replace this software requirement.")

        resource = cleaned_data.get('applicable_resource')
        if resource:
            if resource.laboratory_id != self.requirement.laboratory_id:
                self.add_error(
                    'applicable_resource',
                    "Selected desktop resource does not belong to this requirement's laboratory.",
                )
            elif resource.category.is_consumable or resource.category.slug != DESKTOP_CATEGORY_SLUG:
                self.add_error(
                    'applicable_resource',
                    "Selected resource must belong to the non-consumable computer-equipment category.",
                )

        return cleaned_data


CONFIRMED_OS_CHOICES = [
    (Workstation.OSFamily.WINDOWS, 'Windows'),
    (Workstation.OSFamily.LINUX, 'Linux'),
    (Workstation.OSFamily.DUAL_BOOT, 'Windows & Linux (Dual Boot)'),
]


class WorkstationVerificationOSForm(forms.Form):
    """Explicit confirmed OS selector (never permits UNSPECIFIED) for loading the checklist."""

    confirmed_os_family = forms.ChoiceField(
        choices=[('', 'Select confirmed OS...')] + CONFIRMED_OS_CHOICES,
        label='Confirmed Operating System',
        widget=forms.Select(attrs={'class': 'form-select form-select-sm'}),
    )

    def clean_confirmed_os_family(self):
        value = self.cleaned_data.get('confirmed_os_family')
        if value not in WorkstationVerification.VALID_SNAPSHOT_OS_FAMILIES:
            raise ValidationError(
                "Please select an explicit confirmed OS (Windows, Linux, or Dual Boot)."
            )
        return value


class WorkstationVerificationHeaderForm(forms.Form):
    """Header fields submitted with a server-generated workstation verification checklist."""

    confirmed_os_family = forms.ChoiceField(
        choices=CONFIRMED_OS_CHOICES,
        label='Confirmed Operating System',
        widget=forms.HiddenInput(),
    )
    remarks = forms.CharField(
        required=False,
        label='Overall Inspection Remarks',
        widget=forms.Textarea(
            attrs={
                'rows': 3,
                'placeholder': 'Optional observations about this workstation inspection...',
            }
        ),
    )

    def clean_confirmed_os_family(self):
        value = self.cleaned_data.get('confirmed_os_family')
        if value not in WorkstationVerification.VALID_SNAPSHOT_OS_FAMILIES:
            raise ValidationError(
                "Please select an explicit confirmed OS (Windows, Linux, or Dual Boot)."
            )
        return value

    def clean_remarks(self):
        return (self.cleaned_data.get('remarks') or '').strip()


class WorkstationVerificationItemForm(forms.Form):
    """
    User-editable result fields for a single server-generated checklist requirement.

    Intentionally excludes software_name, requirement_id, expected_version, and is_mandatory
    so the browser cannot tamper with authoritative checklist policy values.
    """

    result = forms.ChoiceField(
        choices=[('', 'Select result...')] + list(SoftwareVerificationItem.CheckResult.choices),
        label='Result',
        widget=forms.Select(attrs={'class': 'form-select form-select-sm'}),
    )
    installed_version = forms.CharField(
        max_length=50,
        required=False,
        label='Observed Version',
        widget=forms.TextInput(
            attrs={
                'class': 'form-control form-control-sm',
                'placeholder': 'e.g. 5.2.0 (optional)',
            }
        ),
    )
    remarks = forms.CharField(
        max_length=255,
        required=False,
        label='Item Remarks',
        widget=forms.TextInput(
            attrs={
                'class': 'form-control form-control-sm',
                'placeholder': 'Optional note...',
            }
        ),
    )

    def clean_installed_version(self):
        return normalize_whitespace(self.cleaned_data.get('installed_version'))

    def clean_remarks(self):
        return (self.cleaned_data.get('remarks') or '').strip()
