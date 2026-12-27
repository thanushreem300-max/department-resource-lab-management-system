import csv
import io
import os
import stat
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from apps.core.models import AuditLog
from apps.departments.models import Department, Laboratory
from apps.departments.views import ManagedLabUpdateView
from apps.inventory.models import Resource, ResourceCategory
from apps.inventory.views import ResourceManageView
from apps.users.forms import (
    AdminUserCreationForm,
    AdminUserUpdateForm,
    DRLMSAdminUserChangeForm,
    DRLMSAdminUserCreationForm,
)
from apps.users.models import User
from apps.users.permissions import user_can_manage_laboratory, user_has_role
from apps.users.services import (
    load_and_validate_student_csv,
    provision_students_from_csv,
    validate_credentials_output_path,
)
from apps.users.views import UserDirectoryView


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
