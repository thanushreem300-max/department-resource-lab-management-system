from django.test import TestCase
from django.urls import reverse

from apps.core.models import AuditLog
from apps.departments.models import Department, Laboratory
from apps.users.models import User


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
