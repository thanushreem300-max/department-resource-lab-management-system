from django.contrib import admin, messages
from django.contrib.admin import helpers
from django.contrib.admin.utils import unquote
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.db.models.deletion import ProtectedError
from django.shortcuts import redirect
from django.urls import reverse

from apps.core.models import AuditLog
from apps.users.forms import DRLMSAdminUserChangeForm, DRLMSAdminUserCreationForm
from apps.users.models import User
from apps.users.services import (
    AdminAccountProtectionError,
    get_admin_update_errors,
    is_admin_role_or_superuser,
    lock_active_admin_pks,
    lock_active_admin_pks_for_actor,
    validate_admin_account_deletion,
)


def _is_authorized_user_admin(user) -> bool:
    """Allow Django Admin User management strictly to active ADMIN users and superusers."""
    return bool(
        user is not None
        and getattr(user, 'is_authenticated', False)
        and getattr(user, 'is_active', False)
        and is_admin_role_or_superuser(user)
    )


def _is_active_admin_in_db(user) -> bool:
    """Verify under lock that the acting user still exists as an active ADMIN/superuser."""
    user_pk = getattr(user, 'pk', None)
    if user_pk is None:
        return False
    return (
        User.objects.filter(pk=user_pk, is_active=True)
        .filter(Q(is_superuser=True) | Q(role=User.Role.ADMIN))
        .exists()
    )


