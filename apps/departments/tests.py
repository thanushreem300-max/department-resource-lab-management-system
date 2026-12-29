import datetime
import json
import re
import threading
from unittest.mock import patch

from django.contrib import admin
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.db import IntegrityError, connections
from django.test import Client, RequestFactory, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from psycopg2.extras import DateTimeTZRange

from apps.core.models import AuditLog
from apps.departments.models import Department, LabReservation, Laboratory
from apps.departments.services import (
    approve_lab_reservation,
    cancel_lab_reservation,
    create_lab_reservation,
    get_laboratory_day_schedule,
    reject_lab_reservation,
)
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


class LabReservationServiceTests(TestCase):
    def setUp(self):
        call_command('seed_aiml_inventory')
        self.dept_aiml = Department.objects.get(code='AIML')
        self.lab_a = Laboratory.objects.get(room_number='721A')  # seating_capacity=41
        self.lab_b = Laboratory.objects.get(room_number='721B')  # seating_capacity=27

        self.incharge_a = User.objects.create_user(
            username='res_incharge_a',
            email='res_incharge_a@college.edu',
            university_id='STF-RES-A',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            department=self.dept_aiml,
            must_change_password=False,
        )
        self.lab_a.in_charge = self.incharge_a
        self.lab_a.save(update_fields=['in_charge'])

        self.incharge_b = User.objects.create_user(
            username='res_incharge_b',
            email='res_incharge_b@college.edu',
            university_id='STF-RES-B',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            department=self.dept_aiml,
            must_change_password=False,
        )
        self.lab_b.in_charge = self.incharge_b
        self.lab_b.save(update_fields=['in_charge'])

        self.admin = User.objects.create_user(
            username='res_admin',
            email='res_admin@college.edu',
            university_id='ADM-RES-01',
            password='Password123!',
            role=User.Role.ADMIN,
            department=self.dept_aiml,
            must_change_password=False,
        )
        self.superuser = User.objects.create_superuser(
            username='res_super',
            email='res_super@college.edu',
            university_id='SUP-RES-01',
            password='Password123!',
        )
        self.faculty = User.objects.create_user(
            username='res_fac_01',
            email='res_fac_01@college.edu',
            university_id='FAC-RES-SVC-01',
            password='Password123!',
            role=User.Role.FACULTY,
            department=self.dept_aiml,
            must_change_password=False,
        )
        self.faculty_hod = User.objects.create_user(
            username='res_fac_hod',
            email='res_fac_hod@college.edu',
            university_id='FAC-RES-HOD',
            password='Password123!',
            role=User.Role.FACULTY,
            department=self.dept_aiml,
            must_change_password=False,
        )
        self.dept_aiml.hod = self.faculty_hod
        self.dept_aiml.save(update_fields=['hod'])

        self.student_a = User.objects.create_user(
            username='res_student_a',
            email='res_student_a@college.edu',
            university_id='1BI22AI401',
            password='Password123!',
            role=User.Role.STUDENT,
            department=self.dept_aiml,
            must_change_password=False,
        )
        self.student_b = User.objects.create_user(
            username='res_student_b',
            email='res_student_b@college.edu',
            university_id='1BI22AI402',
            password='Password123!',
            role=User.Role.STUDENT,
            department=self.dept_aiml,
            must_change_password=False,
        )
        self.tomorrow = timezone.localdate() + datetime.timedelta(days=1)

    def _create_past_pending_reservation(self, *, laboratory, requested_by):
        """Insert a past-dated PENDING row directly (bypassing save) to simulate an existing stale request."""
        yesterday = timezone.localdate() - datetime.timedelta(days=1)
        start_dt = timezone.make_aware(datetime.datetime.combine(yesterday, datetime.time(9, 0)))
        end_dt = timezone.make_aware(datetime.datetime.combine(yesterday, datetime.time(11, 0)))
        res = LabReservation(
            laboratory=laboratory,
            requested_by=requested_by,
            title='Past Pending Session',
            purpose='Simulated existing past booking',
            reservation_date=yesterday,
            start_time=datetime.time(9, 0),
            end_time=datetime.time(11, 0),
            timespan=DateTimeTZRange(start_dt, end_dt, '[)'),
            expected_attendees=15,
            status=LabReservation.ReservationStatus.PENDING,
        )
        LabReservation.objects.bulk_create([res])
        return LabReservation.objects.get(pk=res.pk)

    def test_creation_permissions_and_validation(self):
        audit_before = AuditLog.objects.count()

        # Student and Faculty can create valid PENDING reservations
        res_s = create_lab_reservation(
            laboratory=self.lab_a,
            actor=self.student_a,
            title='  ML Workshop  ',
            purpose='  Student project review  ',
            reservation_date=self.tomorrow,
            start_time=datetime.time(9, 0),
            end_time=datetime.time(11, 0),
            expected_attendees=20,
        )
        self.assertEqual(res_s.status, LabReservation.ReservationStatus.PENDING)
        self.assertEqual(res_s.title, 'ML Workshop')
        self.assertEqual(res_s.purpose, 'Student project review')

        res_f = create_lab_reservation(
            laboratory=self.lab_b,
            actor=self.faculty,
            title='Faculty Practical',
            purpose='Course lab exam',
            reservation_date=self.tomorrow,
            start_time=datetime.time(9, 0),
            end_time=datetime.time(11, 0),
            expected_attendees=27,
        )
        self.assertEqual(res_f.status, LabReservation.ReservationStatus.PENDING)
        self.assertEqual(AuditLog.objects.count(), audit_before + 2)

        # Unauthorized requester roles rejected (no DB rows, no audits)
        inactive_student = User.objects.create_user(
            username='res_inactive_stu',
            email='res_inactive_stu@college.edu',
            university_id='1BI22AI499',
            password='Password123!',
            role=User.Role.STUDENT,
            is_active=False,
            must_change_password=False,
        )
        count_before = LabReservation.objects.count()
        audit_before_denied = AuditLog.objects.count()
        for bad_actor in (
            None,
            AnonymousUser(),
            inactive_student,
            self.incharge_a,
            self.admin,
            self.superuser,
        ):
            with self.assertRaises(PermissionDenied):
                create_lab_reservation(
                    laboratory=self.lab_a,
                    actor=bad_actor,
                    title='Blocked',
                    purpose='Unauthorized role',
                    reservation_date=self.tomorrow,
                    start_time=datetime.time(14, 0),
                    end_time=datetime.time(16, 0),
                    expected_attendees=5,
                )

        # Blank title/purpose, invalid time, past date, zero/excess attendees, inactive lab rejected
        with self.assertRaises(ValidationError) as ctx_blank:
            create_lab_reservation(
                laboratory=self.lab_a,
                actor=self.student_a,
                title='   ',
                purpose='   ',
                reservation_date=self.tomorrow,
                start_time=datetime.time(14, 0),
                end_time=datetime.time(16, 0),
                expected_attendees=5,
            )
        self.assertIn('title', ctx_blank.exception.message_dict)
        self.assertIn('purpose', ctx_blank.exception.message_dict)

        yesterday = timezone.localdate() - datetime.timedelta(days=1)
        with self.assertRaises(ValidationError) as ctx_past:
            create_lab_reservation(
                laboratory=self.lab_a,
                actor=self.student_a,
                title='Past Booking',
                purpose='Should fail',
                reservation_date=yesterday,
                start_time=datetime.time(10, 0),
                end_time=datetime.time(12, 0),
                expected_attendees=10,
            )
        self.assertIn('reservation_date', ctx_past.exception.message_dict)

        # Deterministic same-day past-time validation using localdate/localtime mocks
        fixed_date = datetime.date(2026, 12, 23)
        fixed_dt = timezone.make_aware(datetime.datetime(2026, 12, 23, 14, 0, 0))
        with patch('apps.departments.models.timezone.localdate', return_value=fixed_date):
            with patch('apps.departments.models.timezone.localtime', return_value=fixed_dt):
                with self.assertRaises(ValidationError) as ctx_same_day:
                    create_lab_reservation(
                        laboratory=self.lab_a,
                        actor=self.student_a,
                        title='Same Day Past',
                        purpose='Starts at now',
                        reservation_date=fixed_date,
                        start_time=datetime.time(14, 0),
                        end_time=datetime.time(15, 0),
                        expected_attendees=10,
                    )
                self.assertIn('start_time', ctx_same_day.exception.message_dict)

        for bad_end in (datetime.time(14, 0), datetime.time(13, 0)):
            with self.assertRaises(ValidationError) as ctx_end:
                create_lab_reservation(
                    laboratory=self.lab_a,
                    actor=self.student_a,
                    title='Bad End',
                    purpose='Invalid range',
                    reservation_date=self.tomorrow,
                    start_time=datetime.time(14, 0),
                    end_time=bad_end,
                    expected_attendees=10,
                )
            self.assertIn('end_time', ctx_end.exception.message_dict)

        for bad_qty in (0, 42):
            with self.assertRaises(ValidationError) as ctx_qty:
                create_lab_reservation(
                    laboratory=self.lab_a,
                    actor=self.student_a,
                    title='Bad Attendees',
                    purpose='Bounds check',
                    reservation_date=self.tomorrow,
                    start_time=datetime.time(14, 0),
                    end_time=datetime.time(16, 0),
                    expected_attendees=bad_qty,
                )
            self.assertIn('expected_attendees', ctx_qty.exception.message_dict)

        self.lab_a.is_active = False
        self.lab_a.save(update_fields=['is_active'])
        with self.assertRaises(ValidationError) as ctx_inactive:
            create_lab_reservation(
                laboratory=self.lab_a,
                actor=self.student_a,
                title='Inactive Lab Booking',
                purpose='Should fail',
                reservation_date=self.tomorrow,
                start_time=datetime.time(14, 0),
                end_time=datetime.time(16, 0),
                expected_attendees=5,
            )
        self.assertIn('laboratory', ctx_inactive.exception.message_dict)
        self.lab_a.is_active = True
        self.lab_a.save(update_fields=['is_active'])

        self.assertEqual(LabReservation.objects.count(), count_before)
        self.assertEqual(AuditLog.objects.count(), audit_before_denied)

    def test_conflicts_back_to_back_cross_lab_and_slot_release(self):
        # 10:00 - 12:00 PENDING in Lab A
        r1 = create_lab_reservation(
            laboratory=self.lab_a,
            actor=self.student_a,
            title='Morning Session',
            purpose='Base slot',
            reservation_date=self.tomorrow,
            start_time=datetime.time(10, 0),
            end_time=datetime.time(12, 0),
            expected_attendees=20,
        )

        # Overlapping PENDING rejected with ValidationError
        audit_before = AuditLog.objects.count()
        with self.assertRaises(ValidationError):
            create_lab_reservation(
                laboratory=self.lab_a,
                actor=self.faculty,
                title='Overlap Pending',
                purpose='Should conflict',
                reservation_date=self.tomorrow,
                start_time=datetime.time(11, 0),
                end_time=datetime.time(13, 0),
                expected_attendees=15,
            )
        self.assertEqual(AuditLog.objects.count(), audit_before)

        # Back-to-back [12:00, 14:00) allowed
        r_b2b = create_lab_reservation(
            laboratory=self.lab_a,
            actor=self.faculty,
            title='Back To Back',
            purpose='Adjacent slot',
            reservation_date=self.tomorrow,
            start_time=datetime.time(12, 0),
            end_time=datetime.time(14, 0),
            expected_attendees=25,
        )
        # Same slot in Lab B allowed
        r_lab_b = create_lab_reservation(
            laboratory=self.lab_b,
            actor=self.student_b,
            title='Lab B Same Time',
            purpose='Different lab',
            reservation_date=self.tomorrow,
            start_time=datetime.time(10, 0),
            end_time=datetime.time(12, 0),
            expected_attendees=20,
        )
        self.assertNotEqual(r_lab_b.laboratory_id, r1.laboratory_id)

        # Approving r1 continues to block overlapping slot
        approve_lab_reservation(reservation=r1, actor=self.incharge_a, decision_notes='Approved')
        with self.assertRaises(ValidationError):
            create_lab_reservation(
                laboratory=self.lab_a,
                actor=self.student_b,
                title='Overlap Approved',
                purpose='Should conflict',
                reservation_date=self.tomorrow,
                start_time=datetime.time(10, 30),
                end_time=datetime.time(11, 30),
                expected_attendees=10,
            )

        # Rejecting r_b2b frees [12:00, 14:00)
        reject_lab_reservation(reservation=r_b2b, actor=self.incharge_a, decision_notes='Room maintenance')
        r_rebook = create_lab_reservation(
            laboratory=self.lab_a,
            actor=self.student_b,
            title='Rebooked After Reject',
            purpose='Slot freed',
            reservation_date=self.tomorrow,
            start_time=datetime.time(12, 0),
            end_time=datetime.time(14, 0),
            expected_attendees=12,
        )
        # Cancelling r_rebook frees [12:00, 14:00) again
        cancel_lab_reservation(reservation=r_rebook, actor=self.student_b, decision_notes='Changed plan')
        r_rebook2 = create_lab_reservation(
            laboratory=self.lab_a,
            actor=self.faculty,
            title='Rebooked After Cancel',
            purpose='Slot freed again',
            reservation_date=self.tomorrow,
            start_time=datetime.time(12, 0),
            end_time=datetime.time(14, 0),
            expected_attendees=15,
        )
        self.assertEqual(r_rebook2.status, LabReservation.ReservationStatus.PENDING)

        # Schedule returns deterministic chronological order for Lab A only
        schedule = get_laboratory_day_schedule(
            laboratory=self.lab_a,
            reservation_date=self.tomorrow,
            actor=self.faculty,
        )
        self.assertEqual([r.pk for r in schedule], [r1.pk, r_rebook2.pk])
        full_schedule = get_laboratory_day_schedule(
            laboratory=self.lab_a,
            reservation_date=self.tomorrow,
            include_inactive_statuses=True,
        )
        self.assertEqual(len(full_schedule), 4)
        self.assertTrue(all(r.laboratory_id == self.lab_a.pk for r in full_schedule))

    def test_lifecycle_manager_permissions_hod_isolation_and_audit(self):
        r_a = create_lab_reservation(
            laboratory=self.lab_a,
            actor=self.student_a,
            title='Session A',
            purpose='Testing lifecycle',
            reservation_date=self.tomorrow,
            start_time=datetime.time(10, 0),
            end_time=datetime.time(12, 0),
            expected_attendees=10,
        )
        r_b = create_lab_reservation(
            laboratory=self.lab_b,
            actor=self.student_b,
            title='Session B',
            purpose='Cross-lab check',
            reservation_date=self.tomorrow,
            start_time=datetime.time(10, 0),
            end_time=datetime.time(12, 0),
            expected_attendees=10,
        )

        # Requesters (including HOD) and unassigned Lab In-Charge cannot approve/reject or cancel others'
        audit_before_denied = AuditLog.objects.count()
        for bad_mgr in (self.student_a, self.student_b, self.faculty, self.faculty_hod, self.incharge_b):
            with self.assertRaises(PermissionDenied):
                approve_lab_reservation(reservation=r_a, actor=bad_mgr)
            with self.assertRaises(PermissionDenied):
                reject_lab_reservation(reservation=r_a, actor=bad_mgr)
        for bad_canceller in (self.student_b, self.faculty, self.faculty_hod, self.incharge_b):
            with self.assertRaises(PermissionDenied):
                cancel_lab_reservation(reservation=r_a, actor=bad_canceller)
        self.assertEqual(AuditLog.objects.count(), audit_before_denied)

        # Assigned Lab In-Charge approves r_a; repeated approve & reject fail without audits
        approve_lab_reservation(reservation=r_a, actor=self.incharge_a, decision_notes='OK')
        r_a.refresh_from_db()
        self.assertEqual(r_a.status, LabReservation.ReservationStatus.APPROVED)
        self.assertEqual(r_a.approved_by_id, self.incharge_a.pk)
        audit_after_approve = AuditLog.objects.count()
        self.assertEqual(audit_after_approve, audit_before_denied + 1)

        with self.assertRaises(ValidationError):
            approve_lab_reservation(reservation=r_a, actor=self.incharge_a)
        with self.assertRaises(ValidationError):
            reject_lab_reservation(reservation=r_a, actor=self.incharge_a)
        # Requester cannot cancel an APPROVED reservation
        with self.assertRaises(ValidationError):
            cancel_lab_reservation(reservation=r_a, actor=self.student_a)
        self.assertEqual(AuditLog.objects.count(), audit_after_approve)

        # Manager cancels APPROVED reservation -> succeeds and preserves original approved_by
        cancel_lab_reservation(reservation=r_a, actor=self.admin, decision_notes='Emergency maintenance')
        r_a.refresh_from_db()
        self.assertEqual(r_a.status, LabReservation.ReservationStatus.CANCELLED)
        self.assertEqual(r_a.approved_by_id, self.incharge_a.pk)
        self.assertEqual(AuditLog.objects.count(), audit_after_approve + 1)

        # Repeating cancel on CANCELLED fails without audit
        with self.assertRaises(ValidationError):
            cancel_lab_reservation(reservation=r_a, actor=self.admin)
        self.assertEqual(AuditLog.objects.count(), audit_after_approve + 1)

        # Superuser can reject Lab B reservation; privacy check on audit payload
        reject_lab_reservation(reservation=r_b, actor=self.superuser, decision_notes='Slot unavailable')
        r_b.refresh_from_db()
        self.assertEqual(r_b.status, LabReservation.ReservationStatus.REJECTED)
        latest_audit = AuditLog.objects.order_by('-timestamp', '-id').first()
        serialized = json.dumps(latest_audit.changes)
        self.assertEqual(latest_audit.changes['event'], 'lab_reservation_rejected')
        self.assertNotIn(self.student_b.email, serialized)
        self.assertNotIn(self.student_b.university_id, serialized)

    def test_past_dated_pending_reservation_can_be_rejected_or_cancelled(self):
        past_reject = self._create_past_pending_reservation(
            laboratory=self.lab_a,
            requested_by=self.student_a,
        )
        # Approving a past slot is rejected
        with self.assertRaises(ValidationError):
            approve_lab_reservation(reservation=past_reject, actor=self.incharge_a)

        # Rejecting a past pending slot succeeds
        reject_lab_reservation(
            reservation=past_reject,
            actor=self.incharge_a,
            decision_notes='Slot expired',
        )
        past_reject.refresh_from_db()
        self.assertEqual(past_reject.status, LabReservation.ReservationStatus.REJECTED)

        # Cancelling a past pending slot by requester succeeds
        past_cancel = self._create_past_pending_reservation(
            laboratory=self.lab_b,
            requested_by=self.student_b,
        )
        cancel_lab_reservation(
            reservation=past_cancel,
            actor=self.student_b,
            decision_notes='No longer needed',
        )
        past_cancel.refresh_from_db()
        self.assertEqual(past_cancel.status, LabReservation.ReservationStatus.CANCELLED)

    def test_capacity_reduction_allows_reject_or_cancel_and_blocks_new_over_capacity(self):
        # Create two valid PENDING reservations (35 attendees each in Lab A, capacity 41)
        res_to_reject = create_lab_reservation(
            laboratory=self.lab_a,
            actor=self.student_a,
            title='Session Before Capacity Drop (Reject)',
            purpose='Valid when created',
            reservation_date=self.tomorrow,
            start_time=datetime.time(9, 0),
            end_time=datetime.time(11, 0),
            expected_attendees=35,
        )
        res_to_cancel = create_lab_reservation(
            laboratory=self.lab_a,
            actor=self.faculty,
            title='Session Before Capacity Drop (Cancel)',
            purpose='Valid when created',
            reservation_date=self.tomorrow,
            start_time=datetime.time(11, 0),
            end_time=datetime.time(13, 0),
            expected_attendees=35,
        )

        # Reduce Lab A seating capacity below existing reservations' expected_attendees
        self.lab_a.seating_capacity = 25
        self.lab_a.save(update_fields=['seating_capacity'])

        # Manager can still reject existing pending reservation
        reject_lab_reservation(
            reservation=res_to_reject,
            actor=self.incharge_a,
            decision_notes='Capacity reduced',
        )
        res_to_reject.refresh_from_db()
        self.assertEqual(res_to_reject.status, LabReservation.ReservationStatus.REJECTED)

        # Eligible requester can still cancel existing pending reservation
        cancel_lab_reservation(
            reservation=res_to_cancel,
            actor=self.faculty,
            decision_notes='Moving to larger lab',
        )
        res_to_cancel.refresh_from_db()
        self.assertEqual(res_to_cancel.status, LabReservation.ReservationStatus.CANCELLED)

        # Creating a new reservation above the reduced capacity is still rejected
        with self.assertRaises(ValidationError) as ctx_new:
            create_lab_reservation(
                laboratory=self.lab_a,
                actor=self.student_a,
                title='Over Reduced Capacity',
                purpose='Should fail',
                reservation_date=self.tomorrow,
                start_time=datetime.time(14, 0),
                end_time=datetime.time(16, 0),
                expected_attendees=30,
            )
        self.assertIn('expected_attendees', ctx_new.exception.message_dict)


