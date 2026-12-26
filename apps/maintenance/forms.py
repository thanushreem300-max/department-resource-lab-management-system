from django import forms
from django.core.exceptions import ValidationError

from apps.departments.models import Laboratory
from apps.inventory.models import Resource
from apps.maintenance.models import MaintenanceTicket
from apps.maintenance.services import get_allowed_next_statuses


class StudentSafeResourceChoiceField(forms.ModelChoiceField):
    """Render student-facing equipment labels without internal asset tags or status codes."""

    def label_from_instance(self, obj):
        if obj.brand_model:
            return f"{obj.name} — {obj.brand_model}"
        return obj.name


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
        .select_related('laboratory')
        .order_by('laboratory__room_number', 'name'),
        required=False,
        label='Affected Equipment (Optional)',
        empty_label='None / General Laboratory Facility',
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

        if laboratory and not laboratory.is_active:
            self.add_error('laboratory', 'Selected laboratory is currently inactive.')

        if resource and laboratory and resource.laboratory_id != laboratory.id:
            self.add_error('resource', 'Selected equipment does not belong to the chosen laboratory.')

        return cleaned_data


class ComplaintStatusUpdateForm(forms.Form):
    """Form for Lab In-Charge / Admin to update complaint status, severity, and remarks."""

    ALLOWED_STATUS_CHOICES = [
        (MaintenanceTicket.MaintenanceStatus.OPEN, 'Open'),
        (MaintenanceTicket.MaintenanceStatus.IN_PROGRESS, 'In Progress'),
        (MaintenanceTicket.MaintenanceStatus.RESOLVED, 'Resolved'),
        (MaintenanceTicket.MaintenanceStatus.UNABLE_TO_RESOLVE, 'Unable to Resolve'),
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
