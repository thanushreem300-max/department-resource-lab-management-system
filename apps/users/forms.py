from django import forms
from django.contrib.auth import authenticate
from django.contrib.auth.forms import (
    AdminUserCreationForm as DjangoAdminUserCreationForm,
    UserChangeForm as DjangoUserChangeForm,
    UserCreationForm,
)
from django.core.exceptions import ValidationError

from apps.users.models import User
from apps.users.services import validate_identity_uniqueness
from apps.users.validators import (
    validate_no_control_chars,
    validate_student_email,
    validate_student_username,
    validate_usn_format,
)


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


class _UserIdentityValidationMixin:
    """Shared cleaner normalizing USN/email and rejecting case-insensitive identity duplicates."""

    def clean_university_id(self):
        return validate_usn_format(self.cleaned_data.get('university_id'))

    def clean_email(self):
        return validate_student_email(self.cleaned_data.get('email'))

    def clean_username(self):
        return validate_student_username(self.cleaned_data.get('username'))

    def clean_first_name(self):
        val = self.cleaned_data.get('first_name')
        return validate_no_control_chars(val, 'First name').strip() if val else ''

    def clean_last_name(self):
        val = self.cleaned_data.get('last_name')
        return validate_no_control_chars(val, 'Last name').strip() if val else ''

    def _validate_unique_identities(self, *, check_username: bool = True):
        exclude_pk = (
            self.instance.pk
            if (getattr(self, 'instance', None) is not None and not self.instance._state.adding)
            else None
        )
        conflicts = validate_identity_uniqueness(
            university_id=self.cleaned_data.get('university_id', ''),
            email=self.cleaned_data.get('email', ''),
            username=self.cleaned_data.get('username', '') if check_username else '',
            exclude_pk=exclude_pk,
        )
        for field_name, msg in conflicts.items():
            self.add_error(field_name, msg)


class AdminUserCreationForm(_UserIdentityValidationMixin, UserCreationForm):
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

    def clean(self):
        cleaned_data = super().clean()
        self._validate_unique_identities(check_username=True)
        return cleaned_data


class AdminUserUpdateForm(_UserIdentityValidationMixin, forms.ModelForm):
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

    def clean(self):
        cleaned_data = super().clean()
        self._validate_unique_identities(check_username=False)
        return cleaned_data


class DRLMSAdminUserCreationForm(_UserIdentityValidationMixin, DjangoAdminUserCreationForm):
    """Django Admin add_form preserving usable_password support with canonical USN/email validation."""

    class Meta(DjangoAdminUserCreationForm.Meta):
        model = User
        fields = (
            'username',
            'university_id',
            'email',
            'first_name',
            'last_name',
            'role',
            'department',
            'phone_number',
            'must_change_password',
        )

    def clean(self):
        cleaned_data = super().clean()
        self._validate_unique_identities(check_username=True)
        return cleaned_data


class DRLMSAdminUserChangeForm(_UserIdentityValidationMixin, DjangoUserChangeForm):
    """Django Admin change form preserving password link with canonical USN/email/username validation."""

    class Meta(DjangoUserChangeForm.Meta):
        model = User

    def clean(self):
        cleaned_data = super().clean()
        self._validate_unique_identities(check_username=('username' in self.fields))
        return cleaned_data