def _parse_valid_user_pks(raw_values) -> list:
    """Convert raw Admin PK strings into valid User PKs, ignoring malformed inputs."""
    parsed = []
    to_python = User._meta.pk.to_python
    for raw in raw_values:
        if raw in (None, ''):
            continue
        try:
            parsed.append(to_python(raw))
        except ValidationError:
            continue
    return parsed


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

    def has_module_permission(self, request):
        return _is_authorized_user_admin(request.user)

    def has_view_permission(self, request, obj=None):
        if not _is_authorized_user_admin(request.user):
            return False
        if obj is not None and obj.is_superuser and not request.user.is_superuser:
            return False
        return True

    def has_add_permission(self, request):
        return _is_authorized_user_admin(request.user)

    def has_change_permission(self, request, obj=None):
        if not _is_authorized_user_admin(request.user):
            return False
        if obj is not None and obj.is_superuser and not request.user.is_superuser:
            return False
        return True

    def has_delete_permission(self, request, obj=None):
        if not _is_authorized_user_admin(request.user):
            return False
        if obj is not None:
            if obj.pk == request.user.pk:
                return False
            if obj.is_superuser and not request.user.is_superuser:
                return False
        return True

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        if not _is_authorized_user_admin(request.user):
            return queryset.none()
        if not request.user.is_superuser:
            return queryset.filter(is_superuser=False)
        return queryset

    def get_actions(self, request):
        actions = super().get_actions(request)
        if not _is_authorized_user_admin(request.user):
            return {}
        return actions

    def history_view(self, request, object_id, extra_context=None):
        if not _is_authorized_user_admin(request.user):
            raise PermissionDenied
        return super().history_view(request, object_id, extra_context=extra_context)

    def get_readonly_fields(self, request, obj=None):
        readonly = list(super().get_readonly_fields(request, obj=obj))
        if not getattr(request.user, 'is_superuser', False):
            for field in ('is_superuser', 'groups', 'user_permissions'):
                if field not in readonly:
                    readonly.append(field)
        return tuple(readonly)

    def get_form(self, request, obj=None, **kwargs):
        form_class = super().get_form(request, obj=obj, **kwargs)

        class ActorBoundUserAdminForm(form_class):
            def __init__(form_self, *args, **form_kwargs):
                form_kwargs.setdefault('actor', request.user)
                super().__init__(*args, **form_kwargs)

        ActorBoundUserAdminForm.__name__ = form_class.__name__
        return ActorBoundUserAdminForm

    def _changeform_view(self, request, object_id, form_url, extra_context):
        if (
            request.method == 'POST'
            and object_id is not None
            and _is_authorized_user_admin(request.user)
            and not getattr(request.user, 'is_superuser', False)
        ):
            parsed_pks = _parse_valid_user_pks([unquote(object_id)])
            if parsed_pks:
                lock_active_admin_pks(extra_user_pks=parsed_pks)
        return super()._changeform_view(request, object_id, form_url, extra_context)

    def save_model(self, request, obj, form, change):
        actor = getattr(request, 'user', None)
        with transaction.atomic():
            target_pks = [obj.pk] if (change and getattr(obj, 'pk', None) is not None) else ()
            lock_active_admin_pks_for_actor(actor=actor, extra_user_pks=target_pks)
            if not getattr(actor, 'is_superuser', False):
                if change and getattr(obj, 'pk', None) is not None:
                    if User.objects.filter(pk=obj.pk, is_superuser=True).exists():
                        raise PermissionDenied('Only superusers may modify superuser accounts.')
                if getattr(obj, 'is_superuser', False):
                    raise PermissionDenied('Only superusers may assign superuser privileges.')
            if change:
                errors = get_admin_update_errors(
                    target_pk=obj.pk,
                    actor=actor,
                    next_is_active=obj.is_active,
                    next_role=obj.role,
                    next_is_superuser=obj.is_superuser,
                )
                if errors:
                    raise ValidationError([msg for _, msg in errors])
            super().save_model(request, obj, form, change)

    def get_deleted_objects(self, objs, request):
        to_delete, model_count, perms_needed, protected = super().get_deleted_objects(objs, request)
        target_pks = {obj.pk for obj in objs if getattr(obj, 'pk', None) is not None}
        active_admin_pks = set(
            User.objects.filter(is_active=True)
            .filter(Q(is_superuser=True) | Q(role=User.Role.ADMIN))
            .values_list('pk', flat=True)
        )
        if active_admin_pks and active_admin_pks.issubset(target_pks):
            protected = list(protected) + [
                'At least one active administrator account must remain in the system.'
            ]
        if target_pks and AuditLog.objects.filter(actor_id__in=target_pks).exists():
            protected = list(protected) + [
                'Users with immutable audit log entries cannot be deleted; deactivate them instead.'
            ]
        return to_delete, model_count, perms_needed, protected

    def delete_model(self, request, obj):
        with transaction.atomic():
            validate_admin_account_deletion(
                target_pks=[obj.pk],
                actor=getattr(request, 'user', None),
            )
            super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        with transaction.atomic():
            target_pks = list(queryset.values_list('pk', flat=True))
            validate_admin_account_deletion(
                target_pks=target_pks,
                actor=getattr(request, 'user', None),
            )
            queryset.filter(pk__in=target_pks).delete()

    def _resolve_posted_admin_action(self, request) -> str | None:
        """Resolve the selected admin action matching Django ModelAdmin.response_action."""
        try:
            action_index = int(request.POST.get('index', 0))
        except (TypeError, ValueError):
            action_index = 0
        actions = request.POST.getlist('action')
        try:
            return actions[action_index]
        except IndexError:
            return request.POST.get('action')

    def delete_view(self, request, object_id, extra_context=None):
        return self._handle_delete_view(request, object_id, extra_context=extra_context)

    def _handle_delete_view(self, request, object_id, extra_context=None):
        if not _is_authorized_user_admin(request.user):
            raise PermissionDenied
        raw_pk = unquote(object_id)
        parsed_pks = _parse_valid_user_pks([raw_pk])
        try:
            with transaction.atomic():
                if request.method == 'POST':
                    lock_active_admin_pks(extra_user_pks=parsed_pks)
                    if not _is_active_admin_in_db(request.user):
                        raise AdminAccountProtectionError(
                            'Your administrator account is no longer active; deletion aborted.'
                        )
                return super().delete_view(request, object_id, extra_context=extra_context)
        except (AdminAccountProtectionError, ProtectedError) as exc:
            error_msg = (
                exc.message
                if isinstance(exc, AdminAccountProtectionError)
                else 'Cannot delete this user because protected related records exist.'
            )
            self.message_user(request, error_msg, level=messages.ERROR)
            if (
                parsed_pks
                and _is_active_admin_in_db(request.user)
                and User.objects.filter(pk=parsed_pks[0]).exists()
                and (
                    getattr(request.user, 'is_superuser', False)
                    or User.objects.filter(pk=parsed_pks[0], is_superuser=False).exists()
                )
            ):
                return redirect(reverse('admin:users_user_change', args=[object_id]))
            return redirect(reverse('admin:users_user_changelist'))

    def response_action(self, request, queryset):
        if not _is_authorized_user_admin(request.user):
            raise PermissionDenied
        selected_action = self._resolve_posted_admin_action(request)
        try:
            with transaction.atomic():
                if request.POST.get('post') and selected_action == 'delete_selected':
                    select_across = str(request.POST.get('select_across', '')).strip().lower() not in (
                        '',
                        '0',
                        'false',
                    )
                    target_pks = (
                        list(queryset.values_list('pk', flat=True))
                        if select_across
                        else _parse_valid_user_pks(request.POST.getlist(helpers.ACTION_CHECKBOX_NAME))
                    )
                    lock_active_admin_pks(extra_user_pks=target_pks)
                    if not _is_active_admin_in_db(request.user):
                        raise AdminAccountProtectionError(
                            'Your administrator account is no longer active; bulk deletion aborted.'
                        )
                return super().response_action(request, queryset)
        except (AdminAccountProtectionError, ProtectedError) as exc:
            error_msg = (
                exc.message
                if isinstance(exc, AdminAccountProtectionError)
                else 'No users were deleted because one or more selected accounts have protected related records.'
            )
            self.message_user(request, error_msg, level=messages.ERROR)
            return redirect(reverse('admin:users_user_changelist'))
