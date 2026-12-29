import csv
import io
import os
import stat
import tempfile
import threading
import time
import uuid
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib import admin as django_admin
from django.contrib.auth.models import AnonymousUser, Group, Permission
from django.contrib.messages import get_messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, connection, connections, transaction
from django.db.models import Q
from django.test import Client, RequestFactory, TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from apps.core.audit import log_audit_event
from apps.core.models import AuditLog
from apps.departments.models import Department, Laboratory
from apps.departments.views import ManagedLabUpdateView
from apps.inventory.models import ConsumableDisbursement, ConsumableItem, Resource, ResourceCategory
from apps.inventory.views import ResourceManageView
from apps.users import admin as users_admin_module
from apps.users import services as users_services_module
from apps.users.forms import (
    AdminUserCreationForm,
    AdminUserUpdateForm,
    DRLMSAdminUserChangeForm,
    DRLMSAdminUserCreationForm,
)
from apps.users.models import User
from apps.users.permissions import user_can_manage_laboratory, user_has_role
from apps.users.services import (
    AdminAccountProtectionError,
    get_admin_update_errors,
    load_and_validate_student_csv,
    provision_students_from_csv,
    validate_credentials_output_path,
)
from apps.users.views import AdminUserCreateView, AdminUserUpdateView, UserDirectoryView