class LabReservationConcurrencyTests(TransactionTestCase):
    def setUp(self):
        call_command('seed_aiml_inventory')
        self.lab_a = Laboratory.objects.get(room_number='721A')
        self.student_a = User.objects.create_user(
            username='res_conc_a',
            email='res_conc_a@college.edu',
            university_id='1BI22AI501',
            password='Password123!',
            role=User.Role.STUDENT,
            must_change_password=False,
        )
        self.student_b = User.objects.create_user(
            username='res_conc_b',
            email='res_conc_b@college.edu',
            university_id='1BI22AI502',
            password='Password123!',
            role=User.Role.STUDENT,
            must_change_password=False,
        )

    def test_concurrent_overlapping_reservations_allow_only_one(self):
        tomorrow = timezone.localdate() + datetime.timedelta(days=1)
        barrier = threading.Barrier(2)
        outcomes = []
        lock = threading.Lock()

        def worker(actor, title):
            try:
                barrier.wait(timeout=5)
                res = create_lab_reservation(
                    laboratory=self.lab_a,
                    actor=actor,
                    title=title,
                    purpose='Concurrent overlap test',
                    reservation_date=tomorrow,
                    start_time=datetime.time(10, 0),
                    end_time=datetime.time(12, 0),
                    expected_attendees=15,
                )
                with lock:
                    outcomes.append(('ok', res.pk))
            except ValidationError as exc:
                with lock:
                    outcomes.append(('validation_error', str(exc)))
            except Exception as exc:
                with lock:
                    outcomes.append(('unexpected', type(exc).__name__, str(exc)))
            finally:
                connections.close_all()

        t1 = threading.Thread(target=worker, args=(self.student_a, 'Race A'))
        t2 = threading.Thread(target=worker, args=(self.student_b, 'Race B'))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        self.assertFalse(t1.is_alive(), "First worker thread did not finish.")
        self.assertFalse(t2.is_alive(), "Second worker thread did not finish.")

        self.assertEqual(
            LabReservation.objects.filter(
                laboratory=self.lab_a,
                reservation_date=tomorrow,
            ).count(),
            1,
        )
        self.assertEqual(
            sorted(item[0] for item in outcomes),
            ['ok', 'validation_error'],
            msg=f'outcomes={outcomes!r}',
        )
        self.assertEqual(
            AuditLog.objects.filter(
                target_model='LabReservation',
                changes__event='lab_reservation_created',
            ).count(),
            1,
        )


