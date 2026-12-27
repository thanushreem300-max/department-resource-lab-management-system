from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin

from apps.users.forms import DRLMSAdminUserChangeForm, DRLMSAdminUserCreationForm
from apps.users.models import User


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    form = DRLMSAdminUserChangeForm
    add_form = DRLMSAdminUserCreationForm
    list_display = (
        'university_id',
        'username',
        'email',
        'role',
        'department',
        'must_change_password',
        'is_staff',
        'is_active',
    )
    list_filter = ('role', 'is_staff', 'is_active', 'must_change_password', 'department')
    search_fields = ('university_id', 'username', 'email', 'first_name', 'last_name')
    ordering = ('university_id', 'username')

    fieldsets = BaseUserAdmin.fieldsets + (
        (
            'Institutional & Role Information',
            {
                'fields': (
                    'university_id',
                    'role',
                    'department',
                    'phone_number',
                    'must_change_password',
                )
            },
        ),
    )

    add_fieldsets = BaseUserAdmin.add_fieldsets + (
        (
            'Institutional & Role Information',
            {
                'fields': (
                    'university_id',
                    'email',
                    'first_name',
                    'last_name',
                    'role',
                    'department',
                    'phone_number',
                    'must_change_password',
                )
            },
        ),
    )
