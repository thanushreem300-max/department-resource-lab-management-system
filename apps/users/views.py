from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.views import LoginView, LogoutView, PasswordChangeDoneView, PasswordChangeView
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.shortcuts import redirect
from django.urls import reverse, reverse_lazy
from django.views.generic import CreateView, ListView, UpdateView

from apps.core.audit import log_audit_event
from apps.core.models import AuditLog
from apps.users.forms import (
    AdminUserCreationForm,
    AdminUserUpdateForm,
    USNLoginForm,
    UserProfileForm,
)
from apps.users.models import User
from apps.users.permissions import RoleRequiredMixin
from apps.users.services import (
    get_admin_update_errors,
    lock_active_admin_pks,
    lock_active_admin_pks_for_actor,
)


class DRLMSLoginView(LoginView):
    """Custom login view authenticating via College USN / Employee ID and password."""

    template_name = 'users/login.html'
    authentication_form = USNLoginForm
    redirect_authenticated_user = True
    portal_role = None
    portal_title = 'DRLMS Portal Sign In'
    portal_subtitle = 'Enter your institutional College USN or Employee ID and password.'
    portal_icon = 'bi-cpu-fill'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({
            'portal_role': self.portal_role,
            'portal_title': self.portal_title,
            'portal_subtitle': self.portal_subtitle,
            'portal_icon': self.portal_icon,
        })
        return context

    def form_valid(self, form):
        user = form.get_user()
        if self.portal_role is not None:
            role_matches = (
                (user.role == User.Role.ADMIN or user.is_superuser)
                if self.portal_role == User.Role.ADMIN
                else (user.role == self.portal_role and not user.is_superuser)
            )
            if not role_matches:
                form.add_error(
                    None,
                    f'Access denied for {self.portal_title}. '
                    f'Your account is registered as {user.get_role_display()}. '
                    f'Please use your matching portal on the homepage.',
                )
                return self.form_invalid(form)
        return super().form_valid(form)

    def get_success_url(self):
        if getattr(self.request.user, 'must_change_password', False):
            return reverse('users:password_change')
        return super().get_success_url()


class DRLMSLogoutView(LogoutView):
    """POST-only logout view redirecting to the login screen."""

    next_page = reverse_lazy('users:login')

    def post(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            messages.info(request, 'You have been securely logged out.')
        return super().post(request, *args, **kwargs)


class DRLMSPasswordChangeView(LoginRequiredMixin, PasswordChangeView):
    """Password change view that clears must_change_password on success."""

    template_name = 'users/password_change.html'
    success_url = reverse_lazy('users:password_change_done')

    def form_valid(self, form):
        response = super().form_valid(form)
        user = form.user
        if user.must_change_password:
            user.must_change_password = False
            user.save(update_fields=['must_change_password'])
        log_audit_event(
            actor=user,
            action=AuditLog.AuditAction.UPDATE,
            target=user,
            request=self.request,
            changes={'event': 'password_changed'},
        )
        messages.success(self.request, 'Your password has been updated successfully.')
        return response


class DRLMSPasswordChangeDoneView(LoginRequiredMixin, PasswordChangeDoneView):
    """Confirmation page after changing password."""

    template_name = 'users/password_change_done.html'


class ProfileView(LoginRequiredMixin, UpdateView):
    """Display and update the authenticated user's own contact profile."""

    model = User
    form_class = UserProfileForm
    template_name = 'users/profile.html'
    success_url = reverse_lazy('users:profile')

    def get_object(self, queryset=None):
        return self.request.user

    def form_valid(self, form):
        response = super().form_valid(form)
        log_audit_event(
            actor=self.request.user,
            action=AuditLog.AuditAction.UPDATE,
            target=self.request.user,
            request=self.request,
            changes={'event': 'profile_updated'},
        )
        messages.success(self.request, 'Profile details updated successfully.')
        return response


class UserDirectoryView(RoleRequiredMixin, ListView):
    """Admin-only user directory with search and role filter."""

    allowed_roles = (User.Role.ADMIN,)
    model = User
    template_name = 'users/user_list.html'
    context_object_name = 'users_list'
    paginate_by = 20

    def get_queryset(self):
        queryset = User.objects.select_related('department').order_by('university_id', 'username')
        query = (self.request.GET.get('q') or '').strip()
        role_filter = (self.request.GET.get('role') or '').strip()

        if query:
            queryset = queryset.filter(
                Q(university_id__icontains=query)
                | Q(username__icontains=query)
                | Q(first_name__icontains=query)
                | Q(last_name__icontains=query)
                | Q(email__icontains=query)
            )
        if role_filter in User.Role.values:
            queryset = queryset.filter(role=role_filter)
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['role_choices'] = User.Role.choices
        context['selected_role'] = self.request.GET.get('role', '')
        context['search_query'] = self.request.GET.get('q', '')
        return context


class AdminUserCreateView(RoleRequiredMixin, CreateView):
    """Admin-only view to provision new users with hashed temporary passwords."""

    allowed_roles = (User.Role.ADMIN,)
    model = User
    form_class = AdminUserCreationForm
    template_name = 'users/user_form.html'
    success_url = reverse_lazy('users:user_list')

    def form_valid(self, form):
        with transaction.atomic():
            lock_active_admin_pks_for_actor(actor=self.request.user)
            response = super().form_valid(form)
            log_audit_event(
                actor=self.request.user,
                action=AuditLog.AuditAction.CREATE,
                target=self.object,
                request=self.request,
                changes={'role': self.object.role, 'university_id': self.object.university_id},
            )
        messages.success(self.request, f'User {self.object.university_id} created successfully.')
        return response


class AdminUserUpdateView(RoleRequiredMixin, UpdateView):
    """Admin-only view to update a user's role, department, or active status."""

    allowed_roles = (User.Role.ADMIN,)
    model = User
    form_class = AdminUserUpdateForm
    template_name = 'users/user_form.html'
    success_url = reverse_lazy('users:user_list')

    def get_queryset(self):
        queryset = super().get_queryset()
        if not self.request.user.is_superuser:
            return queryset.filter(is_superuser=False)
        return queryset

    def form_valid(self, form):
        user_obj = form.save(commit=False)

        with transaction.atomic():
            if not self.request.user.is_superuser:
                lock_active_admin_pks(extra_user_pks=[user_obj.pk])
                if User.objects.filter(pk=user_obj.pk, is_superuser=True).exists():
                    raise PermissionDenied('Only superusers may modify superuser accounts.')

            errors = get_admin_update_errors(
                target_pk=user_obj.pk,
                actor=self.request.user,
                next_is_active=user_obj.is_active,
                next_role=user_obj.role,
                next_is_superuser=getattr(user_obj, 'is_superuser', False),
            )
            if errors:
                for field_name, msg in errors:
                    target_field = field_name if (field_name and field_name in form.fields) else None
                    form.add_error(target_field, msg)
                return self.form_invalid(form)

            user_obj.save()
            log_audit_event(
                actor=self.request.user,
                action=AuditLog.AuditAction.UPDATE,
                target=user_obj,
                request=self.request,
                changes={'role': user_obj.role, 'is_active': user_obj.is_active},
            )
        messages.success(self.request, f'User {user_obj.university_id} updated successfully.')
        return redirect(self.success_url)
