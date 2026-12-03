import datetime

from django.core.management import call_command
from django.db import IntegrityError
from django.test import TestCase
from django.utils import timezone

from apps.departments.models import Department, LabReservation, Laboratory
from apps.users.models import User


class DepartmentAndReservationTests(TestCase):
    def test_seed_creates_aiml_department_and_two_laboratories(self):
        call_command('seed_aiml_inventory')
        dept = Department.objects.get(code='AIML')
        self.assertEqual(dept.name, 'Department of Artificial Intelligence & Machine Learning')

        lab_a = Laboratory.objects.get(department=dept, room_number='721A')
        lab_b = Laboratory.objects.get(department=dept, room_number='721B')
        self.assertEqual(lab_a.name, 'John McCarthy Laboratory')
        self.assertEqual(lab_b.name, 'A.M. Turing Laboratory')
        self.assertEqual(Laboratory.objects.filter(department=dept).count(), 2)

    def test_lab_reservation_and_exclusion_constraint_remain_functional(self):
        call_command('seed_aiml_inventory')
        lab_a = Laboratory.objects.get(room_number='721A')
        faculty = User.objects.create_user(
            username='res_faculty',
            email='res_faculty@college.edu',
            university_id='FAC-RES-01',
            password='Password123!',
            role=User.Role.FACULTY,
            must_change_password=False,
        )
        tomorrow = timezone.localdate() + datetime.timedelta(days=1)
        res = LabReservation.objects.create(
            laboratory=lab_a,
            requested_by=faculty,
            title='AIML Lab Practical',
            purpose='Scheduled deep learning lab session',
            reservation_date=tomorrow,
            start_time=datetime.time(10, 0),
            end_time=datetime.time(12, 0),
            expected_attendees=30,
        )
        self.assertEqual(res.status, LabReservation.ReservationStatus.PENDING)

        with self.assertRaises(IntegrityError):
            LabReservation.objects.create(
                laboratory=lab_a,
                requested_by=faculty,
                title='Conflicting Slot',
                purpose='Overlap check',
                reservation_date=tomorrow,
                start_time=datetime.time(11, 0),
                end_time=datetime.time(13, 0),
                expected_attendees=20,
            )
