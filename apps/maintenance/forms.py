from decimal import Decimal

from django import forms
from django.core.exceptions import ValidationError

from apps.departments.models import Laboratory
from apps.inventory.models import Resource
from apps.maintenance.models import MaintenanceTicket, RepairHistory
from apps.maintenance.services import get_allowed_next_statuses
from apps.workstations.models import Workstation


class StudentSafeResourceChoiceField(forms.ModelChoiceField):
    """Render student-facing equipment labels without internal asset tags or status codes."""

    def label_from_instance(self, obj):
        if obj.brand_model:
            return f"{obj.name} — {obj.brand_model}"
        return obj.name


class StudentSafeWorkstationChoiceField(forms.ModelChoiceField):
    """Render student-facing workstation labels with code and seat only (no hostname/IP/asset tag)."""

    def label_from_instance(self, obj):
        if obj.seat_location:
            return f"{obj.code} — {obj.seat_location}"
        return obj.code


class StudentProblemReportForm(forms.Form):
    """Form for students to report laboratory equipment or facility problems."""

    laboratory = forms.ModelChoiceField(
        queryset=Laboratory.objects.filter(is_active=True).order_by('room_number', 'name'),
        label='Laboratory',
        empty_label='Select a laboratory...',
    )
    category = forms.ChoiceField(
        choices=MaintenanceTicket.ProblemCategory.choices,
        label='Problem Category',
    )
    resource = StudentSafeResourceChoiceField(
        queryset=Resource.objects.filter(laboratory__is_active=True)
        .exclude(status=Resource.ResourceStatus.DECOMMISSIONED)
        .select_related('laboratory')
        .order_by('laboratory__room_number', 'name'),
        required=False,
        label='Affected Equipment (Optional)',
        empty_label='None / General Laboratory Facility',
    )
    workstation = StudentSafeWorkstationChoiceField(
        queryset=Workstation.objects.filter(laboratory__is_active=True)
        .exclude(status=Workstation.OperationalStatus.DECOMMISSIONED)
        .exclude(resource__status=Resource.ResourceStatus.DECOMMISSIONED)
        .select_related('laboratory', 'resource')
        .order_by('laboratory__room_number', 'code'),
        required=False,
        label='Affected Workstation (Optional)',
        empty_label='None / General Equipment or Facility',
    )
    title = forms.CharField(
        max_length=200,
        label='Problem Title',
        widget=forms.TextInput(attrs={'placeholder': 'Brief summary of the issue'}),
    )
    description = forms.CharField(
        label='Issue Description',
        widget=forms.Textarea(
            attrs={
                'rows': 4,
                'placeholder': 'Describe the issue, system number/seat if applicable, and symptoms...',
            }
        ),
    )

    def clean_title(self):
        title = (self.cleaned_data.get('title') or '').strip()
        if not title:
            raise ValidationError('Please enter a problem title.')
        return title

    def clean_description(self):
        description = (self.cleaned_data.get('description') or '').strip()
        if not description:
            raise ValidationError('Please describe the laboratory issue.')
        return description

    def clean(self):
        cleaned_data = super().clean()
        laboratory = cleaned_data.get('laboratory')
        resource = cleaned_data.get('resource')
        workstation = cleaned_data.get('workstation')

        if laboratory and not laboratory.is_active:
            self.add_error('laboratory', 'Selected laboratory is currently inactive.')

        if resource:
            if resource.status == Resource.ResourceStatus.DECOMMISSIONED:
                self.add_error('resource', 'Decommissioned equipment cannot be selected.')
            elif laboratory and resource.laboratory_id != laboratory.id:
                self.add_error('resource', 'Selected equipment does not belong to the chosen laboratory.')

        if workstation:
            if workstation.status == Workstation.OperationalStatus.DECOMMISSIONED:
                self.add_error('workstation', 'Decommissioned workstations cannot be selected.')
            elif laboratory and workstation.laboratory_id != laboratory.id:
                self.add_error('workstation', 'Selected workstation does not belong to the chosen laboratory.')
            elif not workstation.laboratory.is_active:
                self.add_error('workstation', 'Selected workstation laboratory is currently inactive.')
            if resource and workstation.resource_id != resource.id:
                self.add_error('resource', 'Selected equipment does not match the selected workstation.')
            elif not resource and not self.errors:
                cleaned_data['resource'] = workstation.resource

        return cleaned_data