class LabReservationWebIntegrationTests(TestCase):
    """End-to-end Stage 5C tests covering views, templates, CSRF, navigation, dashboards, and privacy."""

    def setUp(self):
        call_command('seed_aiml_inventory')
        self.dept_aiml = Department.objects.get(code='AIML')
        self.dept_other = Department.objects.create(
            name='Computer Science & Engineering',
            code='CSE',
        )
        self.lab_a = Laboratory.objects.get(room_number='721A')
        self.lab_b = Laboratory.objects.get(room_number='721B')
        self.lab_other_dept = Laboratory.objects.create(
            department=self.dept_other,
            name='CSE Systems Lab',
            code='CSE-LAB-101',
            building='Main Block',
            room_number='101',
            seating_capacity=30,
            total_workstations=20,
            is_active=True,
        )
        self.lab_inactive = Laboratory.objects.create(
            department=self.dept_aiml,
            name='Inactive Maintenance Lab',
            code='AIML-LAB-OLD',
            building='Block C',
            room_number='799',
            seating_capacity=20,
            total_workstations=10,
            is_active=False,
        )

        self.incharge_a = User.objects.create_user(
            username='web_incharge_a',
            email='web_incharge_a@college.edu',
            university_id='STF-WEB-A',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            department=self.dept_aiml,
            first_name='Vikram',
            last_name='Desai',
            must_change_password=False,
        )
        self.lab_a.in_charge = self.incharge_a
        self.lab_a.save(update_fields=['in_charge'])

        self.incharge_b = User.objects.create_user(
            username='web_incharge_b',
            email='web_incharge_b@college.edu',
            university_id='STF-WEB-B',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            department=self.dept_aiml,
            first_name='Meera',
            last_name='Kulkarni',
            must_change_password=False,
        )
        self.lab_b.in_charge = self.incharge_b
        self.lab_b.save(update_fields=['in_charge'])

        self.admin = User.objects.create_user(
            username='web_admin',
            email='web_admin@college.edu',
            university_id='ADM-WEB-01',
            password='Password123!',
            role=User.Role.ADMIN,
            department=self.dept_aiml,
            first_name='Kavita',
            last_name='Sharma',
            must_change_password=False,
        )
        self.superuser = User.objects.create_superuser(
            username='web_super',
            email='web_super@college.edu',
            university_id='SUP-WEB-01',
            password='Password123!',
        )
        self.faculty = User.objects.create_user(
            username='web_faculty',
            email='web_faculty@college.edu',
            university_id='FAC-WEB-01',
            password='Password123!',
            role=User.Role.FACULTY,
            department=self.dept_aiml,
            first_name='Rohan',
            last_name='Iyer',
            must_change_password=False,
        )
        self.faculty_hod = User.objects.create_user(
            username='web_faculty_hod',
            email='web_faculty_hod@college.edu',
            university_id='FAC-WEB-HOD',
            password='Password123!',
            role=User.Role.FACULTY,
            department=self.dept_aiml,
            first_name='Anita',
            last_name='Patil',
            must_change_password=False,
        )
        self.dept_aiml.hod = self.faculty_hod
        self.dept_aiml.save(update_fields=['hod'])

        self.student_a = User.objects.create_user(
            username='web_student_a',
            email='web_student_a@college.edu',
            university_id='1BI22AI601',
            password='Password123!',
            role=User.Role.STUDENT,
            department=self.dept_aiml,
            first_name='Aarav',
            last_name='Mehta',
            must_change_password=False,
        )
        self.student_b = User.objects.create_user(
            username='web_student_b',
            email='web_student_b@college.edu',
            university_id='1BI22AI602',
            password='Password123!',
            role=User.Role.STUDENT,
            department=self.dept_aiml,
            first_name='Diya',
            last_name='Nair',
            must_change_password=False,
        )
        self.student_nodept = User.objects.create_user(
            username='web_student_nodept',
            email='web_student_nodept@college.edu',
            university_id='1BI22AI699',
            password='Password123!',
            role=User.Role.STUDENT,
            department=None,
            must_change_password=False,
        )
        self.faculty_nodept = User.objects.create_user(
            username='web_faculty_nodept',
            email='web_faculty_nodept@college.edu',
            university_id='FAC-WEB-ND',
            password='Password123!',
            role=User.Role.FACULTY,
            department=None,
            must_change_password=False,
        )
        self.student_pwchange = User.objects.create_user(
            username='web_student_pw',
            email='web_student_pw@college.edu',
            university_id='1BI22AI688',
            password='Password123!',
            role=User.Role.STUDENT,
            department=self.dept_aiml,
            must_change_password=True,
        )

        self.tomorrow = timezone.localdate() + datetime.timedelta(days=1)
        self.day_after = timezone.localdate() + datetime.timedelta(days=2)

    def _create_res(
        self,
        *,
        lab=None,
        actor=None,
        title='Lab Session',
        purpose='Authorized lab booking',
        reservation_date=None,
        start_time=datetime.time(9, 0),
        end_time=datetime.time(11, 0),
        expected_attendees=15,
    ):
        return create_lab_reservation(
            laboratory=lab or self.lab_a,
            actor=actor or self.student_a,
            title=title,
            purpose=purpose,
            reservation_date=reservation_date or self.tomorrow,
            start_time=start_time,
            end_time=end_time,
            expected_attendees=expected_attendees,
        )

    def _assert_sidebar_active_for_url(self, html: str, expected_active_href: str, inactive_hrefs=()):
        """Assert the given sidebar link carries `active` and inactive_hrefs do not."""
        def _link_is_active(href: str) -> bool:
            pattern = re.compile(
                r'<a\s+class="([^"]*)"\s+href="' + re.escape(href) + r'"',
            )
            match = pattern.search(html)
            self.assertIsNotNone(match, f"Sidebar link for {href} not found.")
            return 'active' in match.group(1).split()

        self.assertTrue(_link_is_active(expected_active_href), f"Expected {expected_active_href} to be active.")
        for href in inactive_hrefs:
            self.assertFalse(_link_is_active(href), f"Expected {href} NOT to be active.")

    def test_sidebar_navigation_visibility_active_states_and_pwchange(self):
        res_a = self._create_res(lab=self.lab_a, actor=self.student_a, title='Sidebar Active Check')
        list_url = reverse('departments:reservation_list')
        managed_labs_url = reverse('departments:managed_labs')

        # All four roles see Lab Reservations link + existing workspace links
        for user in (self.student_a, self.faculty, self.incharge_a, self.admin, self.superuser):
            self.client.force_login(user)
            resp = self.client.get(reverse('dashboard'), follow=True)
            self.assertEqual(resp.status_code, 200)
            html = resp.content.decode('utf-8')
            self.assertIn(f'href="{list_url}"', html)
            self.assertIn(f'href="{reverse("dashboard")}"', html)
            self.assertIn(f'href="{reverse("inventory:resource_list")}"', html)

        # Active state on reservation pages highlights Lab Reservations ONLY (never My/All Laboratories)
        self.client.force_login(self.incharge_a)
        for url in (
            list_url,
            reverse('departments:reservation_schedule'),
            reverse('departments:reservation_detail', args=[res_a.pk]),
            reverse('departments:reservation_approve', args=[res_a.pk]),
            reverse('departments:reservation_reject', args=[res_a.pk]),
            reverse('departments:reservation_cancel', args=[res_a.pk]),
        ):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
            self._assert_sidebar_active_for_url(
                resp.content.decode('utf-8'),
                list_url,
                inactive_hrefs=(managed_labs_url,),
            )

        # Existing My Laboratories link still highlights properly on its own page
        labs_resp = self.client.get(managed_labs_url)
        self.assertEqual(labs_resp.status_code, 200)
        self._assert_sidebar_active_for_url(
            labs_resp.content.decode('utf-8'),
            managed_labs_url,
            inactive_hrefs=(list_url,),
        )

        # Admin sees All Laboratories inactive on reservation pages
        self.client.force_login(self.admin)
        admin_list_resp = self.client.get(list_url)
        self.assertEqual(admin_list_resp.status_code, 200)
        self._assert_sidebar_active_for_url(
            admin_list_resp.content.decode('utf-8'),
            list_url,
            inactive_hrefs=(managed_labs_url,),
        )

        # Student sees Lab Reservations active on create page too
        self.client.force_login(self.student_a)
        create_resp = self.client.get(reverse('departments:reservation_create'))
        self.assertEqual(create_resp.status_code, 200)
        self._assert_sidebar_active_for_url(create_resp.content.decode('utf-8'), list_url)

        # Forced-password-change user does not see restricted navigation
        self.client.force_login(self.student_pwchange)
        pw_resp = self.client.get(reverse('users:password_change'))
        self.assertEqual(pw_resp.status_code, 200)
        self.assertNotContains(pw_resp, 'Lab Reservations')
        self.assertNotContains(pw_resp, f'href="{list_url}"')

    def test_student_and_faculty_dashboards_scoped_links_and_counts(self):
        self._create_res(
            lab=self.lab_a,
            actor=self.student_a,
            title='Student A Own Slot',
            start_time=datetime.time(9, 0),
            end_time=datetime.time(11, 0),
        )
        self._create_res(
            lab=self.lab_a,
            actor=self.student_b,
            title='Student B Private Slot',
            start_time=datetime.time(11, 0),
            end_time=datetime.time(13, 0),
        )
        self._create_res(
            lab=self.lab_b,
            actor=self.faculty,
            title='Faculty Own Slot',
            start_time=datetime.time(10, 0),
            end_time=datetime.time(12, 0),
        )
        self._create_res(
            lab=self.lab_b,
            actor=self.faculty_hod,
            title='HOD Own Slot',
            start_time=datetime.time(14, 0),
            end_time=datetime.time(16, 0),
        )

        # Student A dashboard: own count/list only + working links
        self.client.force_login(self.student_a)
        s_resp = self.client.get(reverse('core:student_dashboard'))
        self.assertEqual(s_resp.status_code, 200)
        self.assertEqual(s_resp.context['reservations_count'], 1)
        self.assertEqual(len(s_resp.context['recent_reservations']), 1)
        self.assertContains(s_resp, 'Request a Lab')
        self.assertContains(s_resp, 'View My Reservations')
        self.assertContains(s_resp, reverse('departments:reservation_create'))
        self.assertContains(s_resp, reverse('departments:reservation_list'))
        self.assertNotContains(s_resp, 'Student B Private Slot')
        self.assertNotContains(s_resp, self.student_b.university_id)
        self.assertNotContains(s_resp, self.student_b.email)
        self.assertEqual(self.client.get(reverse('departments:reservation_create')).status_code, 200)
        self.assertEqual(self.client.get(reverse('departments:reservation_list')).status_code, 200)

        # Faculty dashboard: own count only + working links
        self.client.force_login(self.faculty)
        f_resp = self.client.get(reverse('core:faculty_dashboard'))
        self.assertEqual(f_resp.status_code, 200)
        self.assertEqual(f_resp.context['my_reservations_count'], 1)
        self.assertContains(f_resp, 'Request a Lab')
        self.assertContains(f_resp, 'My Lab Reservations')
        self.assertContains(f_resp, 'View Lab Schedule')
        self.assertContains(f_resp, reverse('departments:reservation_create'))
        self.assertContains(f_resp, reverse('departments:reservation_list'))
        self.assertContains(f_resp, reverse('departments:reservation_schedule'))
        self.assertNotContains(f_resp, 'HOD Own Slot')
        self.assertNotContains(f_resp, self.student_a.university_id)
        self.assertNotContains(f_resp, self.student_a.email)
        self.assertEqual(self.client.get(reverse('departments:reservation_schedule')).status_code, 200)

    def test_lab_incharge_and_admin_dashboards_counts_links_and_privacy(self):
        # Admin dashboard with ZERO pending reservations
        self.client.force_login(self.admin)
        admin_zero = self.client.get(reverse('core:admin_dashboard'))
        self.assertEqual(admin_zero.status_code, 200)
        self.assertEqual(admin_zero.context['pending_reservations_count'], 0)
        self.assertContains(admin_zero, 'Lab Reservations')
        self.assertContains(admin_zero, 'View Pending')
        self.assertContains(admin_zero, reverse('departments:reservation_list'))
        self.assertContains(admin_zero, f"{reverse('departments:reservation_list')}?status=PENDING")

        # One pending reservation in Lab A
        res_a = self._create_res(
            lab=self.lab_a,
            actor=self.student_a,
            title='Lab A Pending One',
            start_time=datetime.time(9, 0),
            end_time=datetime.time(11, 0),
        )
        admin_one = self.client.get(reverse('core:admin_dashboard'))
        self.assertEqual(admin_one.context['pending_reservations_count'], 1)

        # Second pending in Lab B + one approved (should NOT count) + one cancelled (should NOT count)
        self._create_res(
            lab=self.lab_b,
            actor=self.student_b,
            title='Lab B Pending Two',
            start_time=datetime.time(9, 0),
            end_time=datetime.time(11, 0),
        )
        res_approved = self._create_res(
            lab=self.lab_a,
            actor=self.faculty,
            title='Lab A Already Approved',
            start_time=datetime.time(11, 0),
            end_time=datetime.time(13, 0),
        )
        approve_lab_reservation(reservation=res_approved, actor=self.incharge_a)
        res_cancelled = self._create_res(
            lab=self.lab_a,
            actor=self.student_a,
            title='Lab A Cancelled',
            start_time=datetime.time(14, 0),
            end_time=datetime.time(16, 0),
        )
        cancel_lab_reservation(reservation=res_cancelled, actor=self.student_a)

        admin_multi = self.client.get(reverse('core:admin_dashboard'))
        self.assertEqual(admin_multi.context['pending_reservations_count'], 2)
        self.assertEqual(
            self.client.get(f"{reverse('departments:reservation_list')}?status=PENDING").status_code,
            200,
        )

        # Lab In-Charge A sees ONLY Lab A pending (1), safe display name, NO requester USN/email
        self.client.force_login(self.incharge_a)
        lic_resp = self.client.get(reverse('core:lab_incharge_dashboard'))
        self.assertEqual(lic_resp.status_code, 200)
        self.assertEqual(lic_resp.context['pending_reservations_count'], 1)
        self.assertContains(lic_resp, 'Manage Reservations')
        self.assertContains(lic_resp, 'Lab A Pending One')
        self.assertContains(lic_resp, 'Aarav Mehta')
        self.assertNotContains(lic_resp, 'Lab B Pending Two')
        self.assertNotContains(lic_resp, self.student_a.university_id)
        self.assertNotContains(lic_resp, self.student_a.email)
        self.assertContains(lic_resp, reverse('departments:reservation_detail', args=[res_a.pk]))
        self.assertEqual(
            self.client.get(f"{reverse('departments:reservation_list')}?status=PENDING").status_code,
            200,
        )

    def test_permissions_idor_hod_isolation_and_audit_privacy(self):
        res_a = self._create_res(
            lab=self.lab_a,
            actor=self.student_a,
            title='Secret Student A Title',
            purpose='Private student purpose',
        )
        res_b = self._create_res(
            lab=self.lab_b,
            actor=self.student_b,
            title='Lab B Private Title',
            purpose='Private Lab B purpose',
        )

        # Anonymous redirects to login for all 7 reservation routes
        self.client.logout()
        for url in (
            reverse('departments:reservation_list'),
            reverse('departments:reservation_create'),
            reverse('departments:reservation_schedule'),
            reverse('departments:reservation_detail', args=[res_a.pk]),
            reverse('departments:reservation_approve', args=[res_a.pk]),
            reverse('departments:reservation_reject', args=[res_a.pk]),
            reverse('departments:reservation_cancel', args=[res_a.pk]),
        ):
            self.assertEqual(self.client.get(url).status_code, 302)

        # Student B cannot view or cancel Student A's reservation (404), cannot approve/reject (403)
        self.client.force_login(self.student_b)
        self.assertEqual(
            self.client.get(reverse('departments:reservation_detail', args=[res_a.pk])).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(reverse('departments:reservation_cancel', args=[res_a.pk])).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(reverse('departments:reservation_cancel', args=[res_a.pk])).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(reverse('departments:reservation_approve', args=[res_a.pk])).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(reverse('departments:reservation_reject', args=[res_a.pk])).status_code,
            403,
        )

        # List search cannot leak another user's reservation or probe email/USN
        leak_resp = self.client.get(
            reverse('departments:reservation_list'),
            {'q': 'Secret Student A'},
        )
        self.assertEqual(leak_resp.status_code, 200)
        self.assertNotContains(leak_resp, 'Secret Student A Title')

        # Faculty and HOD get NO extra access (404 on others' detail/cancel, 403 on approve/reject)
        for fac in (self.faculty, self.faculty_hod):
            self.client.force_login(fac)
            self.assertEqual(
                self.client.get(reverse('departments:reservation_detail', args=[res_a.pk])).status_code,
                404,
            )
            self.assertEqual(
                self.client.post(reverse('departments:reservation_cancel', args=[res_a.pk])).status_code,
                404,
            )
            self.assertEqual(
                self.client.get(reverse('departments:reservation_approve', args=[res_a.pk])).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(reverse('departments:reservation_approve', args=[res_a.pk])).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(reverse('departments:reservation_reject', args=[res_a.pk])).status_code,
                403,
            )

        # Managers and superuser cannot access requester creation endpoint (403)
        for non_requester in (self.incharge_a, self.admin, self.superuser):
            self.client.force_login(non_requester)
            self.assertEqual(
                self.client.get(reverse('departments:reservation_create')).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(reverse('departments:reservation_create'), {}).status_code,
                403,
            )

        # Lab In-Charge A cannot access Lab B reservation (404 across detail & all decision routes)
        self.client.force_login(self.incharge_a)
        self.assertEqual(
            self.client.get(reverse('departments:reservation_detail', args=[res_b.pk])).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(reverse('departments:reservation_detail', args=[res_b.pk])).status_code,
            405,
        )
        for name in (
            'departments:reservation_approve',
            'departments:reservation_reject',
            'departments:reservation_cancel',
        ):
            self.assertEqual(self.client.get(reverse(name, args=[res_b.pk])).status_code, 404)
            self.assertEqual(self.client.post(reverse(name, args=[res_b.pk])).status_code, 404)

        # Search by requester USN or email returns zero matches even for managers
        usn_search = self.client.get(
            reverse('departments:reservation_list'),
            {'q': self.student_a.university_id},
        )
        self.assertEqual(usn_search.status_code, 200)
        self.assertNotContains(usn_search, 'Secret Student A Title')
        email_search = self.client.get(
            reverse('departments:reservation_list'),
            {'q': self.student_a.email},
        )
        self.assertEqual(email_search.status_code, 200)
        self.assertNotContains(email_search, 'Secret Student A Title')

        # Detail audit privacy: student & faculty NEVER receive audit history
        self.client.force_login(self.student_a)
        own_detail = self.client.get(reverse('departments:reservation_detail', args=[res_a.pk]))
        self.assertEqual(own_detail.status_code, 200)
        self.assertNotIn('recent_audit_entries', own_detail.context)
        self.assertNotContains(own_detail, 'Recent Audit History')

        fac_res = self._create_res(
            lab=self.lab_b,
            actor=self.faculty_hod,
            title='HOD Own Detail',
            start_time=datetime.time(14, 0),
            end_time=datetime.time(16, 0),
        )
        self.client.force_login(self.faculty_hod)
        hod_detail = self.client.get(reverse('departments:reservation_detail', args=[fac_res.pk]))
        self.assertEqual(hod_detail.status_code, 200)
        self.assertNotIn('recent_audit_entries', hod_detail.context)
        self.assertNotContains(hod_detail, 'Recent Audit History')

        # Lab In-Charge A sees audit history with safe actor display name (no requester USN/email)
        self.client.force_login(self.incharge_a)
        mgr_detail = self.client.get(reverse('departments:reservation_detail', args=[res_a.pk]))
        self.assertEqual(mgr_detail.status_code, 200)
        self.assertIn('recent_audit_entries', mgr_detail.context)
        self.assertContains(mgr_detail, 'Recent Audit History')
        self.assertEqual(mgr_detail.context['recent_audit_entries'][0]['actor_display'], 'Aarav Mehta')
        self.assertNotContains(mgr_detail, self.student_a.university_id)
        self.assertNotContains(mgr_detail, self.student_a.email)

    def test_schedule_scoping_privacy_and_invalid_filters(self):
        self._create_res(
            lab=self.lab_a,
            actor=self.student_a,
            title='Own Visible Slot',
            purpose='Own private purpose',
            start_time=datetime.time(9, 0),
            end_time=datetime.time(11, 0),
        )
        self._create_res(
            lab=self.lab_a,
            actor=self.student_b,
            title='Other Student Secret Title',
            purpose='Other student confidential purpose',
            start_time=datetime.time(11, 0),
            end_time=datetime.time(13, 0),
        )
        cancelled_res = self._create_res(
            lab=self.lab_a,
            actor=self.student_b,
            title='Cancelled Secret Title',
            purpose='Should stay hidden from students',
            start_time=datetime.time(14, 0),
            end_time=datetime.time(16, 0),
        )
        cancel_lab_reservation(
            reservation=cancelled_res,
            actor=self.student_b,
            decision_notes='Private cancel note',
        )

        schedule_url = reverse('departments:reservation_schedule')

        # Student A & HOD Faculty get redacted entries and cannot view inactive/cancelled slots
        for viewer, expects_own in ((self.student_a, True), (self.faculty_hod, False)):
            self.client.force_login(viewer)
            resp = self.client.get(
                schedule_url,
                {
                    'laboratory': str(self.lab_a.pk),
                    'date': self.tomorrow.isoformat(),
                    'include_inactive': '1',
                },
            )
            self.assertEqual(resp.status_code, 200)
            self.assertTemplateUsed(resp, 'departments/reservation_schedule.html')
            self.assertFalse(resp.context['is_schedule_manager'])
            entries = resp.context['schedule_entries']
            self.assertEqual(len(entries), 2)  # Cancelled slot excluded despite include_inactive=1
            for entry in entries:
                for forbidden_key in (
                    'title',
                    'purpose',
                    'decision_notes',
                    'expected_attendees',
                    'requester_display',
                    'approver_display',
                ):
                    self.assertNotIn(forbidden_key, entry)
            self.assertNotContains(resp, 'Other Student Secret Title')
            self.assertNotContains(resp, 'Other student confidential purpose')
            self.assertNotContains(resp, 'Cancelled Secret Title')
            self.assertNotContains(resp, 'Private cancel note')
            self.assertNotContains(resp, 'Diya Nair')
            self.assertNotContains(resp, self.student_b.university_id)
            self.assertNotContains(resp, self.student_b.email)
            if expects_own:
                self.assertContains(resp, 'Your Request')
            else:
                self.assertNotContains(resp, 'Your Request')
                self.assertNotContains(resp, 'Own Visible Slot')

        # Student cannot access other department lab or inactive lab via ?laboratory=
        self.client.force_login(self.student_a)
        for blocked_lab in (self.lab_other_dept, self.lab_inactive):
            blocked_resp = self.client.get(
                schedule_url,
                {'laboratory': str(blocked_lab.pk), 'date': self.tomorrow.isoformat()},
            )
            self.assertEqual(blocked_resp.status_code, 200)
            self.assertTrue(blocked_resp.context['invalid_laboratory'])
            self.assertEqual(blocked_resp.context['schedule_entries'], [])

        # Malformed UUID and date return HTTP 200 gracefully without 500
        bad_lab_resp = self.client.get(schedule_url, {'laboratory': 'not-a-uuid'})
        self.assertEqual(bad_lab_resp.status_code, 200)
        self.assertTrue(bad_lab_resp.context['invalid_laboratory'])
        bad_date_resp = self.client.get(
            schedule_url,
            {'laboratory': str(self.lab_a.pk), 'date': 'not-a-date'},
        )
        self.assertEqual(bad_date_resp.status_code, 200)
        self.assertTrue(bad_date_resp.context['invalid_date'])

        # Lab In-Charge A cannot view Lab B schedule, but sees operational fields + include_inactive on Lab A
        self.client.force_login(self.incharge_a)
        cross_lab_sched = self.client.get(
            schedule_url,
            {'laboratory': str(self.lab_b.pk), 'date': self.tomorrow.isoformat()},
        )
        self.assertEqual(cross_lab_sched.status_code, 200)
        self.assertTrue(cross_lab_sched.context['invalid_laboratory'])
        self.assertEqual(cross_lab_sched.context['schedule_entries'], [])

        mgr_sched = self.client.get(
            schedule_url,
            {
                'laboratory': str(self.lab_a.pk),
                'date': self.tomorrow.isoformat(),
                'include_inactive': '1',
            },
        )
        self.assertEqual(mgr_sched.status_code, 200)
        self.assertTrue(mgr_sched.context['is_schedule_manager'])
        self.assertEqual(len(mgr_sched.context['schedule_entries']), 3)
        self.assertContains(mgr_sched, 'Other Student Secret Title')
        self.assertContains(mgr_sched, 'Diya Nair')
        self.assertNotContains(mgr_sched, self.student_b.university_id)
        self.assertNotContains(mgr_sched, self.student_b.email)

        # No-department student/faculty get no available labs and cannot create via forged POST
        for nodept_user in (self.student_nodept, self.faculty_nodept):
            self.client.force_login(nodept_user)
            nd_list = self.client.get(reverse('departments:reservation_list'))
            self.assertEqual(nd_list.status_code, 200)
            self.assertEqual(list(nd_list.context['available_labs']), [])
            self.assertFalse(nd_list.context['can_create_reservation'])

            nd_create = self.client.get(reverse('departments:reservation_create'))
            self.assertEqual(nd_create.status_code, 200)
            self.assertFalse(nd_create.context['has_available_labs'])

            nd_sched = self.client.get(schedule_url)
            self.assertEqual(nd_sched.status_code, 200)
            self.assertEqual(nd_sched.context['available_labs'], [])

            forged = self.client.post(
                reverse('departments:reservation_create'),
                {
                    'laboratory': str(self.lab_a.pk),
                    'title': 'Forged NoDept',
                    'purpose': 'Should be rejected',
                    'reservation_date': self.tomorrow.isoformat(),
                    'start_time': '16:00',
                    'end_time': '17:00',
                    'expected_attendees': '5',
                },
            )
            self.assertEqual(forged.status_code, 200)
            self.assertFalse(LabReservation.objects.filter(title='Forged NoDept').exists())

    def test_create_approve_reject_cancel_workflows_validation_and_csrf(self):
        create_url = reverse('departments:reservation_create')
        list_url = reverse('departments:reservation_list')

        # Student A empty list renders cleanly
        self.client.force_login(self.student_a)
        empty_list = self.client.get(list_url)
        self.assertEqual(empty_list.status_code, 200)
        self.assertTemplateUsed(empty_list, 'departments/reservation_list.html')
        self.assertContains(empty_list, 'No lab reservations found matching your scope and filters.')

        # Create form preselection honors permitted lab and ignores unauthorized/malformed lab
        pre_ok = self.client.get(create_url, {'laboratory': str(self.lab_a.pk)})
        self.assertEqual(pre_ok.status_code, 200)
        self.assertTemplateUsed(pre_ok, 'departments/reservation_create_form.html')
        self.assertEqual(pre_ok.context['form'].initial.get('laboratory'), self.lab_a)
        self.assertContains(pre_ok, 'csrfmiddlewaretoken')

        pre_bad = self.client.get(create_url, {'laboratory': str(self.lab_other_dept.pk)})
        self.assertEqual(pre_bad.status_code, 200)
        self.assertNotIn('laboratory', pre_bad.context['form'].initial)

        # Validation failures (blank fields, past date, overlap, other-dept lab) do not create records
        yesterday = timezone.localdate() - datetime.timedelta(days=1)
        audit_before = AuditLog.objects.count()
        invalid_resp = self.client.post(
            create_url,
            {
                'laboratory': str(self.lab_a.pk),
                'title': '   ',
                'purpose': 'Valid purpose',
                'reservation_date': yesterday.isoformat(),
                'start_time': '11:00',
                'end_time': '10:00',
                'expected_attendees': '999',
            },
        )
        self.assertEqual(invalid_resp.status_code, 200)
        self.assertIn('title', invalid_resp.context['form'].errors)
        self.assertEqual(LabReservation.objects.count(), 0)
        self.assertEqual(AuditLog.objects.count(), audit_before)

        past_resp = self.client.post(
            create_url,
            {
                'laboratory': str(self.lab_a.pk),
                'title': 'Past Date Try',
                'purpose': 'Should fail service validation',
                'reservation_date': yesterday.isoformat(),
                'start_time': '10:00',
                'end_time': '11:00',
                'expected_attendees': '10',
            },
        )
        self.assertEqual(past_resp.status_code, 200)
        self.assertIn('reservation_date', past_resp.context['form'].errors)

        # Valid create workflow
        ok_create = self.client.post(
            create_url,
            {
                'laboratory': str(self.lab_a.pk),
                'title': 'AI Workshop',
                'purpose': 'Student technical workshop',
                'reservation_date': self.day_after.isoformat(),
                'start_time': '09:00',
                'end_time': '11:00',
                'expected_attendees': '25',
            },
        )
        self.assertRedirects(ok_create, list_url)
        res = LabReservation.objects.get(title='AI Workshop')
        self.assertEqual(res.status, LabReservation.ReservationStatus.PENDING)

        # Overlapping create surfaces non-field error cleanly
        overlap_resp = self.client.post(
            create_url,
            {
                'laboratory': str(self.lab_a.pk),
                'title': 'Overlapping Workshop',
                'purpose': 'Should conflict',
                'reservation_date': self.day_after.isoformat(),
                'start_time': '10:00',
                'end_time': '12:00',
                'expected_attendees': '10',
            },
        )
        self.assertEqual(overlap_resp.status_code, 200)
        self.assertTrue(overlap_resp.context['form'].non_field_errors())
        self.assertFalse(LabReservation.objects.filter(title='Overlapping Workshop').exists())

        # GET confirmation pages render all templates and do NOT mutate state
        self.client.force_login(self.incharge_a)
        approve_url = reverse('departments:reservation_approve', args=[res.pk])
        reject_url = reverse('departments:reservation_reject', args=[res.pk])
        cancel_url = reverse('departments:reservation_cancel', args=[res.pk])
        detail_url = reverse('departments:reservation_detail', args=[res.pk])

        approve_get = self.client.get(approve_url)
        self.assertEqual(approve_get.status_code, 200)
        self.assertTemplateUsed(approve_get, 'departments/reservation_approve_confirm.html')
        reject_get = self.client.get(reject_url)
        self.assertEqual(reject_get.status_code, 200)
        self.assertTemplateUsed(reject_get, 'departments/reservation_reject_confirm.html')
        cancel_get = self.client.get(cancel_url)
        self.assertEqual(cancel_get.status_code, 200)
        self.assertTemplateUsed(cancel_get, 'departments/reservation_cancel_confirm.html')
        res.refresh_from_db()
        self.assertEqual(res.status, LabReservation.ReservationStatus.PENDING)

        # Approve POST succeeds and updates decision_notes
        approve_post = self.client.post(approve_url, {'decision_notes': 'Approved for workshop'})
        self.assertRedirects(approve_post, detail_url)
        res.refresh_from_db()
        self.assertEqual(res.status, LabReservation.ReservationStatus.APPROVED)
        self.assertEqual(res.decision_notes, 'Approved for workshop')

        # Repeating approve fails cleanly with error message and keeps APPROVED
        repeat_approve = self.client.post(approve_url, {'decision_notes': 'Again'})
        self.assertEqual(repeat_approve.status_code, 200)
        self.assertTrue(repeat_approve.context['form'].non_field_errors())
        res.refresh_from_db()
        self.assertEqual(res.status, LabReservation.ReservationStatus.APPROVED)

        # Student cannot cancel their own APPROVED reservation
        self.client.force_login(self.student_a)
        student_cancel_approved = self.client.post(cancel_url, {'decision_notes': 'Changed mind'})
        self.assertEqual(student_cancel_approved.status_code, 200)
        self.assertTrue(student_cancel_approved.context['form'].non_field_errors())
        res.refresh_from_db()
        self.assertEqual(res.status, LabReservation.ReservationStatus.APPROVED)

        # Manager can cancel APPROVED reservation
        self.client.force_login(self.incharge_a)
        mgr_cancel = self.client.post(cancel_url, {'decision_notes': 'Lab maintenance'})
        self.assertRedirects(mgr_cancel, detail_url)
        res.refresh_from_db()
        self.assertEqual(res.status, LabReservation.ReservationStatus.CANCELLED)

        # Reject workflow on a second reservation (and student can cancel own PENDING)
        res_reject = self._create_res(
            lab=self.lab_a,
            actor=self.student_a,
            title='To Reject',
            reservation_date=self.day_after,
            start_time=datetime.time(13, 0),
            end_time=datetime.time(14, 0),
        )
        reject_post = self.client.post(
            reverse('departments:reservation_reject', args=[res_reject.pk]),
            {'decision_notes': 'Slot reserved for exam'},
        )
        self.assertRedirects(reject_post, reverse('departments:reservation_detail', args=[res_reject.pk]))
        res_reject.refresh_from_db()
        self.assertEqual(res_reject.status, LabReservation.ReservationStatus.REJECTED)

        # Student can cancel their own PENDING reservation
        res_student_cancel = self._create_res(
            lab=self.lab_a,
            actor=self.student_a,
            title='Student Pending Cancellation',
            reservation_date=self.day_after,
            start_time=datetime.time(15, 0),
            end_time=datetime.time(16, 0),
        )
        self.client.force_login(self.student_a)
        student_cancel_post = self.client.post(
            reverse('departments:reservation_cancel', args=[res_student_cancel.pk]),
            {'decision_notes': 'Student no longer needs the slot'},
        )
        self.assertRedirects(
            student_cancel_post,
            reverse('departments:reservation_detail', args=[res_student_cancel.pk]),
        )
        res_student_cancel.refresh_from_db()
        self.assertEqual(res_student_cancel.status, LabReservation.ReservationStatus.CANCELLED)
        self.assertEqual(res_student_cancel.decision_notes, 'Student no longer needs the slot')

        # CSRF enforcement rejects tokenless POST across create/approve/reject/cancel
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.student_a)
        self.assertEqual(csrf_client.post(create_url, {}).status_code, 403)
        self.assertEqual(csrf_client.post(cancel_url, {}).status_code, 403)
        csrf_client.force_login(self.incharge_a)
        self.assertEqual(csrf_client.post(approve_url, {}).status_code, 403)
        self.assertEqual(csrf_client.post(reject_url, {}).status_code, 403)


