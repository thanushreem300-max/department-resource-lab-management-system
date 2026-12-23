from django import forms
from django.core.exceptions import ValidationError

from apps.departments.models import Laboratory
from apps.departments.services import RESERVATION_REQUESTER_ROLES


class LaboratoryOperationalForm(forms.ModelForm):
    """Operational settings a Lab In-Charge (or Admin) can update for an assigned lab."""

    class Meta:
        model = Laboratory
        fields = [
            'seating_capacity',
            'total_workstations',
            'rules_and_guidelines',
            'is_active',
        ]


def _is_valid_reservation_requester(actor) -> bool:
    """Return True when actor is an active, non-superuser Student or Faculty account."""
    return bool(
        actor is not None
        and getattr(actor, 'is_authenticated', False)
        and getattr(actor, 'is_active', False)
        and not getattr(actor, 'is_superuser', False)
        and getattr(actor, 'role', None) in RESERVATION_REQUESTER_ROLES
    )


def _permitted_reservation_laboratories_for_actor(actor):
    """Return active laboratories in the requester's department, failing closed otherwise."""
    if not _is_valid_reservation_requester(actor):
        return Laboratory.objects.none()
    department_id = getattr(actor, 'department_id', None)
    if department_id is None:
        return Laboratory.objects.none()
    return (
        Laboratory.objects.filter(
            department_id=department_id,
            is_active=True,
        )
        .select_related('department')
        .order_by('code')
    )


class LabReservationCreateForm(forms.Form):
    """Plain form for submitting whole-laboratory reservation requests via the service layer."""

    laboratory = forms.ModelChoiceField(
        queryset=Laboratory.objects.none(),
        empty_label='Select a laboratory',
        label='Target Laboratory',
        error_messages={
            'invalid_choice': 'Selected laboratory is invalid or not permitted for your account.',
        },
        widget=forms.Select(attrs={'class': 'form-select'}),
    )
    title = forms.CharField(
        max_length=200,
        label='Event / Practical Title',
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'maxlength': '200',
            'placeholder': 'e.g. ML Practical Examination',
        }),
    )
    purpose = forms.CharField(
        label='Reservation Purpose & Justification',
        help_text='Do not enter passwords, licence keys, or personal contact details.',
        widget=forms.Textarea(attrs={
            'class': 'form-control',
            'rows': 3,
        }),
    )
    reservation_date = forms.DateField(
        label='Reservation Date',
        widget=forms.DateInput(attrs={
            'class': 'form-control',
            'type': 'date',
        }),
    )
    start_time = forms.TimeField(
        label='Start Time',
        widget=forms.TimeInput(attrs={
            'class': 'form-control',
            'type': 'time',
        }),
    )
    end_time = forms.TimeField(
        label='End Time',
        widget=forms.TimeInput(attrs={
            'class': 'form-control',
            'type': 'time',
        }),
    )
    expected_attendees = forms.IntegerField(
        min_value=1,
        initial=1,
        label='Expected Attendees',
        widget=forms.NumberInput(attrs={
            'class': 'form-control',
            'min': '1',
        }),
    )

    def __init__(self, *args, actor=None, **kwargs):
        self.actor = actor
        super().__init__(*args, **kwargs)
        self.fields['laboratory'].queryset = _permitted_reservation_laboratories_for_actor(actor)

    def clean_title(self):
        value = (self.cleaned_data.get('title') or '').strip()
        if not value:
            raise ValidationError('Reservation title cannot be blank.')
        return value

    def clean_purpose(self):
        value = (self.cleaned_data.get('purpose') or '').strip()
        if not value:
            raise ValidationError('Reservation purpose cannot be blank.')
        return value

    def clean(self):
        cleaned_data = super().clean()
        if not _is_valid_reservation_requester(self.actor):
            raise ValidationError(
                'Only active Student and Faculty accounts can submit lab reservations.'
            )
        department_id = getattr(self.actor, 'department_id', None)
        if department_id is None:
            raise ValidationError(
                'Your account is not assigned to a department. '
                'Contact the administrator before requesting a laboratory.'
            )
        laboratory = cleaned_data.get('laboratory')
        if laboratory is not None and (
            not laboratory.is_active or laboratory.department_id != department_id
        ):
            self.add_error(
                'laboratory',
                'Selected laboratory is invalid or not permitted for your account.',
            )
        return cleaned_data


class LabReservationDecisionForm(forms.Form):
    """Plain form for optional decision notes on approve, reject, or cancel actions."""

    decision_notes = forms.CharField(
        required=False,
        max_length=500,
        label='Decision Remarks (Optional)',
        help_text=(
            'Optional note recorded with this decision. '
            'Do not enter passwords, licence keys, or personal contact details.'
        ),
        widget=forms.Textarea(attrs={
            'class': 'form-control',
            'rows': 3,
            'maxlength': '500',
        }),
    )

    def clean_decision_notes(self):
        return (self.cleaned_data.get('decision_notes') or '').strip()
