import datetime
import json
import threading
from unittest.mock import patch

from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.db import IntegrityError, connections
from django.test import TestCase, TransactionTestCase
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
        self.assertEqual(sorted(item[0] for item in outcomes), ['ok', 'validation_error'])
        self.assertEqual(
            AuditLog.objects.filter(
                target_model='LabReservation',
                changes__event='lab_reservation_created',
            ).count(),
            1,
        )
