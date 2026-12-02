from django.test import TestCase
from django.urls import reverse

from apps.departments.models import Department
from apps.users.models import User


class DashboardRoutingTests(TestCase):
    def setUp(self):
        self.student = User.objects.create_user(
            username='dash_student',
            email='dash_student@college.edu',
            university_id='1MS22CS101',
            password='Password123!',
            role=User.Role.STUDENT,
            must_change_password=False,
        )
        self.faculty = User.objects.create_user(
            username='dash_faculty',
            email='dash_faculty@college.edu',
            university_id='FAC-101',
            password='Password123!',
            role=User.Role.FACULTY,
            must_change_password=False,
        )
        self.incharge = User.objects.create_user(
            username='dash_incharge',
            email='dash_incharge@college.edu',
            university_id='STF-101',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            must_change_password=False,
        )
        self.admin = User.objects.create_user(
            username='dash_admin',
            email='dash_admin@college.edu',
            university_id='ADM-101',
            password='Password123!',
            role=User.Role.ADMIN,
            must_change_password=False,
        )

    def test_dashboard_router_directs_each_role(self):
        cases = [
            (self.student, 'core:student_dashboard'),
            (self.faculty, 'core:faculty_dashboard'),
            (self.incharge, 'core:lab_incharge_dashboard'),
            (self.admin, 'core:admin_dashboard'),
        ]
        for user, expected_url_name in cases:
            self.client.force_login(user)
            resp = self.client.get(reverse('dashboard'))
            self.assertRedirects(resp, reverse(expected_url_name), target_status_code=200)

    def test_profile_view_updates_contact_details(self):
        self.client.force_login(self.student)
        resp = self.client.post(
            reverse('users:profile'),
            {
                'first_name': 'Ananya',
                'last_name': 'Rao',
                'phone_number': '9988776655',
            },
        )
        self.assertRedirects(resp, reverse('users:profile'))
        self.student.refresh_from_db()
        self.assertEqual(self.student.first_name, 'Ananya')
        self.assertEqual(self.student.phone_number, '9988776655')

    def test_student_dashboard_without_assigned_department(self):
        self.assertIsNone(self.student.department)
        self.client.force_login(self.student)
        resp = self.client.get(reverse('core:student_dashboard'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Dept. of Artificial Intelligence &amp; Machine Learning')

    def test_student_dashboard_with_assigned_department(self):
        dept = Department.objects.create(
            name='Artificial Intelligence & Machine Learning',
            code='AIML',
        )
        self.student.department = dept
        self.student.save(update_fields=['department'])
        self.client.force_login(self.student)
        resp = self.client.get(reverse('core:student_dashboard'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Artificial Intelligence &amp; Machine Learning')
