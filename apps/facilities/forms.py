from django import forms

from apps.facilities.models import DepartmentFacilityRequest


class FacilityRequestCreateForm(forms.Form):
    category = forms.ChoiceField(
        choices=DepartmentFacilityRequest.Category.choices,
        label='Requirement Category',
        widget=forms.Select(attrs={'class': 'form-select'}),
    )
    item_name = forms.CharField(
        max_length=150,
        label='Item Name',
        widget=forms.TextInput(
            attrs={
                'class': 'form-control',
                'placeholder': 'e.g. Ergonomic Chair, Water Purifier Servicing, Whiteboard Markers, Extension Board',
            }
        ),
    )
    quantity = forms.IntegerField(
        min_value=1,
        initial=1,
        label='Required Quantity',
        widget=forms.NumberInput(attrs={'class': 'form-control', 'min': '1'}),
    )
    location_type = forms.ChoiceField(
        choices=DepartmentFacilityRequest.LocationType.choices,
        label='Department Location',
        widget=forms.Select(attrs={'class': 'form-select'}),
    )
    location_detail = forms.CharField(
        max_length=150,
        required=False,
        label='Specific Room / Area (Optional)',
        widget=forms.TextInput(
            attrs={
                'class': 'form-control',
                'placeholder': 'e.g. Staffroom 2, AIML Classroom 704',
            }
        ),
    )
    reason = forms.CharField(
        label='Reason / Justification',
        widget=forms.Textarea(
            attrs={
                'class': 'form-control',
                'rows': 3,
                'placeholder': 'Describe why this department item or facility is needed...',
            }
        ),
    )

    def clean_item_name(self):
        val = (self.cleaned_data.get('item_name') or '').strip()
        if not val:
            raise forms.ValidationError('Item name is required.')
        return val

    def clean_reason(self):
        val = (self.cleaned_data.get('reason') or '').strip()
        if not val:
            raise forms.ValidationError('Reason or description is required.')
        return val


class FacilityRequestAdminRemarksForm(forms.Form):
    admin_remarks = forms.CharField(
        label='Administrative Remarks',
        widget=forms.Textarea(
            attrs={
                'class': 'form-control form-control-sm',
                'rows': 2,
                'placeholder': 'Add procurement or fulfilment notes...',
            }
        ),
    )


class FacilityRequestRejectForm(forms.Form):
    rejection_reason = forms.CharField(
        label='Rejection Reason',
        widget=forms.Textarea(
            attrs={
                'class': 'form-control form-control-sm',
                'rows': 2,
                'placeholder': 'Mandatory reason for rejecting this request...',
            }
        ),
    )
    admin_remarks = forms.CharField(
        required=False,
        label='Additional Remarks (Optional)',
        widget=forms.TextInput(
            attrs={'class': 'form-control form-control-sm', 'placeholder': 'Optional internal/requester note'}
        ),
    )