class DepartmentAndReservationAdminSecurityTests(TestCase):
    def setUp(self):
        self.student = User.objects.create_user(
            username='deptsec_student',
            email='deptsec_student@college.edu',
            university_id='DSEC-STU-01',
            password='Password123!',
            role=User.Role.STUDENT,
            must_change_password=False,
        )
        self.faculty = User.objects.create_user(
            username='deptsec_faculty',
            email='deptsec_faculty@college.edu',
            university_id='DSEC-FAC-01',
            password='Password123!',
            role=User.Role.FACULTY,
            must_change_password=False,
        )
        self.hod_faculty = User.objects.create_user(
            username='deptsec_hod_faculty',
            email='deptsec_hod_faculty@college.edu',
            university_id='DSEC-HOD-01',
            password='Password123!',
            role=User.Role.FACULTY,
            must_change_password=False,
        )
        self.incharge_multi = User.objects.create_user(
            username='deptsec_incharge_multi',
            email='deptsec_incharge_multi@college.edu',
            university_id='DSEC-LAB-01',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            must_change_password=False,
        )
        self.incharge_other = User.objects.create_user(
            username='deptsec_incharge_other',
            email='deptsec_incharge_other@college.edu',
            university_id='DSEC-LAB-02',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            must_change_password=False,
        )
        self.unassigned_incharge = User.objects.create_user(
            username='deptsec_incharge_unassigned',
            email='deptsec_incharge_unassigned@college.edu',
            university_id='DSEC-LAB-03',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            must_change_password=False,
        )
        self.inactive_incharge = User.objects.create_user(
            username='deptsec_incharge_inactive',
            email='deptsec_incharge_inactive@college.edu',
            university_id='DSEC-LAB-04',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            must_change_password=False,
        )
        self.inactive_incharge.is_active = False
        self.inactive_incharge.save(update_fields=['is_active'])

        self.admin_user = User.objects.create_user(
            username='deptsec_admin',
            email='deptsec_admin@college.edu',
            university_id='DSEC-ADM-01',
            password='Password123!',
            role=User.Role.ADMIN,
            must_change_password=False,
        )
        self.inactive_admin = User.objects.create_user(
            username='deptsec_inactive_admin',
            email='deptsec_inactive_admin@college.edu',
            university_id='DSEC-ADM-02',
            password='Password123!',
            role=User.Role.ADMIN,
            must_change_password=False,
        )
        self.inactive_admin.is_active = False
        self.inactive_admin.save(update_fields=['is_active'])

        self.superuser = User.objects.create_superuser(
            username='deptsec_superuser',
            email='deptsec_superuser@college.edu',
            university_id='DSEC-SUP-01',
            password='Password123!',
        )
        self.inactive_superuser = User.objects.create_superuser(
            username='deptsec_inactive_superuser',
            email='deptsec_inactive_superuser@college.edu',
            university_id='DSEC-SUP-02',
            password='Password123!',
        )
        self.inactive_superuser.is_active = False
        self.inactive_superuser.save(update_fields=['is_active'])

        self.dept = Department.objects.create(
            name='Security Test Department',
            code='DSEC',
            hod=self.hod_faculty,
        )
        self.lab_1 = Laboratory.objects.create(
            department=self.dept,
            name='Security Lab Alpha',
            code='DSEC-LAB-101',
            building='Block A',
            room_number='101',
            in_charge=self.incharge_multi,
        )
        self.lab_2 = Laboratory.objects.create(
            department=self.dept,
            name='Security Lab Beta',
            code='DSEC-LAB-102',
            building='Block A',
            room_number='102',
            in_charge=self.incharge_multi,
        )
        self.lab_3 = Laboratory.objects.create(
            department=self.dept,
            name='Security Lab Gamma',
            code='DSEC-LAB-103',
            building='Block B',
            room_number='103',
            in_charge=self.incharge_other,
        )

        res_date = timezone.localdate() + datetime.timedelta(days=2)
        self.res_1 = create_lab_reservation(
            laboratory=self.lab_1,
            actor=self.student,
            title='Alpha Practical Session',
            purpose='Lab session in Alpha',
            reservation_date=res_date,
            start_time=datetime.time(9, 0),
            end_time=datetime.time(10, 0),
            expected_attendees=15,
        )
        self.res_2 = create_lab_reservation(
            laboratory=self.lab_2,
            actor=self.faculty,
            title='Beta Workshop Session',
            purpose='Workshop in Beta',
            reservation_date=res_date,
            start_time=datetime.time(11, 0),
            end_time=datetime.time(12, 0),
            expected_attendees=20,
        )
        self.res_3 = create_lab_reservation(
            laboratory=self.lab_3,
            actor=self.student,
            title='Gamma Secret Session',
            purpose='Session in Gamma',
            reservation_date=res_date,
            start_time=datetime.time(14, 0),
            end_time=datetime.time(15, 0),
            expected_attendees=10,
        )

        self.dept_admin = admin.site._registry[Department]
        self.lab_admin = admin.site._registry[Laboratory]
        self.res_admin = admin.site._registry[LabReservation]

    def _request_for(self, user):
        return type('Request', (), {'user': user})()

    def test_active_admin_and_superuser_have_full_dept_lab_and_readonly_reservation_access(self):
        for actor in (self.admin_user, self.superuser):
            request = self._request_for(actor)

            for model_admin, obj in ((self.dept_admin, self.dept), (self.lab_admin, self.lab_1)):
                with self.subTest(user=actor.username, model=model_admin.model.__name__):
                    self.assertTrue(model_admin.has_module_permission(request))
                    self.assertTrue(model_admin.has_view_permission(request, obj))
                    self.assertTrue(model_admin.has_add_permission(request))
                    self.assertTrue(model_admin.has_change_permission(request, obj))
                    self.assertTrue(model_admin.has_delete_permission(request, obj))

            with self.subTest(user=actor.username, model='LabReservation'):
                self.assertTrue(self.res_admin.has_module_permission(request))
                self.assertTrue(self.res_admin.has_view_permission(request))
                self.assertTrue(self.res_admin.has_view_permission(request, self.res_1))
                self.assertTrue(self.res_admin.has_view_permission(request, self.res_3))
                self.assertFalse(self.res_admin.has_add_permission(request))
                self.assertFalse(self.res_admin.has_change_permission(request, self.res_1))
                self.assertFalse(self.res_admin.has_delete_permission(request, self.res_1))
                self.assertEqual(
                    set(self.res_admin.get_queryset(request).values_list('pk', flat=True)),
                    {self.res_1.pk, self.res_2.pk, self.res_3.pk},
                )

    def test_non_admin_and_inactive_users_denied_department_and_laboratory_admin(self):
        denied_users = (
            self.student,
            self.faculty,
            self.hod_faculty,
            self.incharge_multi,
            self.unassigned_incharge,
            self.inactive_incharge,
            self.inactive_admin,
            self.inactive_superuser,
            AnonymousUser(),
        )

        for actor in denied_users:
            request = self._request_for(actor)
            for model_admin, obj in ((self.dept_admin, self.dept), (self.lab_admin, self.lab_1)):
                with self.subTest(user=getattr(actor, 'username', 'anon'), model=model_admin.model.__name__):
                    self.assertFalse(model_admin.has_module_permission(request))
                    self.assertFalse(model_admin.has_view_permission(request, obj))
                    self.assertFalse(model_admin.has_add_permission(request))
                    self.assertFalse(model_admin.has_change_permission(request, obj))
                    self.assertFalse(model_admin.has_delete_permission(request, obj))
                    self.assertEqual(model_admin.get_queryset(request).count(), 0)

    def test_denied_users_cannot_access_lab_reservation_admin(self):
        denied_users = (
            self.student,
            self.faculty,
            self.hod_faculty,
            self.unassigned_incharge,
            self.inactive_incharge,
            self.inactive_admin,
            self.inactive_superuser,
            AnonymousUser(),
        )

        for actor in denied_users:
            request = self._request_for(actor)
            with self.subTest(user=getattr(actor, 'username', 'anon')):
                self.assertFalse(self.res_admin.has_module_permission(request))
                self.assertFalse(self.res_admin.has_view_permission(request))
                self.assertFalse(self.res_admin.has_view_permission(request, self.res_1))
                self.assertFalse(self.res_admin.has_add_permission(request))
                self.assertFalse(self.res_admin.has_change_permission(request, self.res_1))
                self.assertFalse(self.res_admin.has_delete_permission(request, self.res_1))
                self.assertEqual(self.res_admin.get_queryset(request).count(), 0)

    def test_assigned_incharge_with_multiple_labs_has_scoped_readonly_reservation_access(self):
        request = self._request_for(self.incharge_multi)

        self.assertTrue(self.res_admin.has_module_permission(request))
        self.assertTrue(self.res_admin.has_view_permission(request))
        self.assertTrue(self.res_admin.has_view_permission(request, self.res_1))
        self.assertTrue(self.res_admin.has_view_permission(request, self.res_2))
        self.assertFalse(self.res_admin.has_view_permission(request, self.res_3))

        self.assertFalse(self.res_admin.has_add_permission(request))
        self.assertFalse(self.res_admin.has_change_permission(request, self.res_1))
        self.assertFalse(self.res_admin.has_delete_permission(request, self.res_1))

        scoped_pks = set(self.res_admin.get_queryset(request).values_list('pk', flat=True))
        self.assertEqual(scoped_pks, {self.res_1.pk, self.res_2.pk})

    def test_direct_changelist_and_object_urls_enforce_policy(self):
        dept_list_url = reverse('admin:departments_department_changelist')
        lab_list_url = reverse('admin:departments_laboratory_changelist')
        res_list_url = reverse('admin:departments_labreservation_changelist')
        res_add_url = reverse('admin:departments_labreservation_add')
        res_1_change_url = reverse('admin:departments_labreservation_change', args=[self.res_1.pk])
        res_3_change_url = reverse('admin:departments_labreservation_change', args=[self.res_3.pk])
        res_1_delete_url = reverse('admin:departments_labreservation_delete', args=[self.res_1.pk])

        # Active Admin and active superuser can access all three changelists and view reservation detail
        for actor in (self.admin_user, self.superuser):
            self.client.force_login(actor)
            self.assertEqual(self.client.get(dept_list_url).status_code, 200)
            self.assertEqual(self.client.get(lab_list_url).status_code, 200)
            res_resp = self.client.get(res_list_url)
            self.assertEqual(res_resp.status_code, 200)
            self.assertContains(res_resp, 'Alpha Practical Session')
            self.assertContains(res_resp, 'Gamma Secret Session')
            self.assertEqual(self.client.get(res_1_change_url).status_code, 200)
            self.assertEqual(self.client.get(res_add_url).status_code, 403)
            self.assertEqual(self.client.get(res_1_delete_url).status_code, 403)

        # Assigned Lab In-Charge: denied dept/lab, allowed scoped reservation changelist & own object view
        self.client.force_login(self.incharge_multi)
        self.assertEqual(self.client.get(dept_list_url).status_code, 403)
        self.assertEqual(self.client.get(lab_list_url).status_code, 403)
        self.assertEqual(self.client.get(res_1_change_url).status_code, 200)
        self.assertEqual(self.client.get(res_add_url).status_code, 403)
        self.assertEqual(self.client.get(res_1_delete_url).status_code, 403)

        # Direct object URL for another lab's reservation must not succeed
        other_obj_resp = self.client.get(res_3_change_url)
        self.assertNotEqual(other_obj_resp.status_code, 200)

        # Denied roles (including HOD faculty, unassigned incharge, inactive admin/superuser)
        for actor in (
            self.student,
            self.faculty,
            self.hod_faculty,
            self.unassigned_incharge,
            self.inactive_admin,
            self.inactive_superuser,
        ):
            self.client.force_login(actor)
            for url in (dept_list_url, lab_list_url, res_list_url, res_1_change_url):
                resp = self.client.get(url)
                self.assertNotEqual(resp.status_code, 200)

    def test_reservation_changelist_search_filter_and_counts_are_isolated(self):
        res_list_url = reverse('admin:departments_labreservation_changelist')
        self.client.force_login(self.incharge_multi)

        # Changelist shows only assigned labs' reservations and does not leak other lab in filter sidebar
        resp = self.client.get(res_list_url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Alpha Practical Session')
        self.assertContains(resp, 'Beta Workshop Session')
        self.assertNotContains(resp, 'Gamma Secret Session')
        self.assertNotContains(resp, 'DSEC-LAB-103')
        self.assertContains(resp, '2 Lab Reservations')

        # Searching for another lab's reservation title returns 0 results
        search_other = self.client.get(res_list_url, {'q': 'Gamma Secret Session'})
        self.assertEqual(search_other.status_code, 200)
        self.assertNotContains(search_other, 'DSEC-LAB-103')
        self.assertContains(search_other, '0 results')
        self.assertContains(search_other, '0 Lab Reservations')

        # Filtering directly by another lab's UUID returns 0 results
        filter_other = self.client.get(res_list_url, {'laboratory__id__exact': str(self.lab_3.pk)})
        self.assertEqual(filter_other.status_code, 200)
        self.assertNotContains(filter_other, 'Gamma Secret Session')
        self.assertContains(filter_other, '0 Lab Reservations')

    def test_reservation_admin_blocks_mutations_and_bulk_delete(self):
        res_list_url = reverse('admin:departments_labreservation_changelist')
        res_1_change_url = reverse('admin:departments_labreservation_change', args=[self.res_1.pk])
        factory = RequestFactory()

        for actor in (self.admin_user, self.superuser, self.incharge_multi):
            request = factory.get(res_list_url)
            request.user = actor
            self.assertNotIn('delete_selected', self.res_admin.get_actions(request))

            self.client.force_login(actor)
            post_change = self.client.post(res_1_change_url, {'title': 'Tampered Title'})
            self.assertEqual(post_change.status_code, 403)

            post_bulk_delete = self.client.post(
                res_list_url,
                {
                    'action': 'delete_selected',
                    '_selected_action': [str(self.res_1.pk)],
                },
            )
            self.assertIn(post_bulk_delete.status_code, (200, 302, 403))
            if post_bulk_delete.status_code == 200:
                self.assertNotContains(post_bulk_delete, 'delete_selected')

        self.res_1.refresh_from_db()
        self.assertEqual(self.res_1.title, 'Alpha Practical Session')
        self.assertTrue(LabReservation.objects.filter(pk=self.res_1.pk).exists())