class ComplaintStatusUpdateForm(forms.Form):
    """Form for Lab In-Charge / Admin to update complaint status, severity, and remarks."""

    ALLOWED_STATUS_CHOICES = [
        (MaintenanceTicket.MaintenanceStatus.OPEN, 'Open'),
        (MaintenanceTicket.MaintenanceStatus.IN_PROGRESS, 'In Progress'),
        (MaintenanceTicket.MaintenanceStatus.RESOLVED, 'Resolved'),
        (MaintenanceTicket.MaintenanceStatus.UNABLE_TO_RESOLVE, 'Unable to Resolve'),
        (MaintenanceTicket.MaintenanceStatus.SCRAPPED, 'Irreparable - Asset Scrapped'),
    ]

    status = forms.ChoiceField(
        choices=ALLOWED_STATUS_CHOICES,
        label='Status',
    )
    severity = forms.ChoiceField(
        choices=MaintenanceTicket.Severity.choices,
        label='Severity',
        required=False,
    )
    resolution_remarks = forms.CharField(
        required=False,
        label='Resolution Remarks',
        widget=forms.Textarea(
            attrs={
                'rows': 3,
                'placeholder': 'Enter diagnosis, action taken, or resolution notes...',
            }
        ),
    )

    def __init__(self, *args, current_status=None, **kwargs):
        super().__init__(*args, **kwargs)
        if current_status is not None:
            allowed_values = get_allowed_next_statuses(current_status)
            self.fields['status'].choices = [
                (value, MaintenanceTicket.MaintenanceStatus(value).label)
                for value in allowed_values
            ]

    def clean_resolution_remarks(self):
        return (self.cleaned_data.get('resolution_remarks') or '').strip()


class RepairHistoryCreateForm(forms.Form):
    """Append-only form for Lab In-Charge / Admin to record repair history entries."""

    action_taken = forms.CharField(
        max_length=255,
        label='Corrective Action Taken',
        widget=forms.TextInput(attrs={'placeholder': 'e.g., Replaced power supply unit'}),
    )
    parts_replaced = forms.CharField(
        required=False,
        label='Parts & Part Numbers Replaced (Optional)',
        widget=forms.Textarea(
            attrs={
                'rows': 2,
                'placeholder': 'List any components or part numbers replaced...',
            }
        ),
    )
    repair_type = forms.ChoiceField(
        choices=RepairHistory.RepairType.choices,
        label='Repair Source',
        initial=RepairHistory.RepairType.INTERNAL,
    )
    technician_name = forms.CharField(
        max_length=150,
        label='Technician / Service Agency',
        widget=forms.TextInput(attrs={'placeholder': 'Technician or vendor name'}),
    )
    labor_cost = forms.DecimalField(
        max_digits=10,
        decimal_places=2,
        min_value=Decimal('0.00'),
        initial=Decimal('0.00'),
        label='Labor Cost (₹)',
    )
    parts_cost = forms.DecimalField(
        max_digits=10,
        decimal_places=2,
        min_value=Decimal('0.00'),
        initial=Decimal('0.00'),
        label='Parts & Materials Cost (₹)',
    )
    invoice_number = forms.CharField(
        max_length=100,
        required=False,
        label='Work Order / Invoice Number (Optional)',
    )
    completion_date = forms.DateField(
        label='Completion Date',
        widget=forms.DateInput(attrs={'type': 'date'}),
    )
    post_repair_condition = forms.ChoiceField(
        choices=RepairHistory._meta.get_field('post_repair_condition').choices,
        initial='GOOD',
        label='Condition Post-Testing',
    )

    def clean_action_taken(self):
        value = (self.cleaned_data.get('action_taken') or '').strip()
        if not value:
            raise ValidationError('Describe the corrective action taken.')
        return value

    def clean_technician_name(self):
        value = (self.cleaned_data.get('technician_name') or '').strip()
        if not value:
            raise ValidationError('Enter the technician or service agency name.')
        return value

    def clean_parts_replaced(self):
        return (self.cleaned_data.get('parts_replaced') or '').strip()

    def clean_invoice_number(self):
        return (self.cleaned_data.get('invoice_number') or '').strip()

    def clean(self):
        cleaned_data = super().clean()
        labor_cost = cleaned_data.get('labor_cost')
        parts_cost = cleaned_data.get('parts_cost')
        if (
            labor_cost is not None
            and parts_cost is not None
            and (labor_cost + parts_cost) > RepairHistory.MAX_COST_VALUE
        ):
            raise ValidationError(
                f"Total cost (labor + parts) cannot exceed {RepairHistory.MAX_COST_VALUE}."
            )
        return cleaned_data
