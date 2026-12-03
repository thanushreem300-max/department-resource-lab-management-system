from django import forms

from apps.inventory.models import Resource


class ResourceOperationalForm(forms.ModelForm):
    """Allows Admin or assigned Lab In-Charge to update operational resource details."""

    class Meta:
        model = Resource
        fields = [
            'status',
            'condition',
            'available_quantity',
            'storage_location',
        ]
