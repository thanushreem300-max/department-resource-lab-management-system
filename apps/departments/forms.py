from django import forms

from apps.departments.models import Laboratory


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
