from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied
from django.test import RequestFactory, TestCase
from django.urls import reverse

from apps.core.models import AuditLog
from apps.departments.models import Department, Laboratory
from apps.departments.views import ManagedLabUpdateView
from apps.inventory.models import Resource, ResourceCategory
from apps.inventory.views import ResourceManageView
from apps.users.models import User
from apps.users.permissions import user_can_manage_laboratory, user_has_role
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