class AuthenticationAndPasswordPolicyTests(TestCase):
    def setUp(self):
        self.department = Department.objects.create(name='Computer Science', code='CSE')
        self.student = User.objects.create_user(
            username='student_one',
            email='student1@college.edu',
            university_id='1MS22CS001',
            password='TempPassword123!',
            role=User.Role.STUDENT,
            department=self.department,
            first_name='Aarav',
            last_name='Sharma',
            must_change_password=True,
        )
        self.faculty = User.objects.create_user(
            username='faculty_one',
            email='faculty1@college.edu',
            university_id='FAC-CSE-01',
            password='FacultyPass123!',
            role=User.Role.FACULTY,
            department=self.department,
            must_change_password=False,
        )

    def test_password_is_hashed_not_plaintext(self):
        self.student.refresh_from_db()
        self.assertNotEqual(self.student.password, 'TempPassword123!')
        self.assertTrue(self.student.password.startswith('pbkdf2_'))
        self.assertTrue(self.student.check_password('TempPassword123!'))

    def test_login_using_college_usn_succeeds_and_logs_audit(self):
        response = self.client.post(
            reverse('users:login'),
            {'university_id': '1MS22CS001', 'password': 'TempPassword123!'},
        )
        self.assertRedirects(response, reverse('users:password_change'))
        self.assertTrue(
            AuditLog.objects.filter(
                actor=self.student,
                action=AuditLog.AuditAction.LOGIN,
            ).exists()
        )

    def test_login_using_case_insensitive_usn_succeeds(self):
        response = self.client.post(
            reverse('users:login'),
            {'university_id': 'fac-cse-01', 'password': 'FacultyPass123!'},
            follow=True,
        )
        self.assertRedirects(
            response,
            reverse('core:faculty_dashboard'),
            status_code=302,
            target_status_code=200,
        )

    def test_case_insensitive_usn_login_enforces_first_login_password_change(self):
        response = self.client.post(
            reverse('users:login'),
            {'university_id': '1ms22cs001', 'password': 'TempPassword123!'},
        )
        self.assertRedirects(response, reverse('users:password_change'))

    def test_login_rejects_username_instead_of_usn(self):
        response = self.client.post(
            reverse('users:login'),
            {'university_id': 'faculty_one', 'password': 'FacultyPass123!'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Invalid College USN or password')

    def test_login_rejects_invalid_password(self):
        response = self.client.post(
            reverse('users:login'),
            {'university_id': 'FAC-CSE-01', 'password': 'WrongPassword!'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.wsgi_request.user.is_authenticated)

    def test_inactive_user_cannot_login(self):
        self.faculty.is_active = False
        self.faculty.save()
        response = self.client.post(
            reverse('users:login'),
            {'university_id': 'FAC-CSE-01', 'password': 'FacultyPass123!'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.wsgi_request.user.is_authenticated)

    def test_first_login_middleware_blocks_other_pages_until_password_changed(self):
        self.client.post(
            reverse('users:login'),
            {'university_id': '1MS22CS001', 'password': 'TempPassword123!'},
        )
        # Blocked from dashboard and profile until password is changed
        dash_resp = self.client.get(reverse('core:student_dashboard'))
        self.assertRedirects(dash_resp, reverse('users:password_change'))

        profile_resp = self.client.get(reverse('users:profile'))
        self.assertRedirects(profile_resp, reverse('users:password_change'))

        # Allowed to change password
        change_resp = self.client.post(
            reverse('users:password_change'),
            {
                'old_password': 'TempPassword123!',
                'new_password1': 'NewSecurePass456!',
                'new_password2': 'NewSecurePass456!',
            },
        )
        self.assertRedirects(change_resp, reverse('users:password_change_done'))

        self.student.refresh_from_db()
        self.assertFalse(self.student.must_change_password)
        self.assertTrue(self.student.check_password('NewSecurePass456!'))

        # Now dashboard is accessible
        dash_after = self.client.get(reverse('core:student_dashboard'))
        self.assertEqual(dash_after.status_code, 200)

    def test_logout_requires_post_and_clears_session(self):
        self.client.force_login(self.faculty)
        get_resp = self.client.get(reverse('users:logout'))
        self.assertEqual(get_resp.status_code, 405)

        post_resp = self.client.post(reverse('users:logout'))
        self.assertRedirects(post_resp, reverse('users:login'))
        self.assertFalse(post_resp.wsgi_request.user.is_authenticated)

    def test_user_save_revokes_staff_when_downgraded(self):
        user = User.objects.create_user(
            username='temp_incharge',
            email='incharge_temp@college.edu',
            university_id='STF-009',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            must_change_password=False,
        )
        self.assertTrue(user.is_staff)
        user.role = User.Role.STUDENT
        user.save()
        user.refresh_from_db()
        self.assertFalse(user.is_staff)


class RoleBasedAccessControlTests(TestCase):
    def setUp(self):
        self.department = Department.objects.create(name='Electronics', code='ECE')
        self.student = User.objects.create_user(
            username='rb_student',
            email='rb_student@college.edu',
            university_id='1MS22EC001',
            password='Password123!',
            role=User.Role.STUDENT,
            department=self.department,
            must_change_password=False,
        )
        self.faculty = User.objects.create_user(
            username='rb_faculty',
            email='rb_faculty@college.edu',
            university_id='FAC-ECE-01',
            password='Password123!',
            role=User.Role.FACULTY,
            department=self.department,
            must_change_password=False,
        )
        self.incharge_a = User.objects.create_user(
            username='rb_incharge_a',
            email='rb_incharge_a@college.edu',
            university_id='STF-ECE-01',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            department=self.department,
            must_change_password=False,
        )
        self.incharge_b = User.objects.create_user(
            username='rb_incharge_b',
            email='rb_incharge_b@college.edu',
            university_id='STF-ECE-02',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            department=self.department,
            must_change_password=False,
        )
        self.admin = User.objects.create_user(
            username='rb_admin',
            email='rb_admin@college.edu',
            university_id='ADM-ECE-01',
            password='Password123!',
            role=User.Role.ADMIN,
            department=self.department,
            must_change_password=False,
        )
        self.lab_a = Laboratory.objects.create(
            department=self.department,
            name='Embedded Systems Lab',
            code='ECE-LAB-101',
            building='Block A',
            room_number='101',
            in_charge=self.incharge_a,
        )
        self.lab_b = Laboratory.objects.create(
            department=self.department,
            name='VLSI Lab',
            code='ECE-LAB-102',
            building='Block A',
            room_number='102',
            in_charge=self.incharge_b,
        )

    def test_unauthenticated_redirects_to_login(self):
        for url_name in [
            'dashboard',
            'core:student_dashboard',
            'core:faculty_dashboard',
            'core:lab_incharge_dashboard',
            'core:admin_dashboard',
            'users:profile',
            'users:user_list',
            'departments:managed_labs',
        ]:
            resp = self.client.get(reverse(url_name))
            self.assertEqual(resp.status_code, 302, f'Expected redirect for {url_name}')
            self.assertIn(reverse('users:login'), resp.url)

    def test_student_rbac_boundaries(self):
        self.client.force_login(self.student)
        self.assertEqual(self.client.get(reverse('core:student_dashboard')).status_code, 200)
        for forbidden_url in [
            reverse('core:faculty_dashboard'),
            reverse('core:lab_incharge_dashboard'),
            reverse('core:admin_dashboard'),
            reverse('users:user_list'),
            reverse('users:user_create'),
            reverse('departments:managed_labs'),
            reverse('departments:manage_lab', args=[self.lab_a.pk]),
            reverse('departments:department_overview'),
        ]:
            self.assertEqual(self.client.get(forbidden_url).status_code, 403)

    def test_faculty_rbac_boundaries(self):
        self.client.force_login(self.faculty)
        self.assertEqual(self.client.get(reverse('core:faculty_dashboard')).status_code, 200)
        for forbidden_url in [
            reverse('core:student_dashboard'),
            reverse('core:lab_incharge_dashboard'),
            reverse('core:admin_dashboard'),
            reverse('users:user_list'),
            reverse('users:user_create'),
            reverse('departments:managed_labs'),
            reverse('departments:department_overview'),
        ]:
            self.assertEqual(self.client.get(forbidden_url).status_code, 403)

    def test_lab_incharge_manages_only_assigned_labs(self):
        self.client.force_login(self.incharge_a)
        self.assertEqual(self.client.get(reverse('core:lab_incharge_dashboard')).status_code, 200)

        list_resp = self.client.get(reverse('departments:managed_labs'))
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, 'ECE-LAB-101')
        self.assertNotContains(list_resp, 'ECE-LAB-102')

        # Allowed to manage assigned lab_a
        own_lab_resp = self.client.get(reverse('departments:manage_lab', args=[self.lab_a.pk]))
        self.assertEqual(own_lab_resp.status_code, 200)

        update_resp = self.client.post(
            reverse('departments:manage_lab', args=[self.lab_a.pk]),
            {
                'seating_capacity': 40,
                'total_workstations': 35,
                'rules_and_guidelines': 'ESD wrist straps mandatory.',
                'is_active': True,
            },
        )
        self.assertRedirects(update_resp, reverse('departments:managed_labs'))
        self.lab_a.refresh_from_db()
        self.assertEqual(self.lab_a.seating_capacity, 40)

        # Forbidden from managing another in-charge's lab_b or admin pages
        self.assertEqual(
            self.client.get(reverse('departments:manage_lab', args=[self.lab_b.pk])).status_code,
            403,
        )
        self.assertEqual(self.client.get(reverse('core:admin_dashboard')).status_code, 403)
        self.assertEqual(self.client.get(reverse('users:user_list')).status_code, 403)
        self.assertEqual(self.client.get(reverse('departments:department_overview')).status_code, 403)

    def test_admin_access_and_user_provisioning(self):
        self.client.force_login(self.admin)
        for allowed_url in [
            reverse('core:admin_dashboard'),
            reverse('users:user_list'),
            reverse('users:user_create'),
            reverse('departments:department_overview'),
            reverse('departments:managed_labs'),
            reverse('departments:manage_lab', args=[self.lab_a.pk]),
        ]:
            self.assertEqual(self.client.get(allowed_url).status_code, 200)

        create_resp = self.client.post(
            reverse('users:user_create'),
            {
                'university_id': '1MS22EC099',
                'username': 'new_student_99',
                'email': 'student99@college.edu',
                'first_name': 'Meera',
                'last_name': 'Nair',
                'role': User.Role.STUDENT,
                'department': self.department.pk,
                'phone_number': '9876543210',
                'must_change_password': True,
                'is_active': True,
                'password1': 'InitialPass123!',
                'password2': 'InitialPass123!',
            },
        )
        self.assertRedirects(create_resp, reverse('users:user_list'))
        new_user = User.objects.get(university_id='1MS22EC099')
        self.assertTrue(new_user.must_change_password)
        self.assertTrue(new_user.check_password('InitialPass123!'))

    def test_admin_department_and_lab_pages_handle_unassigned_hod_and_incharge(self):
        Laboratory.objects.create(
            department=self.department,
            name='AI Research Lab',
            code='ECE-LAB-103',
            building='Block B',
            room_number='201',
            in_charge=None,
        )
        self.client.force_login(self.admin)

        overview_resp = self.client.get(reverse('departments:department_overview'))
        self.assertEqual(overview_resp.status_code, 200)
        self.assertContains(overview_resp, 'Unassigned')

        labs_resp = self.client.get(reverse('departments:managed_labs'))
        self.assertEqual(labs_resp.status_code, 200)
        self.assertContains(labs_resp, 'ECE-LAB-103')
        self.assertContains(labs_resp, 'Unassigned')

    def test_admin_role_label_and_dashboard_wording_separate_from_hod(self):
        self.assertEqual(User.Role.ADMIN.value, 'ADMIN')
        self.assertEqual(User.Role.ADMIN.label, 'Department Administrator')
        self.assertEqual(self.admin.get_role_display(), 'Department Administrator')

        self.department.hod = self.faculty
        self.department.save(update_fields=['hod'])

        self.client.force_login(self.admin)

        dash_resp = self.client.get(reverse('core:admin_dashboard'))
        self.assertEqual(dash_resp.status_code, 200)
        self.assertContains(dash_resp, 'Administrator Command Center')
        self.assertContains(dash_resp, 'Department Administrators')
        self.assertContains(dash_resp, 'Department Administrator')
        self.assertNotContains(dash_resp, 'Administrator &amp; HOD Command Center')
        self.assertNotContains(dash_resp, 'Admins / HODs')
        self.assertNotContains(dash_resp, 'Department Administrator / HOD')

        profile_resp = self.client.get(reverse('users:profile'))
        self.assertEqual(profile_resp.status_code, 200)
        self.assertContains(profile_resp, 'Department Administrator')
        self.assertNotContains(profile_resp, 'Department Administrator / HOD')

        dept_resp = self.client.get(reverse('departments:department_overview'))
        self.assertEqual(dept_resp.status_code, 200)
        self.assertContains(dept_resp, 'HOD:')
        self.assertContains(dept_resp, self.faculty.username)

    def test_homepage_shows_only_four_portals_and_enforces_portal_role(self):
        home_resp = self.client.get(reverse('home'))
        self.assertEqual(home_resp.status_code, 200)
        self.assertContains(home_resp, 'Student / Research Scholar')
        self.assertContains(home_resp, 'Faculty')
        self.assertContains(home_resp, 'Lab In-Charge')
        self.assertContains(home_resp, 'Admin')
        self.assertContains(home_resp, reverse('users:login_student'))
        self.assertContains(home_resp, reverse('users:login_faculty'))
        self.assertContains(home_resp, reverse('users:login_lab_incharge'))
        self.assertContains(home_resp, reverse('users:login_admin'))

        # Wrong portal login is rejected on the server
        wrong_resp = self.client.post(
            reverse('users:login_admin'),
            {'university_id': self.student.university_id, 'password': 'Password123!'},
        )
        self.assertEqual(wrong_resp.status_code, 200)
        self.assertContains(wrong_resp, 'Access denied')
        self.assertFalse(wrong_resp.wsgi_request.user.is_authenticated)

        # Matching portal login succeeds and routes to role dashboard
        portal_cases = [
            ('users:login_student', self.student, 'core:student_dashboard'),
            ('users:login_faculty', self.faculty, 'core:faculty_dashboard'),
            ('users:login_lab_incharge', self.incharge_a, 'core:lab_incharge_dashboard'),
            ('users:login_admin', self.admin, 'core:admin_dashboard'),
        ]
        for login_url, account, expected_dash in portal_cases:
            self.client.logout()
            resp = self.client.post(
                reverse(login_url),
                {'university_id': account.university_id, 'password': 'Password123!'},
                follow=True,
            )
            self.assertRedirects(
                resp,
                reverse(expected_dash),
                status_code=302,
                target_status_code=200,
            )

    def test_permission_helpers_reject_inactive_users_and_none_laboratory(self):
        superuser = User.objects.create_superuser(
            username='rb_super',
            email='rb_super@college.edu',
            university_id='SUP-ECE-01',
            password='Password123!',
        )
        category, _ = ResourceCategory.objects.get_or_create(
            slug='computer-equipment',
            defaults={'name': 'Computer Equipment', 'is_consumable': False},
        )
        resource_a = Resource.objects.create(
            name='ECE Test PC',
            asset_tag='BIT-ECE-101-01',
            category=category,
            laboratory=self.lab_a,
            quantity=1,
            available_quantity=1,
            storage_location='Room 101',
        )

        # Active users retain expected role and lab-management access
        self.assertTrue(user_has_role(self.student, (User.Role.STUDENT,)))
        self.assertTrue(user_has_role(self.faculty, (User.Role.FACULTY,)))
        self.assertTrue(user_has_role(self.incharge_a, (User.Role.LAB_INCHARGE,)))
        self.assertTrue(user_has_role(self.admin, (User.Role.ADMIN,)))
        self.assertTrue(user_has_role(superuser, (User.Role.STUDENT,)))

        self.assertTrue(user_can_manage_laboratory(self.incharge_a, self.lab_a))
        self.assertFalse(user_can_manage_laboratory(self.incharge_a, self.lab_b))
        self.assertTrue(user_can_manage_laboratory(self.admin, self.lab_a))
        self.assertTrue(user_can_manage_laboratory(superuser, self.lab_b))
        self.assertFalse(user_can_manage_laboratory(self.student, self.lab_a))
        self.assertFalse(user_can_manage_laboratory(self.faculty, self.lab_a))

        # None / anonymous user and None laboratory fail closed without errors
        for invalid_user in (None, AnonymousUser()):
            self.assertFalse(user_has_role(invalid_user, (User.Role.ADMIN, User.Role.STUDENT)))
            self.assertFalse(user_can_manage_laboratory(invalid_user, self.lab_a))

        unassigned_lab = Laboratory.objects.create(
            department=self.department,
            name='Unassigned Lab',
            code='ECE-LAB-199',
            building='Block C',
            room_number='199',
            in_charge=None,
        )
        unsaved_incharge = User(
            id=None,
            username='unsaved_incharge',
            email='unsaved_incharge@college.edu',
            university_id='STF-UNSAVED-01',
            role=User.Role.LAB_INCHARGE,
            is_active=True,
        )
        self.assertIsNone(unsaved_incharge.id)
        self.assertIsNone(unassigned_lab.in_charge_id)
        self.assertFalse(user_can_manage_laboratory(unsaved_incharge, unassigned_lab))
        self.assertFalse(user_can_manage_laboratory(unsaved_incharge, self.lab_a))
        self.assertFalse(user_can_manage_laboratory(self.incharge_a, unassigned_lab))
        self.assertTrue(user_can_manage_laboratory(self.admin, unassigned_lab))
        self.assertTrue(user_can_manage_laboratory(superuser, unassigned_lab))

        for actor in (self.incharge_a, self.admin, superuser, self.student, self.faculty):
            self.assertFalse(user_can_manage_laboratory(actor, None))

        # Inactive users are rejected by both helpers even if superuser/ADMIN/assigned LAB_INCHARGE
        for account, allowed_role in (
            (self.student, User.Role.STUDENT),
            (self.faculty, User.Role.FACULTY),
            (self.incharge_a, User.Role.LAB_INCHARGE),
            (self.admin, User.Role.ADMIN),
            (superuser, User.Role.ADMIN),
        ):
            account.is_active = False
            account.save(update_fields=['is_active'])
            self.assertFalse(user_has_role(account, (allowed_role,)))
            self.assertFalse(user_can_manage_laboratory(account, self.lab_a))

        # Deactivated session users lose auth on middleware reload (302 to login);
        # direct/in-memory inactive user objects are blocked with PermissionDenied (403).
        rf = RequestFactory()
        for account, url, view_cls, view_kwargs in (
            (
                self.incharge_a,
                reverse('departments:manage_lab', args=[self.lab_a.pk]),
                ManagedLabUpdateView,
                {'pk': self.lab_a.pk},
            ),
            (
                self.incharge_a,
                reverse('inventory:resource_manage', args=[resource_a.pk]),
                ResourceManageView,
                {'pk': resource_a.pk},
            ),
            (
                self.admin,
                reverse('users:user_list'),
                UserDirectoryView,
                {},
            ),
        ):
            account.is_active = True
            account.save(update_fields=['is_active'])
            self.client.force_login(account)
            self.assertEqual(self.client.get(url).status_code, 200)

            account.is_active = False
            account.save(update_fields=['is_active'])
            deactivated_resp = self.client.get(url)
            self.assertEqual(deactivated_resp.status_code, 302)
            self.assertIn(reverse('users:login'), deactivated_resp.url)
            self.client.logout()

            req = rf.get(url)
            req.user = account
            with self.assertRaises(PermissionDenied):
                view_cls.as_view()(req, **view_kwargs)

        # RoleRequiredMixin handles request.user=None safely by redirecting to login
        none_user_req = rf.get(reverse('users:user_list'))
        none_user_req.user = None
        none_resp = UserDirectoryView.as_view()(none_user_req)
        self.assertEqual(none_resp.status_code, 302)
        self.assertIn(reverse('users:login'), none_resp.url)

    def test_admin_self_demotion_guard_and_url_encoded_pagination(self):
        edit_self_url = reverse('users:user_edit', args=[self.admin.pk])
        base_self_payload = {
            'university_id': self.admin.university_id,
            'email': self.admin.email,
            'first_name': self.admin.first_name or 'Admin',
            'last_name': self.admin.last_name or 'One',
            'role': User.Role.ADMIN,
            'department': str(self.department.pk),
            'phone_number': '9876543210',
            'must_change_password': False,
            'is_active': True,
        }

        # An inactive second admin or inactive superuser must NOT satisfy the active-admin requirement
        inactive_admin = User.objects.create_user(
            username='rb_inactive_admin',
            email='rb_inactive_admin@college.edu',
            university_id='ADM-ECE-INA',
            password='Password123!',
            role=User.Role.ADMIN,
            is_active=False,
            must_change_password=False,
        )
        inactive_super = User.objects.create_superuser(
            username='rb_inactive_super',
            email='rb_inactive_super@college.edu',
            university_id='SUP-ECE-INA',
            password='Password123!',
            is_active=False,
        )
        self.assertFalse(inactive_admin.is_active)
        self.assertFalse(inactive_super.is_active)

        self.client.force_login(self.admin)
        audit_before = AuditLog.objects.count()
        blocked_resp = self.client.post(
            edit_self_url,
            {**base_self_payload, 'role': User.Role.FACULTY},
        )
        self.assertEqual(blocked_resp.status_code, 200)
        self.assertIn('role', blocked_resp.context['form'].errors)
        self.admin.refresh_from_db()
        self.assertEqual(self.admin.role, User.Role.ADMIN)
        self.assertEqual(AuditLog.objects.count(), audit_before)

        # Self-deactivation is also blocked
        blocked_deact = self.client.post(
            edit_self_url,
            {**base_self_payload, 'is_active': False},
        )
        self.assertEqual(blocked_deact.status_code, 200)
        self.assertIn('is_active', blocked_deact.context['form'].errors)
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.is_active)

        # An active superuser (or second active ADMIN) allows ordinary self-demotion safely
        active_super = User.objects.create_superuser(
            username='rb_active_super',
            email='rb_active_super@college.edu',
            university_id='SUP-ECE-01',
            password='Password123!',
        )
        self.client.force_login(active_super)
        super_deact = self.client.post(
            reverse('users:user_edit', args=[active_super.pk]),
            {
                'university_id': active_super.university_id,
                'email': active_super.email,
                'first_name': 'Super',
                'last_name': 'One',
                'role': User.Role.ADMIN,
                'department': str(self.department.pk),
                'phone_number': '9876543210',
                'must_change_password': False,
                'is_active': False,
            },
        )
        self.assertEqual(super_deact.status_code, 200)
        self.assertIn('is_active', super_deact.context['form'].errors)

        self.client.force_login(self.admin)
        allowed_with_super = self.client.post(
            edit_self_url,
            {**base_self_payload, 'role': User.Role.FACULTY},
        )
        self.assertEqual(allowed_with_super.status_code, 302)
        self.admin.refresh_from_db()
        self.assertEqual(self.admin.role, User.Role.FACULTY)
        self.assertFalse(self.admin.is_staff)

        # Restore admin and confirm another active non-superuser ADMIN also allows ordinary self-demotion
        self.admin.role = User.Role.ADMIN
        self.admin.save()
        active_super.is_active = False
        active_super.save(update_fields=['is_active'])

        second_active_admin = User.objects.create_user(
            username='rb_active_admin2',
            email='rb_active_admin2@college.edu',
            university_id='ADM-ECE-02',
            password='Password123!',
            role=User.Role.ADMIN,
            is_active=True,
            must_change_password=False,
        )
        self.assertTrue(second_active_admin.is_active)
        allowed_resp = self.client.post(
            edit_self_url,
            {**base_self_payload, 'role': User.Role.FACULTY},
        )
        self.assertEqual(allowed_resp.status_code, 302)
        self.admin.refresh_from_db()
        self.assertEqual(self.admin.role, User.Role.FACULTY)
        self.assertFalse(self.admin.is_staff)

        # UserDirectoryView pagination URL-encodes search query and role filters
        self.client.force_login(second_active_admin)
        special_users = [
            User(
                username=f'pag_u_{idx}',
                email=f'pag_u_{idx}@college.edu',
                university_id=f'PAG-ECE-{idx:02d}',
                first_name='A&B 100%',
                last_name=f'User{idx}',
                role=User.Role.STUDENT,
                department=self.department,
                must_change_password=False,
            )
            for idx in range(25)
        ]
        for u in special_users:
            u.set_unusable_password()
        User.objects.bulk_create(special_users)

        pag_resp = self.client.get(
            reverse('users:user_list'),
            {'q': 'A&B 100%', 'role': User.Role.STUDENT},
        )
        self.assertEqual(pag_resp.status_code, 200)
        self.assertTrue(pag_resp.context['is_paginated'])
        self.assertContains(pag_resp, 'page=2')
        self.assertContains(pag_resp, 'q=A%26B%20100%25')
        self.assertContains(pag_resp, f'role={User.Role.STUDENT}')
        self.assertNotContains(pag_resp, 'q=A&B 100%')


class StudentProvisioningAndBulkImportTests(TestCase):
    def setUp(self):
        self.aiml = Department.objects.create(
            name='Department of Artificial Intelligence & Machine Learning',
            code='AIML',
        )
        self.cse = Department.objects.create(
            name='Computer Science & Engineering',
            code='CSE',
        )
        self.existing_student = User.objects.create_user(
            username='1BI23AI001',
            email='existing.student@bit.edu.in',
            university_id='1BI23AI001',
            password='ExistingPass123!',
            role=User.Role.STUDENT,
            department=self.aiml,
            first_name='Aarav',
            last_name='K',
            must_change_password=False,
        )
        self.legacy_username_holder = User.objects.create_user(
            username='1BI25AI406',
            email='legacy.holder@bit.edu.in',
            university_id='LEGACY-01',
            password='LegacyPass123!',
            role=User.Role.STUDENT,
            department=self.cse,
            first_name='Legacy',
            last_name='Account',
            must_change_password=False,
        )

    def _write_csv(self, directory: str | Path, filename: str, headers: list[str], rows: list[list[str]]) -> Path:
        csv_path = Path(directory) / filename
        with csv_path.open('w', encoding='utf-8', newline='') as handle:
            writer = csv.writer(handle)
            writer.writerow(headers)
            writer.writerows(rows)
        return csv_path

    def test_admin_user_forms_normalize_and_reject_case_insensitive_duplicates(self):
        base_payload = {
            'university_id': ' 1bi25ai400 ',
            'username': '1BI25AI400',
            'email': ' Lateral.Student@BIT.Edu.In ',
            'first_name': 'Diya',
            'last_name': 'Rao',
            'role': User.Role.STUDENT,
            'department': self.aiml.pk,
            'phone_number': '9876543210',
            'must_change_password': True,
            'is_active': True,
            'password1': 'TempSecurePass99!',
            'password2': 'TempSecurePass99!',
        }
        valid_form = AdminUserCreationForm(data=base_payload)
        self.assertTrue(valid_form.is_valid(), msg=valid_form.errors)
        created = valid_form.save()
        self.assertEqual(created.university_id, '1BI25AI400')
        self.assertEqual(created.email, 'lateral.student@bit.edu.in')
        self.assertFalse(created.is_staff)
        self.assertTrue(created.must_change_password)

        # Case-insensitive duplicate USN, email, username, and invalid USN format rejected
        dup_usn_form = AdminUserCreationForm(data={
            **base_payload,
            'university_id': '1bi23ai001',
            'username': 'unique_user_1',
            'email': 'fresh1@bit.edu.in',
        })
        self.assertFalse(dup_usn_form.is_valid())
        self.assertIn('university_id', dup_usn_form.errors)

        dup_email_form = AdminUserCreationForm(data={
            **base_payload,
            'university_id': '1BI25AI401',
            'username': 'unique_user_2',
            'email': 'EXISTING.STUDENT@bit.edu.in',
        })
        self.assertFalse(dup_email_form.is_valid())
        self.assertIn('email', dup_email_form.errors)

        dup_username_form = AdminUserCreationForm(data={
            **base_payload,
            'university_id': '1BI25AI402',
            'username': '1bi25ai406',
            'email': 'fresh2@bit.edu.in',
        })
        self.assertFalse(dup_username_form.is_valid())
        self.assertIn('username', dup_username_form.errors)

        bad_usn_form = AdminUserCreationForm(data={
            **base_payload,
            'university_id': '1BI 25AI403',
            'username': 'bad_usn_user',
            'email': 'fresh3@bit.edu.in',
        })
        self.assertFalse(bad_usn_form.is_valid())
        self.assertIn('university_id', bad_usn_form.errors)

        # Update form preserves self without false conflict, but blocks collision with another user
        edit_self = AdminUserUpdateForm(
            instance=created,
            data={
                'university_id': '1bi25ai400',
                'email': 'LATERAL.STUDENT@bit.edu.in',
                'first_name': 'Diya',
                'last_name': 'Rao',
                'role': User.Role.STUDENT,
                'department': self.aiml.pk,
                'phone_number': '9876543210',
                'must_change_password': True,
                'is_active': True,
            },
        )
        self.assertTrue(edit_self.is_valid(), msg=edit_self.errors)

        edit_conflict = AdminUserUpdateForm(
            instance=created,
            data={
                'university_id': '1bi23ai001',
                'email': 'existing.student@bit.edu.in',
                'first_name': 'Diya',
                'last_name': 'Rao',
                'role': User.Role.STUDENT,
                'department': self.aiml.pk,
                'phone_number': '',
                'must_change_password': True,
                'is_active': True,
            },
        )
        self.assertFalse(edit_conflict.is_valid())
        self.assertIn('university_id', edit_conflict.errors)
        self.assertIn('email', edit_conflict.errors)

    def test_csv_validation_rejects_duplicates_invalid_formats_missing_fields_and_db_conflicts(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            # Missing required header column
            bad_header_csv = self._write_csv(
                tmpdir,
                'missing_header.csv',
                ['university_id', 'first_name', 'last_name'],
                [['1BI25AI401', 'Kiran', 'S']],
            )
            with self.assertRaises(ValidationError):
                load_and_validate_student_csv(bad_header_csv)

            # Empty data file
            empty_csv = self._write_csv(
                tmpdir,
                'empty.csv',
                ['university_id', 'first_name', 'last_name', 'email'],
                [],
            )
            with self.assertRaises(ValidationError):
                load_and_validate_student_csv(empty_csv)

            # Exact duplicate USNs, case-insensitive duplicate USNs, duplicate emails,
            # invalid USNs, missing required fields, and existing DB USN/email/username conflicts
            mixed_bad_csv = self._write_csv(
                tmpdir,
                'mixed_invalid.csv',
                ['university_id', 'first_name', 'last_name', 'email'],
                [
                    ['1BI25AI400', 'Ananya', 'N', 'ananya@bit.edu.in'],  # valid row 2
                    ['1BI25AI400', 'Copy', 'Exact', 'copy1@bit.edu.in'],  # exact duplicate USN
                    ['1bi25ai400', 'Copy', 'Case', 'copy2@bit.edu.in'],  # case-insensitive duplicate USN
                    ['1BI25AI401', 'Duplicate', 'Email', 'ANANYA@bit.edu.in'],  # duplicate email
                    ['1BI 25AI402', 'Space', 'USN', 'space@bit.edu.in'],  # invalid space in USN
                    ['-1BI25AI402', 'Dash', 'USN', 'dash@bit.edu.in'],  # invalid leading dash
                    ['1BI25AI403', '', 'NoFirst', 'nofirst@bit.edu.in'],  # missing first_name
                    ['', 'NoUSN', 'Student', 'nousn@bit.edu.in'],  # missing university_id
                    ['1BI25AI404', 'BadEmail', 'User', 'not-an-email'],  # invalid email
                    ['1bi23ai001', 'DB', 'USN', 'db_conflict1@bit.edu.in'],  # DB USN conflict (case-insensitive)
                    ['1BI25AI405', 'DB', 'Email', 'EXISTING.STUDENT@BIT.EDU.IN'],  # DB email conflict
                    ['1bi25ai406', 'DB', 'Username', 'db_username_conflict@bit.edu.in'],  # DB username conflict
                ],
            )
            with self.assertRaises(ValidationError) as ctx:
                load_and_validate_student_csv(mixed_bad_csv)

            joined = '\n'.join(ctx.exception.messages)
            self.assertIn('duplicate College USN 1BI25AI400', joined)
            self.assertIn('duplicate email ananya@bit.edu.in', joined)
            self.assertIn('must start with a letter or digit', joined)
            self.assertIn('missing required value(s): first_name', joined)
            self.assertIn('missing required value(s): university_id', joined)
            self.assertIn('Enter a valid email address', joined)
            self.assertIn('College USN 1BI23AI001 already exists in database', joined)
            self.assertIn('already exists in database', joined)
            self.assertIn('username 1BI25AI406 already exists in database', joined)

    def test_atomic_rollback_on_partial_failure_or_credential_write_error(self):
        initial_user_count = User.objects.count()
        initial_audit_count = AuditLog.objects.count()

        with tempfile.TemporaryDirectory() as tmpdir:
            bad_batch_csv = self._write_csv(
                tmpdir,
                'partial_bad.csv',
                ['university_id', 'first_name', 'last_name', 'email'],
                [
                    ['1BI25AI400', 'Valid', 'First', 'valid.first@bit.edu.in'],
                    ['1BI25AI401', 'Valid', 'Second', 'valid.second@bit.edu.in'],
                    ['1bi25ai400', 'Dup', 'Third', 'dup.third@bit.edu.in'],
                ],
            )
            cred_path = Path(tmpdir) / 'out_creds.csv'
            with self.assertRaises(ValidationError):
                provision_students_from_csv(
                    csv_path=bad_batch_csv,
                    department_code='AIML',
                    credentials_out=cred_path,
                )

            self.assertEqual(User.objects.count(), initial_user_count)
            self.assertEqual(AuditLog.objects.count(), initial_audit_count)
            self.assertFalse(cred_path.exists())

            # Credential I/O error inside transaction rolls back all created users & audit entry
            good_csv = self._write_csv(
                tmpdir,
                'good_for_io_fail.csv',
                ['university_id', 'first_name', 'last_name', 'email'],
                [
                    ['1BI25AI400', 'Roll', 'Back1', 'rb1@bit.edu.in'],
                    ['1BI25AI401', 'Roll', 'Back2', 'rb2@bit.edu.in'],
                ],
            )
            with patch('apps.users.services._write_credentials_file', side_effect=OSError('disk full')):
                with self.assertRaises(OSError):
                    provision_students_from_csv(
                        csv_path=good_csv,
                        department_code='AIML',
                        credentials_out=cred_path,
                    )
            self.assertEqual(User.objects.count(), initial_user_count)
            self.assertEqual(AuditLog.objects.count(), initial_audit_count)
            self.assertFalse(User.objects.filter(university_id='1BI25AI400').exists())

    def test_credentials_output_path_rejects_repository_and_webroot(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_cand = Path(settings.BASE_DIR) / 'unsafe_creds.csv'
            with self.assertRaises(ValidationError):
                validate_credentials_output_path(repo_cand)

            with override_settings(
                MEDIA_ROOT=Path(tmpdir) / 'media',
                STATIC_ROOT=Path(tmpdir) / 'staticfiles',
            ):
                media_cand = Path(tmpdir) / 'media' / 'creds.csv'
                static_cand = Path(tmpdir) / 'staticfiles' / 'creds.csv'
                with self.assertRaises(ValidationError):
                    validate_credentials_output_path(media_cand)
                with self.assertRaises(ValidationError):
                    validate_credentials_output_path(static_cand)

                safe_cand = Path(tmpdir) / 'outside_creds.csv'
                self.assertEqual(validate_credentials_output_path(safe_cand), safe_cand.resolve())

    def test_import_students_command_dry_run_and_full_secure_provisioning(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            # Includes extra untrusted columns (role, is_staff) and mononym empty last_name
            csv_path = self._write_csv(
                tmpdir,
                'aiml_batch.csv',
                ['university_id', 'first_name', 'last_name', 'email', 'phone_number', 'role', 'is_staff'],
                [
                    [' 1bi25ai400 ', 'Rakshith', '', 'Rakshith.AIML@BIT.Edu.In', '9876500001', 'ADMIN', 'True'],
                    ['1BI25AI401', 'Sneha', 'Patil', 'sneha.patil@bit.edu.in', '', 'FACULTY', '1'],
                    ['1bi25ai402', 'Vikram', 'M', 'vikram.m@bit.edu.in', '9876500003', 'LAB_INCHARGE', 'True'],
                ],
            )
            cred_out = Path(tmpdir) / 'secure_exports' / 'aiml_credentials.csv'

            # Non-existent department rejected cleanly
            with self.assertRaises(CommandError):
                call_command('import_students', file=str(csv_path), department='MECH', dry_run=True)

            # Dry run validates cleanly without creating users, audit logs, or credential files
            dry_stdout = io.StringIO()
            call_command(
                'import_students',
                file=str(csv_path),
                department='aiml',
                credentials_out=str(cred_out),
                dry_run=True,
                stdout=dry_stdout,
            )
            self.assertIn('Dry run passed: validated 3 student record(s) for department AIML', dry_stdout.getvalue())
            self.assertFalse(cred_out.exists())
            self.assertFalse(User.objects.filter(university_id='1BI25AI400').exists())

            # Reject path inside repository even via CLI flag
            with self.assertRaises(CommandError):
                call_command(
                    'import_students',
                    file=str(csv_path),
                    department='AIML',
                    credentials_out=str(Path(settings.BASE_DIR) / 'students_creds_bad.csv'),
                )

            # Live import in test database: check logs & stdout reveal zero passwords or PII
            out = io.StringIO()
            err = io.StringIO()
            with self.assertLogs('apps.users.services', level='INFO') as log_ctx:
                call_command(
                    'import_students',
                    file=str(csv_path),
                    department='AIML',
                    credentials_out=str(cred_out),
                    stdout=out,
                    stderr=err,
                )

            self.assertEqual(err.getvalue(), '')
            stdout_text = out.getvalue()
            logs_text = '\n'.join(log_ctx.output)
            self.assertIn('Successfully provisioned 3 STUDENT account(s) in department AIML', stdout_text)
            self.assertTrue(cred_out.is_file())
            self.assertEqual(stat.S_IMODE(os.stat(cred_out).st_mode), 0o600)

            with cred_out.open('r', encoding='utf-8', newline='') as handle:
                cred_rows = list(csv.DictReader(handle))

            self.assertEqual(len(cred_rows), 3)
            passwords = [row['temporary_password'] for row in cred_rows]
            # Every student receives a unique non-empty random temporary password
            self.assertEqual(len(set(passwords)), 3)

            for row in cred_rows:
                usn = row['university_id']
                temp_pw = row['temporary_password']
                self.assertGreaterEqual(len(temp_pw), 16)
                self.assertNotIn(temp_pw, stdout_text)
                self.assertNotIn(temp_pw, logs_text)

                student = User.objects.get(university_id=usn)
                self.assertEqual(student.username, usn)
                self.assertEqual(student.role, User.Role.STUDENT)
                self.assertEqual(student.department, self.aiml)
                self.assertFalse(student.is_staff)
                self.assertFalse(student.is_superuser)
                self.assertTrue(student.is_active)
                self.assertTrue(student.must_change_password)
                self.assertTrue(student.password.startswith('pbkdf2_'))
                self.assertNotEqual(student.password, temp_pw)
                self.assertTrue(student.check_password(temp_pw))
                self.assertNotIn(student.email, stdout_text)
                self.assertNotIn(student.email, logs_text)
                self.assertNotIn(student.first_name, stdout_text)
                self.assertNotIn(student.first_name, logs_text)

            first_student = User.objects.get(university_id='1BI25AI400')
            self.assertEqual(first_student.email, 'rakshith.aiml@bit.edu.in')
            self.assertEqual(first_student.last_name, '')

            # Imported student can authenticate via Student Portal using temporary password
            # and is forced to change password before reaching Student Dashboard
            self.client.logout()
            login_resp = self.client.post(
                reverse('users:login_student'),
                {'university_id': '1bi25ai400', 'password': cred_rows[0]['temporary_password']},
            )
            self.assertRedirects(login_resp, reverse('users:password_change'))

            # AuditLog records aggregate batch metadata without passwords or student PII
            audit_entry = AuditLog.objects.filter(
                action=AuditLog.AuditAction.CREATE,
                target_model='Department',
                target_object_id=str(self.aiml.pk),
            ).first()
            self.assertIsNotNone(audit_entry)
            self.assertEqual(audit_entry.changes.get('event'), 'bulk_student_import')
            self.assertEqual(audit_entry.changes.get('created_count'), 3)
            audit_dump = str(audit_entry.changes)
            for pw in passwords:
                self.assertNotIn(pw, audit_dump)
            self.assertNotIn('rakshith.aiml@bit.edu.in', audit_dump)

            # Re-running the same CSV fails atomically without creating duplicates
            before_rerun_count = User.objects.count()
            with self.assertRaises(CommandError):
                call_command(
                    'import_students',
                    file=str(csv_path),
                    department='AIML',
                    credentials_out=str(Path(tmpdir) / 'second_run.csv'),
                )
            self.assertEqual(User.objects.count(), before_rerun_count)

            # Omitting --credentials-out defaults safely under ~/drlms_credentials outside repo/webroot
            single_csv = self._write_csv(
                tmpdir,
                'default_cred_path.csv',
                ['university_id', 'first_name', 'last_name', 'email'],
                [['1BI25AI403', 'DefaultPath', 'Student', 'default.path@bit.edu.in']],
            )
            fake_home = Path(tmpdir) / 'fake_home'
            fake_home.mkdir()
            with patch('apps.users.services.Path.home', return_value=fake_home):
                call_command(
                    'import_students',
                    file=str(single_csv),
                    department='AIML',
                    stdout=io.StringIO(),
                )
            default_files = list((fake_home / 'drlms_credentials').glob('student_credentials_aiml_*.csv'))
            self.assertEqual(len(default_files), 1)
            self.assertEqual(stat.S_IMODE(os.stat(default_files[0]).st_mode), 0o600)

    def test_django_admin_and_model_validation_reject_case_variants_and_normalize(self):
        # 1. Direct User.full_clean() normalizes and rejects case-insensitive USN, email, username
        dup_model = User(
            username='1bi25ai406',
            email='EXISTING.STUDENT@BIT.EDU.IN',
            university_id='1bi23ai001',
            first_name='Dup',
            last_name='Model',
            role=User.Role.STUDENT,
        )
        with self.assertRaises(ValidationError) as ctx:
            dup_model.full_clean()
        self.assertIn('university_id', ctx.exception.message_dict)
        self.assertIn('email', ctx.exception.message_dict)
        self.assertIn('username', ctx.exception.message_dict)

        # Direct User.save() / create_user() normalizes university_id & email without requiring full_clean()
        direct_user = User.objects.create_user(
            username='DirectUser1',
            email=' Direct.Student@BIT.Edu.In ',
            university_id=' 1bi25ai411 ',
            password='DirectPass123!',
            role=User.Role.STUDENT,
            department=self.aiml,
        )
        self.assertEqual(direct_user.university_id, '1BI25AI411')
        self.assertEqual(direct_user.email, 'direct.student@bit.edu.in')
        self.assertFalse(direct_user.is_staff)

        # Same lowercase USN via direct create_user() hits DB UNIQUE constraint after normalization
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                User.objects.create_user(
                    username='DirectUser2',
                    email='fresh.direct@bit.edu.in',
                    university_id='1bi25ai411',
                    password='DirectPass123!',
                    role=User.Role.STUDENT,
                )

        # 2. Django Admin add & change forms reject case-insensitive duplicates cleanly
        admin_add_dup = DRLMSAdminUserCreationForm(data={
            'username': '1bi25ai406',
            'usable_password': 'true',
            'password1': 'AdminSetPass123!',
            'password2': 'AdminSetPass123!',
            'university_id': '1bi23ai001',
            'email': 'EXISTING.STUDENT@bit.edu.in',
            'first_name': 'Admin',
            'last_name': 'Add',
            'role': User.Role.STUDENT,
            'department': self.aiml.pk,
            'phone_number': '',
            'must_change_password': True,
        })
        self.assertFalse(admin_add_dup.is_valid())
        self.assertIn('university_id', admin_add_dup.errors)
        self.assertIn('email', admin_add_dup.errors)
        self.assertIn('username', admin_add_dup.errors)

        # 3. Real HTTP Django Admin endpoints (/admin/users/user/add/ & change/) enforce validation
        superuser = User.objects.create_superuser(
            username='admin_checker',
            email='admin.checker@bit.edu.in',
            university_id='SUP-CHK-01',
            password='SuperPass123!',
        )
        self.client.force_login(superuser)

        add_url = reverse('admin:users_user_add')
        add_bad_resp = self.client.post(add_url, {
            'username': '1bi25ai406',
            'usable_password': 'true',
            'password1': 'NewStudentPass123!',
            'password2': 'NewStudentPass123!',
            'university_id': '1bi23ai001',
            'email': 'EXISTING.STUDENT@bit.edu.in',
            'first_name': 'Bad',
            'last_name': 'Admin',
            'role': User.Role.STUDENT,
            'department': str(self.aiml.pk),
            'phone_number': '',
            'must_change_password': 'on',
        })
        self.assertEqual(add_bad_resp.status_code, 200)
        self.assertContains(add_bad_resp, 'already exists')

        add_ok_resp = self.client.post(add_url, {
            'username': 'admin_created_student',
            'usable_password': 'true',
            'password1': 'NewStudentPass123!',
            'password2': 'NewStudentPass123!',
            'university_id': ' 1bi25ai412 ',
            'email': ' Admin.Created@BIT.Edu.In ',
            'first_name': 'Nikhil',
            'last_name': 'P',
            'role': User.Role.STUDENT,
            'department': str(self.aiml.pk),
            'phone_number': '',
            'must_change_password': 'on',
        })
        self.assertEqual(add_ok_resp.status_code, 302)
        created_via_admin = User.objects.get(username='admin_created_student')
        self.assertEqual(created_via_admin.university_id, '1BI25AI412')
        self.assertEqual(created_via_admin.email, 'admin.created@bit.edu.in')
        self.assertFalse(created_via_admin.is_staff)

        change_url = reverse('admin:users_user_change', args=[created_via_admin.pk])
        change_bad_resp = self.client.post(change_url, {
            'username': 'admin_created_student',
            'university_id': '1bi23ai001',
            'email': 'EXISTING.STUDENT@bit.edu.in',
            'first_name': 'Nikhil',
            'last_name': 'P',
            'role': User.Role.STUDENT,
            'department': str(self.aiml.pk),
            'phone_number': '',
            'date_joined_0': created_via_admin.date_joined.strftime('%Y-%m-%d'),
            'date_joined_1': created_via_admin.date_joined.strftime('%H:%M:%S'),
            'is_active': 'on',
            'must_change_password': 'on',
        })
        self.assertEqual(change_bad_resp.status_code, 200)
        self.assertContains(change_bad_resp, 'already exists')
        created_via_admin.refresh_from_db()
        self.assertEqual(created_via_admin.university_id, '1BI25AI412')

        # AdminUserCreateView HTTP view also rejects case-insensitive duplicate USN/email/username
        view_dup_resp = self.client.post(reverse('users:user_create'), {
            'university_id': '1bi23ai001',
            'username': '1bi25ai406',
            'email': 'EXISTING.STUDENT@bit.edu.in',
            'first_name': 'Web',
            'last_name': 'Dup',
            'role': User.Role.STUDENT,
            'department': str(self.aiml.pk),
            'phone_number': '',
            'must_change_password': 'on',
            'is_active': 'on',
            'password1': 'TempSecurePass99!',
            'password2': 'TempSecurePass99!',
        })
        self.assertEqual(view_dup_resp.status_code, 200)
        self.assertContains(view_dup_resp, 'already exists')

    def test_malformed_csv_nul_bytes_encoding_symlinks_and_commit_rollback_cleanup(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)

            # Missing path and directory path give distinct clear errors
            with self.assertRaises(CommandError) as missing_ctx:
                call_command('import_students', file=str(tmp / 'does_not_exist.csv'), department='AIML', dry_run=True)
            self.assertIn('does not exist', str(missing_ctx.exception))

            with self.assertRaises(CommandError) as dir_ctx:
                call_command('import_students', file=str(tmp), department='AIML', dry_run=True)
            self.assertIn('not a directory', str(dir_ctx.exception))

            # NUL byte anywhere in CSV fails pre-flight cleanly (no DB write, clean CommandError)
            nul_csv = tmp / 'nul_byte.csv'
            nul_csv.write_bytes(b'university_id,first_name,last_name,email\n1BI25AI400,Test\x00Name,A,nul@bit.edu.in\n')
            with self.assertRaises(CommandError) as nul_ctx:
                call_command('import_students', file=str(nul_csv), department='AIML')
            self.assertIn('NUL', str(nul_ctx.exception))
            self.assertFalse(User.objects.filter(university_id='1BI25AI400').exists())

            # Control char inside quoted multi-line CSV value rejected cleanly
            ctrl_csv = tmp / 'control_char.csv'
            ctrl_csv.write_text(
                'university_id,first_name,last_name,email\n'
                '1BI25AI400,"Line1\nLine2",A,ctrl@bit.edu.in\n',
                encoding='utf-8',
            )
            with self.assertRaises(ValidationError) as ctrl_ctx:
                load_and_validate_student_csv(ctrl_csv)
            self.assertIn('disallowed control or NUL characters', '\n'.join(ctrl_ctx.exception.messages))

            # Invalid UTF-8 bytes
            bad_utf8 = tmp / 'bad_utf8.csv'
            bad_utf8.write_bytes(b'\xff\xfe\x00\x00bad')
            with self.assertRaises(CommandError) as utf_ctx:
                call_command('import_students', file=str(bad_utf8), department='AIML', dry_run=True)
            self.assertIn('NUL', str(utf_ctx.exception))

            bad_utf8_no_nul = tmp / 'bad_utf8_plain.csv'
            bad_utf8_no_nul.write_bytes(b'university_id,first_name,last_name,email\n1BI25AI400,\x80\x81,A,a@b.com\n')
            with self.assertRaises(CommandError) as utf2_ctx:
                call_command('import_students', file=str(bad_utf8_no_nul), department='AIML', dry_run=True)
            self.assertIn('UTF-8', str(utf2_ctx.exception))

            # Malformed CSV quoting (strict parser raises csv.Error -> ValidationError -> CommandError)
            bad_quote_csv = tmp / 'bad_quote.csv'
            bad_quote_csv.write_text(
                'university_id,first_name,last_name,email\n'
                '1BI25AI400,"Bad"Quote,Last,a@bit.edu.in\n',
                encoding='utf-8',
            )
            with self.assertRaises(CommandError) as csv_err_ctx:
                call_command('import_students', file=str(bad_quote_csv), department='AIML', dry_run=True)
            self.assertIn('Malformed CSV syntax', str(csv_err_ctx.exception))

            # Invalid phone numbers, extra unheadered columns, and multi-error reporting on same row
            bad_details_csv = tmp / 'bad_details.csv'
            bad_details_csv.write_text(
                'university_id,first_name,last_name,email,phone_number\n'
                '1BI25AI400,Valid,One,dup_both@bit.edu.in,9876543210\n'
                '1bi25ai400,Dup,Both,DUP_BOTH@bit.edu.in,invalid-phone,extra_cell\n',
                encoding='utf-8',
            )
            with self.assertRaises(ValidationError) as multi_ctx:
                load_and_validate_student_csv(bad_details_csv)
            multi_msg = '\n'.join(multi_ctx.exception.messages)
            self.assertIn('unexpected extra columns without headers', multi_msg)
            self.assertIn('phone_number format is invalid', multi_msg)

            same_row_multi_dup_csv = self._write_csv(
                tmp,
                'same_row_multi_dup.csv',
                ['university_id', 'first_name', 'last_name', 'email'],
                [
                    ['1BI25AI400', 'First', 'Student', 'same@bit.edu.in'],
                    ['1bi25ai400', 'Second', 'Student', 'SAME@bit.edu.in'],
                ],
            )
            with self.assertRaises(ValidationError) as dup_multi_ctx:
                load_and_validate_student_csv(same_row_multi_dup_csv)
            dup_multi_msg = '\n'.join(dup_multi_ctx.exception.messages)
            self.assertIn('duplicate College USN 1BI25AI400', dup_multi_msg)
            self.assertIn('duplicate email same@bit.edu.in', dup_multi_msg)

            # Symlink rejection: dangling outside repo, dangling into repo, and symlinked parent into repo
            dangling_outside = tmp / 'dangling_outside.csv'
            os.symlink(str(tmp / 'outside_target.csv'), dangling_outside)
            with self.assertRaises(ValidationError) as sym1_ctx:
                validate_credentials_output_path(dangling_outside)
            self.assertIn('symlink', str(sym1_ctx.exception).lower())

            dangling_repo = tmp / 'dangling_repo.csv'
            os.symlink(str(Path(settings.BASE_DIR) / 'repo_target_creds.csv'), dangling_repo)
            with self.assertRaises(ValidationError):
                validate_credentials_output_path(dangling_repo)

            parent_repo_link = tmp / 'repo_link_dir'
            os.symlink(str(Path(settings.BASE_DIR)), parent_repo_link)
            with self.assertRaises(ValidationError):
                validate_credentials_output_path(parent_repo_link / 'creds.csv')

            # Existing credentials file is rejected and NEVER deleted on failure
            preexisting_cred = tmp / 'preexisting.csv'
            preexisting_cred.write_text('keep-me', encoding='utf-8')
            good_csv = self._write_csv(
                tmp,
                'good.csv',
                ['university_id', 'first_name', 'last_name', 'email'],
                [['1BI25AI420', 'Clean', 'Student', 'clean.420@bit.edu.in']],
            )
            with self.assertRaises(CommandError):
                call_command(
                    'import_students',
                    file=str(good_csv),
                    department='AIML',
                    credentials_out=str(preexisting_cred),
                )
            self.assertEqual(preexisting_cred.read_text(encoding='utf-8'), 'keep-me')

            # Transaction commit-time IntegrityError deletes newly written credentials file and rolls back DB
            initial_users = User.objects.count()
            initial_audits = AuditLog.objects.count()
            commit_fail_cred = tmp / 'commit_fail_creds.csv'

            real_atomic = transaction.atomic

            class _FailingCommitAtomic:
                def __init__(self, inner):
                    self.inner = inner

                def __enter__(self):
                    return self.inner.__enter__()

                def __exit__(self, exc_type, exc_val, exc_tb):
                    if exc_type is None:
                        # Force inner savepoint rollback before raising deferred commit IntegrityError
                        self.inner.__exit__(IntegrityError, IntegrityError('deferred commit failure'), None)
                        raise IntegrityError('deferred commit failure')
                    return self.inner.__exit__(exc_type, exc_val, exc_tb)

            with patch('apps.users.services.transaction.atomic', side_effect=lambda *a, **kw: _FailingCommitAtomic(real_atomic(*a, **kw))):
                with self.assertRaises(ValidationError):
                    provision_students_from_csv(
                        csv_path=good_csv,
                        department_code='AIML',
                        credentials_out=commit_fail_cred,
                    )

            self.assertFalse(commit_fail_cred.exists())
            self.assertEqual(User.objects.count(), initial_users)
            self.assertEqual(AuditLog.objects.count(), initial_audits)
            self.assertFalse(User.objects.filter(university_id='1BI25AI420').exists())


class AdminSelfDemotionConcurrencyTests(TransactionTestCase):
    def test_concurrent_self_demotions_allow_only_one_and_preserve_active_admin(self):
        dept = Department.objects.create(
            name='Electronics & Communication Engineering',
            code='ECE',
        )
        admin_one = User.objects.create_user(
            username='conc_admin_1',
            email='conc_admin_1@college.edu',
            university_id='ADM-CONC-01',
            password='Password123!',
            first_name='Admin',
            last_name='One',
            role=User.Role.ADMIN,
            department=dept,
            must_change_password=False,
        )
        admin_two = User.objects.create_user(
            username='conc_admin_2',
            email='conc_admin_2@college.edu',
            university_id='ADM-CONC-02',
            password='Password123!',
            first_name='Admin',
            last_name='Two',
            role=User.Role.ADMIN,
            department=dept,
            must_change_password=False,
        )

        barrier = threading.Barrier(2)
        outcomes = []
        lock = threading.Lock()
        orig_form_valid = AdminUserUpdateView.form_valid

        def synchronized_form_valid(view_self, form):
            barrier.wait(timeout=5)
            return orig_form_valid(view_self, form)

        def worker(account):
            try:
                client = Client()
                client.force_login(account)
                resp = client.post(
                    reverse('users:user_edit', args=[account.pk]),
                    {
                        'university_id': account.university_id,
                        'email': account.email,
                        'first_name': account.first_name,
                        'last_name': account.last_name,
                        'role': User.Role.FACULTY,
                        'department': str(dept.pk),
                        'phone_number': '9876543210',
                        'must_change_password': False,
                        'is_active': True,
                    },
                )
                with lock:
                    outcomes.append((account.pk, resp.status_code))
            except Exception as exc:
                with lock:
                    outcomes.append((account.pk, f'error:{type(exc).__name__}:{exc}'))
            finally:
                connections.close_all()

        with patch.object(AdminUserUpdateView, 'form_valid', synchronized_form_valid):
            t1 = threading.Thread(target=worker, args=(admin_one,))
            t2 = threading.Thread(target=worker, args=(admin_two,))
            t1.start()
            t2.start()
            t1.join(timeout=15)
            t2.join(timeout=15)

        statuses = sorted(code for _, code in outcomes)
        self.assertEqual(statuses, [200, 302], outcomes)

        remaining_admins = (
            User.objects.filter(is_active=True)
            .filter(Q(is_superuser=True) | Q(role=User.Role.ADMIN))
        )
        self.assertEqual(remaining_admins.count(), 1)
        admin_one.refresh_from_db()
        admin_two.refresh_from_db()
        self.assertEqual(sorted([admin_one.role, admin_two.role]), [User.Role.ADMIN, User.Role.FACULTY])

    def test_concurrent_mutual_demotions_and_deactivations_in_admin_user_update_view(self):
        dept = Department.objects.create(
            name='Computer Science & Engineering',
            code='CSE',
        )
        admin_one = User.objects.create_user(
            username='mut_admin_1',
            email='mut_admin_1@college.edu',
            university_id='ADM-MUT-01',
            password='Password123!',
            first_name='MutOne',
            last_name='Admin',
            role=User.Role.ADMIN,
            department=dept,
            must_change_password=False,
        )
        admin_two = User.objects.create_user(
            username='mut_admin_2',
            email='mut_admin_2@college.edu',
            university_id='ADM-MUT-02',
            password='Password123!',
            first_name='MutTwo',
            last_name='Admin',
            role=User.Role.ADMIN,
            department=dept,
            must_change_password=False,
        )

        # 1. Mutual concurrent demotion: Admin 1 edits Admin 2 while Admin 2 edits Admin 1
        barrier = threading.Barrier(2)
        outcomes = []
        lock = threading.Lock()
        orig_form_valid = AdminUserUpdateView.form_valid

        def synchronized_form_valid(view_self, form):
            barrier.wait(timeout=5)
            return orig_form_valid(view_self, form)

        def worker(actor, target, *, role, is_active, result_list):
            try:
                client = Client()
                client.force_login(actor)
                resp = client.post(
                    reverse('users:user_edit', args=[target.pk]),
                    {
                        'university_id': target.university_id,
                        'email': target.email,
                        'first_name': target.first_name,
                        'last_name': target.last_name,
                        'role': role,
                        'department': str(dept.pk),
                        'phone_number': '9876543210',
                        'must_change_password': False,
                        'is_active': is_active,
                    },
                )
                with lock:
                    result_list.append((actor.pk, resp.status_code))
            except Exception as exc:
                with lock:
                    result_list.append((actor.pk, f'error:{type(exc).__name__}:{exc}'))
            finally:
                connections.close_all()

        with patch.object(AdminUserUpdateView, 'form_valid', synchronized_form_valid):
            t1 = threading.Thread(
                target=worker,
                args=(admin_one, admin_two),
                kwargs={'role': User.Role.FACULTY, 'is_active': True, 'result_list': outcomes},
            )
            t2 = threading.Thread(
                target=worker,
                args=(admin_two, admin_one),
                kwargs={'role': User.Role.FACULTY, 'is_active': True, 'result_list': outcomes},
            )
            t1.start()
            t2.start()
            t1.join(timeout=15)
            t2.join(timeout=15)

        self.assertEqual(sorted(code for _, code in outcomes), [200, 302], outcomes)
        active_admins = User.objects.filter(is_active=True).filter(
            Q(is_superuser=True) | Q(role=User.Role.ADMIN)
        )
        self.assertEqual(active_admins.count(), 1)
        admin_one.refresh_from_db()
        admin_two.refresh_from_db()
        self.assertEqual(sorted([admin_one.role, admin_two.role]), [User.Role.ADMIN, User.Role.FACULTY])

        # Restore both as active ADMINs and test mutual concurrent deactivation
        admin_one.role = User.Role.ADMIN
        admin_one.is_active = True
        admin_one.save()
        admin_two.role = User.Role.ADMIN
        admin_two.is_active = True
        admin_two.save()

        barrier2 = threading.Barrier(2)
        outcomes2 = []

        def synchronized_form_valid_2(view_self, form):
            barrier2.wait(timeout=5)
            return orig_form_valid(view_self, form)

        with patch.object(AdminUserUpdateView, 'form_valid', synchronized_form_valid_2):
            t3 = threading.Thread(
                target=worker,
                args=(admin_one, admin_two),
                kwargs={'role': User.Role.ADMIN, 'is_active': False, 'result_list': outcomes2},
            )
            t4 = threading.Thread(
                target=worker,
                args=(admin_two, admin_one),
                kwargs={'role': User.Role.ADMIN, 'is_active': False, 'result_list': outcomes2},
            )
            t3.start()
            t4.start()
            t3.join(timeout=15)
            t4.join(timeout=15)

        self.assertEqual(sorted(code for _, code in outcomes2), [200, 302], outcomes2)
        self.assertEqual(active_admins.count(), 1)
        admin_one.refresh_from_db()
        admin_two.refresh_from_db()
        self.assertEqual(sorted([admin_one.is_active, admin_two.is_active]), [False, True])


class BatchB1AdminAccountSecurityTests(TestCase):
    def setUp(self):
        self.department = Department.objects.create(
            name='Artificial Intelligence & Machine Learning',
            code='AIML',
        )
        self.superuser = User.objects.create_superuser(
            username='b1_super_1',
            email='b1_super_1@college.edu',
            university_id='SUP-B1-01',
            password='SuperPass123!',
            first_name='Super',
            last_name='One',
            department=self.department,
        )
        self.admin_user = User.objects.create_user(
            username='b1_admin_1',
            email='b1_admin_1@college.edu',
            university_id='ADM-B1-01',
            password='AdminPass123!',
            role=User.Role.ADMIN,
            department=self.department,
            first_name='Admin',
            last_name='User',
            must_change_password=False,
        )
        self.incharge = User.objects.create_user(
            username='b1_incharge_1',
            email='b1_incharge_1@college.edu',
            university_id='STF-B1-01',
            password='InchargePass123!',
            role=User.Role.LAB_INCHARGE,
            department=self.department,
            first_name='Lab',
            last_name='Incharge',
            must_change_password=False,
        )
        self.faculty = User.objects.create_user(
            username='b1_faculty_1',
            email='b1_faculty_1@college.edu',
            university_id='FAC-B1-01',
            password='FacultyPass123!',
            role=User.Role.FACULTY,
            department=self.department,
            first_name='Faculty',
            last_name='Member',
            must_change_password=False,
        )
        self.student = User.objects.create_user(
            username='b1_student_1',
            email='b1_student_1@college.edu',
            university_id='1BI23AI090',
            password='StudentPass123!',
            role=User.Role.STUDENT,
            department=self.department,
            first_name='Student',
            last_name='One',
            must_change_password=False,
        )
        self.inactive_admin = User.objects.create_user(
            username='b1_inactive_adm',
            email='b1_inactive_adm@college.edu',
            university_id='ADM-B1-INA',
            password='Password123!',
            role=User.Role.ADMIN,
            department=self.department,
            is_active=False,
            must_change_password=False,
        )

    def _admin_change_payload(self, target: User, **overrides) -> dict:
        payload = {
            'username': target.username,
            'university_id': target.university_id,
            'email': target.email,
            'first_name': target.first_name or 'First',
            'last_name': target.last_name or 'Last',
            'role': target.role,
            'department': str(target.department_id or self.department.pk),
            'phone_number': target.phone_number or '',
            'date_joined_0': target.date_joined.strftime('%Y-%m-%d'),
            'date_joined_1': target.date_joined.strftime('%H:%M:%S'),
            'is_staff': 'on' if target.is_staff else '',
            'is_active': 'on' if target.is_active else '',
            'is_superuser': 'on' if target.is_superuser else '',
            'must_change_password': 'on' if target.must_change_password else '',
        }
        payload.update(overrides)
        return {k: v for k, v in payload.items() if v is not None}

    def _grant_user_model_permissions(self, user: User) -> None:
        perms = Permission.objects.filter(content_type__app_label='users', content_type__model='user')
        user.user_permissions.add(*perms)

    def test_admin_user_update_view_non_self_and_already_non_admin_edits(self):
        # 2 active admins exist (superuser + admin_user): non-self demotion and deactivation succeed
        self.client.force_login(self.superuser)
        demote_resp = self.client.post(
            reverse('users:user_edit', args=[self.admin_user.pk]),
            {
                'university_id': self.admin_user.university_id,
                'email': self.admin_user.email,
                'first_name': self.admin_user.first_name,
                'last_name': self.admin_user.last_name,
                'role': User.Role.FACULTY,
                'department': str(self.department.pk),
                'phone_number': '',
                'must_change_password': False,
                'is_active': True,
            },
        )
        self.assertRedirects(demote_resp, reverse('users:user_list'))
        self.admin_user.refresh_from_db()
        self.assertEqual(self.admin_user.role, User.Role.FACULTY)

        # Promote admin_user back, then verify non-self deactivation succeeds while superuser stays active
        self.admin_user.role = User.Role.ADMIN
        self.admin_user.save()
        deact_resp = self.client.post(
            reverse('users:user_edit', args=[self.admin_user.pk]),
            {
                'university_id': self.admin_user.university_id,
                'email': self.admin_user.email,
                'first_name': self.admin_user.first_name,
                'last_name': self.admin_user.last_name,
                'role': User.Role.ADMIN,
                'department': str(self.department.pk),
                'phone_number': '',
                'must_change_password': False,
                'is_active': False,
            },
        )
        self.assertRedirects(deact_resp, reverse('users:user_list'))
        self.admin_user.refresh_from_db()
        self.assertFalse(self.admin_user.is_active)

        # Now only ONE active admin exists (self.superuser): editing already inactive/non-admin users still succeeds
        edit_inactive_resp = self.client.post(
            reverse('users:user_edit', args=[self.inactive_admin.pk]),
            {
                'university_id': self.inactive_admin.university_id,
                'email': self.inactive_admin.email,
                'first_name': 'UpdatedInactive',
                'last_name': 'Admin',
                'role': User.Role.FACULTY,
                'department': str(self.department.pk),
                'phone_number': '',
                'must_change_password': False,
                'is_active': False,
            },
        )
        self.assertRedirects(edit_inactive_resp, reverse('users:user_list'))
        self.inactive_admin.refresh_from_db()
        self.assertEqual(self.inactive_admin.role, User.Role.FACULTY)
        self.assertFalse(self.inactive_admin.is_active)

        edit_student_resp = self.client.post(
            reverse('users:user_edit', args=[self.student.pk]),
            {
                'university_id': self.student.university_id,
                'email': self.student.email,
                'first_name': 'Deactivated',
                'last_name': 'Student',
                'role': User.Role.STUDENT,
                'department': str(self.department.pk),
                'phone_number': '',
                'must_change_password': False,
                'is_active': False,
            },
        )
        self.assertRedirects(edit_student_resp, reverse('users:user_list'))
        self.student.refresh_from_db()
        self.assertFalse(self.student.is_active)

    def test_user_admin_self_and_last_admin_protections_including_superuser_and_role(self):
        # Leave only ONE active administrator (self.superuser)
        self.admin_user.is_active = False
        self.admin_user.save()

        self.client.force_login(self.superuser)
        change_self_url = reverse('admin:users_user_change', args=[self.superuser.pk])

        # 1. Self-deactivation blocked
        deact_resp = self.client.post(
            change_self_url,
            self._admin_change_payload(self.superuser, is_active=''),
        )
        self.assertEqual(deact_resp.status_code, 200)
        self.superuser.refresh_from_db()
        self.assertTrue(self.superuser.is_active)

        # 2. Self-demotion of sole active superuser/ADMIN blocked when removing both is_superuser and ADMIN role
        demote_resp = self.client.post(
            change_self_url,
            self._admin_change_payload(
                self.superuser,
                is_superuser='',
                role=User.Role.FACULTY,
            ),
        )
        self.assertEqual(demote_resp.status_code, 200)
        self.superuser.refresh_from_db()
        self.assertTrue(self.superuser.is_superuser)
        self.assertEqual(self.superuser.role, User.Role.ADMIN)

        # 3. Sole active superuser can still edit already inactive/non-admin users in Django Admin
        edit_student_resp = self.client.post(
            reverse('admin:users_user_change', args=[self.student.pk]),
            self._admin_change_payload(self.student, first_name='EditedViaAdmin', is_active=''),
        )
        self.assertEqual(edit_student_resp.status_code, 302)
        self.student.refresh_from_db()
        self.assertEqual(self.student.first_name, 'EditedViaAdmin')
        self.assertFalse(self.student.is_active)

        # 4. Now make admin_user the SOLE active administrator (role=ADMIN, is_superuser=False),
        #    confirm self-demotion and self-deactivation are blocked for role=ADMIN too.
        self.admin_user.is_active = True
        self.admin_user.save()
        self.superuser.is_active = False
        self.superuser.save()

        self.client.force_login(self.admin_user)
        admin_self_url = reverse('admin:users_user_change', args=[self.admin_user.pk])
        role_demote_resp = self.client.post(
            admin_self_url,
            self._admin_change_payload(
                self.admin_user,
                is_superuser=None,
                role=User.Role.LAB_INCHARGE,
            ),
        )
        self.assertEqual(role_demote_resp.status_code, 200)
        self.admin_user.refresh_from_db()
        self.assertEqual(self.admin_user.role, User.Role.ADMIN)

        role_deact_resp = self.client.post(
            admin_self_url,
            self._admin_change_payload(
                self.admin_user,
                is_superuser=None,
                is_active='',
            ),
        )
        self.assertEqual(role_deact_resp.status_code, 200)
        self.admin_user.refresh_from_db()
        self.assertTrue(self.admin_user.is_active)

    def test_user_admin_single_and_bulk_deletion_protection(self):
        self.client.force_login(self.superuser)
        changelist_url = reverse('admin:users_user_changelist')

        # 1. Self single deletion is denied (HTTP 403)
        self_del_url = reverse('admin:users_user_delete', args=[self.superuser.pk])
        self.assertEqual(self.client.get(self_del_url).status_code, 403)
        self.assertEqual(self.client.post(self_del_url, {'post': 'yes'}).status_code, 403)
        self.assertTrue(User.objects.filter(pk=self.superuser.pk).exists())

        # 2. Bulk delete_selected including self is denied on confirmation and forged POST
        bulk_confirm_self = self.client.post(
            changelist_url,
            {
                'action': 'delete_selected',
                '_selected_action': [str(self.superuser.pk), str(self.student.pk)],
            },
        )
        self.assertEqual(bulk_confirm_self.status_code, 200)
        self.assertContains(bulk_confirm_self, 'Cannot delete')

        bulk_exec_self = self.client.post(
            changelist_url,
            {
                'action': 'delete_selected',
                'post': 'yes',
                '_selected_action': [str(self.superuser.pk), str(self.student.pk)],
            },
        )
        self.assertIn(bulk_exec_self.status_code, (200, 403))
        if bulk_exec_self.status_code == 200:
            self.assertContains(bulk_exec_self, 'Cannot delete')
        self.assertTrue(User.objects.filter(pk=self.superuser.pk).exists())
        self.assertTrue(User.objects.filter(pk=self.student.pk).exists())

        # Direct permission/queryset checks also forbid self-deletion even without AuditLog UI gating
        user_admin = django_admin.site.get_model_admin(User)
        self_req = RequestFactory().post('/admin/users/user/')
        self_req.user = self.superuser
        self.assertFalse(user_admin.has_delete_permission(self_req, self.superuser))
        with self.assertRaises(AdminAccountProtectionError):
            user_admin.delete_queryset(
                self_req,
                User.objects.filter(pk__in=[self.superuser.pk, self.student.pk]),
            )

        # 3. Direct UserAdmin model/queryset protection blocks deleting last active admin
        fake_req = RequestFactory().post('/admin/users/user/')
        fake_req.user = self.admin_user
        with self.assertRaises(AdminAccountProtectionError):
            user_admin.delete_queryset(
                fake_req,
                User.objects.filter(pk__in=[self.superuser.pk, self.admin_user.pk]),
            )
        self.assertTrue(User.objects.filter(pk=self.superuser.pk).exists())
        self.assertTrue(User.objects.filter(pk=self.admin_user.pk).exists())

        # Check get_deleted_objects marks protection if all active admins targeted
        _, _, _, protected = user_admin.get_deleted_objects([self.superuser, self.admin_user], fake_req)
        self.assertTrue(protected)

        # 4. Bulk delete_selected of non-admin users works normally
        bulk_ok_resp = self.client.post(
            changelist_url,
            {
                'action': 'delete_selected',
                'post': 'yes',
                '_selected_action': [str(self.student.pk)],
            },
        )
        self.assertEqual(bulk_ok_resp.status_code, 302)
        self.assertFalse(User.objects.filter(pk=self.student.pk).exists())

        # 5. Single deletion of another active admin (without AuditLogs) succeeds while superuser remains
        other_del_resp = self.client.post(
            reverse('admin:users_user_delete', args=[self.admin_user.pk]),
            {'post': 'yes'},
        )
        self.assertEqual(other_del_resp.status_code, 302)
        self.assertFalse(User.objects.filter(pk=self.admin_user.pk).exists())
        self.assertTrue(User.objects.filter(pk=self.superuser.pk).exists())

        # 6. Deleting a user who already has immutable AuditLog entries is prevented cleanly (no 500 InternalError)
        AuditLog.objects.create(
            actor=self.faculty,
            action=AuditLog.AuditAction.LOGIN,
            target_model='User',
            target_object_id=str(self.faculty.pk),
            target_repr=str(self.faculty),
        )
        audit_del_get = self.client.get(reverse('admin:users_user_delete', args=[self.faculty.pk]))
        self.assertEqual(audit_del_get.status_code, 200)
        self.assertContains(audit_del_get, 'Cannot delete')
        audit_del_post = self.client.post(
            reverse('admin:users_user_delete', args=[self.faculty.pk]),
            {'post': 'yes'},
        )
        self.assertEqual(audit_del_post.status_code, 200)
        self.assertContains(audit_del_post, 'Cannot delete')
        self.assertTrue(User.objects.filter(pk=self.faculty.pk).exists())
        with self.assertRaises(AdminAccountProtectionError):
            user_admin.delete_model(fake_req, self.faculty)

        # 7. HTTP bulk self-deletion hits Django Admin perms_needed (403) directly when AuditLog is absent
        audit_free_admin = User.objects.create_user(
            username='b1_audit_free_adm',
            email='b1_audit_free_adm@college.edu',
            university_id='ADM-B1-NOAUD',
            password='AdminPass123!',
            role=User.Role.ADMIN,
            department=self.department,
            must_change_password=False,
        )
        deletable_student = User.objects.create_user(
            username='b1_del_stud_2',
            email='b1_del_stud_2@college.edu',
            university_id='1BI23AI099',
            password='StudentPass123!',
            role=User.Role.STUDENT,
            department=self.department,
            must_change_password=False,
        )
        clean_client = Client()
        with patch('apps.users.signals.log_audit_event'):
            clean_client.force_login(audit_free_admin)
        self.assertFalse(AuditLog.objects.filter(actor=audit_free_admin).exists())

        bulk_403_confirm = clean_client.post(
            changelist_url,
            {
                'action': 'delete_selected',
                '_selected_action': [str(audit_free_admin.pk), str(deletable_student.pk)],
            },
        )
        self.assertEqual(bulk_403_confirm.status_code, 200)
        self.assertContains(bulk_403_confirm, 'Cannot delete')

        bulk_403_resp = clean_client.post(
            changelist_url,
            {
                'action': 'delete_selected',
                'post': 'yes',
                '_selected_action': [str(audit_free_admin.pk), str(deletable_student.pk)],
            },
        )
        self.assertEqual(bulk_403_resp.status_code, 403)
        self.assertTrue(User.objects.filter(pk=audit_free_admin.pk).exists())
        self.assertTrue(User.objects.filter(pk=deletable_student.pk).exists())

        # 8. Indexed / multi-value action POST resolves actions[index] cleanly for delete_selected
        multi_action_resp = clean_client.post(
            changelist_url,
            {
                'index': '0',
                'action': ['delete_selected', ''],
                'post': 'yes',
                '_selected_action': [str(deletable_student.pk)],
            },
        )
        self.assertEqual(multi_action_resp.status_code, 302)
        self.assertFalse(User.objects.filter(pk=deletable_student.pk).exists())

        # 9. Malformed UUID in UserAdmin single-delete URL fails safely without 500
        malformed_del_url = reverse('admin:users_user_delete', args=['not-a-valid-uuid'])
        self.assertEqual(clean_client.get(malformed_del_url).status_code, 302)
        self.assertEqual(clean_client.post(malformed_del_url, {'post': 'yes'}).status_code, 302)

    def test_user_admin_select_across_and_invalid_action_indexes(self):
        changelist_url = reverse('admin:users_user_changelist')
        audit_free_admin = User.objects.create_user(
            username='sel_adm_1',
            email='sel_adm_1@college.edu',
            university_id='SEL-ADM-01',
            password='AdminPass123!',
            role=User.Role.ADMIN,
            department=self.department,
            must_change_password=False,
        )
        sel_adm_student = User.objects.create_user(
            username='sel_adm_stud',
            email='sel_adm_stud@college.edu',
            university_id='SEL-ADM-02',
            password='StudentPass123!',
            role=User.Role.STUDENT,
            department=self.department,
            must_change_password=False,
        )
        sel_aud_student = User.objects.create_user(
            username='sel_aud_stud',
            email='sel_aud_stud@college.edu',
            university_id='SEL-AUD-01',
            password='StudentPass123!',
            role=User.Role.STUDENT,
            department=self.department,
            must_change_password=False,
        )
        AuditLog.objects.create(
            actor=sel_aud_student,
            action=AuditLog.AuditAction.LOGIN,
            target_model='User',
            target_object_id=str(sel_aud_student.pk),
            target_repr=str(sel_aud_student),
        )
        sel_aud_clean = User.objects.create_user(
            username='sel_aud_clean',
            email='sel_aud_clean@college.edu',
            university_id='SEL-AUD-02',
            password='StudentPass123!',
            role=User.Role.STUDENT,
            department=self.department,
            must_change_password=False,
        )
        sel_del_1 = User.objects.create_user(
            username='sel_del_1',
            email='sel_del_1@college.edu',
            university_id='SEL-DEL-01',
            password='StudentPass123!',
            role=User.Role.STUDENT,
            department=self.department,
            must_change_password=False,
        )
        sel_del_2 = User.objects.create_user(
            username='sel_del_2',
            email='sel_del_2@college.edu',
            university_id='SEL-DEL-02',
            password='StudentPass123!',
            role=User.Role.STUDENT,
            department=self.department,
            must_change_password=False,
        )

        clean_client = Client()
        with patch('apps.users.signals.log_audit_event'):
            clean_client.force_login(audit_free_admin)

        # 1. select_across='1' with filtered queryset containing self blocks with 403 and deletes nobody
        self_across_resp = clean_client.post(
            f'{changelist_url}?q=SEL-ADM-',
            {
                'action': 'delete_selected',
                'select_across': '1',
                'post': 'yes',
                '_selected_action': [str(sel_adm_student.pk)],
            },
        )
        self.assertEqual(self_across_resp.status_code, 403)
        self.assertTrue(User.objects.filter(pk=audit_free_admin.pk).exists())
        self.assertTrue(User.objects.filter(pk=sel_adm_student.pk).exists())

        # 2. select_across='1' with AuditLog-referenced account in filtered queryset blocks cleanly
        audit_across_resp = clean_client.post(
            f'{changelist_url}?q=SEL-AUD-',
            {
                'action': 'delete_selected',
                'select_across': '1',
                'post': 'yes',
                '_selected_action': [str(sel_aud_clean.pk)],
            },
        )
        self.assertEqual(audit_across_resp.status_code, 200)
        self.assertContains(audit_across_resp, 'Cannot delete')
        self.assertTrue(User.objects.filter(pk=sel_aud_student.pk).exists())
        self.assertTrue(User.objects.filter(pk=sel_aud_clean.pk).exists())

        # 3. Direct UserAdmin.delete_queryset enforces last-active-admin protection on full filtered queryset
        user_admin = django_admin.site.get_model_admin(User)
        all_admins_req = RequestFactory().post(changelist_url)
        all_admins_req.user = self.superuser
        other_admin = User.objects.create_user(
            username='sel_other_adm',
            email='sel_other_adm@college.edu',
            university_id='ADM-SEL-99',
            password='AdminPass123!',
            role=User.Role.ADMIN,
            department=self.department,
            must_change_password=False,
        )
        # Deactivate self.admin_user and audit_free_admin so self.superuser and other_admin are the only active admins
        self.admin_user.is_active = False
        self.admin_user.save()
        audit_free_admin.is_active = False
        audit_free_admin.save()
        with self.assertRaises(AdminAccountProtectionError):
            user_admin.delete_queryset(
                all_admins_req,
                User.objects.filter(pk__in=[other_admin.pk, self.superuser.pk]),
            )
        self.assertTrue(User.objects.filter(pk=other_admin.pk).exists())
        self.assertTrue(User.objects.filter(pk=self.superuser.pk).exists())

        # 4. select_across='1' over deletable filtered users deletes all matching rows cleanly
        audit_free_admin.is_active = True
        audit_free_admin.save()
        del_across_resp = clean_client.post(
            f'{changelist_url}?q=SEL-DEL-',
            {
                'action': 'delete_selected',
                'select_across': '1',
                'post': 'yes',
                '_selected_action': [str(sel_del_1.pk)],
            },
        )
        self.assertEqual(del_across_resp.status_code, 302)
        self.assertFalse(User.objects.filter(pk=sel_del_1.pk).exists())
        self.assertFalse(User.objects.filter(pk=sel_del_2.pk).exists())

        # 5. Duplicate action parameters with invalid indexes (-1, 99, non-integer)
        #    cannot bypass protections and degrade cleanly without 500 errors
        idx_neg_prot = clean_client.post(
            changelist_url,
            {
                'index': '-1',
                'action': ['', 'delete_selected'],
                'post': 'yes',
                '_selected_action': [str(audit_free_admin.pk)],
            },
        )
        self.assertEqual(idx_neg_prot.status_code, 403)
        self.assertTrue(User.objects.filter(pk=audit_free_admin.pk).exists())

        idx_neg_empty = clean_client.post(
            changelist_url,
            {
                'index': '-1',
                'action': ['delete_selected', ''],
                'post': 'yes',
                '_selected_action': [str(sel_adm_student.pk)],
            },
        )
        self.assertEqual(idx_neg_empty.status_code, 302)
        self.assertTrue(User.objects.filter(pk=sel_adm_student.pk).exists())

        idx_oob = clean_client.post(
            changelist_url,
            {
                'index': '99',
                'action': ['delete_selected', ''],
                'post': 'yes',
                '_selected_action': [str(sel_adm_student.pk)],
            },
        )
        self.assertEqual(idx_oob.status_code, 302)
        self.assertTrue(User.objects.filter(pk=sel_adm_student.pk).exists())

        idx_non_int_prot = clean_client.post(
            changelist_url,
            {
                'index': 'not-an-int',
                'action': ['delete_selected', ''],
                'post': 'yes',
                '_selected_action': [str(audit_free_admin.pk)],
            },
        )
        self.assertEqual(idx_non_int_prot.status_code, 403)
        self.assertTrue(User.objects.filter(pk=audit_free_admin.pk).exists())

        idx_non_int_ok = clean_client.post(
            changelist_url,
            {
                'index': 'not-an-int',
                'action': ['delete_selected', ''],
                'post': 'yes',
                '_selected_action': [str(sel_adm_student.pk)],
            },
        )
        self.assertEqual(idx_non_int_ok.status_code, 302)
        self.assertFalse(User.objects.filter(pk=sel_adm_student.pk).exists())

    def test_user_admin_non_self_demotion_deactivation_and_sole_admin_rejection(self):
        # 1. With two active admins, non-self demotion and deactivation in UserAdmin succeed
        self.client.force_login(self.superuser)
        admin_edit_url = reverse('admin:users_user_change', args=[self.admin_user.pk])

        demote_ok = self.client.post(
            admin_edit_url,
            self._admin_change_payload(self.admin_user, role=User.Role.FACULTY),
        )
        self.assertEqual(demote_ok.status_code, 302)
        self.admin_user.refresh_from_db()
        self.assertEqual(self.admin_user.role, User.Role.FACULTY)

        self.admin_user.role = User.Role.ADMIN
        self.admin_user.save()

        deact_ok = self.client.post(
            admin_edit_url,
            self._admin_change_payload(self.admin_user, is_active=''),
        )
        self.assertEqual(deact_ok.status_code, 302)
        self.admin_user.refresh_from_db()
        self.assertFalse(self.admin_user.is_active)

        # 2. Only self.superuser remains active: non-self demotion/deactivation of sole active admin
        #    via DRLMSAdminUserChangeForm, UserAdmin.save_model, and get_admin_update_errors is rejected.
        form_demote = DRLMSAdminUserChangeForm(
            data=self._admin_change_payload(
                self.superuser,
                is_superuser='',
                role=User.Role.FACULTY,
            ),
            instance=self.superuser,
        )
        self.assertFalse(form_demote.is_valid())
        self.assertIn('role', form_demote.errors)

        form_deact = DRLMSAdminUserChangeForm(
            data=self._admin_change_payload(self.superuser, is_active=''),
            instance=self.superuser,
        )
        self.assertFalse(form_deact.is_valid())
        self.assertIn('is_active', form_deact.errors)

        non_self_errors = get_admin_update_errors(
            target_pk=self.superuser.pk,
            actor=self.faculty,
            next_is_active=False,
            next_role=User.Role.ADMIN,
            next_is_superuser=True,
        )
        self.assertEqual(non_self_errors[0][0], 'is_active')

        user_admin = django_admin.site.get_model_admin(User)
        req = RequestFactory().post('/admin/users/user/')
        req.user = User.objects.get(pk=self.superuser.pk)
        target_copy = User.objects.get(pk=self.superuser.pk)
        target_copy.role = User.Role.FACULTY
        target_copy.is_superuser = False
        with self.assertRaises(ValidationError):
            user_admin.save_model(req, target_copy, form_demote, change=True)
        self.superuser.refresh_from_db()
        self.assertTrue(self.superuser.is_superuser)
        self.assertEqual(self.superuser.role, User.Role.ADMIN)

    def test_forged_saveasnew_and_stale_superuser_promotion_check(self):
        # 1. Forged _saveasnew=1 with is_superuser='on' by non-superuser ADMIN cannot create a superuser
        self.client.force_login(self.admin_user)
        saveasnew_resp = self.client.post(
            reverse('admin:users_user_change', args=[self.student.pk]),
            {
                '_saveasnew': '1',
                'username': 'forged_saveasnew_user',
                'usable_password': 'true',
                'password1': 'NormalPass123!',
                'password2': 'NormalPass123!',
                'university_id': '1bi24ai088',
                'email': 'forged.saveasnew@college.edu',
                'first_name': 'Forged',
                'last_name': 'SaveAsNew',
                'role': User.Role.ADMIN,
                'department': str(self.department.pk),
                'phone_number': '',
                'must_change_password': 'on',
                'is_superuser': 'on',
            },
        )
        self.assertEqual(saveasnew_resp.status_code, 200)
        self.assertFalse(User.objects.filter(username='forged_saveasnew_user').exists())

        # 2. AdminUserUpdateView rechecks superuser status under lock if target was promoted concurrently
        target = User.objects.create_user(
            username='b1_promoted_target',
            email='b1_promoted_target@college.edu',
            university_id='STF-B1-99',
            password='Password123!',
            role=User.Role.FACULTY,
            department=self.department,
            must_change_password=False,
        )
        edit_url = reverse('users:user_edit', args=[target.pk])
        orig_form_valid = AdminUserUpdateView.form_valid

        def promote_before_save(view_self, form):
            User.objects.filter(pk=target.pk).update(is_superuser=True, role=User.Role.ADMIN, is_staff=True)
            return orig_form_valid(view_self, form)

        with patch.object(AdminUserUpdateView, 'form_valid', promote_before_save):
            resp = self.client.post(
                edit_url,
                {
                    'university_id': target.university_id,
                    'email': target.email,
                    'first_name': 'UpdatedBeforeCheck',
                    'last_name': target.last_name,
                    'role': User.Role.FACULTY,
                    'department': str(self.department.pk),
                    'phone_number': '',
                    'must_change_password': False,
                    'is_active': True,
                },
            )
        self.assertEqual(resp.status_code, 403)
        target.refresh_from_db()
        self.assertTrue(target.is_superuser)
        self.assertEqual(target.role, User.Role.ADMIN)

        # 3. Direct UserAdmin.save_model rechecks superuser state under lock for stale objects
        direct_target = User.objects.create_user(
            username='b1_direct_promoted',
            email='b1_direct_promoted@college.edu',
            university_id='STF-B1-100',
            password='Password123!',
            first_name='DirectInitial',
            last_name='Target',
            role=User.Role.ADMIN,
            department=self.department,
            must_change_password=False,
        )
        stale_obj = User.objects.get(pk=direct_target.pk)
        User.objects.filter(pk=direct_target.pk).update(is_superuser=True, is_staff=True)
        stale_obj.first_name = 'StaleSaveModel'
        stale_obj.is_superuser = False
        user_admin = django_admin.site.get_model_admin(User)
        req = RequestFactory().post(reverse('admin:users_user_change', args=[direct_target.pk]))
        req.user = self.admin_user
        with self.assertRaises(PermissionDenied):
            user_admin.save_model(req, stale_obj, form=None, change=True)
        direct_target.refresh_from_db()
        self.assertTrue(direct_target.is_superuser)
        self.assertEqual(direct_target.first_name, 'DirectInitial')

    def test_concurrently_demoted_actor_blocked_from_creating_or_preserving_admin(self):
        # 1. get_admin_update_errors rejects deactivated/demoted actor even on active-admin updates
        self.admin_user.role = User.Role.FACULTY
        self.admin_user.save()
        stale_actor = User(
            pk=self.admin_user.pk,
            role=User.Role.ADMIN,
            is_active=True,
            is_superuser=False,
        )
        demoted_errors = get_admin_update_errors(
            target_pk=self.student.pk,
            actor=stale_actor,
            next_is_active=True,
            next_role=User.Role.ADMIN,
            next_is_superuser=False,
        )
        self.assertEqual(len(demoted_errors), 1)
        self.assertIsNone(demoted_errors[0][0])

        self.admin_user.role = User.Role.ADMIN
        self.admin_user.save()

        # 2. AdminUserCreateView blocks user creation when actor loses admin status before form_valid lock
        self.client.force_login(self.admin_user)
        orig_create_valid = AdminUserCreateView.form_valid

        def demote_before_create(view_self, form):
            User.objects.filter(pk=self.admin_user.pk).update(role=User.Role.FACULTY, is_staff=False)
            return orig_create_valid(view_self, form)

        with patch.object(AdminUserCreateView, 'form_valid', demote_before_create):
            create_resp = self.client.post(
                reverse('users:user_create'),
                {
                    'university_id': 'ADM-B1-NEW',
                    'username': 'b1_demoted_creator',
                    'email': 'demoted.creator@college.edu',
                    'first_name': 'Blocked',
                    'last_name': 'Create',
                    'role': User.Role.ADMIN,
                    'department': str(self.department.pk),
                    'phone_number': '',
                    'must_change_password': False,
                    'is_active': True,
                    'password1': 'TempSecurePass99!',
                    'password2': 'TempSecurePass99!',
                },
            )
        self.assertEqual(create_resp.status_code, 403)
        self.assertFalse(User.objects.filter(username='b1_demoted_creator').exists())

        # Restore admin status and verify UserAdmin add_view also rejects concurrently demoted actor
        User.objects.filter(pk=self.admin_user.pk).update(role=User.Role.ADMIN, is_staff=True)
        user_admin_cls = type(django_admin.site.get_model_admin(User))
        orig_save_model = user_admin_cls.save_model

        def demote_before_admin_save(ma_self, request, obj, form, change):
            User.objects.filter(pk=self.admin_user.pk).update(is_active=False)
            return orig_save_model(ma_self, request, obj, form, change)

        with patch.object(user_admin_cls, 'save_model', demote_before_admin_save):
            add_resp = self.client.post(
                reverse('admin:users_user_add'),
                {
                    'username': 'b1_demoted_admin_add',
                    'usable_password': 'true',
                    'password1': 'NormalPass123!',
                    'password2': 'NormalPass123!',
                    'university_id': '1bi24ai077',
                    'email': 'demoted.admin.add@college.edu',
                    'first_name': 'Blocked',
                    'last_name': 'AdminAdd',
                    'role': User.Role.ADMIN,
                    'department': str(self.department.pk),
                    'phone_number': '',
                    'must_change_password': 'on',
                },
            )
        self.assertEqual(add_resp.status_code, 403)
        self.assertFalse(User.objects.filter(username='b1_demoted_admin_add').exists())

        # 3. Restore admin and verify AdminUserUpdateView & UserAdmin block promoting a user to ADMIN
        #    when actor was concurrently demoted before lock acquisition
        User.objects.filter(pk=self.admin_user.pk).update(is_active=True, role=User.Role.ADMIN, is_staff=True)
        orig_update_valid = AdminUserUpdateView.form_valid

        def demote_before_update(view_self, form):
            User.objects.filter(pk=self.admin_user.pk).update(role=User.Role.STUDENT, is_staff=False)
            return orig_update_valid(view_self, form)

        with patch.object(AdminUserUpdateView, 'form_valid', demote_before_update):
            upd_resp = self.client.post(
                reverse('users:user_edit', args=[self.student.pk]),
                {
                    'university_id': self.student.university_id,
                    'email': self.student.email,
                    'first_name': self.student.first_name,
                    'last_name': self.student.last_name,
                    'role': User.Role.ADMIN,
                    'department': str(self.department.pk),
                    'phone_number': '',
                    'must_change_password': False,
                    'is_active': True,
                },
            )
        self.assertEqual(upd_resp.status_code, 200)
        self.student.refresh_from_db()
        self.assertEqual(self.student.role, User.Role.STUDENT)

        User.objects.filter(pk=self.admin_user.pk).update(role=User.Role.ADMIN, is_staff=True, is_active=True)
        orig_changeform = user_admin_cls.changeform_view

        def demote_before_admin_change(ma_self, request, object_id=None, form_url='', extra_context=None):
            User.objects.filter(pk=self.admin_user.pk).update(role=User.Role.FACULTY, is_staff=False)
            return orig_changeform(ma_self, request, object_id, form_url, extra_context)

        with patch.object(user_admin_cls, 'changeform_view', demote_before_admin_change):
            admin_upd_resp = self.client.post(
                reverse('admin:users_user_change', args=[self.student.pk]),
                self._admin_change_payload(
                    self.student,
                    is_superuser=None,
                    role=User.Role.ADMIN,
                ),
            )
        self.assertEqual(admin_upd_resp.status_code, 200)
        self.student.refresh_from_db()
        self.assertEqual(self.student.role, User.Role.STUDENT)

    def test_lab_incharge_denied_user_admin_even_with_explicit_model_permissions(self):
        self._grant_user_model_permissions(self.incharge)
        self.assertTrue(self.incharge.is_staff)
        self.assertTrue(self.incharge.has_perm('users.view_user'))
        self.assertTrue(self.incharge.has_perm('users.change_user'))
        self.assertTrue(self.incharge.has_perm('users.add_user'))
        self.assertTrue(self.incharge.has_perm('users.delete_user'))

        self.client.force_login(self.incharge)
        admin_index = self.client.get(reverse('admin:index'))
        self.assertEqual(admin_index.status_code, 200)
        self.assertNotContains(admin_index, reverse('admin:users_user_changelist'))

        for url in [
            reverse('admin:users_user_changelist'),
            reverse('admin:users_user_add'),
            reverse('admin:users_user_change', args=[self.student.pk]),
            reverse('admin:users_user_delete', args=[self.student.pk]),
            reverse('admin:users_user_history', args=[self.student.pk]),
            reverse('admin:auth_user_password_change', args=[self.student.pk]),
        ]:
            self.assertEqual(self.client.get(url).status_code, 403, url)

        self.assertEqual(
            self.client.post(
                reverse('admin:users_user_changelist'),
                {'action': 'delete_selected', 'post': 'yes', '_selected_action': [str(self.student.pk)]},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                reverse('admin:users_user_delete', args=[self.student.pk]),
                {'post': 'yes'},
            ).status_code,
            403,
        )
        self.assertTrue(User.objects.filter(pk=self.student.pk).exists())
        self.assertEqual(
            self.client.post(
                reverse('admin:users_user_change', args=[self.student.pk]),
                self._admin_change_payload(self.student, is_superuser=None, first_name='NoAccess'),
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                reverse('admin:users_user_add'),
                {'username': 'incharge_no_add'},
            ).status_code,
            403,
        )

    def test_non_superuser_admin_restrictions_and_normal_management_in_user_admin(self):
        self.client.force_login(self.admin_user)
        user_admin = django_admin.site.get_model_admin(User)
        req = RequestFactory().get('/admin/users/user/')
        req.user = self.admin_user
        self.assertFalse(user_admin.has_view_permission(req, self.superuser))
        self.assertFalse(user_admin.has_change_permission(req, self.superuser))
        self.assertFalse(user_admin.has_delete_permission(req, self.superuser))

        # 1. Superuser accounts are hidden in changelist and protected from change/delete/password reset
        list_resp = self.client.get(reverse('admin:users_user_changelist'))
        self.assertEqual(list_resp.status_code, 200)
        self.assertNotContains(list_resp, self.superuser.university_id)
        self.assertContains(list_resp, self.student.university_id)

        super_change_resp = self.client.post(
            reverse('admin:users_user_change', args=[self.superuser.pk]),
            self._admin_change_payload(self.superuser, first_name='Hacked'),
        )
        self.assertEqual(super_change_resp.status_code, 302)
        self.superuser.refresh_from_db()
        self.assertEqual(self.superuser.first_name, 'Super')

        super_del_resp = self.client.post(
            reverse('admin:users_user_delete', args=[self.superuser.pk]),
            {'post': 'yes'},
        )
        self.assertEqual(super_del_resp.status_code, 302)
        self.assertTrue(User.objects.filter(pk=self.superuser.pk).exists())

        super_pw_resp = self.client.get(
            reverse('admin:auth_user_password_change', args=[self.superuser.pk])
        )
        self.assertEqual(super_pw_resp.status_code, 404)

        # 2. Privilege escalation (is_superuser, groups, user_permissions) is readonly and rejected on forged POST
        self_get = self.client.get(reverse('admin:users_user_change', args=[self.admin_user.pk]))
        self.assertEqual(self_get.status_code, 200)
        admin_form = self_get.context['adminform'].form
        self.assertNotIn('is_superuser', admin_form.fields)
        self.assertNotIn('groups', admin_form.fields)
        self.assertNotIn('user_permissions', admin_form.fields)

        escalate_add = self.client.post(
            reverse('admin:users_user_add'),
            {
                'username': 'b1_forged_super',
                'usable_password': 'true',
                'password1': 'NormalPass123!',
                'password2': 'NormalPass123!',
                'university_id': '1bi24ai054',
                'email': 'Forged.Super@College.Edu',
                'first_name': 'Forged',
                'last_name': 'Super',
                'role': User.Role.ADMIN,
                'department': str(self.department.pk),
                'phone_number': '',
                'must_change_password': 'on',
                'is_superuser': 'on',
            },
        )
        self.assertEqual(escalate_add.status_code, 200)
        self.assertFalse(User.objects.filter(username='b1_forged_super').exists())

        escalate_self = self.client.post(
            reverse('admin:users_user_change', args=[self.admin_user.pk]),
            self._admin_change_payload(self.admin_user, is_superuser='on'),
        )
        self.assertEqual(escalate_self.status_code, 200)
        self.admin_user.refresh_from_db()
        self.assertFalse(self.admin_user.is_superuser)

        group = Group.objects.create(name='EscalationTestGroup')
        perm = Permission.objects.filter(content_type__app_label='users', content_type__model='user').first()
        escalate_group = self.client.post(
            reverse('admin:users_user_change', args=[self.student.pk]),
            self._admin_change_payload(
                self.student,
                is_superuser=None,
                groups=[str(group.pk)],
                user_permissions=[str(perm.pk)],
            ),
        )
        self.assertEqual(escalate_group.status_code, 200)
        self.student.refresh_from_db()
        self.assertEqual(self.student.groups.count(), 0)
        self.assertEqual(self.student.user_permissions.count(), 0)

        # 3. Normal authorized non-superuser ADMIN user management (create, update, delete) works cleanly
        add_resp = self.client.post(
            reverse('admin:users_user_add'),
            {
                'username': 'b1_normal_created',
                'usable_password': 'true',
                'password1': 'NormalPass123!',
                'password2': 'NormalPass123!',
                'university_id': '1bi24ai055',
                'email': 'Normal.Created@College.Edu',
                'first_name': 'Normal',
                'last_name': 'Student',
                'role': User.Role.STUDENT,
                'department': str(self.department.pk),
                'phone_number': '',
                'must_change_password': 'on',
            },
        )
        self.assertEqual(add_resp.status_code, 302)
        created = User.objects.get(username='b1_normal_created')
        self.assertFalse(created.is_superuser)

        edit_resp = self.client.post(
            reverse('admin:users_user_change', args=[self.student.pk]),
            self._admin_change_payload(
                self.student,
                is_superuser=None,
                first_name='UpdatedByAdmin',
            ),
        )
        self.assertEqual(edit_resp.status_code, 302)
        self.student.refresh_from_db()
        self.assertEqual(self.student.first_name, 'UpdatedByAdmin')

        del_resp = self.client.post(
            reverse('admin:users_user_delete', args=[created.pk]),
            {'post': 'yes'},
        )
        self.assertEqual(del_resp.status_code, 302)
        self.assertFalse(User.objects.filter(pk=created.pk).exists())


class UserAdminConcurrencyTests(TransactionTestCase):
    def _create_superusers(self):
        dept = Department.objects.create(name='Computer Science', code='CSE')
        s1 = User.objects.create_superuser(
            username='ua_conc_sup1',
            email='ua_conc_sup1@college.edu',
            university_id='SUP-CONC-01',
            password='SuperPass123!',
            first_name='Super1',
            last_name='Conc',
            department=dept,
        )
        s2 = User.objects.create_superuser(
            username='ua_conc_sup2',
            email='ua_conc_sup2@college.edu',
            university_id='SUP-CONC-02',
            password='SuperPass123!',
            first_name='Super2',
            last_name='Conc',
            department=dept,
        )
        return dept, s1, s2

    def _change_payload(self, dept, target: User, **overrides):
        data = {
            'username': target.username,
            'university_id': target.university_id,
            'email': target.email,
            'first_name': target.first_name,
            'last_name': target.last_name,
            'role': target.role,
            'department': str(dept.pk),
            'phone_number': '',
            'date_joined_0': target.date_joined.strftime('%Y-%m-%d'),
            'date_joined_1': target.date_joined.strftime('%H:%M:%S'),
            'is_staff': 'on' if target.is_staff else '',
            'is_active': 'on' if target.is_active else '',
            'is_superuser': 'on' if target.is_superuser else '',
            'must_change_password': 'on' if target.must_change_password else '',
        }
        data.update(overrides)
        return data

    def test_concurrent_mutual_demotions_and_deactivations_in_user_admin(self):
        dept, sup1, sup2 = self._create_superusers()
        user_admin_cls = type(django_admin.site.get_model_admin(User))
        orig_changeform = user_admin_cls.changeform_view

        # 1. Mutual concurrent demotion in UserAdmin
        barrier = threading.Barrier(2)
        outcomes = []
        lock = threading.Lock()

        def sync_changeform(ma_self, request, object_id=None, form_url='', extra_context=None):
            barrier.wait(timeout=5)
            return orig_changeform(ma_self, request, object_id, form_url, extra_context)

        def worker(actor, target, *, role, is_superuser, is_active, result_list):
            try:
                client = Client()
                client.force_login(actor)
                resp = client.post(
                    reverse('admin:users_user_change', args=[target.pk]),
                    self._change_payload(
                        dept,
                        target,
                        role=role,
                        is_superuser='on' if is_superuser else '',
                        is_active='on' if is_active else '',
                    ),
                )
                with lock:
                    result_list.append((actor.pk, resp.status_code))
            except Exception as exc:
                with lock:
                    result_list.append((actor.pk, f'error:{type(exc).__name__}:{exc}'))
            finally:
                connections.close_all()

        with patch.object(user_admin_cls, 'changeform_view', sync_changeform):
            t1 = threading.Thread(
                target=worker,
                args=(sup1, sup2),
                kwargs={'role': User.Role.FACULTY, 'is_superuser': False, 'is_active': True, 'result_list': outcomes},
            )
            t2 = threading.Thread(
                target=worker,
                args=(sup2, sup1),
                kwargs={'role': User.Role.FACULTY, 'is_superuser': False, 'is_active': True, 'result_list': outcomes},
            )
            t1.start()
            t2.start()
            t1.join(timeout=15)
            t2.join(timeout=15)

        self.assertEqual(sorted(code for _, code in outcomes), [200, 302], outcomes)
        active_admins = User.objects.filter(is_active=True).filter(
            Q(is_superuser=True) | Q(role=User.Role.ADMIN)
        )
        self.assertEqual(active_admins.count(), 1)

        # 2. Restore both superusers and verify concurrent mutual deactivation in UserAdmin
        sup1.is_superuser = True
        sup1.role = User.Role.ADMIN
        sup1.is_active = True
        sup1.save()
        sup2.is_superuser = True
        sup2.role = User.Role.ADMIN
        sup2.is_active = True
        sup2.save()

        barrier2 = threading.Barrier(2)
        outcomes2 = []

        def sync_changeform_2(ma_self, request, object_id=None, form_url='', extra_context=None):
            barrier2.wait(timeout=5)
            return orig_changeform(ma_self, request, object_id, form_url, extra_context)

        with patch.object(user_admin_cls, 'changeform_view', sync_changeform_2):
            t3 = threading.Thread(
                target=worker,
                args=(sup1, sup2),
                kwargs={'role': User.Role.ADMIN, 'is_superuser': True, 'is_active': False, 'result_list': outcomes2},
            )
            t4 = threading.Thread(
                target=worker,
                args=(sup2, sup1),
                kwargs={'role': User.Role.ADMIN, 'is_superuser': True, 'is_active': False, 'result_list': outcomes2},
            )
            t3.start()
            t4.start()
            t3.join(timeout=15)
            t4.join(timeout=15)

        self.assertEqual(sorted(code for _, code in outcomes2), [200, 302], outcomes2)
        self.assertEqual(active_admins.count(), 1)

    def test_concurrent_single_delete_and_demote_preserve_one_active_admin(self):
        dept = Department.objects.create(name='Information Science', code='ISE')
        admin_actor = User.objects.create_user(
            username='ua_del_actor',
            email='ua_del_actor@college.edu',
            university_id='ADM-DEL-01',
            password='AdminPass123!',
            first_name='Actor',
            last_name='Admin',
            role=User.Role.ADMIN,
            department=dept,
            must_change_password=False,
        )
        admin_target = User.objects.create_user(
            username='ua_del_target',
            email='ua_del_target@college.edu',
            university_id='ADM-DEL-02',
            password='AdminPass123!',
            first_name='Target',
            last_name='Admin',
            role=User.Role.ADMIN,
            department=dept,
            must_change_password=False,
        )
        user_admin_cls = type(django_admin.site.get_model_admin(User))
        orig_delete_view = user_admin_cls._handle_delete_view
        orig_changeform = user_admin_cls.changeform_view

        barrier = threading.Barrier(2)
        outcomes = {}
        lock = threading.Lock()

        def sync_delete_view(ma_self, request, object_id, extra_context=None):
            barrier.wait(timeout=5)
            return orig_delete_view(ma_self, request, object_id, extra_context)

        def sync_changeform(ma_self, request, object_id=None, form_url='', extra_context=None):
            barrier.wait(timeout=5)
            return orig_changeform(ma_self, request, object_id, form_url, extra_context)

        def delete_worker():
            try:
                client = Client()
                client.force_login(admin_actor)
                resp = client.post(
                    reverse('admin:users_user_delete', args=[admin_target.pk]),
                    {'post': 'yes'},
                )
                with lock:
                    outcomes['delete'] = resp.status_code
            except Exception as exc:
                with lock:
                    outcomes['delete'] = f'error:{type(exc).__name__}:{exc}'
            finally:
                connections.close_all()

        def demote_worker():
            try:
                client = Client()
                client.force_login(admin_actor)
                payload = self._change_payload(
                    dept,
                    admin_actor,
                    role=User.Role.FACULTY,
                    is_active='on',
                )
                payload.pop('is_superuser', None)
                resp = client.post(
                    reverse('admin:users_user_change', args=[admin_actor.pk]),
                    payload,
                )
                with lock:
                    outcomes['demote'] = resp.status_code
            except Exception as exc:
                with lock:
                    outcomes['demote'] = f'error:{type(exc).__name__}:{exc}'
            finally:
                connections.close_all()

        with (
            patch.object(user_admin_cls, '_handle_delete_view', sync_delete_view),
            patch.object(user_admin_cls, 'changeform_view', sync_changeform),
        ):
            t1 = threading.Thread(target=delete_worker)
            t2 = threading.Thread(target=demote_worker)
            t1.start()
            t2.start()
            t1.join(timeout=15)
            t2.join(timeout=15)

        self.assertEqual(outcomes.get('delete'), 302, outcomes)
        self.assertIn(outcomes.get('demote'), (200, 302), outcomes)
        remaining = User.objects.filter(is_active=True).filter(
            Q(is_superuser=True) | Q(role=User.Role.ADMIN)
        )
        self.assertEqual(remaining.count(), 1)
        admin_actor.refresh_from_db()
        target_exists = User.objects.filter(pk=admin_target.pk).exists()
        self.assertNotEqual(admin_actor.role == User.Role.ADMIN, target_exists)

    def test_concurrent_bulk_delete_selected_and_demote_preserve_one_active_admin(self):
        dept = Department.objects.create(name='Mechanical Engineering', code='MECH')
        admin_actor = User.objects.create_user(
            username='ua_bulk_actor',
            email='ua_bulk_actor@college.edu',
            university_id='ADM-BLK-01',
            password='AdminPass123!',
            first_name='BulkActor',
            last_name='Admin',
            role=User.Role.ADMIN,
            department=dept,
            must_change_password=False,
        )
        admin_target = User.objects.create_user(
            username='ua_bulk_target',
            email='ua_bulk_target@college.edu',
            university_id='ADM-BLK-02',
            password='AdminPass123!',
            first_name='BulkTarget',
            last_name='Admin',
            role=User.Role.ADMIN,
            department=dept,
            must_change_password=False,
        )
        user_admin_cls = type(django_admin.site.get_model_admin(User))
        orig_response_action = user_admin_cls.response_action
        orig_form_valid = AdminUserUpdateView.form_valid

        barrier = threading.Barrier(2)
        outcomes = {}
        lock = threading.Lock()

        def sync_response_action(ma_self, request, queryset):
            barrier.wait(timeout=5)
            return orig_response_action(ma_self, request, queryset)

        def sync_form_valid(view_self, form):
            barrier.wait(timeout=5)
            return orig_form_valid(view_self, form)

        def bulk_worker():
            try:
                client = Client()
                client.force_login(admin_actor)
                resp = client.post(
                    reverse('admin:users_user_changelist'),
                    {
                        'action': 'delete_selected',
                        'post': 'yes',
                        '_selected_action': [str(admin_target.pk)],
                    },
                )
                with lock:
                    outcomes['bulk'] = resp.status_code
            except Exception as exc:
                with lock:
                    outcomes['bulk'] = f'error:{type(exc).__name__}:{exc}'
            finally:
                connections.close_all()

        def update_view_demote_worker():
            try:
                client = Client()
                client.force_login(admin_actor)
                resp = client.post(
                    reverse('users:user_edit', args=[admin_actor.pk]),
                    {
                        'university_id': admin_actor.university_id,
                        'email': admin_actor.email,
                        'first_name': admin_actor.first_name,
                        'last_name': admin_actor.last_name,
                        'role': User.Role.FACULTY,
                        'department': str(dept.pk),
                        'phone_number': '9876543210',
                        'must_change_password': False,
                        'is_active': True,
                    },
                )
                with lock:
                    outcomes['demote'] = resp.status_code
            except Exception as exc:
                with lock:
                    outcomes['demote'] = f'error:{type(exc).__name__}:{exc}'
            finally:
                connections.close_all()

        with (
            patch.object(user_admin_cls, 'response_action', sync_response_action),
            patch.object(AdminUserUpdateView, 'form_valid', sync_form_valid),
        ):
            t1 = threading.Thread(target=bulk_worker)
            t2 = threading.Thread(target=update_view_demote_worker)
            t1.start()
            t2.start()
            t1.join(timeout=15)
            t2.join(timeout=15)

        self.assertEqual(outcomes.get('bulk'), 302, outcomes)
        self.assertIn(outcomes.get('demote'), (200, 302), outcomes)
        remaining = User.objects.filter(is_active=True).filter(
            Q(is_superuser=True) | Q(role=User.Role.ADMIN)
        )
        self.assertEqual(remaining.count(), 1)
        admin_actor.refresh_from_db()
        target_exists = User.objects.filter(pk=admin_target.pk).exists()
        self.assertNotEqual(admin_actor.role == User.Role.ADMIN, target_exists)

    def test_concurrent_user_admin_self_demotions_allow_only_one(self):
        dept, sup1, sup2 = self._create_superusers()
        user_admin_cls = type(django_admin.site.get_model_admin(User))
        orig_changeform = user_admin_cls.changeform_view

        barrier = threading.Barrier(2)
        outcomes = []
        lock = threading.Lock()

        def sync_changeform(ma_self, request, object_id=None, form_url='', extra_context=None):
            barrier.wait(timeout=5)
            return orig_changeform(ma_self, request, object_id, form_url, extra_context)

        def self_demote_worker(account):
            try:
                client = Client()
                client.force_login(account)
                resp = client.post(
                    reverse('admin:users_user_change', args=[account.pk]),
                    self._change_payload(
                        dept,
                        account,
                        role=User.Role.FACULTY,
                        is_superuser='',
                        is_active='on',
                    ),
                )
                with lock:
                    outcomes.append((account.pk, resp.status_code))
            except Exception as exc:
                with lock:
                    outcomes.append((account.pk, f'error:{type(exc).__name__}:{exc}'))
            finally:
                connections.close_all()

        with patch.object(user_admin_cls, 'changeform_view', sync_changeform):
            t1 = threading.Thread(target=self_demote_worker, args=(sup1,))
            t2 = threading.Thread(target=self_demote_worker, args=(sup2,))
            t1.start()
            t2.start()
            t1.join(timeout=15)
            t2.join(timeout=15)

        self.assertEqual(sorted(code for _, code in outcomes), [200, 302], outcomes)
        remaining = User.objects.filter(is_active=True).filter(
            Q(is_superuser=True) | Q(role=User.Role.ADMIN)
        )
        self.assertEqual(remaining.count(), 1)
        sup1.refresh_from_db()
        sup2.refresh_from_db()
        self.assertEqual(sorted([sup1.role, sup2.role]), [User.Role.ADMIN, User.Role.FACULTY])

    def test_concurrent_indexed_multi_value_delete_selected_preserves_one_active_admin(self):
        dept = Department.objects.create(name='Civil Engineering', code='CIV')
        admin_actor = User.objects.create_user(
            username='ua_idx_actor',
            email='ua_idx_actor@college.edu',
            university_id='ADM-IDX-01',
            password='AdminPass123!',
            first_name='IdxActor',
            last_name='Admin',
            role=User.Role.ADMIN,
            department=dept,
            must_change_password=False,
        )
        admin_target = User.objects.create_user(
            username='ua_idx_target',
            email='ua_idx_target@college.edu',
            university_id='ADM-IDX-02',
            password='AdminPass123!',
            first_name='IdxTarget',
            last_name='Admin',
            role=User.Role.ADMIN,
            department=dept,
            must_change_password=False,
        )
        user_admin_cls = type(django_admin.site.get_model_admin(User))
        orig_response_action = user_admin_cls.response_action
        orig_form_valid = AdminUserUpdateView.form_valid

        barrier = threading.Barrier(2)
        outcomes = {}
        lock = threading.Lock()

        def sync_response_action(ma_self, request, queryset):
            barrier.wait(timeout=5)
            return orig_response_action(ma_self, request, queryset)

        def sync_form_valid(view_self, form):
            barrier.wait(timeout=5)
            return orig_form_valid(view_self, form)

        def indexed_bulk_worker():
            try:
                client = Client()
                client.force_login(admin_actor)
                resp = client.post(
                    reverse('admin:users_user_changelist'),
                    {
                        'index': '0',
                        'action': ['delete_selected', ''],
                        'post': 'yes',
                        '_selected_action': [str(admin_target.pk)],
                    },
                )
                with lock:
                    outcomes['bulk'] = resp.status_code
            except Exception as exc:
                with lock:
                    outcomes['bulk'] = f'error:{type(exc).__name__}:{exc}'
            finally:
                connections.close_all()

        def update_view_demote_worker():
            try:
                client = Client()
                client.force_login(admin_actor)
                resp = client.post(
                    reverse('users:user_edit', args=[admin_actor.pk]),
                    {
                        'university_id': admin_actor.university_id,
                        'email': admin_actor.email,
                        'first_name': admin_actor.first_name,
                        'last_name': admin_actor.last_name,
                        'role': User.Role.FACULTY,
                        'department': str(dept.pk),
                        'phone_number': '9876543210',
                        'must_change_password': False,
                        'is_active': True,
                    },
                )
                with lock:
                    outcomes['demote'] = resp.status_code
            except Exception as exc:
                with lock:
                    outcomes['demote'] = f'error:{type(exc).__name__}:{exc}'
            finally:
                connections.close_all()

        with (
            patch.object(user_admin_cls, 'response_action', sync_response_action),
            patch.object(AdminUserUpdateView, 'form_valid', sync_form_valid),
        ):
            t1 = threading.Thread(target=indexed_bulk_worker)
            t2 = threading.Thread(target=update_view_demote_worker)
            t1.start()
            t2.start()
            t1.join(timeout=15)
            t2.join(timeout=15)

        self.assertEqual(outcomes.get('bulk'), 302, outcomes)
        self.assertIn(outcomes.get('demote'), (200, 302), outcomes)
        remaining = User.objects.filter(is_active=True).filter(
            Q(is_superuser=True) | Q(role=User.Role.ADMIN)
        )
        self.assertEqual(remaining.count(), 1)
        admin_actor.refresh_from_db()
        target_exists = User.objects.filter(pk=admin_target.pk).exists()
        self.assertNotEqual(admin_actor.role == User.Role.ADMIN, target_exists)

    def test_concurrent_auditlog_insertion_and_non_admin_user_deletion(self):
        dept = Department.objects.create(name='Chemical Engineering', code='CHE')
        admin_actor = User.objects.create_user(
            username='ua_aud_admin',
            email='ua_aud_admin@college.edu',
            university_id='ADM-AUD-01',
            password='AdminPass123!',
            role=User.Role.ADMIN,
            department=dept,
            must_change_password=False,
        )
        target_student = User.objects.create_user(
            username='ua_aud_student',
            email='ua_aud_student@college.edu',
            university_id='1BI23CH001',
            password='StudentPass123!',
            role=User.Role.STUDENT,
            department=dept,
            must_change_password=False,
        )
        user_admin_cls = type(django_admin.site.get_model_admin(User))
        orig_handle_delete = user_admin_cls._handle_delete_view

        barrier = threading.Barrier(2)
        outcomes = {}
        lock = threading.Lock()

        def sync_handle_delete(ma_self, request, object_id, extra_context=None):
            barrier.wait(timeout=5)
            return orig_handle_delete(ma_self, request, object_id, extra_context)

        def delete_worker():
            try:
                client = Client()
                client.force_login(admin_actor)
                resp = client.post(
                    reverse('admin:users_user_delete', args=[target_student.pk]),
                    {'post': 'yes'},
                )
                with lock:
                    outcomes['delete'] = (resp.status_code, resp.content.decode('utf-8', errors='ignore'))
            except Exception as exc:
                with lock:
                    outcomes['delete'] = (f'error:{type(exc).__name__}:{exc}', '')
            finally:
                connections.close_all()

        def audit_worker():
            try:
                with transaction.atomic():
                    barrier.wait(timeout=5)
                    log_audit_event(
                        actor=target_student,
                        action=AuditLog.AuditAction.LOGIN,
                        target=target_student,
                    )
                with lock:
                    outcomes['audit'] = 'committed'
            except IntegrityError as exc:
                with lock:
                    outcomes['audit'] = f'fk_aborted:{exc}'
            except Exception as exc:
                with lock:
                    outcomes['audit'] = f'error:{type(exc).__name__}:{exc}'
            finally:
                connections.close_all()

        with patch.object(user_admin_cls, '_handle_delete_view', sync_handle_delete):
            t1 = threading.Thread(target=delete_worker)
            t2 = threading.Thread(target=audit_worker)
            t1.start()
            t2.start()
            t1.join(timeout=15)
            t2.join(timeout=15)

        del_status, del_body = outcomes.get('delete', (None, ''))
        audit_state = str(outcomes.get('audit', ''))
        self.assertIn(del_status, (200, 302), outcomes)
        self.assertFalse(audit_state.startswith('error:'), outcomes)
        user_exists = User.objects.filter(pk=target_student.pk).exists()
        audit_exists = AuditLog.objects.filter(actor_id=target_student.pk).exists()
        self.assertEqual(user_exists, audit_exists, outcomes)
        if audit_state == 'committed':
            self.assertTrue(user_exists)
            if del_status == 200:
                self.assertIn('Cannot delete', del_body)

        # 2. Separate thread commits AuditLog right before validate_admin_account_deletion runs
        target_student_2 = User.objects.create_user(
            username='ua_aud_student_2',
            email='ua_aud_student_2@college.edu',
            university_id='1BI23CH002',
            password='StudentPass123!',
            role=User.Role.STUDENT,
            department=dept,
            must_change_password=False,
        )
        user_admin = django_admin.site.get_model_admin(User)
        committed_event = threading.Event()
        direct_outcomes = {}

        def direct_delete_worker():
            try:
                committed_event.wait(timeout=5)
                req = RequestFactory().post('/admin/users/user/')
                req.user = admin_actor
                try:
                    user_admin.delete_model(req, target_student_2)
                    direct_outcomes['delete'] = 'deleted'
                except AdminAccountProtectionError as exc:
                    direct_outcomes['delete'] = f'protected:{exc.message}'
            except Exception as exc:
                direct_outcomes['delete'] = f'error:{type(exc).__name__}:{exc}'
            finally:
                connections.close_all()

        def direct_audit_worker():
            try:
                with transaction.atomic():
                    log_audit_event(
                        actor=target_student_2,
                        action=AuditLog.AuditAction.LOGIN,
                        target=target_student_2,
                    )
                direct_outcomes['audit'] = 'committed'
            except Exception as exc:
                direct_outcomes['audit'] = f'error:{type(exc).__name__}:{exc}'
            finally:
                committed_event.set()
                connections.close_all()

        t3 = threading.Thread(target=direct_delete_worker)
        t4 = threading.Thread(target=direct_audit_worker)
        t3.start()
        t4.start()
        t3.join(timeout=15)
        t4.join(timeout=15)

        self.assertEqual(direct_outcomes.get('audit'), 'committed', direct_outcomes)
        self.assertTrue(
            str(direct_outcomes.get('delete', '')).startswith('protected:'),
            direct_outcomes,
        )
        self.assertTrue(User.objects.filter(pk=target_student_2.pk).exists())
        self.assertTrue(AuditLog.objects.filter(actor=target_student_2).exists())

    def test_concurrent_protected_error_handled_safely_in_user_admin_deletions(self):
        dept = Department.objects.create(name='Biotechnology', code='BT')
        lab = Laboratory.objects.create(
            department=dept,
            name='Bio Lab',
            code='BT-LAB-101',
            building='Block C',
            room_number='101',
        )
        cat = ResourceCategory.objects.create(name='Lab Consumables', slug='lab-consumables', is_consumable=True)
        consumable = ConsumableItem.objects.create(
            item_code='BIO-TIP-01',
            name='Pipette Tips',
            category=cat,
            laboratory=lab,
            quantity_on_hand=10,
            storage_location='Shelf A1',
        )
        admin_actor = User.objects.create_user(
            username='ua_prot_admin',
            email='ua_prot_admin@college.edu',
            university_id='ADM-PRT-01',
            password='AdminPass123!',
            role=User.Role.ADMIN,
            department=dept,
            must_change_password=False,
        )
        target_single = User.objects.create_user(
            username='ua_prot_single',
            email='ua_prot_single@college.edu',
            university_id='1BI23BT001',
            password='StudentPass123!',
            role=User.Role.STUDENT,
            department=dept,
            must_change_password=False,
        )
        target_bulk = User.objects.create_user(
            username='ua_prot_bulk',
            email='ua_prot_bulk@college.edu',
            university_id='1BI23BT002',
            password='StudentPass123!',
            role=User.Role.STUDENT,
            department=dept,
            must_change_password=False,
        )
        user_admin_cls = type(django_admin.site.get_model_admin(User))
        orig_delete_model = user_admin_cls.delete_model
        orig_delete_queryset = user_admin_cls.delete_queryset

        # 1. Single delete: concurrent creation of Protected FK between get_deleted_objects and delete_model
        def inject_protected_single(ma_self, request, obj):
            ConsumableDisbursement.objects.create(
                consumable=consumable,
                disbursed_to=obj,
                disbursed_by=admin_actor,
                quantity=1,
                purpose='Concurrent protection check',
            )
            return orig_delete_model(ma_self, request, obj)

        client = Client()
        client.force_login(admin_actor)
        with patch.object(user_admin_cls, 'delete_model', inject_protected_single):
            single_resp = client.post(
                reverse('admin:users_user_delete', args=[target_single.pk]),
                {'post': 'yes'},
            )
        self.assertEqual(single_resp.status_code, 302)
        single_msgs = [str(m) for m in get_messages(single_resp.wsgi_request)]
        self.assertTrue(any('protected' in msg.lower() for msg in single_msgs), single_msgs)
        self.assertTrue(User.objects.filter(pk=target_single.pk).exists())

        # 2. Bulk delete: concurrent creation of Protected FK between get_deleted_objects and delete_queryset
        def inject_protected_bulk(ma_self, request, queryset):
            ConsumableDisbursement.objects.create(
                consumable=consumable,
                disbursed_to=target_bulk,
                disbursed_by=admin_actor,
                quantity=1,
                purpose='Concurrent bulk protection check',
            )
            return orig_delete_queryset(ma_self, request, queryset)

        with patch.object(user_admin_cls, 'delete_queryset', inject_protected_bulk):
            bulk_resp = client.post(
                reverse('admin:users_user_changelist'),
                {
                    'action': 'delete_selected',
                    'post': 'yes',
                    '_selected_action': [str(target_bulk.pk)],
                },
            )
        self.assertEqual(bulk_resp.status_code, 302)
        bulk_msgs = [str(m) for m in get_messages(bulk_resp.wsgi_request)]
        self.assertTrue(any('protected' in msg.lower() for msg in bulk_msgs), bulk_msgs)
        self.assertTrue(User.objects.filter(pk=target_bulk.pk).exists())

    def _assert_pg_blocked_by_pid(
        self,
        *,
        blocker_pid: int,
        blocked_pid: int,
        blocked_exited_event: threading.Event,
        blocked_thread: threading.Thread,
        context: dict,
    ) -> None:
        """Poll PostgreSQL pg_blocking_pids until blocker_pid is actively blocking blocked_pid."""
        blocked_by_blocker = False
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_blocking_pids(%s)', [blocked_pid])
                blocking_pids = cursor.fetchone()[0] or []
            if blocker_pid in blocking_pids:
                blocked_by_blocker = True
                break
            time.sleep(0.01)

        self.assertTrue(
            blocked_by_blocker,
            f'Expected pid {blocker_pid} to block pid {blocked_pid}; context={context}',
        )
        self.assertFalse(blocked_exited_event.is_set())
        self.assertTrue(blocked_thread.is_alive())

    def test_concurrent_superuser_promotion_and_non_superuser_admin_edit(self):
        dept = Department.objects.create(name='Aerospace Engineering', code='AERO')
        super_actor = User.objects.create_superuser(
            username='ua_prom_sup',
            email='ua_prom_sup@college.edu',
            university_id='SUP-PRM-01',
            password='SuperPass123!',
            first_name='Super',
            last_name='Promoter',
            department=dept,
        )
        admin_actor = User.objects.create_user(
            username='ua_prom_adm',
            email='ua_prom_adm@college.edu',
            university_id='ADM-PRM-01',
            password='AdminPass123!',
            role=User.Role.ADMIN,
            department=dept,
            must_change_password=False,
        )
        target = User.objects.create_user(
            username='ua_prom_target',
            email='ua_prom_target@college.edu',
            university_id='ADM-PRM-02',
            password='AdminPass123!',
            first_name='Initial',
            last_name='Target',
            role=User.Role.ADMIN,
            department=dept,
            must_change_password=False,
        )
        stale_obj = User.objects.get(pk=target.pk)
        user_admin = django_admin.site.get_model_admin(User)
        orig_services_lock = users_services_module.lock_active_admin_pks

        promo_ready = threading.Event()
        allow_commit = threading.Event()
        edit_entering_lock = threading.Event()
        edit_exited_lock = threading.Event()
        pids = {}
        holder = {}
        outcomes = {}

        def tracked_services_lock(*args, **kwargs):
            if threading.get_ident() == holder.get('edit_tid') and not edit_entering_lock.is_set():
                with connection.cursor() as cursor:
                    cursor.execute('SELECT pg_backend_pid()')
                    pids['edit'] = cursor.fetchone()[0]
                edit_entering_lock.set()
                try:
                    return orig_services_lock(*args, **kwargs)
                finally:
                    edit_exited_lock.set()
            return orig_services_lock(*args, **kwargs)

        def promo_worker():
            try:
                req = RequestFactory().post(reverse('admin:users_user_change', args=[target.pk]))
                req.user = super_actor
                with transaction.atomic():
                    locked_target = User.objects.select_for_update().get(pk=target.pk)
                    locked_target.is_superuser = True
                    locked_target.role = User.Role.ADMIN
                    user_admin.save_model(req, locked_target, form=None, change=True)
                    with connection.cursor() as cursor:
                        cursor.execute('SELECT pg_backend_pid()')
                        pids['promo'] = cursor.fetchone()[0]
                    promo_ready.set()
                    if not allow_commit.wait(timeout=10):
                        raise TimeoutError('Timed out waiting to commit promotion transaction.')
                outcomes['promote'] = 'promoted'
            except Exception as exc:
                outcomes['promote'] = f'error:{type(exc).__name__}:{exc}'
                promo_ready.set()
            finally:
                connections.close_all()

        def stale_edit_worker():
            holder['edit_tid'] = threading.get_ident()
            try:
                req = RequestFactory().post(reverse('admin:users_user_change', args=[target.pk]))
                req.user = admin_actor
                stale_obj.first_name = 'StaleOverwritten'
                stale_obj.is_superuser = False
                with transaction.atomic():
                    try:
                        user_admin.save_model(req, stale_obj, form=None, change=True)
                        outcomes['edit'] = 'saved'
                    except PermissionDenied:
                        outcomes['edit'] = 'denied'
            except Exception as exc:
                outcomes['edit'] = f'error:{type(exc).__name__}:{exc}'
            finally:
                edit_entering_lock.set()
                connections.close_all()

        t_promo = threading.Thread(target=promo_worker)
        t_edit = threading.Thread(target=stale_edit_worker)
        with (
            patch.object(users_services_module, 'lock_active_admin_pks', tracked_services_lock),
            patch.object(users_admin_module, 'lock_active_admin_pks', tracked_services_lock),
        ):
            try:
                t_promo.start()
                self.assertTrue(promo_ready.wait(timeout=10), outcomes)
                self.assertIn('promo', pids, outcomes)

                t_edit.start()
                self.assertTrue(edit_entering_lock.wait(timeout=10), outcomes)
                self.assertIn('edit', pids, outcomes)

                self._assert_pg_blocked_by_pid(
                    blocker_pid=pids['promo'],
                    blocked_pid=pids['edit'],
                    blocked_exited_event=edit_exited_lock,
                    blocked_thread=t_edit,
                    context=outcomes,
                )
            finally:
                allow_commit.set()
                t_promo.join(timeout=15)
                t_edit.join(timeout=15)
                connections.close_all()

        self.assertFalse(t_promo.is_alive())
        self.assertFalse(t_edit.is_alive())
        self.assertTrue(edit_exited_lock.is_set())
        self.assertEqual(outcomes.get('promote'), 'promoted', outcomes)
        self.assertEqual(outcomes.get('edit'), 'denied', outcomes)
        target.refresh_from_db()
        self.assertTrue(target.is_superuser)
        self.assertEqual(target.role, User.Role.ADMIN)
        self.assertEqual(target.first_name, 'Initial')

    def test_concurrent_http_changeform_superuser_promotion_blocks_non_superuser_edit(self):
        dept = Department.objects.create(name='Robotics Engineering', code='ROB')
        super_actor = User.objects.create_superuser(
            username='ua_http_sup',
            email='ua_http_sup@college.edu',
            university_id='SUP-HTP-01',
            password='SuperPass123!',
            first_name='Super',
            last_name='Http',
            department=dept,
        )
        admin_actor = User.objects.create_user(
            username='ua_http_adm',
            email='ua_http_adm@college.edu',
            university_id='ADM-HTP-01',
            password='AdminPass123!',
            role=User.Role.ADMIN,
            department=dept,
            must_change_password=False,
        )
        target = User.objects.create_user(
            username='ua_http_target',
            email='ua_http_target@college.edu',
            university_id='ADM-HTP-02',
            password='AdminPass123!',
            first_name='InitialHttp',
            last_name='Target',
            role=User.Role.ADMIN,
            department=dept,
            must_change_password=False,
        )
        user_admin_cls = type(django_admin.site.get_model_admin(User))
        orig_save_model = user_admin_cls.save_model
        orig_admin_lock = users_admin_module.lock_active_admin_pks

        promo_holding = threading.Event()
        allow_commit = threading.Event()
        edit_entering_lock = threading.Event()
        edit_exited_lock = threading.Event()
        pids = {}
        holder = {}
        outcomes = {}

        def held_promo_save_model(ma_self, request, obj, form, change):
            result = orig_save_model(ma_self, request, obj, form, change)
            if threading.get_ident() == holder.get('promo_tid'):
                with connection.cursor() as cursor:
                    cursor.execute('SELECT pg_backend_pid()')
                    pids['promo'] = cursor.fetchone()[0]
                promo_holding.set()
                if not allow_commit.wait(timeout=10):
                    raise TimeoutError('Timed out waiting to commit HTTP promotion transaction.')
            return result

        def tracked_admin_lock(*args, **kwargs):
            if threading.get_ident() == holder.get('edit_tid') and not edit_entering_lock.is_set():
                with connection.cursor() as cursor:
                    cursor.execute('SELECT pg_backend_pid()')
                    pids['edit'] = cursor.fetchone()[0]
                edit_entering_lock.set()
                try:
                    return orig_admin_lock(*args, **kwargs)
                finally:
                    edit_exited_lock.set()
            return orig_admin_lock(*args, **kwargs)

        promo_client = Client()
        promo_client.force_login(super_actor)
        edit_client = Client()
        edit_client.force_login(admin_actor)

        def promo_http_worker():
            holder['promo_tid'] = threading.get_ident()
            try:
                resp = promo_client.post(
                    reverse('admin:users_user_change', args=[target.pk]),
                    self._change_payload(dept, target, is_superuser='on', role=User.Role.ADMIN),
                )
                outcomes['promote'] = resp.status_code
            except Exception as exc:
                outcomes['promote'] = f'error:{type(exc).__name__}:{exc}'
                promo_holding.set()
            finally:
                connections.close_all()

        def stale_http_edit_worker():
            holder['edit_tid'] = threading.get_ident()
            try:
                payload = self._change_payload(
                    dept,
                    target,
                    first_name='StaleHttpEdit',
                    role=User.Role.ADMIN,
                )
                payload.pop('is_superuser', None)
                resp = edit_client.post(
                    reverse('admin:users_user_change', args=[target.pk]),
                    payload,
                )
                outcomes['edit'] = resp.status_code
            except Exception as exc:
                outcomes['edit'] = f'error:{type(exc).__name__}:{exc}'
            finally:
                edit_entering_lock.set()
                connections.close_all()

        t_promo = threading.Thread(target=promo_http_worker)
        t_edit = threading.Thread(target=stale_http_edit_worker)
        with (
            patch.object(user_admin_cls, 'save_model', held_promo_save_model),
            patch.object(users_admin_module, 'lock_active_admin_pks', tracked_admin_lock),
        ):
            try:
                t_promo.start()
                self.assertTrue(promo_holding.wait(timeout=10), outcomes)
                self.assertIn('promo', pids, outcomes)

                t_edit.start()
                self.assertTrue(edit_entering_lock.wait(timeout=10), outcomes)
                self.assertIn('edit', pids, outcomes)

                self._assert_pg_blocked_by_pid(
                    blocker_pid=pids['promo'],
                    blocked_pid=pids['edit'],
                    blocked_exited_event=edit_exited_lock,
                    blocked_thread=t_edit,
                    context=outcomes,
                )
            finally:
                allow_commit.set()
                t_promo.join(timeout=15)
                t_edit.join(timeout=15)
                connections.close_all()

        self.assertFalse(t_promo.is_alive())
        self.assertFalse(t_edit.is_alive())
        self.assertTrue(edit_exited_lock.is_set())
        self.assertEqual(outcomes.get('promote'), 302, outcomes)
        self.assertEqual(outcomes.get('edit'), 302, outcomes)
        target.refresh_from_db()
        self.assertTrue(target.is_superuser)
        self.assertEqual(target.role, User.Role.ADMIN)
        self.assertEqual(target.first_name, 'InitialHttp')

    def test_concurrent_superuser_non_admin_edit_and_non_super_edit_preserve_lock_order(self):
        dept = Department.objects.create(name='Mathematics', code='MATH')
        super_actor = User.objects.create_superuser(
            id=uuid.UUID('ffffffff-ffff-4fff-bfff-ffffffffffff'),
            username='ua_ord_sup',
            email='ua_ord_sup@college.edu',
            university_id='SUP-ORD-01',
            password='SuperPass123!',
            first_name='Super',
            last_name='Order',
            department=dept,
        )
        admin_actor = User.objects.create_user(
            id=uuid.UUID('eeeeeeee-eeee-4eee-aeee-eeeeeeeeeeee'),
            username='ua_ord_adm',
            email='ua_ord_adm@college.edu',
            university_id='ADM-ORD-01',
            password='AdminPass123!',
            role=User.Role.ADMIN,
            department=dept,
            must_change_password=False,
        )
        target_non_admin = User.objects.create_user(
            id=uuid.UUID('00000000-0000-4000-8000-000000000001'),
            username='ua_ord_target',
            email='ua_ord_target@college.edu',
            university_id='FAC-ORD-01',
            password='Password123!',
            first_name='Target',
            last_name='Faculty',
            role=User.Role.FACULTY,
            department=dept,
            must_change_password=False,
        )
        user_admin_cls = type(django_admin.site.get_model_admin(User))
        orig_changeform = user_admin_cls.changeform_view
        barrier = threading.Barrier(2)
        outcomes = {}
        lock = threading.Lock()

        def sync_changeform(ma_self, request, object_id=None, form_url='', extra_context=None):
            barrier.wait(timeout=5)
            return orig_changeform(ma_self, request, object_id, form_url, extra_context)

        def super_worker():
            try:
                client = Client()
                client.force_login(super_actor)
                resp = client.post(
                    reverse('admin:users_user_change', args=[target_non_admin.pk]),
                    self._change_payload(dept, target_non_admin, role=User.Role.STUDENT),
                )
                with lock:
                    outcomes['super'] = resp.status_code
            except Exception as exc:
                with lock:
                    outcomes['super'] = f'error:{type(exc).__name__}:{exc}'
            finally:
                connections.close_all()

        def non_super_worker():
            try:
                client = Client()
                client.force_login(admin_actor)
                payload = self._change_payload(dept, target_non_admin, role=User.Role.STUDENT)
                payload.pop('is_superuser', None)
                resp = client.post(
                    reverse('admin:users_user_change', args=[target_non_admin.pk]),
                    payload,
                )
                with lock:
                    outcomes['admin'] = resp.status_code
            except Exception as exc:
                with lock:
                    outcomes['admin'] = f'error:{type(exc).__name__}:{exc}'
            finally:
                connections.close_all()

        with patch.object(user_admin_cls, 'changeform_view', sync_changeform):
            t1 = threading.Thread(target=super_worker)
            t2 = threading.Thread(target=non_super_worker)
            t1.start()
            t2.start()
            t1.join(timeout=15)
            t2.join(timeout=15)

        self.assertEqual(outcomes.get('super'), 302, outcomes)
        self.assertEqual(outcomes.get('admin'), 302, outcomes)
        target_non_admin.refresh_from_db()
        self.assertEqual(target_non_admin.role, User.Role.STUDENT)
