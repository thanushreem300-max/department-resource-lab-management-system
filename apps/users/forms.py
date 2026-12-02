from django import forms
from django.contrib.auth import authenticate
from django.contrib.auth.forms import UserCreationForm
from django.core.exceptions import ValidationError

from apps.users.models import User


class USNLoginForm(forms.Form):
    """Authentication form accepting College USN / Employee ID and password."""

    university_id = forms.CharField(
        label='College USN / Employee ID',
        max_length=50,
        widget=forms.TextInput(
            attrs={
                'class': 'form-control',
                'placeholder': 'e.g. 1MS22CS001 or FAC-CSE-01',
                'autofocus': True,
                'autocomplete': 'username',
            }
        ),
    )
    password = forms.CharField(
        label='Password',
        strip=False,
        widget=forms.PasswordInput(
            attrs={
                'class': 'form-control',
                'placeholder': 'Enter your password',
                'autocomplete': 'current-password',
            }
        ),
    )

    def __init__(self, request=None, *args, **kwargs):
        self.request = request
        self.user_cache = None
        super().__init__(*args, **kwargs)

    def clean(self):
        cleaned_data = super().clean()
        university_id = (cleaned_data.get('university_id') or '').strip()
        password = cleaned_data.get('password')

        if university_id and password:
            self.user_cache = authenticate(
                self.request,
                university_id=university_id,
                password=password,
            )
            if self.user_cache is None:
                raise ValidationError(
                    'Invalid College USN or password. Please verify your credentials and try again.',
                    code='invalid_login',
                )
            self.confirm_login_allowed(self.user_cache)

        return cleaned_data

    def confirm_login_allowed(self, user):
        if not user.is_active:
            raise ValidationError(
                'This account is inactive. Please contact your department administrator.',
                code='inactive',
            )

    def get_user(self):
        return self.user_cache


class UserProfileForm(forms.ModelForm):
    """Allows authenticated users to update basic personal contact details."""

    class Meta:
        model = User
        fields = ['first_name', 'last_name', 'phone_number']


class AdminUserCreationForm(UserCreationForm):
    """Admin-only user provisioning form with temporary password and first-login flag."""

    class Meta(UserCreationForm.Meta):
        model = User
        fields = [
            'university_id',
            'username',
            'email',
            'first_name',
            'last_name',
            'role',
            'department',
            'phone_number',
            'must_change_password',
            'is_active',
        ]


class AdminUserUpdateForm(forms.ModelForm):
    """Admin-only form to manage role, department, status, and forced password reset."""

    class Meta:
        model = User
        fields = [
            'university_id',
            'email',
            'first_name',
            'last_name',
            'role',
            'department',
            'phone_number',
            'must_change_password',
            'is_active',
        ]
