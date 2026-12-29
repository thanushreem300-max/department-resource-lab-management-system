from unittest.mock import patch

from decimal import Decimal
from types import SimpleNamespace

from django.contrib import admin
from django.contrib.auth.models import AnonymousUser, Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.db import DataError, IntegrityError, ProgrammingError, connection, transaction
from django.db.models.deletion import ProtectedError
from django.template.loader import render_to_string
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from apps.core.models import AuditLog
from apps.departments.models import Department, Laboratory
from apps.inventory.models import Resource, ResourceCategory
from apps.maintenance.admin import (
    MaintenanceTicketAdminForm,
    RepairHistoryInline,
)
from apps.maintenance.forms import ComplaintStatusUpdateForm
from apps.maintenance.models import MaintenanceTicket, RepairHistory
from apps.maintenance.services import (
    TERMINAL_TICKET_STATUSES,
    _is_ticket_number_collision,
    create_maintenance_ticket,
    get_allowed_next_statuses,
    get_ticket_laboratory,
    record_repair_history,
    update_maintenance_ticket_status,
)
from apps.maintenance.views import _build_ticket_manage_context
from apps.users.models import User
from apps.workstations.models import Workstation


class LabComplaintAndMaintenanceTests(TestCase):
    def setUp(self):
        call_command('seed_aiml_inventory')
        self.lab_a = Laboratory.objects.get(room_number='721A')
        self.lab_b = Laboratory.objects.get(room_number='721B')
        self.res_a = Resource.objects.get(asset_tag='BIT-AIML-721A-03')
        self.res_b = Resource.objects.get(asset_tag='BIT-AIML-721B-13')

        self.student_one = User.objects.create_user(
            username='cmp_student1',
            email='cmp_s1@college.edu',
            university_id='1BI22AI011',
            password='Password123!',
            role=User.Role.STUDENT,
            first_name='Asha',
            last_name='K',
            must_change_password=False,
        )
        self.student_two = User.objects.create_user(
            username='cmp_student2',
            email='cmp_s2@college.edu',
            university_id='1BI22AI012',
            password='Password123!',
            role=User.Role.STUDENT,
            must_change_password=False,
        )
        self.faculty = User.objects.create_user(
            username='cmp_faculty',
            email='cmp_f@college.edu',
            university_id='FAC-CMP-01',
            password='Password123!',
            role=User.Role.FACULTY,
            department=self.lab_a.department,
            must_change_password=False,
        )
        self.incharge_a = User.objects.create_user(
            username='cmp_incharge_a',
            email='cmp_in_a@college.edu',
            university_id='STF-CMP-01',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            first_name='Keerti',
            last_name='Kumar',
            must_change_password=False,
        )
        self.lab_a.in_charge = self.incharge_a
        self.lab_a.save(update_fields=['in_charge'])

        self.admin = User.objects.create_user(
            username='cmp_admin',
            email='cmp_ad@college.edu',
            university_id='ADM-CMP-01',
            password='Password123!',
            role=User.Role.ADMIN,
            must_change_password=False,
        )

    def test_student_report_lab_problem_and_isolation(self):
        self.client.force_login(self.student_one)

        # Mismatched lab and equipment rejected
        mismatch = self.client.post(
            reverse('maintenance:report_problem'),
            {
                'laboratory': self.lab_a.pk,
                'category': MaintenanceTicket.ProblemCategory.OTHER_FACILITIES,
                'resource': self.res_b.pk,
                'title': 'Wrong lab equipment',
                'description': 'Should fail validation.',
            },
        )
        self.assertEqual(mismatch.status_code, 200)
        self.assertEqual(MaintenanceTicket.objects.count(), 0)

        # Valid facility report without optional equipment (e.g. Internet / Wi-Fi)
        ok_facility = self.client.post(
            reverse('maintenance:report_problem'),
            {
                'laboratory': self.lab_a.pk,
                'category': MaintenanceTicket.ProblemCategory.INTERNET_WIFI,
                'title': 'Wi-Fi dropping in Room 721A',
                'description': 'Connection drops every 10 minutes near back row.',
            },
        )
        self.assertRedirects(ok_facility, reverse('maintenance:student_list'))

        # Valid equipment-specific report
        ok_equip = self.client.post(
            reverse('maintenance:report_problem'),
            {
                'laboratory': self.lab_b.pk,
                'category': MaintenanceTicket.ProblemCategory.OTHER_FACILITIES,
                'resource': self.res_b.pk,
                'title': 'Printer paper jam in 721B',
                'description': 'Tray 1 jams repeatedly.',
            },
        )
        self.assertRedirects(ok_equip, reverse('maintenance:student_list'))

        tickets = MaintenanceTicket.objects.filter(reported_by=self.student_one)
        self.assertEqual(tickets.count(), 2)
        for t in tickets:
            self.assertTrue(t.ticket_number.startswith('MNT-'))
            self.assertEqual(t.status, MaintenanceTicket.MaintenanceStatus.OPEN)

        # Student two cannot view student one's complaint
        self.client.force_login(self.student_two)
        first_ticket = tickets.first()
        self.assertEqual(
            self.client.get(reverse('maintenance:student_detail', args=[first_ticket.pk])).status_code,
            403,
        )

    def test_incharge_admin_and_faculty_complaint_workflows_and_dashboard_counts(self):
        t_a = MaintenanceTicket.objects.create(
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.AC,
            reported_by=self.student_one,
            title='AC cooling issue in 721A',
            description='2 ton AC not cooling properly.',
        )
        t_b = MaintenanceTicket.objects.create(
            laboratory=self.lab_b,
            category=MaintenanceTicket.ProblemCategory.PROJECTOR,
            reported_by=self.student_one,
            title='Projector flicker in 721B',
            description='HDMI input flickers.',
        )

        # Lab In-Charge sees only assigned lab_a complaints and can update status + remarks
        self.client.force_login(self.incharge_a)
        list_resp = self.client.get(reverse('maintenance:ticket_list'))
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, t_a.ticket_number)
        self.assertNotContains(list_resp, t_b.ticket_number)

        # Forbidden to view/update unassigned lab_b complaint
        self.assertEqual(self.client.get(reverse('maintenance:ticket_detail', args=[t_b.pk])).status_code, 403)

        # Update lab_a complaint to IN_PROGRESS then RESOLVED
        self.client.post(
            reverse('maintenance:ticket_detail', args=[t_a.pk]),
            {
                'status': MaintenanceTicket.MaintenanceStatus.IN_PROGRESS,
                'resolution_remarks': 'Technician inspecting compressor.',
            },
        )
        t_a.refresh_from_db()
        self.assertEqual(t_a.status, MaintenanceTicket.MaintenanceStatus.IN_PROGRESS)
        self.assertEqual(t_a.updated_by, self.incharge_a)
        self.assertIsNotNone(t_a.status_updated_at)

        self.client.post(
            reverse('maintenance:ticket_detail', args=[t_a.pk]),
            {
                'status': MaintenanceTicket.MaintenanceStatus.RESOLVED,
                'resolution_remarks': 'Cleaned filter and restored cooling.',
            },
        )
        t_a.refresh_from_db()
        self.assertEqual(t_a.status, MaintenanceTicket.MaintenanceStatus.RESOLVED)
        self.assertIsNotNone(t_a.resolved_at)

        # Student sees updated status & resolution remarks
        self.client.force_login(self.student_one)
        s_detail = self.client.get(reverse('maintenance:student_detail', args=[t_a.pk]))
        self.assertContains(s_detail, 'Resolved')
        self.assertContains(s_detail, 'Cleaned filter and restored cooling.')

        # Admin monitors both labs and sees accurate dashboard counts (1 open, 2 total)
        self.client.force_login(self.admin)
        admin_list = self.client.get(reverse('maintenance:ticket_list'))
        self.assertContains(admin_list, t_a.ticket_number)
        self.assertContains(admin_list, t_b.ticket_number)
        self.assertContains(admin_list, 'Cleaned filter and restored cooling.')

        dash_resp = self.client.get(reverse('core:admin_dashboard'))
        self.assertEqual(dash_resp.context['open_tickets_count'], 1)
        self.assertEqual(dash_resp.context['total_tickets_count'], 2)

        # Faculty has read-only visibility and cannot manage/update complaints or report student complaints
        self.client.force_login(self.faculty)
        fac_reports = self.client.get(reverse('maintenance:faculty_reports'))
        self.assertEqual(fac_reports.status_code, 200)
        self.assertContains(fac_reports, 'John McCarthy Laboratory')
        self.assertContains(fac_reports, t_a.ticket_number)
        self.assertContains(fac_reports, t_b.ticket_number)
        self.assertEqual(self.client.get(reverse('maintenance:ticket_detail', args=[t_a.pk])).status_code, 403)
        self.assertEqual(self.client.get(reverse('maintenance:report_problem')).status_code, 403)


class MaintenanceReliabilityAndServiceTests(TestCase):
    """Stage 6A tests for UUID safety, transactional services, lifecycle, privacy, and XSS safety."""

    def setUp(self):
        call_command('seed_aiml_inventory')
        self.lab_a = Laboratory.objects.get(room_number='721A')
        self.lab_b = Laboratory.objects.get(room_number='721B')
        self.lab_inactive = Laboratory.objects.create(
            department=self.lab_a.department,
            name='Closed Lab',
            code='AIML-LAB-CLS',
            building='Block Z',
            room_number='998',
            seating_capacity=10,
            total_workstations=5,
            is_active=False,
        )
        self.res_a = Resource.objects.get(asset_tag='BIT-AIML-721A-03')
        self.res_b = Resource.objects.get(asset_tag='BIT-AIML-721B-13')

        self.student_one = User.objects.create_user(
            username='rel_student1',
            email='rel_s1@college.edu',
            university_id='1BI22AI801',
            password='Password123!',
            role=User.Role.STUDENT,
            department=self.lab_a.department,
            must_change_password=False,
        )
        self.student_two = User.objects.create_user(
            username='rel_student2',
            email='rel_s2@college.edu',
            university_id='1BI22AI802',
            password='Password123!',
            role=User.Role.STUDENT,
            department=self.lab_a.department,
            must_change_password=False,
        )
        self.student_inactive = User.objects.create_user(
            username='rel_student_inact',
            email='rel_si@college.edu',
            university_id='1BI22AI809',
            password='Password123!',
            role=User.Role.STUDENT,
            is_active=False,
            must_change_password=False,
        )
        self.faculty = User.objects.create_user(
            username='rel_faculty',
            email='rel_f@college.edu',
            university_id='FAC-REL-01',
            password='Password123!',
            role=User.Role.FACULTY,
            department=self.lab_a.department,
            must_change_password=False,
        )
        self.incharge_a = User.objects.create_user(
            username='rel_incharge_a',
            email='rel_in_a@college.edu',
            university_id='STF-REL-A',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            must_change_password=False,
        )
        self.lab_a.in_charge = self.incharge_a
        self.lab_a.save(update_fields=['in_charge'])

        self.incharge_b = User.objects.create_user(
            username='rel_incharge_b',
            email='rel_in_b@college.edu',
            university_id='STF-REL-B',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            must_change_password=False,
        )
        self.lab_b.in_charge = self.incharge_b
        self.lab_b.save(update_fields=['in_charge'])

        self.admin = User.objects.create_user(
            username='rel_admin',
            email='rel_ad@college.edu',
            university_id='ADM-REL-01',
            password='Password123!',
            role=User.Role.ADMIN,
            must_change_password=False,
        )
        self.superuser = User.objects.create_superuser(
            username='rel_super',
            email='rel_sup@college.edu',
            university_id='SUP-REL-01',
            password='Password123!',
        )

    def test_ticket_list_malformed_laboratory_uuid_and_valid_filters(self):
        t_a = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.AC,
            title='AC noise 721A',
            description='Rattling noise.',
        )
        t_b = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_b,
            category=MaintenanceTicket.ProblemCategory.PROJECTOR,
            title='Projector dim 721B',
            description='Bulb dim.',
        )
        update_maintenance_ticket_status(
            ticket=t_a,
            actor=self.incharge_a,
            status=MaintenanceTicket.MaintenanceStatus.IN_PROGRESS,
            resolution_remarks='Inspecting fan.',
        )

        self.client.force_login(self.admin)
        list_url = reverse('maintenance:ticket_list')

        bad_resp = self.client.get(list_url, {'laboratory': 'not-a-uuid'})
        self.assertEqual(bad_resp.status_code, 200)
        self.assertTrue(bad_resp.context['invalid_laboratory'])
        self.assertEqual(list(bad_resp.context['tickets']), [])
        self.assertContains(bad_resp, 'The selected laboratory filter is invalid.')

        filtered = self.client.get(
            list_url,
            {
                'laboratory': str(self.lab_a.pk),
                'category': MaintenanceTicket.ProblemCategory.AC,
                'status': MaintenanceTicket.MaintenanceStatus.IN_PROGRESS,
            },
        )
        self.assertEqual(filtered.status_code, 200)
        self.assertFalse(filtered.context['invalid_laboratory'])
        self.assertEqual([t.pk for t in filtered.context['tickets']], [t_a.pk])
        self.assertNotContains(filtered, t_b.ticket_number)

    def test_create_service_authorization_validation_audit_and_rollback(self):
        audit_before = AuditLog.objects.count()
        for bad_actor in (
            None,
            AnonymousUser(),
            self.student_inactive,
            self.faculty,
            self.incharge_a,
            self.admin,
            self.superuser,
        ):
            with self.assertRaises(PermissionDenied):
                create_maintenance_ticket(
                    actor=bad_actor,
                    laboratory=self.lab_a,
                    category=MaintenanceTicket.ProblemCategory.AC,
                    title='Unauthorized',
                    description='Should fail.',
                )

        # Validation failures
        with self.assertRaises(ValidationError) as ctx_blank:
            create_maintenance_ticket(
                actor=self.student_one,
                laboratory=self.lab_a,
                category=MaintenanceTicket.ProblemCategory.AC,
                title='   ',
                description=' ',
            )
        self.assertIn('title', ctx_blank.exception.message_dict)
        self.assertIn('description', ctx_blank.exception.message_dict)

        with self.assertRaises(ValidationError) as ctx_cat:
            create_maintenance_ticket(
                actor=self.student_one,
                laboratory=self.lab_a,
                category='INVALID_CATEGORY',
                title='Bad cat',
                description='Desc',
            )
        self.assertIn('category', ctx_cat.exception.message_dict)

        with self.assertRaises(ValidationError) as ctx_inactive:
            create_maintenance_ticket(
                actor=self.student_one,
                laboratory=self.lab_inactive,
                category=MaintenanceTicket.ProblemCategory.AC,
                title='Closed lab issue',
                description='Desc',
            )
        self.assertIn('laboratory', ctx_inactive.exception.message_dict)

        with self.assertRaises(ValidationError) as ctx_mismatch:
            create_maintenance_ticket(
                actor=self.student_one,
                laboratory=self.lab_a,
                category=MaintenanceTicket.ProblemCategory.PROJECTOR,
                resource=self.res_b,
                title='Wrong lab equipment',
                description='Desc',
            )
        self.assertIn('resource', ctx_mismatch.exception.message_dict)

        self.assertEqual(MaintenanceTicket.objects.count(), 0)
        self.assertEqual(AuditLog.objects.count(), audit_before)

        # Atomic rollback when audit logging fails
        with patch('apps.maintenance.services.log_audit_event', side_effect=RuntimeError('audit fail')):
            with self.assertRaises(RuntimeError):
                create_maintenance_ticket(
                    actor=self.student_one,
                    laboratory=self.lab_a,
                    category=MaintenanceTicket.ProblemCategory.AC,
                    title='Rollback test',
                    description='Should not persist.',
                )
        self.assertEqual(MaintenanceTicket.objects.count(), 0)
        self.assertEqual(AuditLog.objects.count(), audit_before)

        # Successful creation writes ticket and DEFECT_LOGGED audit atomically
        ticket = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.PROJECTOR,
            resource=self.res_a,
            title='HDMI port loose',
            description='No signal on input 1.',
        )
        self.assertEqual(ticket.status, MaintenanceTicket.MaintenanceStatus.OPEN)
        audit = AuditLog.objects.get(
            target_model='MaintenanceTicket',
            target_object_id=str(ticket.pk),
        )
        self.assertEqual(audit.action, AuditLog.AuditAction.DEFECT_LOGGED)
        self.assertEqual(audit.changes['event'], 'maintenance_ticket_created')
        self.assertEqual(audit.changes['ticket_number'], ticket.ticket_number)
        self.assertEqual(audit.changes['laboratory'], self.lab_a.code)
        self.assertEqual(audit.changes['status'], MaintenanceTicket.MaintenanceStatus.OPEN)

    def test_update_service_lifecycle_remarks_only_noop_audit_and_rollback(self):
        ticket = MaintenanceTicket.objects.create(
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.AC,
            reported_by=self.student_one,
            title='Legacy diagnosis ticket',
            description='Started in legacy status.',
            status=MaintenanceTicket.MaintenanceStatus.UNDER_DIAGNOSIS,
        )

        # Unauthorized actors rejected
        for bad_actor in (None, AnonymousUser(), self.student_one, self.faculty, self.incharge_b):
            with self.assertRaises(PermissionDenied):
                update_maintenance_ticket_status(
                    ticket=ticket,
                    actor=bad_actor,
                    status=MaintenanceTicket.MaintenanceStatus.IN_PROGRESS,
                )

        # Legacy non-terminal status progresses to IN_PROGRESS -> RESOLVED
        self.assertIn(
            MaintenanceTicket.MaintenanceStatus.IN_PROGRESS,
            get_allowed_next_statuses(MaintenanceTicket.MaintenanceStatus.UNDER_DIAGNOSIS),
        )
        update_maintenance_ticket_status(
            ticket=ticket,
            actor=self.incharge_a,
            status=MaintenanceTicket.MaintenanceStatus.IN_PROGRESS,
            resolution_remarks='Replacing capacitor.',
        )
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, MaintenanceTicket.MaintenanceStatus.IN_PROGRESS)
        in_progress_ts = ticket.status_updated_at

        # Rollback when audit logging fails
        with patch('apps.maintenance.services.log_audit_event', side_effect=RuntimeError('audit fail')):
            with self.assertRaises(RuntimeError):
                update_maintenance_ticket_status(
                    ticket=ticket,
                    actor=self.incharge_a,
                    status=MaintenanceTicket.MaintenanceStatus.RESOLVED,
                    resolution_remarks='Should roll back.',
                )
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, MaintenanceTicket.MaintenanceStatus.IN_PROGRESS)
        self.assertEqual(ticket.resolution_remarks, 'Replacing capacitor.')

        # Resolve ticket and verify audit payload
        update_maintenance_ticket_status(
            ticket=ticket,
            actor=self.incharge_a,
            status=MaintenanceTicket.MaintenanceStatus.RESOLVED,
            resolution_remarks='Capacitor replaced and tested.',
        )
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, MaintenanceTicket.MaintenanceStatus.RESOLVED)
        self.assertIsNotNone(ticket.resolved_at)
        self.assertGreaterEqual(ticket.status_updated_at, in_progress_ts)
        resolved_status_ts = ticket.status_updated_at
        resolved_at = ticket.resolved_at

        latest_audit = AuditLog.objects.filter(
            target_model='MaintenanceTicket',
            target_object_id=str(ticket.pk),
        ).order_by('-timestamp', '-id').first()
        self.assertEqual(latest_audit.action, AuditLog.AuditAction.UPDATE)
        self.assertEqual(latest_audit.changes['event'], 'maintenance_ticket_updated')
        self.assertEqual(latest_audit.changes['previous_status'], MaintenanceTicket.MaintenanceStatus.IN_PROGRESS)
        self.assertEqual(latest_audit.changes['new_status'], MaintenanceTicket.MaintenanceStatus.RESOLVED)
        self.assertTrue(latest_audit.changes['remarks_changed'])

        # Remarks-only update on terminal RESOLVED succeeds without changing status_updated_at or resolved_at
        audit_count_before_remarks = AuditLog.objects.count()
        update_maintenance_ticket_status(
            ticket=ticket,
            actor=self.admin,
            status=MaintenanceTicket.MaintenanceStatus.RESOLVED,
            resolution_remarks='Final verification completed.',
        )
        ticket.refresh_from_db()
        self.assertEqual(ticket.resolution_remarks, 'Final verification completed.')
        self.assertEqual(ticket.status_updated_at, resolved_status_ts)
        self.assertEqual(ticket.resolved_at, resolved_at)
        self.assertEqual(AuditLog.objects.count(), audit_count_before_remarks + 1)

        # Identical no-op update performs zero DB write and creates zero audit entry
        audit_count_before_noop = AuditLog.objects.count()
        prev_updated_by = ticket.updated_by_id
        update_maintenance_ticket_status(
            ticket=ticket,
            actor=self.incharge_a,
            status=MaintenanceTicket.MaintenanceStatus.RESOLVED,
            resolution_remarks='Final verification completed.',
        )
        ticket.refresh_from_db()
        self.assertEqual(AuditLog.objects.count(), audit_count_before_noop)
        self.assertEqual(ticket.updated_by_id, prev_updated_by)

        # Terminal statuses block reopening at both service and HTTP layer
        for terminal_status, forbidden_target in (
            (MaintenanceTicket.MaintenanceStatus.RESOLVED, MaintenanceTicket.MaintenanceStatus.OPEN),
            (MaintenanceTicket.MaintenanceStatus.UNABLE_TO_RESOLVE, MaintenanceTicket.MaintenanceStatus.IN_PROGRESS),
            (MaintenanceTicket.MaintenanceStatus.SCRAPPED, MaintenanceTicket.MaintenanceStatus.OPEN),
        ):
            term_ticket = MaintenanceTicket.objects.create(
                laboratory=self.lab_a,
                category=MaintenanceTicket.ProblemCategory.OTHER_FACILITIES,
                reported_by=self.student_one,
                title=f'Terminal {terminal_status}',
                description='Closed.',
                status=terminal_status,
            )
            with self.assertRaises(ValidationError) as ctx_term:
                update_maintenance_ticket_status(
                    ticket=term_ticket,
                    actor=self.admin,
                    status=forbidden_target,
                )
            self.assertIn('status', ctx_term.exception.message_dict)

        self.client.force_login(self.incharge_a)
        detail_get = self.client.get(reverse('maintenance:ticket_detail', args=[ticket.pk]))
        self.assertEqual(detail_get.status_code, 200)
        self.assertTrue(detail_get.context['is_terminal_status'])
        self.assertContains(detail_get, 'terminal status')

        reopen_post = self.client.post(
            reverse('maintenance:ticket_detail', args=[ticket.pk]),
            {
                'status': MaintenanceTicket.MaintenanceStatus.OPEN,
                'resolution_remarks': 'Try reopen',
            },
        )
        self.assertEqual(reopen_post.status_code, 200)
        self.assertIn('status', reopen_post.context['form'].errors)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, MaintenanceTicket.MaintenanceStatus.RESOLVED)

        # HTTP 403 preserved for unassigned lab manager and cross-student detail
        ticket_b = MaintenanceTicket.objects.create(
            laboratory=self.lab_b,
            category=MaintenanceTicket.ProblemCategory.PROJECTOR,
            reported_by=self.student_one,
            title='Lab B ticket',
            description='Unassigned for A.',
        )
        self.assertEqual(
            self.client.get(reverse('maintenance:ticket_detail', args=[ticket_b.pk])).status_code,
            403,
        )
        self.client.force_login(self.student_two)
        self.assertEqual(
            self.client.get(reverse('maintenance:student_detail', args=[ticket.pk])).status_code,
            403,
        )

    def test_student_asset_tag_privacy_and_json_script_xss_safety(self):
        cat = ResourceCategory.objects.get(slug='computer-equipment')
        xss_res = Resource.objects.create(
            name='Monitor </script><script>alert(1)</script>',
            asset_tag='BIT-SECRET-TAG-99',
            category=cat,
            laboratory=self.lab_a,
            brand='SafeBrand',
            model_number='M1',
            brand_model='SafeBrand M1',
            quantity=2,
            available_quantity=2,
            status=Resource.ResourceStatus.AVAILABLE,
            condition=Resource.Condition.GOOD,
            storage_location='Room 721A',
        )

        # Student report form hides asset_tag in both <select> and json_script payload, safely escaping </script>
        self.client.force_login(self.student_one)
        form_resp = self.client.get(reverse('maintenance:report_problem'))
        self.assertEqual(form_resp.status_code, 200)
        self.assertContains(form_resp, 'id="maintenance-resources-data"')
        self.assertNotContains(form_resp, 'BIT-SECRET-TAG-99')
        self.assertNotContains(form_resp, self.res_a.asset_tag)
        self.assertNotContains(form_resp, '</script><script>alert(1)</script>')
        self.assertContains(form_resp, '\\u003C/script\\u003E')

        # Student detail page hides asset_tag
        ticket = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.DESKTOP,
            resource=xss_res,
            title='Monitor display issue',
            description='Flickers.',
        )
        s_detail = self.client.get(reverse('maintenance:student_detail', args=[ticket.pk]))
        self.assertEqual(s_detail.status_code, 200)
        self.assertNotContains(s_detail, 'BIT-SECRET-TAG-99')
        self.assertContains(s_detail, 'SafeBrand M1')

        # Lab In-Charge retains full equipment visibility including asset_tag
        self.client.force_login(self.incharge_a)
        m_detail = self.client.get(reverse('maintenance:ticket_detail', args=[ticket.pk]))
        self.assertEqual(m_detail.status_code, 200)
        self.assertContains(m_detail, 'BIT-SECRET-TAG-99')

    def test_resolution_remarks_required_for_resolved_and_unable_to_resolve(self):
        self.client.force_login(self.incharge_a)
        for target_status in (
            MaintenanceTicket.MaintenanceStatus.RESOLVED,
            MaintenanceTicket.MaintenanceStatus.UNABLE_TO_RESOLVE,
        ):
            ticket = create_maintenance_ticket(
                actor=self.student_one,
                laboratory=self.lab_a,
                category=MaintenanceTicket.ProblemCategory.AC,
                title=f'Remarks check {target_status}',
                description='Testing required remarks.',
            )
            audit_before = AuditLog.objects.count()

            # Blank and whitespace-only remarks rejected at the service layer
            for bad_remarks in ('', '   \t\n  '):
                with self.assertRaises(ValidationError) as ctx:
                    update_maintenance_ticket_status(
                        ticket=ticket,
                        actor=self.incharge_a,
                        status=target_status,
                        resolution_remarks=bad_remarks,
                    )
                self.assertIn('resolution_remarks', ctx.exception.message_dict)
                ticket.refresh_from_db()
                self.assertEqual(ticket.status, MaintenanceTicket.MaintenanceStatus.OPEN)
                self.assertIsNone(ticket.resolved_at)
                self.assertEqual(AuditLog.objects.count(), audit_before)

            # Blank and whitespace-only remarks rejected via HTTP POST
            for bad_remarks in ('', '   '):
                resp = self.client.post(
                    reverse('maintenance:ticket_detail', args=[ticket.pk]),
                    {
                        'status': target_status,
                        'resolution_remarks': bad_remarks,
                    },
                )
                self.assertEqual(resp.status_code, 200)
                self.assertIn('resolution_remarks', resp.context['form'].errors)
                ticket.refresh_from_db()
                self.assertEqual(ticket.status, MaintenanceTicket.MaintenanceStatus.OPEN)
                self.assertEqual(AuditLog.objects.count(), audit_before)

            # Valid remarks succeed (stripped cleanly)
            update_maintenance_ticket_status(
                ticket=ticket,
                actor=self.incharge_a,
                status=target_status,
                resolution_remarks='  Completed after inspection.  ',
            )
            ticket.refresh_from_db()
            self.assertEqual(ticket.status, target_status)
            self.assertEqual(ticket.resolution_remarks, 'Completed after inspection.')
            self.assertEqual(AuditLog.objects.count(), audit_before + 1)

    def test_exhaustive_terminal_transitions_forged_post_and_cross_lab_post(self):
        # Every terminal status rejects every different destination status (3 x 7 = 21)
        for terminal_status in TERMINAL_TICKET_STATUSES:
            term_ticket = MaintenanceTicket.objects.create(
                laboratory=self.lab_a,
                category=MaintenanceTicket.ProblemCategory.OTHER_FACILITIES,
                reported_by=self.student_one,
                title=f'Matrix {terminal_status}',
                description='Terminal lock check.',
                status=terminal_status,
                resolution_remarks='Closed with remarks.',
            )
            audit_before = AuditLog.objects.count()
            for dest_status in MaintenanceTicket.MaintenanceStatus.values:
                if dest_status == terminal_status:
                    continue
                with self.assertRaises(ValidationError) as ctx:
                    update_maintenance_ticket_status(
                        ticket=term_ticket,
                        actor=self.admin,
                        status=dest_status,
                        resolution_remarks='Attempted transition',
                    )
                self.assertIn('status', ctx.exception.message_dict)
                term_ticket.refresh_from_db()
                self.assertEqual(term_ticket.status, terminal_status)
                self.assertEqual(AuditLog.objects.count(), audit_before)

        # Forged status POST values rejected on ticket_detail
        open_ticket = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.AC,
            title='Forged status target',
            description='Checking forged POST values.',
        )
        self.client.force_login(self.incharge_a)
        audit_before_forged = AuditLog.objects.count()
        for forged_status in ('INVALID_STATUS', MaintenanceTicket.MaintenanceStatus.SCRAPPED):
            resp = self.client.post(
                reverse('maintenance:ticket_detail', args=[open_ticket.pk]),
                {
                    'status': forged_status,
                    'resolution_remarks': 'Trying forged status.',
                },
            )
            self.assertEqual(resp.status_code, 200)
            self.assertIn('status', resp.context['form'].errors)
            open_ticket.refresh_from_db()
            self.assertEqual(open_ticket.status, MaintenanceTicket.MaintenanceStatus.OPEN)
            self.assertEqual(AuditLog.objects.count(), audit_before_forged)

        # Cross-lab Lab In-Charge POST update returns HTTP 403 and leaves DB/audit untouched
        ticket_b = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_b,
            category=MaintenanceTicket.ProblemCategory.PROJECTOR,
            title='Cross-lab POST check',
            description='Assigned to Lab B.',
        )
        audit_before_cross = AuditLog.objects.count()
        cross_post = self.client.post(
            reverse('maintenance:ticket_detail', args=[ticket_b.pk]),
            {
                'status': MaintenanceTicket.MaintenanceStatus.IN_PROGRESS,
                'resolution_remarks': 'Unauthorized update attempt.',
            },
        )
        self.assertEqual(cross_post.status_code, 403)
        ticket_b.refresh_from_db()
        self.assertEqual(ticket_b.status, MaintenanceTicket.MaintenanceStatus.OPEN)
        self.assertEqual(ticket_b.resolution_remarks, '')
        self.assertEqual(AuditLog.objects.count(), audit_before_cross)

    def test_django_admin_blocks_terminal_ticket_status_changes_and_allows_other_fields(self):
        self.client.force_login(self.superuser)

        for terminal_status in TERMINAL_TICKET_STATUSES:
            ticket = MaintenanceTicket.objects.create(
                laboratory=self.lab_a,
                category=MaintenanceTicket.ProblemCategory.AC,
                reported_by=self.student_one,
                title=f'Admin lock {terminal_status}',
                description='Original description.',
                status=terminal_status,
                resolution_remarks='Original remarks.',
            )

            # Direct Admin ModelForm rejects changing terminal status
            bad_form = MaintenanceTicketAdminForm(
                data={
                    'ticket_number': ticket.ticket_number,
                    'laboratory': str(self.lab_a.pk),
                    'category': ticket.category,
                    'title': ticket.title,
                    'description': ticket.description,
                    'severity': ticket.severity,
                    'status': MaintenanceTicket.MaintenanceStatus.OPEN,
                    'resolution_remarks': 'Trying to reopen via admin form.',
                },
                instance=ticket,
            )
            self.assertFalse(bad_form.is_valid())
            self.assertIn('status', bad_form.errors)

            # Django Admin change-view POST ignores/locks status and preserves legitimate edits
            change_url = reverse('admin:maintenance_maintenanceticket_change', args=[ticket.pk])
            admin_get = self.client.get(change_url)
            self.assertEqual(admin_get.status_code, 200)
            self.assertNotContains(admin_get, 'name="status"')

            admin_post = self.client.post(
                change_url,
                {
                    'ticket_number': ticket.ticket_number,
                    'laboratory': str(self.lab_a.pk),
                    'category': ticket.category,
                    'title': ticket.title,
                    'description': 'Updated description via admin.',
                    'severity': MaintenanceTicket.Severity.HIGH,
                    'status': MaintenanceTicket.MaintenanceStatus.OPEN,
                    'resolution_remarks': 'Updated remarks via admin.',
                    'repair_history-TOTAL_FORMS': '0',
                    'repair_history-INITIAL_FORMS': '0',
                    'repair_history-MIN_NUM_FORMS': '0',
                    'repair_history-MAX_NUM_FORMS': '1000',
                },
            )
            self.assertEqual(admin_post.status_code, 302)
            ticket.refresh_from_db()
            self.assertEqual(ticket.status, terminal_status)
            self.assertEqual(ticket.description, 'Updated description via admin.')
            self.assertEqual(ticket.severity, MaintenanceTicket.Severity.HIGH)
            self.assertEqual(ticket.resolution_remarks, 'Updated remarks via admin.')

    def test_terminal_ticket_remarks_cannot_be_cleared_and_scrapped_not_reachable(self):
        self.client.force_login(self.incharge_a)

        # Clearing remarks on any terminal ticket via remarks-only update is rejected;
        # valid non-empty remarks-only edits continue to succeed.
        for terminal_status in TERMINAL_TICKET_STATUSES:
            ticket = MaintenanceTicket.objects.create(
                laboratory=self.lab_a,
                category=MaintenanceTicket.ProblemCategory.AC,
                reported_by=self.student_one,
                title=f'No clear {terminal_status}',
                description='Closed ticket.',
                status=terminal_status,
                resolution_remarks='Initial closing remarks.',
            )
            audit_before = AuditLog.objects.count()
            for blank_val in ('', '   \t\n  '):
                with self.assertRaises(ValidationError) as ctx:
                    update_maintenance_ticket_status(
                        ticket=ticket,
                        actor=self.incharge_a,
                        status=terminal_status,
                        resolution_remarks=blank_val,
                    )
                self.assertIn('resolution_remarks', ctx.exception.message_dict)
                ticket.refresh_from_db()
                self.assertEqual(ticket.resolution_remarks, 'Initial closing remarks.')
                self.assertEqual(AuditLog.objects.count(), audit_before)

            # HTTP POST clearing remarks on terminal ticket is also rejected
            resp = self.client.post(
                reverse('maintenance:ticket_detail', args=[ticket.pk]),
                {'status': terminal_status, 'resolution_remarks': '   '},
            )
            self.assertEqual(resp.status_code, 200)
            self.assertIn('resolution_remarks', resp.context['form'].errors)
            ticket.refresh_from_db()
            self.assertEqual(ticket.resolution_remarks, 'Initial closing remarks.')
            self.assertEqual(AuditLog.objects.count(), audit_before)

            # Non-empty remarks-only edit still succeeds
            update_maintenance_ticket_status(
                ticket=ticket,
                actor=self.incharge_a,
                status=terminal_status,
                resolution_remarks='Updated closing remarks.',
            )
            ticket.refresh_from_db()
            self.assertEqual(ticket.resolution_remarks, 'Updated closing remarks.')
            self.assertEqual(AuditLog.objects.count(), audit_before + 1)

        # Confirm SCRAPPED is NOT reachable from non-IN_PROGRESS statuses (only IN_PROGRESS -> SCRAPPED)
        disallowed_for_scrapped = [
            s for s in MaintenanceTicket.MaintenanceStatus.values
            if s != MaintenanceTicket.MaintenanceStatus.IN_PROGRESS
        ]
        for source_status in disallowed_for_scrapped:
            if source_status != MaintenanceTicket.MaintenanceStatus.SCRAPPED:
                self.assertNotIn(
                    MaintenanceTicket.MaintenanceStatus.SCRAPPED,
                    get_allowed_next_statuses(source_status),
                )
            ticket = MaintenanceTicket.objects.create(
                laboratory=self.lab_a,
                category=MaintenanceTicket.ProblemCategory.OTHER_FACILITIES,
                reported_by=self.student_one,
                title=f'No scrap from {source_status}',
                description='Testing SCRAPPED reachability.',
                status=source_status,
                resolution_remarks='Existing remarks.' if source_status in TERMINAL_TICKET_STATUSES else '',
            )
            if source_status == MaintenanceTicket.MaintenanceStatus.SCRAPPED:
                continue
            audit_before = AuditLog.objects.count()
            with self.assertRaises(ValidationError) as ctx:
                update_maintenance_ticket_status(
                    ticket=ticket,
                    actor=self.admin,
                    status=MaintenanceTicket.MaintenanceStatus.SCRAPPED,
                    resolution_remarks='Trying to scrap.',
                )
            self.assertIn('status', ctx.exception.message_dict)
            ticket.refresh_from_db()
            self.assertEqual(ticket.status, source_status)
            self.assertEqual(AuditLog.objects.count(), audit_before)

        # IN_PROGRESS -> SCRAPPED IS permitted for assigned LAB_INCHARGE / ADMIN with mandatory remarks
        self.assertIn(
            MaintenanceTicket.MaintenanceStatus.SCRAPPED,
            get_allowed_next_statuses(MaintenanceTicket.MaintenanceStatus.IN_PROGRESS),
        )
        in_prog = MaintenanceTicket.objects.create(
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.DESKTOP,
            reported_by=self.student_one,
            title='In Progress Scrap Target',
            description='System board failed.',
            status=MaintenanceTicket.MaintenanceStatus.IN_PROGRESS,
        )
        # Blank remarks rejected
        with self.assertRaises(ValidationError) as blank_scrap_ctx:
            update_maintenance_ticket_status(
                ticket=in_prog,
                actor=self.incharge_a,
                status=MaintenanceTicket.MaintenanceStatus.SCRAPPED,
                resolution_remarks='   ',
            )
        self.assertIn('resolution_remarks', blank_scrap_ctx.exception.message_dict)

        # Student, Faculty, and cross-lab In-Charge blocked
        for unauthorized in (self.student_one, self.faculty, self.incharge_b):
            self.client.force_login(unauthorized)
            self.assertEqual(
                self.client.post(
                    reverse('maintenance:ticket_detail', args=[in_prog.pk]),
                    {
                        'status': MaintenanceTicket.MaintenanceStatus.SCRAPPED,
                        'resolution_remarks': 'Unauthorized scrap.',
                    },
                ).status_code,
                403,
            )
            with self.assertRaises(PermissionDenied):
                update_maintenance_ticket_status(
                    ticket=in_prog,
                    actor=unauthorized,
                    status=MaintenanceTicket.MaintenanceStatus.SCRAPPED,
                    resolution_remarks='Unauthorized scrap.',
                )

        # Assigned LAB_INCHARGE performs IN_PROGRESS -> SCRAPPED via HTTP POST
        self.client.force_login(self.incharge_a)
        scrap_get = self.client.get(reverse('maintenance:ticket_detail', args=[in_prog.pk]))
        self.assertContains(scrap_get, MaintenanceTicket.MaintenanceStatus.SCRAPPED.label)
        scrap_post = self.client.post(
            reverse('maintenance:ticket_detail', args=[in_prog.pk]),
            {
                'status': MaintenanceTicket.MaintenanceStatus.SCRAPPED,
                'resolution_remarks': 'Motherboard burnt beyond repair.',
            },
            follow=True,
        )
        self.assertRedirects(scrap_post, reverse('maintenance:ticket_detail', args=[in_prog.pk]))
        in_prog.refresh_from_db()
        self.assertEqual(in_prog.status, MaintenanceTicket.MaintenanceStatus.SCRAPPED)
        self.assertEqual(in_prog.resolution_remarks, 'Motherboard burnt beyond repair.')
        self.assertNotContains(scrap_post, 'Log Repair Entry')

    def test_faculty_reports_fail_closed_without_department_and_scope_to_own_department(self):
        other_dept = Department.objects.create(
            name='Computer Science & Engineering',
            code='CSE',
        )
        other_lab = Laboratory.objects.create(
            department=other_dept,
            name='Ada Lovelace Laboratory',
            code='CSE-LAB-201',
            building='Block C',
            room_number='201',
            seating_capacity=30,
            total_workstations=30,
            is_active=True,
        )
        faculty_no_dept = User.objects.create_user(
            username='rel_fac_nodept',
            email='rel_fac_nodept@college.edu',
            university_id='FAC-REL-NONE',
            password='Password123!',
            role=User.Role.FACULTY,
            department=None,
            must_change_password=False,
        )
        faculty_other = User.objects.create_user(
            username='rel_fac_cse',
            email='rel_fac_cse@college.edu',
            university_id='FAC-REL-CSE',
            password='Password123!',
            role=User.Role.FACULTY,
            department=other_dept,
            must_change_password=False,
        )

        aiml_ticket = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.AC,
            title='AIML Lab Report',
            description='AC issue in AIML.',
        )
        cse_ticket = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=other_lab,
            category=MaintenanceTicket.ProblemCategory.PROJECTOR,
            title='CSE Lab Report',
            description='Projector issue in CSE.',
        )

        # Faculty with department=None sees no labs and no reports (no AIML fallback)
        self.client.force_login(faculty_no_dept)
        none_resp = self.client.get(reverse('maintenance:faculty_reports'))
        self.assertEqual(none_resp.status_code, 200)
        self.assertEqual(list(none_resp.context['department_labs']), [])
        self.assertEqual(list(none_resp.context['complaints']), [])
        self.assertNotContains(none_resp, self.lab_a.name)
        self.assertNotContains(none_resp, other_lab.name)
        self.assertNotContains(none_resp, aiml_ticket.ticket_number)
        self.assertNotContains(none_resp, cse_ticket.ticket_number)

        # Faculty with AIML department sees only AIML labs and reports
        self.client.force_login(self.faculty)
        aiml_resp = self.client.get(reverse('maintenance:faculty_reports'))
        self.assertEqual(aiml_resp.status_code, 200)
        self.assertEqual(
            {lab.pk for lab in aiml_resp.context['department_labs']},
            {self.lab_a.pk, self.lab_b.pk},
        )
        self.assertEqual([t.pk for t in aiml_resp.context['complaints']], [aiml_ticket.pk])
        self.assertContains(aiml_resp, aiml_ticket.ticket_number)
        self.assertNotContains(aiml_resp, cse_ticket.ticket_number)
        self.assertNotContains(aiml_resp, other_lab.name)

        # Faculty with CSE department sees only CSE lab and report
        self.client.force_login(faculty_other)
        cse_resp = self.client.get(reverse('maintenance:faculty_reports'))
        self.assertEqual(cse_resp.status_code, 200)
        self.assertEqual([lab.pk for lab in cse_resp.context['department_labs']], [other_lab.pk])
        self.assertEqual([t.pk for t in cse_resp.context['complaints']], [cse_ticket.pk])
        self.assertContains(cse_resp, cse_ticket.ticket_number)
        self.assertNotContains(cse_resp, aiml_ticket.ticket_number)
        self.assertNotContains(cse_resp, self.lab_a.name)

    def _admin_inline_mgmt_fields(self):
        return {
            'repair_history-TOTAL_FORMS': '0',
            'repair_history-INITIAL_FORMS': '0',
            'repair_history-MIN_NUM_FORMS': '0',
            'repair_history-MAX_NUM_FORMS': '1000',
        }

    def test_admin_only_access_policy_blocks_non_admins_even_with_model_permissions(self):
        ticket_a = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.AC,
            title='Admin Policy Lab A',
            description='Lab A issue.',
        )
        repair_a = RepairHistory.objects.create(
            ticket=ticket_a,
            action_taken='Replaced fuse',
            repair_type=RepairHistory.RepairType.INTERNAL,
            technician_name='Tech A',
            labor_cost=0,
            parts_cost=100,
            total_cost=100,
            completion_date=timezone.localdate(),
            verified_by=self.incharge_a,
        )

        # Grant every MaintenanceTicket and RepairHistory auth permission explicitly
        perms = Permission.objects.filter(
            content_type__app_label='maintenance',
            content_type__model__in=('maintenanceticket', 'repairhistory'),
        )
        self.assertEqual(perms.count(), 8)
        for user in (self.incharge_a, self.faculty, self.student_one):
            user.user_permissions.add(*perms)

        rf = RequestFactory()
        ticket_admin = admin.site._registry[MaintenanceTicket]
        repair_admin = admin.site._registry[RepairHistory]
        inline = RepairHistoryInline(MaintenanceTicket, admin.site)

        for non_admin in (self.incharge_a, self.faculty, self.student_one):
            req = rf.get('/admin/')
            req.user = non_admin
            for model_admin, obj in ((ticket_admin, ticket_a), (repair_admin, repair_a)):
                self.assertFalse(model_admin.has_module_permission(req))
                self.assertFalse(model_admin.has_view_permission(req))
                self.assertFalse(model_admin.has_view_permission(req, obj))
                self.assertFalse(model_admin.has_add_permission(req))
                self.assertFalse(model_admin.has_change_permission(req))
                self.assertFalse(model_admin.has_change_permission(req, obj))
                self.assertFalse(model_admin.has_delete_permission(req))
                self.assertFalse(model_admin.has_delete_permission(req, obj))
                self.assertEqual(model_admin.get_queryset(req).count(), 0)
            self.assertFalse(inline.has_view_permission(req, ticket_a))
            self.assertFalse(inline.has_add_permission(req, ticket_a))
            self.assertFalse(inline.has_change_permission(req, ticket_a))
            self.assertFalse(inline.has_delete_permission(req, ticket_a))

        admin_urls = (
            reverse('admin:maintenance_maintenanceticket_changelist'),
            reverse('admin:maintenance_maintenanceticket_add'),
            reverse('admin:maintenance_maintenanceticket_change', args=[ticket_a.pk]),
            reverse('admin:maintenance_maintenanceticket_delete', args=[ticket_a.pk]),
            reverse('admin:maintenance_repairhistory_changelist'),
            reverse('admin:maintenance_repairhistory_add'),
            reverse('admin:maintenance_repairhistory_change', args=[repair_a.pk]),
            reverse('admin:maintenance_repairhistory_delete', args=[repair_a.pk]),
        )

        # LAB_INCHARGE (is_staff=True) gets HTTP 403 on every maintenance Admin URL
        self.client.force_login(self.incharge_a)
        for url in admin_urls:
            self.assertEqual(self.client.get(url).status_code, 403, f'Expected 403 for {url}')
        # Portal access for LAB_INCHARGE remains intact for assigned lab
        self.assertEqual(self.client.get(reverse('maintenance:ticket_list')).status_code, 200)
        self.assertEqual(self.client.get(reverse('maintenance:ticket_detail', args=[ticket_a.pk])).status_code, 200)

        # STUDENT and FACULTY (is_staff=False) are redirected to admin login and cannot access
        for non_staff in (self.faculty, self.student_one):
            self.client.force_login(non_staff)
            for url in admin_urls:
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 302, f'Expected 302 for {url}')
                self.assertIn('/admin/login/', resp['Location'])

        # Non-superuser ADMIN and superuser retain ticket Admin access and RepairHistory view/add access;
        # RepairHistory delete URL stays blocked (403) because RepairHistory is append-only in Admin.
        allowed_admin_urls = (
            reverse('admin:maintenance_maintenanceticket_changelist'),
            reverse('admin:maintenance_maintenanceticket_add'),
            reverse('admin:maintenance_maintenanceticket_change', args=[ticket_a.pk]),
            reverse('admin:maintenance_maintenanceticket_delete', args=[ticket_a.pk]),
            reverse('admin:maintenance_repairhistory_changelist'),
            reverse('admin:maintenance_repairhistory_add'),
            reverse('admin:maintenance_repairhistory_change', args=[repair_a.pk]),  # read-only view
        )
        blocked_repair_delete_url = reverse('admin:maintenance_repairhistory_delete', args=[repair_a.pk])
        for admin_user in (self.admin, self.superuser):
            self.client.force_login(admin_user)
            for url in allowed_admin_urls:
                self.assertEqual(self.client.get(url).status_code, 200, f'Expected 200 for {url}')
            self.assertEqual(self.client.get(blocked_repair_delete_url).status_code, 403)
            self.assertEqual(self.client.post(blocked_repair_delete_url, {'post': 'yes'}).status_code, 403)

    def test_admin_ticket_validation_metadata_noop_and_audit_lifecycle(self):
        self.client.force_login(self.admin)
        add_url = reverse('admin:maintenance_maintenanceticket_add')

        # Creating ticket without laboratory or resource fails validation
        audit_before = AuditLog.objects.count()
        missing_lab = self.client.post(
            add_url,
            {
                'ticket_number': 'MNT-ADM-NOLAB',
                'category': MaintenanceTicket.ProblemCategory.AC,
                'title': 'No lab ticket',
                'description': 'Missing association.',
                'severity': MaintenanceTicket.Severity.MEDIUM,
                'status': MaintenanceTicket.MaintenanceStatus.OPEN,
                **self._admin_inline_mgmt_fields(),
            },
        )
        self.assertEqual(missing_lab.status_code, 200)
        self.assertIn('laboratory', missing_lab.context['adminform'].form.errors)
        self.assertEqual(MaintenanceTicket.objects.count(), 0)
        self.assertEqual(AuditLog.objects.count(), audit_before)

        # Creating RESOLVED / UNABLE_TO_RESOLVE ticket with blank remarks fails validation
        for target_status in (
            MaintenanceTicket.MaintenanceStatus.RESOLVED,
            MaintenanceTicket.MaintenanceStatus.UNABLE_TO_RESOLVE,
        ):
            bad_create = self.client.post(
                add_url,
                {
                    'ticket_number': f'MNT-ADM-{target_status[:4]}',
                    'laboratory': str(self.lab_a.pk),
                    'category': MaintenanceTicket.ProblemCategory.AC,
                    'title': 'Missing remarks create',
                    'description': 'Testing create remarks.',
                    'severity': MaintenanceTicket.Severity.MEDIUM,
                    'status': target_status,
                    'resolution_remarks': '   ',
                    **self._admin_inline_mgmt_fields(),
                },
            )
            self.assertEqual(bad_create.status_code, 200)
            self.assertIn('resolution_remarks', bad_create.context['adminform'].form.errors)
        self.assertEqual(MaintenanceTicket.objects.count(), 0)

        # Creating OPEN ticket succeeds and logs DEFECT_LOGGED with source=django_admin
        create_resp = self.client.post(
            add_url,
            {
                'ticket_number': 'MNT-ADM-0001',
                'laboratory': str(self.lab_a.pk),
                'category': MaintenanceTicket.ProblemCategory.AC,
                'title': 'Admin Created Ticket',
                'description': 'Initial description.',
                'severity': MaintenanceTicket.Severity.MEDIUM,
                'status': MaintenanceTicket.MaintenanceStatus.OPEN,
                'resolution_remarks': '',
                **self._admin_inline_mgmt_fields(),
            },
        )
        self.assertEqual(create_resp.status_code, 302)
        ticket = MaintenanceTicket.objects.get(ticket_number='MNT-ADM-0001')
        self.assertIsNone(ticket.updated_by)
        self.assertIsNone(ticket.status_updated_at)
        self.assertIsNone(ticket.resolved_at)
        create_audit = AuditLog.objects.filter(
            target_model='MaintenanceTicket',
            target_object_id=str(ticket.pk),
            action=AuditLog.AuditAction.DEFECT_LOGGED,
        ).first()
        self.assertIsNotNone(create_audit)
        self.assertEqual(create_audit.changes['source'], 'django_admin')
        self.assertEqual(create_audit.changes['event'], 'maintenance_ticket_admin_created')
        self.assertEqual(create_audit.changes['severity'], MaintenanceTicket.Severity.MEDIUM)

        # Metadata fields are readonly on the change page
        change_url = reverse('admin:maintenance_maintenanceticket_change', args=[ticket.pk])
        change_get = self.client.get(change_url)
        self.assertEqual(change_get.status_code, 200)
        for ro_field in ('updated_by', 'status_updated_at', 'resolved_at', 'created_at', 'updated_at'):
            self.assertNotContains(change_get, f'name="{ro_field}"')

        # No-op save (including whitespace-only remarks) writes no AuditLog and no metadata change
        audit_before_noop = AuditLog.objects.count()
        noop_resp = self.client.post(
            change_url,
            {
                'ticket_number': ticket.ticket_number,
                'laboratory': str(self.lab_a.pk),
                'category': ticket.category,
                'title': ticket.title,
                'description': ticket.description,
                'severity': ticket.severity,
                'status': ticket.status,
                'resolution_remarks': '   ',
                **self._admin_inline_mgmt_fields(),
            },
        )
        self.assertEqual(noop_resp.status_code, 302)
        ticket.refresh_from_db()
        self.assertIsNone(ticket.updated_by)
        self.assertIsNone(ticket.status_updated_at)
        self.assertEqual(AuditLog.objects.count(), audit_before_noop)

        # Non-status edit sets updated_by, keeps status_updated_at/resolved_at None, logs UPDATE
        edit_resp = self.client.post(
            change_url,
            {
                'ticket_number': ticket.ticket_number,
                'laboratory': str(self.lab_a.pk),
                'category': ticket.category,
                'title': ticket.title,
                'description': 'Edited description.',
                'severity': ticket.severity,
                'status': ticket.status,
                'resolution_remarks': '',
                **self._admin_inline_mgmt_fields(),
            },
        )
        self.assertEqual(edit_resp.status_code, 302)
        ticket.refresh_from_db()
        self.assertEqual(ticket.updated_by, self.admin)
        self.assertIsNone(ticket.status_updated_at)
        self.assertIsNone(ticket.resolved_at)
        edit_audit = AuditLog.objects.filter(
            target_model='MaintenanceTicket',
            target_object_id=str(ticket.pk),
            action=AuditLog.AuditAction.UPDATE,
        ).order_by('-timestamp', '-id').first()
        self.assertIsNotNone(edit_audit)
        self.assertEqual(edit_audit.changes['changed_fields'], ['description'])
        self.assertFalse(edit_audit.changes['remarks_changed'])

        # Transition to RESOLVED with blank remarks fails validation
        bad_resolve = self.client.post(
            change_url,
            {
                'ticket_number': ticket.ticket_number,
                'laboratory': str(self.lab_a.pk),
                'category': ticket.category,
                'title': ticket.title,
                'description': ticket.description,
                'severity': ticket.severity,
                'status': MaintenanceTicket.MaintenanceStatus.RESOLVED,
                'resolution_remarks': '   ',
                **self._admin_inline_mgmt_fields(),
            },
        )
        self.assertEqual(bad_resolve.status_code, 200)
        self.assertIn('resolution_remarks', bad_resolve.context['adminform'].form.errors)

        # Transition to RESOLVED with valid remarks sets timestamps and logs UPDATE
        resolve_resp = self.client.post(
            change_url,
            {
                'ticket_number': ticket.ticket_number,
                'laboratory': str(self.lab_a.pk),
                'category': ticket.category,
                'title': ticket.title,
                'description': ticket.description,
                'severity': ticket.severity,
                'status': MaintenanceTicket.MaintenanceStatus.RESOLVED,
                'resolution_remarks': '  Repaired and tested.  ',
                **self._admin_inline_mgmt_fields(),
            },
        )
        self.assertEqual(resolve_resp.status_code, 302)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, MaintenanceTicket.MaintenanceStatus.RESOLVED)
        self.assertEqual(ticket.resolution_remarks, 'Repaired and tested.')
        self.assertIsNotNone(ticket.status_updated_at)
        self.assertIsNotNone(ticket.resolved_at)
        res_audit = AuditLog.objects.filter(
            target_model='MaintenanceTicket',
            target_object_id=str(ticket.pk),
            action=AuditLog.AuditAction.UPDATE,
        ).order_by('-timestamp', '-id').first()
        self.assertEqual(res_audit.changes['previous_status'], MaintenanceTicket.MaintenanceStatus.OPEN)
        self.assertEqual(res_audit.changes['new_status'], MaintenanceTicket.MaintenanceStatus.RESOLVED)
        self.assertTrue(res_audit.changes['remarks_changed'])

        # Clearing remarks on an already-terminal ticket fails validation
        audit_before_clear = AuditLog.objects.count()
        clear_resp = self.client.post(
            change_url,
            {
                'ticket_number': ticket.ticket_number,
                'laboratory': str(self.lab_a.pk),
                'category': ticket.category,
                'title': ticket.title,
                'description': ticket.description,
                'severity': ticket.severity,
                'resolution_remarks': '   ',
                **self._admin_inline_mgmt_fields(),
            },
        )
        self.assertEqual(clear_resp.status_code, 200)
        self.assertIn('resolution_remarks', clear_resp.context['adminform'].form.errors)
        ticket.refresh_from_db()
        self.assertEqual(ticket.resolution_remarks, 'Repaired and tested.')
        self.assertEqual(AuditLog.objects.count(), audit_before_clear)

        # Single delete via Admin logs DELETE audit entry
        del_url = reverse('admin:maintenance_maintenanceticket_delete', args=[ticket.pk])
        del_resp = self.client.post(del_url, {'post': 'yes'})
        self.assertEqual(del_resp.status_code, 302)
        self.assertFalse(MaintenanceTicket.objects.filter(pk=ticket.pk).exists())
        del_audit = AuditLog.objects.filter(
            target_model='MaintenanceTicket',
            target_object_id=str(ticket.pk),
            action=AuditLog.AuditAction.DELETE,
        ).first()
        self.assertIsNotNone(del_audit)
        self.assertEqual(del_audit.changes['source'], 'django_admin')
        self.assertEqual(del_audit.changes['ticket_number'], ticket.ticket_number)

        # Bulk delete_selected via Admin logs DELETE audit entry per ticket
        bulk_1 = MaintenanceTicket.objects.create(
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.AC,
            title='Bulk 1',
            description='First.',
        )
        bulk_2 = MaintenanceTicket.objects.create(
            laboratory=self.lab_b,
            category=MaintenanceTicket.ProblemCategory.PROJECTOR,
            title='Bulk 2',
            description='Second.',
        )
        changelist_url = reverse('admin:maintenance_maintenanceticket_changelist')
        bulk_resp = self.client.post(
            changelist_url,
            {
                'action': 'delete_selected',
                '_selected_action': [str(bulk_1.pk), str(bulk_2.pk)],
                'post': 'yes',
            },
        )
        self.assertEqual(bulk_resp.status_code, 302)
        self.assertEqual(MaintenanceTicket.objects.count(), 0)
        bulk_audits = AuditLog.objects.filter(
            target_model='MaintenanceTicket',
            action=AuditLog.AuditAction.DELETE,
            target_object_id__in=[str(bulk_1.pk), str(bulk_2.pk)],
        )
        self.assertEqual(bulk_audits.count(), 2)
        self.assertTrue(all(a.changes.get('bulk') is True for a in bulk_audits))

    def test_admin_ticket_audit_failure_rolls_back_create_update_and_delete(self):
        self.client.force_login(self.superuser)
        add_url = reverse('admin:maintenance_maintenanceticket_add')

        # Create rollback
        with patch('apps.maintenance.admin.log_audit_event', side_effect=RuntimeError('audit fail')):
            with self.assertRaises(RuntimeError):
                self.client.post(
                    add_url,
                    {
                        'ticket_number': 'MNT-RB-0001',
                        'laboratory': str(self.lab_a.pk),
                        'category': MaintenanceTicket.ProblemCategory.AC,
                        'title': 'Rollback Create',
                        'description': 'Should roll back.',
                        'severity': MaintenanceTicket.Severity.MEDIUM,
                        'status': MaintenanceTicket.MaintenanceStatus.OPEN,
                        **self._admin_inline_mgmt_fields(),
                    },
                )
        self.assertFalse(MaintenanceTicket.objects.filter(ticket_number='MNT-RB-0001').exists())

        ticket = MaintenanceTicket.objects.create(
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.AC,
            title='Rollback Target',
            description='Original description.',
            status=MaintenanceTicket.MaintenanceStatus.OPEN,
        )
        change_url = reverse('admin:maintenance_maintenanceticket_change', args=[ticket.pk])
        del_url = reverse('admin:maintenance_maintenanceticket_delete', args=[ticket.pk])
        changelist_url = reverse('admin:maintenance_maintenanceticket_changelist')

        # Update rollback
        with patch('apps.maintenance.admin.log_audit_event', side_effect=RuntimeError('audit fail')):
            with self.assertRaises(RuntimeError):
                self.client.post(
                    change_url,
                    {
                        'ticket_number': ticket.ticket_number,
                        'laboratory': str(self.lab_a.pk),
                        'category': ticket.category,
                        'title': ticket.title,
                        'description': 'Mutated description.',
                        'severity': ticket.severity,
                        'status': MaintenanceTicket.MaintenanceStatus.IN_PROGRESS,
                        'resolution_remarks': 'Trying update.',
                        **self._admin_inline_mgmt_fields(),
                    },
                )
        ticket.refresh_from_db()
        self.assertEqual(ticket.description, 'Original description.')
        self.assertEqual(ticket.status, MaintenanceTicket.MaintenanceStatus.OPEN)

        # Single delete rollback
        with patch('apps.maintenance.admin.log_audit_event', side_effect=RuntimeError('audit fail')):
            with self.assertRaises(RuntimeError):
                self.client.post(del_url, {'post': 'yes'})
        self.assertTrue(MaintenanceTicket.objects.filter(pk=ticket.pk).exists())

        # Bulk delete rollback
        with patch('apps.maintenance.admin.log_audit_event', side_effect=RuntimeError('audit fail')):
            with self.assertRaises(RuntimeError):
                self.client.post(
                    changelist_url,
                    {
                        'action': 'delete_selected',
                        '_selected_action': [str(ticket.pk)],
                        'post': 'yes',
                    },
                )
        self.assertTrue(MaintenanceTicket.objects.filter(pk=ticket.pk).exists())

    def test_admin_enforces_allowed_ticket_transitions(self):
        self.client.force_login(self.admin)

        # Creating a new ticket retains existing behavior (e.g., OPEN succeeds)
        create_resp = self.client.post(
            reverse('admin:maintenance_maintenanceticket_add'),
            {
                'ticket_number': 'MNT-TRN-0001',
                'laboratory': str(self.lab_a.pk),
                'category': MaintenanceTicket.ProblemCategory.AC,
                'title': 'Admin Transition Ticket',
                'description': 'Checking allowed transitions.',
                'severity': MaintenanceTicket.Severity.MEDIUM,
                'status': MaintenanceTicket.MaintenanceStatus.OPEN,
                'resolution_remarks': '',
                **self._admin_inline_mgmt_fields(),
            },
        )
        self.assertEqual(create_resp.status_code, 302)
        ticket = MaintenanceTicket.objects.get(ticket_number='MNT-TRN-0001')
        change_url = reverse('admin:maintenance_maintenanceticket_change', args=[ticket.pk])

        # Rejected non-terminal transitions from OPEN (not in ALLOWED_TICKET_TRANSITIONS[OPEN])
        for disallowed in (
            MaintenanceTicket.MaintenanceStatus.UNDER_DIAGNOSIS,
            MaintenanceTicket.MaintenanceStatus.SCRAPPED,
        ):
            audit_before = AuditLog.objects.count()
            resp = self.client.post(
                change_url,
                {
                    'ticket_number': ticket.ticket_number,
                    'laboratory': str(self.lab_a.pk),
                    'category': ticket.category,
                    'title': ticket.title,
                    'description': ticket.description,
                    'severity': ticket.severity,
                    'status': disallowed,
                    'resolution_remarks': 'Attempting disallowed transition.',
                    **self._admin_inline_mgmt_fields(),
                },
            )
            self.assertEqual(resp.status_code, 200)
            self.assertIn('status', resp.context['adminform'].form.errors)
            ticket.refresh_from_db()
            self.assertEqual(ticket.status, MaintenanceTicket.MaintenanceStatus.OPEN)
            self.assertEqual(AuditLog.objects.count(), audit_before)

        # Permitted non-terminal transition: OPEN -> IN_PROGRESS
        ok_in_progress = self.client.post(
            change_url,
            {
                'ticket_number': ticket.ticket_number,
                'laboratory': str(self.lab_a.pk),
                'category': ticket.category,
                'title': ticket.title,
                'description': ticket.description,
                'severity': ticket.severity,
                'status': MaintenanceTicket.MaintenanceStatus.IN_PROGRESS,
                'resolution_remarks': 'Started diagnosis.',
                **self._admin_inline_mgmt_fields(),
            },
        )
        self.assertEqual(ok_in_progress.status_code, 302)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, MaintenanceTicket.MaintenanceStatus.IN_PROGRESS)
        self.assertIsNone(ticket.resolved_at)

        # Permitted transition into terminal statuses: IN_PROGRESS -> RESOLVED and IN_PROGRESS -> SCRAPPED
        ok_resolved = self.client.post(
            change_url,
            {
                'ticket_number': ticket.ticket_number,
                'laboratory': str(self.lab_a.pk),
                'category': ticket.category,
                'title': ticket.title,
                'description': ticket.description,
                'severity': ticket.severity,
                'status': MaintenanceTicket.MaintenanceStatus.RESOLVED,
                'resolution_remarks': 'Fixed and verified.',
                **self._admin_inline_mgmt_fields(),
            },
        )
        self.assertEqual(ok_resolved.status_code, 302)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, MaintenanceTicket.MaintenanceStatus.RESOLVED)
        self.assertIsNotNone(ticket.resolved_at)

        # Existing terminal-status locking remains intact
        change_get = self.client.get(change_url)
        self.assertNotContains(change_get, 'name="status"')
        bad_reopen = MaintenanceTicketAdminForm(
            data={
                'ticket_number': ticket.ticket_number,
                'laboratory': str(self.lab_a.pk),
                'category': ticket.category,
                'title': ticket.title,
                'description': ticket.description,
                'severity': ticket.severity,
                'status': MaintenanceTicket.MaintenanceStatus.OPEN,
                'resolution_remarks': 'Attempt reopen.',
            },
            instance=ticket,
        )
        self.assertFalse(bad_reopen.is_valid())
        self.assertIn('status', bad_reopen.errors)

        # Legacy non-terminal UNDER_DIAGNOSIS rejects OPEN, allows IN_PROGRESS
        legacy = MaintenanceTicket.objects.create(
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.AC,
            title='Legacy Transition Ticket',
            description='Starts in UNDER_DIAGNOSIS.',
            status=MaintenanceTicket.MaintenanceStatus.UNDER_DIAGNOSIS,
        )
        legacy_url = reverse('admin:maintenance_maintenanceticket_change', args=[legacy.pk])
        legacy_bad = self.client.post(
            legacy_url,
            {
                'ticket_number': legacy.ticket_number,
                'laboratory': str(self.lab_a.pk),
                'category': legacy.category,
                'title': legacy.title,
                'description': legacy.description,
                'severity': legacy.severity,
                'status': MaintenanceTicket.MaintenanceStatus.OPEN,
                'resolution_remarks': '',
                **self._admin_inline_mgmt_fields(),
            },
        )
        self.assertEqual(legacy_bad.status_code, 200)
        self.assertIn('status', legacy_bad.context['adminform'].form.errors)

        legacy_ok = self.client.post(
            legacy_url,
            {
                'ticket_number': legacy.ticket_number,
                'laboratory': str(self.lab_a.pk),
                'category': legacy.category,
                'title': legacy.title,
                'description': legacy.description,
                'severity': legacy.severity,
                'status': MaintenanceTicket.MaintenanceStatus.IN_PROGRESS,
                'resolution_remarks': 'Moved to active repair.',
                **self._admin_inline_mgmt_fields(),
            },
        )
        self.assertEqual(legacy_ok.status_code, 302)
        legacy.refresh_from_db()
        self.assertEqual(legacy.status, MaintenanceTicket.MaintenanceStatus.IN_PROGRESS)

    def test_batch3_em_dash_faculty_badge_admin_label_and_resolved_at(self):
        # Lab B has only terminal tickets -> badge must show Active (not Operational / Open Issue)
        MaintenanceTicket.objects.create(
            laboratory=self.lab_b,
            category=MaintenanceTicket.ProblemCategory.PROJECTOR,
            reported_by=self.student_one,
            title='Lab B Resolved',
            description='Already fixed.',
            status=MaintenanceTicket.MaintenanceStatus.RESOLVED,
            resolution_remarks='Fixed.',
        )
        MaintenanceTicket.objects.create(
            laboratory=self.lab_b,
            category=MaintenanceTicket.ProblemCategory.AC,
            reported_by=self.student_one,
            title='Lab B Unable',
            description='Vendor issue.',
            status=MaintenanceTicket.MaintenanceStatus.UNABLE_TO_RESOLVE,
            resolution_remarks='Waiting vendor.',
        )

        # Lab A has 1 direct open ticket (empty remarks) -> singular "1 Open Issue"
        open_direct = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.AC,
            title='Direct Open Ticket',
            description='Cooling issue.',
        )

        # Faculty reports page: singular count for Lab A, Active for Lab B, no hardcoded Operational, no &amp;mdash;
        self.client.force_login(self.faculty)
        fac_single = self.client.get(reverse('maintenance:faculty_reports'))
        self.assertEqual(fac_single.status_code, 200)
        self.assertContains(fac_single, '1 Open Issue')
        self.assertNotContains(fac_single, '1 Open Issues')
        self.assertContains(fac_single, '>Active<')
        self.assertNotContains(fac_single, 'Operational')
        self.assertNotContains(fac_single, '&amp;mdash;')
        self.assertContains(fac_single, '—')

        # Add 1 resource-linked open ticket with laboratory=None (bypass save() to test fallback counting)
        # + 1 terminal SCRAPPED ticket in Lab A -> count must be exactly 2 Open Issues (no double-count, no terminal)
        res_only = MaintenanceTicket(
            laboratory=None,
            resource=self.res_a,
            category=MaintenanceTicket.ProblemCategory.PROJECTOR,
            reported_by=self.student_one,
            title='Resource-Only Open Ticket',
            description='Fallback lab link.',
            status=MaintenanceTicket.MaintenanceStatus.OPEN,
        )
        res_only.save()
        MaintenanceTicket.objects.filter(pk=res_only.pk).update(laboratory=None)
        MaintenanceTicket.objects.create(
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.DESKTOP,
            reported_by=self.student_one,
            title='Lab A Scrapped',
            description='Retired.',
            status=MaintenanceTicket.MaintenanceStatus.SCRAPPED,
            resolution_remarks='Scrapped.',
        )

        fac_multi = self.client.get(reverse('maintenance:faculty_reports'))
        self.assertEqual(fac_multi.status_code, 200)
        self.assertContains(fac_multi, '2 Open Issues')
        self.assertContains(fac_multi, '>Active<')
        self.assertNotContains(fac_multi, '&amp;mdash;')

        # res_only (laboratory=None, resource=res_a) satisfies chk_mnt_lab_or_resource_req
        # and still verifies missing laboratory + empty remarks render Unicode em dash (no &amp;mdash;)
        ticket_list_url = reverse('maintenance:ticket_list')
        for manager in (self.incharge_a, self.admin, self.superuser):
            self.client.force_login(manager)
            list_resp = self.client.get(ticket_list_url)
            self.assertEqual(list_resp.status_code, 200)
            self.assertNotContains(list_resp, '&amp;mdash;')
            self.assertContains(list_resp, '—')
            self.assertContains(list_resp, 'Manage')
            self.assertNotContains(list_resp, '>View<')

        # Defensive template fallback: non-manager read-only user sees "View"
        ro_request = RequestFactory().get(ticket_list_url)
        ro_request.user = self.faculty
        rendered_ro = render_to_string(
            'maintenance/ticket_list.html',
            {
                'user': self.faculty,
                'tickets': [open_direct],
                'laboratories': [],
                'status_choices': MaintenanceTicket.MaintenanceStatus.choices,
                'category_choices': MaintenanceTicket.ProblemCategory.choices,
            },
            request=ro_request,
        )
        self.assertIn('>View<', rendered_ro.replace(' ', '').replace('\n', ''))

        # student_list and dashboards render Unicode em dash (no &amp;mdash;)
        self.client.force_login(self.student_one)
        s_list = self.client.get(reverse('maintenance:student_list'))
        self.assertEqual(s_list.status_code, 200)
        self.assertNotContains(s_list, '&amp;mdash;')
        self.assertContains(s_list, '—')
        s_dash = self.client.get(reverse('core:student_dashboard'))
        self.assertNotContains(s_dash, '&amp;mdash;')
        self.assertContains(s_dash, '—')
        self.assertContains(s_dash, res_only.ticket_number)

        self.client.force_login(self.faculty)
        f_dash = self.client.get(reverse('core:faculty_dashboard'))
        self.assertNotContains(f_dash, '&amp;mdash;')

        # Admin dashboard (AuditLog with ip_address=None), inventory resource_list, users user_list
        AuditLog.objects.create(
            actor=self.admin,
            action=AuditLog.AuditAction.UPDATE,
            target_model='MaintenanceTicket',
            target_object_id=str(open_direct.pk),
            target_repr=str(open_direct)[:255],
            ip_address=None,
            changes={'event': 'test_null_ip'},
        )
        self.client.force_login(self.admin)
        a_dash = self.client.get(reverse('core:admin_dashboard'))
        self.assertNotContains(a_dash, '&amp;mdash;')
        self.assertContains(a_dash, '—')

        inv_resp = self.client.get(reverse('inventory:resource_list'))
        self.assertEqual(inv_resp.status_code, 200)
        self.assertNotContains(inv_resp, '&amp;mdash;')

        users_resp = self.client.get(reverse('users:user_list'))
        self.assertEqual(users_resp.status_code, 200)
        self.assertNotContains(users_resp, '&amp;mdash;')
        self.assertContains(users_resp, '—')

        # ticket_detail & student_detail omit "Resolved On" when resolved_at is None
        detail_url = reverse('maintenance:ticket_detail', args=[open_direct.pk])
        s_detail_url = reverse('maintenance:student_detail', args=[open_direct.pk])
        self.client.force_login(self.incharge_a)
        m_open = self.client.get(detail_url)
        self.assertNotContains(m_open, '&amp;mdash;')
        self.assertContains(m_open, '—')
        self.assertNotContains(m_open, 'Resolved On')
        self.assertContains(m_open, 'Last Updated')

        self.client.force_login(self.student_one)
        s_open = self.client.get(s_detail_url)
        self.assertNotContains(s_open, 'Resolved On')
        self.assertContains(s_open, 'Last Updated')

        # Resolve ticket -> both detail pages display "Resolved On" formatted d M Y, H:i
        resolved_ticket = update_maintenance_ticket_status(
            ticket=open_direct,
            actor=self.incharge_a,
            status=MaintenanceTicket.MaintenanceStatus.RESOLVED,
            resolution_remarks='Replaced capacitor.',
        )
        expected_ts = timezone.localtime(resolved_ticket.resolved_at).strftime('%d %b %Y, %H:%M')

        self.client.force_login(self.incharge_a)
        m_res = self.client.get(detail_url)
        self.assertContains(m_res, 'Resolved On')
        self.assertContains(m_res, expected_ts)
        self.assertContains(m_res, 'Last Updated')

        self.client.force_login(self.student_one)
        s_res = self.client.get(s_detail_url)
        self.assertContains(s_res, 'Resolved On')
        self.assertContains(s_res, expected_ts)
        self.assertContains(s_res, 'Last Updated')

    def test_stage_6b2a_protect_constraints_and_orphan_rejection(self):
        ticket = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.PROJECTOR,
            resource=self.res_a,
            title='Protect FK Test',
            description='Testing PROTECT constraints.',
        )
        repair = RepairHistory.objects.create(
            ticket=ticket,
            action_taken='Replaced lamp',
            repair_type=RepairHistory.RepairType.INTERNAL,
            technician_name='Tech One',
            labor_cost=Decimal('150.00'),
            parts_cost=Decimal('350.00'),
            completion_date=timezone.localdate(),
            verified_by=self.incharge_a,
        )

        # Deleting a Resource linked to a MaintenanceTicket is blocked
        with self.assertRaises(ProtectedError):
            self.res_a.delete()
        self.assertTrue(Resource.objects.filter(pk=self.res_a.pk).exists())
        self.assertTrue(MaintenanceTicket.objects.filter(pk=ticket.pk).exists())
        self.assertTrue(RepairHistory.objects.filter(pk=repair.pk).exists())

        # Deleting a MaintenanceTicket linked to a RepairHistory is blocked
        with self.assertRaises(ProtectedError):
            ticket.delete()
        self.assertTrue(MaintenanceTicket.objects.filter(pk=ticket.pk).exists())
        self.assertTrue(RepairHistory.objects.filter(pk=repair.pk).exists())

        # Admin ticket delete also fails closed and rolls back DELETE audit log
        self.client.force_login(self.superuser)
        audit_before = AuditLog.objects.filter(
            target_model='MaintenanceTicket',
            target_object_id=str(ticket.pk),
            action=AuditLog.AuditAction.DELETE,
        ).count()
        admin_req = RequestFactory().post('/admin/')
        admin_req.user = self.superuser
        with self.assertRaises(ProtectedError):
            admin.site._registry[MaintenanceTicket].delete_model(admin_req, ticket)
        self.assertTrue(MaintenanceTicket.objects.filter(pk=ticket.pk).exists())
        self.assertTrue(RepairHistory.objects.filter(pk=repair.pk).exists())
        self.assertEqual(
            AuditLog.objects.filter(
                target_model='MaintenanceTicket',
                target_object_id=str(ticket.pk),
                action=AuditLog.AuditAction.DELETE,
            ).count(),
            audit_before,
        )

        # Orphan ticket (laboratory=None, resource=None) rejected by model clean() AND DB constraint
        orphan = MaintenanceTicket(
            laboratory=None,
            resource=None,
            category=MaintenanceTicket.ProblemCategory.OTHER_FACILITIES,
            reported_by=self.student_one,
            title='Orphan',
            description='Missing lab and resource.',
            status=MaintenanceTicket.MaintenanceStatus.OPEN,
        )
        with self.assertRaises(ValidationError) as ctx:
            orphan.full_clean(exclude=['ticket_number'])
        self.assertIn('laboratory', ctx.exception.message_dict)

        orphan.ticket_number = 'MNT-ORPHAN-001'
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                MaintenanceTicket.objects.bulk_create([orphan])

        # Ticket number uniqueness remains strictly enforced (unique=True)
        dup = MaintenanceTicket(
            ticket_number=ticket.ticket_number,
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.AC,
            reported_by=self.student_one,
            title='Duplicate Ticket Number',
            description='Should fail uniqueness.',
            status=MaintenanceTicket.MaintenanceStatus.OPEN,
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                MaintenanceTicket.objects.bulk_create([dup])

    def test_stage_6b2a_repair_history_costs_verifier_and_admin_readonly(self):
        ticket = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.AC,
            title='Repair Validation Ticket',
            description='Testing costs and verifiers.',
        )

        # Valid LAB_INCHARGE (including unassigned lab_b manager), ADMIN, and superuser accepted
        for idx, verifier in enumerate((self.incharge_a, self.incharge_b, self.admin, self.superuser), start=1):
            rec = RepairHistory.objects.create(
                ticket=ticket,
                action_taken=f'Action {idx}',
                repair_type=RepairHistory.RepairType.INTERNAL,
                technician_name='Tech',
                labor_cost=Decimal('100.00'),
                parts_cost=Decimal('50.00'),
                total_cost=Decimal('999.00'),  # Must be recalculated on save()
                completion_date=timezone.localdate(),
                verified_by=verifier,
            )
            rec.refresh_from_db()
            self.assertEqual(rec.total_cost, Decimal('150.00'))

        # Partial update_fields saving labor_cost keeps total_cost synchronized
        first_rec = RepairHistory.objects.filter(ticket=ticket).first()
        first_rec.labor_cost = Decimal('200.00')
        first_rec.save(update_fields=['labor_cost'])
        first_rec.refresh_from_db()
        self.assertEqual(first_rec.total_cost, Decimal('250.00'))

        # Negative labor_cost and parts_cost rejected by model clean() / save()
        for bad_kwargs, expected_field in (
            ({'labor_cost': Decimal('-1.00'), 'parts_cost': Decimal('10.00')}, 'labor_cost'),
            ({'labor_cost': Decimal('10.00'), 'parts_cost': Decimal('-0.50')}, 'parts_cost'),
        ):
            bad_rec = RepairHistory(
                ticket=ticket,
                action_taken='Negative cost',
                repair_type=RepairHistory.RepairType.INTERNAL,
                technician_name='Tech',
                completion_date=timezone.localdate(),
                verified_by=self.incharge_a,
                **bad_kwargs,
            )
            with self.assertRaises(ValidationError) as ctx:
                bad_rec.clean()
            self.assertIn(expected_field, ctx.exception.message_dict)
            with self.assertRaises(ValidationError):
                bad_rec.save()

        # DB CheckConstraints reject negative labor_cost, parts_cost, total_cost, and mismatched sum
        db_bad_cases = (
            (Decimal('-1.00'), Decimal('0.00'), Decimal('-1.00')),
            (Decimal('0.00'), Decimal('-1.00'), Decimal('-1.00')),
            (Decimal('10.00'), Decimal('10.00'), Decimal('-5.00')),
            (Decimal('10.00'), Decimal('15.00'), Decimal('99.00')),
        )
        for labor, parts, total in db_bad_cases:
            raw_rec = RepairHistory(
                ticket=ticket,
                action_taken='DB constraint test',
                repair_type=RepairHistory.RepairType.INTERNAL,
                technician_name='Tech',
                labor_cost=labor,
                parts_cost=parts,
                total_cost=total,
                completion_date=timezone.localdate(),
                verified_by=self.incharge_a,
            )
            with self.assertRaises(IntegrityError):
                with transaction.atomic():
                    RepairHistory.objects.bulk_create([raw_rec])

        # Inactive LAB_INCHARGE / ADMIN and wrong-role verifiers rejected
        inactive_incharge = User.objects.create_user(
            username='rel_incharge_inactive',
            email='rel_in_inact@college.edu',
            university_id='STF-REL-INA',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            is_active=False,
            must_change_password=False,
        )
        inactive_admin = User.objects.create_user(
            username='rel_admin_inactive',
            email='rel_ad_inact@college.edu',
            university_id='ADM-REL-INA',
            password='Password123!',
            role=User.Role.ADMIN,
            is_active=False,
            must_change_password=False,
        )
        for bad_verifier in (inactive_incharge, inactive_admin, self.student_one, self.faculty):
            bad_rec = RepairHistory(
                ticket=ticket,
                action_taken='Invalid verifier',
                repair_type=RepairHistory.RepairType.INTERNAL,
                technician_name='Tech',
                labor_cost=Decimal('50.00'),
                parts_cost=Decimal('50.00'),
                completion_date=timezone.localdate(),
                verified_by=bad_verifier,
            )
            with self.assertRaises(ValidationError) as ctx:
                bad_rec.clean()
            self.assertIn('verified_by', ctx.exception.message_dict)
            with self.assertRaises(ValidationError):
                bad_rec.save()

        # RepairHistoryAdmin exposes total_cost as read-only
        self.client.force_login(self.admin)
        add_get = self.client.get(reverse('admin:maintenance_repairhistory_add'))
        self.assertEqual(add_get.status_code, 200)
        self.assertNotContains(add_get, 'name="total_cost"')
        change_get = self.client.get(reverse('admin:maintenance_repairhistory_change', args=[first_rec.pk]))
        self.assertEqual(change_get.status_code, 200)
        self.assertNotContains(change_get, 'name="total_cost"')

    def test_stage_6b2a_ticket_number_collision_retry_and_unrelated_integrity_error(self):
        original_save = MaintenanceTicket.save
        audit_before = AuditLog.objects.count()

        # Retry succeeds when attempt 1 collides on ticket_number and attempt 2 succeeds
        calls = {'count': 0}

        def collide_once(instance, *args, **kwargs):
            calls['count'] += 1
            if calls['count'] == 1:
                raise IntegrityError(
                    'duplicate key value violates unique constraint '
                    '"maintenance_maintenanceticket_ticket_number_key"'
                )
            return original_save(instance, *args, **kwargs)

        with patch.object(MaintenanceTicket, 'save', autospec=True, side_effect=collide_once):
            ticket = create_maintenance_ticket(
                actor=self.student_one,
                laboratory=self.lab_a,
                category=MaintenanceTicket.ProblemCategory.AC,
                title='Retry Success',
                description='Should succeed on second attempt.',
            )
        self.assertEqual(calls['count'], 2)
        self.assertTrue(MaintenanceTicket.objects.filter(pk=ticket.pk).exists())
        self.assertEqual(AuditLog.objects.count(), audit_before + 1)

        # Retry stops after exactly 3 attempts on repeated ticket_number collisions
        calls_three = {'count': 0}

        def collide_always(instance, *args, **kwargs):
            calls_three['count'] += 1
            raise IntegrityError(
                'duplicate key value violates unique constraint '
                '"maintenance_maintenanceticket_ticket_number_key"'
            )

        with patch.object(MaintenanceTicket, 'save', autospec=True, side_effect=collide_always):
            with self.assertRaises(ValidationError):
                create_maintenance_ticket(
                    actor=self.student_one,
                    laboratory=self.lab_a,
                    category=MaintenanceTicket.ProblemCategory.AC,
                    title='Retry Exhausted',
                    description='Should stop after 3 attempts.',
                )
        self.assertEqual(calls_three['count'], 3)
        self.assertEqual(MaintenanceTicket.objects.count(), 1)
        self.assertEqual(AuditLog.objects.count(), audit_before + 1)

        # Unrelated IntegrityError is NOT retried (stops after 1 attempt)
        calls_other = {'count': 0}

        def unrelated_error(instance, *args, **kwargs):
            calls_other['count'] += 1
            raise IntegrityError(
                'new row for relation "maintenance_maintenanceticket" violates check constraint '
                '"chk_mnt_lab_or_resource_req"'
            )

        with patch.object(MaintenanceTicket, 'save', autospec=True, side_effect=unrelated_error):
            with self.assertRaises(ValidationError):
                create_maintenance_ticket(
                    actor=self.student_one,
                    laboratory=self.lab_a,
                    category=MaintenanceTicket.ProblemCategory.AC,
                    title='Unrelated IntegrityError',
                    description='Should not retry.',
                )
        self.assertEqual(calls_other['count'], 1)
        self.assertEqual(MaintenanceTicket.objects.count(), 1)
        self.assertEqual(AuditLog.objects.count(), audit_before + 1)

    def test_stage_6b2a_hardening_decimal_inline_and_pgcode_detection(self):
        ticket = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.AC,
            title='Hardening Test Ticket',
            description='Testing decimal hardening, inline readonly, and pgcode.',
        )

        # NaN, Infinity, -Infinity, non-numeric, and None rejected with ValidationError
        invalid_values = (
            Decimal('NaN'),
            Decimal('Infinity'),
            Decimal('-Infinity'),
            'abc',
            object(),
            None,
        )
        for bad_val in invalid_values:
            for field_name in ('labor_cost', 'parts_cost'):
                kwargs = {'labor_cost': Decimal('10.00'), 'parts_cost': Decimal('10.00')}
                kwargs[field_name] = bad_val
                rec = RepairHistory(
                    ticket=ticket,
                    action_taken='Bad decimal',
                    repair_type=RepairHistory.RepairType.INTERNAL,
                    technician_name='Tech',
                    completion_date=timezone.localdate(),
                    verified_by=self.incharge_a,
                    **kwargs,
                )
                with self.assertRaises(ValidationError, msg=f'{field_name}={bad_val!r}') as ctx:
                    rec.clean()
                self.assertIn(field_name, ctx.exception.message_dict)
                with self.assertRaises(ValidationError, msg=f'{field_name}={bad_val!r}'):
                    rec.save()

        # Float input converts via str() without binary precision artifacts
        float_rec = RepairHistory.objects.create(
            ticket=ticket,
            action_taken='Float precision check',
            repair_type=RepairHistory.RepairType.INTERNAL,
            technician_name='Tech',
            labor_cost=100.1,
            parts_cost=0.2,
            completion_date=timezone.localdate(),
            verified_by=self.incharge_a,
        )
        float_rec.refresh_from_db()
        self.assertEqual(float_rec.labor_cost, Decimal('100.10'))
        self.assertEqual(float_rec.parts_cost, Decimal('0.20'))
        self.assertEqual(float_rec.total_cost, Decimal('100.30'))

        # Partial update_fields on parts_cost keeps total_cost synchronized
        float_rec.parts_cost = 19.9
        float_rec.save(update_fields=['parts_cost'])
        float_rec.refresh_from_db()
        self.assertEqual(float_rec.parts_cost, Decimal('19.90'))
        self.assertEqual(float_rec.total_cost, Decimal('120.00'))

        # save(update_fields=['verified_by']) rejects inactive or wrong-role verifier
        inactive_incharge = User.objects.create_user(
            username='hard_incharge_ina',
            email='hard_in_ina@college.edu',
            university_id='STF-HRD-INA',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            is_active=False,
            must_change_password=False,
        )
        for bad_verifier in (inactive_incharge, self.student_one, self.faculty):
            float_rec.verified_by = bad_verifier
            with self.assertRaises(ValidationError) as ctx:
                float_rec.save(update_fields=['verified_by'])
            self.assertIn('verified_by', ctx.exception.message_dict)
            float_rec.refresh_from_db()
            self.assertEqual(float_rec.verified_by_id, self.incharge_a.pk)

        # RepairHistoryInline marks total_cost as read-only on MaintenanceTicket change page
        inline = RepairHistoryInline(MaintenanceTicket, admin.site)
        self.assertIn('total_cost', inline.readonly_fields)
        self.client.force_login(self.admin)
        change_resp = self.client.get(
            reverse('admin:maintenance_maintenanceticket_change', args=[ticket.pk])
        )
        self.assertEqual(change_resp.status_code, 200)
        self.assertNotContains(change_resp, 'name="repair_history-0-total_cost"')
        self.assertNotContains(change_resp, 'name="repair_history-__prefix__-total_cost"')

        # _is_ticket_number_collision() checks pgcode='23505' + constraint_name accurately
        class _FakePGError(Exception):
            def __init__(self, pgcode, constraint_name):
                super().__init__('pg error')
                self.pgcode = pgcode
                self.diag = SimpleNamespace(constraint_name=constraint_name)

        ticket_col_exc = IntegrityError('generic unique failure')
        ticket_col_exc.__cause__ = _FakePGError(
            '23505',
            'maintenance_maintenanceticket_ticket_number_key',
        )
        self.assertTrue(_is_ticket_number_collision(ticket_col_exc))

        other_col_exc = IntegrityError('generic unique failure')
        other_col_exc.__cause__ = _FakePGError('23505', 'unique_other_constraint')
        self.assertFalse(_is_ticket_number_collision(other_col_exc))

    def test_stage_6b2b1_shared_helper_and_mismatched_query_isolation(self):
        # Direct laboratory
        direct = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.AC,
            title='Direct Lab Ticket',
            description='Assigned to lab_a.',
        )
        self.assertEqual(get_ticket_laboratory(direct), self.lab_a)

        # Resource-derived laboratory (laboratory=None, resource=res_a)
        res_derived = MaintenanceTicket(
            ticket_number='MNT-6B2B1-RES',
            laboratory=None,
            resource=self.res_a,
            category=MaintenanceTicket.ProblemCategory.PROJECTOR,
            reported_by=self.student_one,
            title='Resource-Derived Ticket',
            description='Lab derived from resource.',
            status=MaintenanceTicket.MaintenanceStatus.OPEN,
        )
        MaintenanceTicket.objects.bulk_create([res_derived])
        res_derived = MaintenanceTicket.objects.get(ticket_number='MNT-6B2B1-RES')
        self.assertEqual(get_ticket_laboratory(res_derived), self.lab_a)

        # Neither laboratory nor resource (in-memory check) and None
        neither = MaintenanceTicket(laboratory=None, resource=None)
        self.assertIsNone(get_ticket_laboratory(neither))
        self.assertIsNone(get_ticket_laboratory(None))

        # Corrupt mismatched row: laboratory=lab_a, resource=res_b (in lab_b in a separate dept)
        other_dept = Department.objects.create(name='Other Dept', code='OTHR')
        other_lab = Laboratory.objects.create(
            department=other_dept,
            name='Other Dept Lab',
            code='OTHR-LAB-101',
            building='Block D',
            room_number='101',
            seating_capacity=20,
            total_workstations=10,
            is_active=True,
        )
        other_incharge = User.objects.create_user(
            username='b2b1_other_ic',
            email='b2b1_other_ic@college.edu',
            university_id='STF-B2B1-O',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            department=other_dept,
            must_change_password=False,
        )
        other_lab.in_charge = other_incharge
        other_lab.save(update_fields=['in_charge'])
        other_faculty = User.objects.create_user(
            username='b2b1_other_fac',
            email='b2b1_other_fac@college.edu',
            university_id='FAC-B2B1-O',
            password='Password123!',
            role=User.Role.FACULTY,
            department=other_dept,
            must_change_password=False,
        )
        other_res = Resource.objects.create(
            name='Other Dept PC',
            asset_tag='BIT-OTHR-101-01',
            category=ResourceCategory.objects.get(slug='computer-equipment'),
            laboratory=other_lab,
            quantity=2,
            available_quantity=2,
            status=Resource.ResourceStatus.AVAILABLE,
            condition=Resource.Condition.GOOD,
            storage_location='Room 101',
        )
        mismatched = MaintenanceTicket(
            ticket_number='MNT-6B2B1-MIS',
            laboratory=self.lab_a,
            resource=other_res,
            category=MaintenanceTicket.ProblemCategory.DESKTOP,
            reported_by=self.student_one,
            title='Mismatched Lab/Resource Ticket',
            description='Direct lab is lab_a; resource is in other_lab.',
            status=MaintenanceTicket.MaintenanceStatus.OPEN,
        )
        MaintenanceTicket.objects.bulk_create([mismatched])
        mismatched = MaintenanceTicket.objects.get(ticket_number='MNT-6B2B1-MIS')
        self.assertEqual(get_ticket_laboratory(mismatched), self.lab_a)

        # In-Charge of lab_a sees all 3 (effective lab is lab_a)
        self.client.force_login(self.incharge_a)
        ic_a_resp = self.client.get(reverse('maintenance:ticket_list'))
        self.assertEqual(
            {t.pk for t in ic_a_resp.context['tickets']},
            {direct.pk, res_derived.pk, mismatched.pk},
        )

        # In-Charge of other_lab must NOT see mismatched row
        self.client.force_login(other_incharge)
        ic_o_resp = self.client.get(reverse('maintenance:ticket_list'))
        self.assertEqual(list(ic_o_resp.context['tickets']), [])

        # Admin filter ?laboratory=other_lab must NOT return mismatched row
        self.client.force_login(self.admin)
        admin_filtered = self.client.get(
            reverse('maintenance:ticket_list'),
            {'laboratory': str(other_lab.pk)},
        )
        self.assertEqual(list(admin_filtered.context['tickets']), [])

        # Faculty in other_dept must NOT see mismatched row or count it in open_tickets_count
        self.client.force_login(other_faculty)
        fac_resp = self.client.get(reverse('maintenance:faculty_reports'))
        self.assertEqual(list(fac_resp.context['complaints']), [])
        self.assertEqual(fac_resp.context['department_labs'][0].open_tickets_count, 0)
        self.assertContains(fac_resp, '>Active<')

    def test_stage_6b2b1_repair_history_admin_and_inline_audits_and_rollback(self):
        ticket = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.AC,
            title='Repair Audit Ticket',
            description='Testing append-only RepairHistoryAdmin and inline audits.',
        )
        self.client.force_login(self.admin)
        add_url = reverse('admin:maintenance_repairhistory_add')
        changelist_url = reverse('admin:maintenance_repairhistory_changelist')

        def _assert_safe_payload(audit):
            for key in ('ticket_number', 'repair_type', 'total_cost', 'completion_date'):
                self.assertIn(key, audit.changes)
            serialized = str(audit.changes)
            self.assertNotIn(self.student_one.university_id, serialized)
            self.assertNotIn(self.student_one.email, serialized)

        # RepairHistoryAdmin CREATE
        create_resp = self.client.post(
            add_url,
            {
                'ticket': str(ticket.pk),
                'action_taken': 'Replaced fuse',
                'parts_replaced': 'Fuse 5A',
                'repair_type': RepairHistory.RepairType.INTERNAL,
                'technician_name': 'Tech A',
                'labor_cost': '100.00',
                'parts_cost': '50.00',
                'invoice_number': 'INV-1',
                'completion_date': timezone.localdate().isoformat(),
                'post_repair_condition': 'GOOD',
                'verified_by': str(self.incharge_a.pk),
            },
        )
        self.assertEqual(create_resp.status_code, 302)
        repair = RepairHistory.objects.get(ticket=ticket, action_taken='Replaced fuse')
        create_audit = AuditLog.objects.get(
            target_model='RepairHistory',
            target_object_id=str(repair.pk),
            action=AuditLog.AuditAction.CREATE,
        )
        self.assertEqual(create_audit.changes['event'], 'repair_history_admin_created')
        self.assertEqual(create_audit.changes['total_cost'], '150.00')
        _assert_safe_payload(create_audit)

        # Append-only Admin enforcement: RepairHistoryAdmin rejects change & delete (HTTP 403, no actions)
        repair_admin = admin.site._registry[RepairHistory]
        inline = RepairHistoryInline(MaintenanceTicket, admin.site)
        rf = RequestFactory()
        admin_req = rf.get('/admin/')
        admin_req.user = self.admin
        self.assertFalse(repair_admin.has_change_permission(admin_req))
        self.assertFalse(repair_admin.has_change_permission(admin_req, repair))
        self.assertFalse(repair_admin.has_delete_permission(admin_req))
        self.assertFalse(repair_admin.has_delete_permission(admin_req, repair))
        self.assertIsNone(repair_admin.actions)
        self.assertFalse(inline.can_delete)
        self.assertFalse(inline.has_change_permission(admin_req, ticket))
        self.assertFalse(inline.has_delete_permission(admin_req, ticket))

        change_url = reverse('admin:maintenance_repairhistory_change', args=[repair.pk])
        del_url = reverse('admin:maintenance_repairhistory_delete', args=[repair.pk])
        base_data = {
            'ticket': str(ticket.pk),
            'action_taken': 'Replaced fuse',
            'parts_replaced': 'Fuse 5A',
            'repair_type': RepairHistory.RepairType.INTERNAL,
            'technician_name': 'Tech A',
            'labor_cost': '100.00',
            'parts_cost': '50.00',
            'invoice_number': 'INV-1',
            'completion_date': timezone.localdate().isoformat(),
            'post_repair_condition': 'GOOD',
            'verified_by': str(self.incharge_a.pk),
        }
        audit_before_ro = AuditLog.objects.count()
        ro_get = self.client.get(change_url)
        self.assertEqual(ro_get.status_code, 200)
        self.assertNotContains(ro_get, 'name="_save"')
        self.assertEqual(self.client.post(change_url, {**base_data, 'technician_name': 'Mutated'}).status_code, 403)
        self.assertEqual(self.client.get(del_url).status_code, 403)
        self.assertEqual(self.client.post(del_url, {'post': 'yes'}).status_code, 403)
        bulk_del_resp = self.client.post(
            changelist_url,
            {'action': 'delete_selected', '_selected_action': [str(repair.pk)], 'post': 'yes'},
        )
        self.assertEqual(bulk_del_resp.status_code, 200)
        repair.refresh_from_db()
        self.assertEqual(repair.technician_name, 'Tech A')
        self.assertEqual(AuditLog.objects.count(), audit_before_ro)

        # RepairHistoryInline CREATE via MaintenanceTicket change view
        ticket_change_url = reverse('admin:maintenance_maintenanceticket_change', args=[ticket.pk])
        ticket_fields = {
            'ticket_number': ticket.ticket_number,
            'laboratory': str(self.lab_a.pk),
            'category': ticket.category,
            'title': ticket.title,
            'description': ticket.description,
            'severity': ticket.severity,
            'status': ticket.status,
            'resolution_remarks': '',
        }
        inline_create_data = {
            **ticket_fields,
            'repair_history-TOTAL_FORMS': '2',
            'repair_history-INITIAL_FORMS': '1',
            'repair_history-MIN_NUM_FORMS': '0',
            'repair_history-MAX_NUM_FORMS': '1000',
            'repair_history-0-id': str(repair.pk),
            'repair_history-0-ticket': str(ticket.pk),
            'repair_history-1-action_taken': 'Inline Create',
            'repair_history-1-parts_replaced': '',
            'repair_history-1-repair_type': RepairHistory.RepairType.INTERNAL,
            'repair_history-1-technician_name': 'Inline Tech',
            'repair_history-1-labor_cost': '75.00',
            'repair_history-1-parts_cost': '25.00',
            'repair_history-1-invoice_number': '',
            'repair_history-1-completion_date': timezone.localdate().isoformat(),
            'repair_history-1-post_repair_condition': 'GOOD',
            'repair_history-1-verified_by': str(self.incharge_a.pk),
        }
        self.assertEqual(self.client.post(ticket_change_url, inline_create_data).status_code, 302)
        in_rec = RepairHistory.objects.get(ticket=ticket, action_taken='Inline Create')
        in_create_audit = AuditLog.objects.get(
            target_model='RepairHistory',
            target_object_id=str(in_rec.pk),
            action=AuditLog.AuditAction.CREATE,
        )
        self.assertTrue(in_create_audit.changes.get('inline'))
        _assert_safe_payload(in_create_audit)

        # Forged inline update & delete fields are ignored when RepairHistoryInline is append-only
        audit_before_forged_inline = AuditLog.objects.count()
        forged_inline = {
            **ticket_fields,
            'repair_history-TOTAL_FORMS': '2',
            'repair_history-INITIAL_FORMS': '2',
            'repair_history-MIN_NUM_FORMS': '0',
            'repair_history-MAX_NUM_FORMS': '1000',
            'repair_history-0-id': str(repair.pk),
            'repair_history-0-ticket': str(ticket.pk),
            'repair_history-0-action_taken': 'Forged Mutation',
            'repair_history-0-DELETE': 'on',
            'repair_history-1-id': str(in_rec.pk),
            'repair_history-1-ticket': str(ticket.pk),
            'repair_history-1-DELETE': 'on',
        }
        self.assertEqual(self.client.post(ticket_change_url, forged_inline).status_code, 302)
        repair.refresh_from_db()
        in_rec.refresh_from_db()
        self.assertEqual(repair.action_taken, 'Replaced fuse')
        self.assertEqual(in_rec.action_taken, 'Inline Create')
        self.assertEqual(AuditLog.objects.count(), audit_before_forged_inline)

        # AuditLog failure rolls back RepairHistoryAdmin and RepairHistoryInline creations
        with patch('apps.maintenance.admin.log_audit_event', side_effect=RuntimeError('audit fail')):
            with self.assertRaises(RuntimeError):
                self.client.post(add_url, {**base_data, 'action_taken': 'Rollback Add'})
        self.assertFalse(RepairHistory.objects.filter(action_taken='Rollback Add').exists())

        with patch('apps.maintenance.admin.log_audit_event', side_effect=RuntimeError('audit fail')):
            with self.assertRaises(RuntimeError):
                self.client.post(
                    ticket_change_url,
                    {
                        **ticket_fields,
                        'repair_history-TOTAL_FORMS': '3',
                        'repair_history-INITIAL_FORMS': '2',
                        'repair_history-MIN_NUM_FORMS': '0',
                        'repair_history-MAX_NUM_FORMS': '1000',
                        'repair_history-0-id': str(repair.pk),
                        'repair_history-0-ticket': str(ticket.pk),
                        'repair_history-1-id': str(in_rec.pk),
                        'repair_history-1-ticket': str(ticket.pk),
                        'repair_history-2-action_taken': 'Inline RB',
                        'repair_history-2-parts_replaced': '',
                        'repair_history-2-repair_type': RepairHistory.RepairType.INTERNAL,
                        'repair_history-2-technician_name': 'Inline Tech',
                        'repair_history-2-labor_cost': '75.00',
                        'repair_history-2-parts_cost': '25.00',
                        'repair_history-2-invoice_number': '',
                        'repair_history-2-completion_date': timezone.localdate().isoformat(),
                        'repair_history-2-post_repair_condition': 'GOOD',
                        'repair_history-2-verified_by': str(self.incharge_a.pk),
                    },
                )
        self.assertFalse(RepairHistory.objects.filter(action_taken='Inline RB').exists())

    def test_stage_6b2b1_admin_protected_ticket_delete_ux_and_atomicity(self):
        protected_ticket = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.PROJECTOR,
            title='Protected Ticket',
            description='Has repair history.',
        )
        unprotected_ticket = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.AC,
            title='Unprotected Ticket',
            description='No repair history.',
        )
        repair = RepairHistory.objects.create(
            ticket=protected_ticket,
            action_taken='Replaced bulb',
            repair_type=RepairHistory.RepairType.VENDOR,
            technician_name='Vendor Tech',
            labor_cost=Decimal('200.00'),
            parts_cost=Decimal('800.00'),
            completion_date=timezone.localdate(),
            verified_by=self.incharge_a,
        )

        self.client.force_login(self.admin)
        del_url = reverse('admin:maintenance_maintenanceticket_delete', args=[protected_ticket.pk])
        change_url = reverse('admin:maintenance_maintenanceticket_change', args=[protected_ticket.pk])
        changelist_url = reverse('admin:maintenance_maintenanceticket_changelist')

        # 1. GET delete confirmation blocks deletion (permission/protected relation to RepairHistory)
        get_resp = self.client.get(del_url)
        self.assertEqual(get_resp.status_code, 200)
        get_html = get_resp.content.decode().lower()
        self.assertIn('cannot delete maintenance ticket', get_html)
        self.assertIn('repair history log', get_html)
        self.assertNotContains(get_resp, 'name="post"')

        # 2. Direct/forged POST deletion is blocked cleanly by Django Admin (HTTP 200 warning), no DELETE audit
        audit_before = AuditLog.objects.filter(action=AuditLog.AuditAction.DELETE).count()
        post_resp = self.client.post(del_url, {'post': 'yes'}, follow=True)
        self.assertEqual(post_resp.status_code, 200)
        self.assertIn('cannot delete maintenance ticket', post_resp.content.decode().lower())
        self.assertTrue(MaintenanceTicket.objects.filter(pk=protected_ticket.pk).exists())
        self.assertTrue(RepairHistory.objects.filter(pk=repair.pk).exists())
        self.assertEqual(AuditLog.objects.filter(action=AuditLog.AuditAction.DELETE).count(), audit_before)

        # 2b. Raced POST (RepairHistory inserted after get_deleted_objects) redirects safely with error message
        ticket_admin = admin.site._registry[MaintenanceTicket]
        with patch.object(
            ticket_admin,
            'get_deleted_objects',
            return_value=([str(protected_ticket)], {}, set(), []),
        ):
            raced_resp = self.client.post(del_url, {'post': 'yes'}, follow=True)
        self.assertRedirects(raced_resp, change_url)
        self.assertContains(raced_resp, 'protected repair history records exist')
        self.assertTrue(MaintenanceTicket.objects.filter(pk=protected_ticket.pk).exists())
        self.assertTrue(RepairHistory.objects.filter(pk=repair.pk).exists())
        self.assertEqual(AuditLog.objects.filter(action=AuditLog.AuditAction.DELETE).count(), audit_before)

        # 3. Bulk delete containing protected + unprotected ticket rolls back completely (raced POST)
        with patch.object(
            ticket_admin,
            'get_deleted_objects',
            return_value=([str(protected_ticket), str(unprotected_ticket)], {}, set(), []),
        ):
            bulk_resp = self.client.post(
                changelist_url,
                {
                    'action': 'delete_selected',
                    '_selected_action': [str(protected_ticket.pk), str(unprotected_ticket.pk)],
                    'post': 'yes',
                },
                follow=True,
            )
        self.assertRedirects(bulk_resp, changelist_url)
        self.assertContains(bulk_resp, 'No maintenance tickets were deleted')
        self.assertTrue(MaintenanceTicket.objects.filter(pk=protected_ticket.pk).exists())
        self.assertTrue(MaintenanceTicket.objects.filter(pk=unprotected_ticket.pk).exists())
        self.assertTrue(RepairHistory.objects.filter(pk=repair.pk).exists())
        self.assertEqual(AuditLog.objects.filter(action=AuditLog.AuditAction.DELETE).count(), audit_before)

    def test_stage_6b2b2_reporter_usn_privacy_and_display_name_fallback(self):
        # Distinct reporter with full name set
        named_reporter = User.objects.create_user(
            username='b2b2_named_rep',
            email='b2b2_named@college.edu',
            university_id='1BI22AI888',
            password='Password123!',
            role=User.Role.STUDENT,
            department=self.lab_a.department,
            first_name='Asha',
            last_name='Rao',
            must_change_password=False,
        )
        # Reporter with blank first/last name -> falls back to username
        blank_reporter = User.objects.create_user(
            username='b2b2_blank_rep',
            email='b2b2_blank@college.edu',
            university_id='1BI22AI889',
            password='Password123!',
            role=User.Role.STUDENT,
            department=self.lab_a.department,
            first_name='',
            last_name='',
            must_change_password=False,
        )
        # Reporter with whitespace-only first/last name -> falls back to username
        ws_reporter = User.objects.create_user(
            username='b2b2_ws_rep',
            email='b2b2_ws@college.edu',
            university_id='1BI22AI890',
            password='Password123!',
            role=User.Role.STUDENT,
            department=self.lab_a.department,
            first_name='   ',
            last_name='  ',
            must_change_password=False,
        )

        named_ticket = create_maintenance_ticket(
            actor=named_reporter,
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.AC,
            title='Named Reporter Ticket',
            description='AC cooling issue.',
        )
        blank_ticket = create_maintenance_ticket(
            actor=blank_reporter,
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.PROJECTOR,
            title='Blank Name Reporter Ticket',
            description='Projector flicker.',
        )
        ws_ticket = create_maintenance_ticket(
            actor=ws_reporter,
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.ELECTRICAL_POWER,
            title='Whitespace Name Reporter Ticket',
            description='Tube light out.',
        )

        list_url = reverse('maintenance:ticket_list')
        named_detail_url = reverse('maintenance:ticket_detail', args=[named_ticket.pk])
        blank_detail_url = reverse('maintenance:ticket_detail', args=[blank_ticket.pk])
        ws_detail_url = reverse('maintenance:ticket_detail', args=[ws_ticket.pk])

        # 1. LAB_INCHARGE sees safe display name / username fallback, NEVER reporter USN or email
        self.client.force_login(self.incharge_a)
        ic_list = self.client.get(list_url)
        self.assertEqual(ic_list.status_code, 200)
        self.assertContains(ic_list, 'Asha Rao')
        self.assertContains(ic_list, 'b2b2_blank_rep')
        self.assertContains(ic_list, 'b2b2_ws_rep')
        for rep in (named_reporter, blank_reporter, ws_reporter):
            self.assertNotContains(ic_list, rep.university_id)
            self.assertNotContains(ic_list, rep.email)

        for detail_url, expected_label, rep in (
            (named_detail_url, 'Asha Rao', named_reporter),
            (blank_detail_url, 'b2b2_blank_rep', blank_reporter),
            (ws_detail_url, 'b2b2_ws_rep', ws_reporter),
        ):
            ic_detail = self.client.get(detail_url)
            self.assertEqual(ic_detail.status_code, 200)
            self.assertContains(ic_detail, expected_label)
            self.assertNotContains(ic_detail, rep.university_id)
            self.assertNotContains(ic_detail, rep.email)

        # 2. ADMIN and superuser see display name AND reporter USN, NEVER reporter email
        for privileged in (self.admin, self.superuser):
            self.client.force_login(privileged)
            priv_list = self.client.get(list_url)
            self.assertEqual(priv_list.status_code, 200)
            self.assertContains(priv_list, 'Asha Rao')
            self.assertContains(priv_list, 'b2b2_blank_rep')
            self.assertContains(priv_list, 'b2b2_ws_rep')
            for rep in (named_reporter, blank_reporter, ws_reporter):
                self.assertContains(priv_list, f'({rep.university_id})')
                self.assertNotContains(priv_list, rep.email)

            for detail_url, expected_label, rep in (
                (named_detail_url, 'Asha Rao', named_reporter),
                (blank_detail_url, 'b2b2_blank_rep', blank_reporter),
                (ws_detail_url, 'b2b2_ws_rep', ws_reporter),
            ):
                priv_detail = self.client.get(detail_url)
                self.assertEqual(priv_detail.status_code, 200)
                self.assertContains(priv_detail, f'{expected_label}')
                self.assertContains(priv_detail, f'({rep.university_id})')
                self.assertNotContains(priv_detail, rep.email)

        # 3. FACULTY live views expose no reporter USN/email; defensive template render hides USN
        self.client.force_login(self.faculty)
        for fac_url in (reverse('maintenance:faculty_reports'), reverse('core:faculty_dashboard')):
            fac_resp = self.client.get(fac_url)
            self.assertEqual(fac_resp.status_code, 200)
            for rep in (named_reporter, blank_reporter, ws_reporter):
                self.assertNotContains(fac_resp, rep.university_id)
                self.assertNotContains(fac_resp, rep.email)

        # Existing permissions unchanged for faculty & cross-lab in-charge
        self.assertEqual(self.client.get(list_url).status_code, 403)
        self.assertEqual(self.client.get(named_detail_url).status_code, 403)

        self.client.force_login(self.incharge_b)
        self.assertEqual(self.client.get(named_detail_url).status_code, 403)

        # 4. STUDENT live views expose no other student's USN or reporter email; isolation intact
        self.client.force_login(named_reporter)
        stu_list = self.client.get(reverse('maintenance:student_list'))
        self.assertEqual(stu_list.status_code, 200)
        self.assertNotContains(stu_list, blank_reporter.university_id)
        self.assertNotContains(stu_list, named_reporter.email)

        stu_detail = self.client.get(reverse('maintenance:student_detail', args=[named_ticket.pk]))
        self.assertEqual(stu_detail.status_code, 200)
        self.assertNotContains(stu_detail, blank_reporter.university_id)
        self.assertNotContains(stu_detail, named_reporter.email)

        self.client.force_login(self.student_two)
        self.assertEqual(
            self.client.get(reverse('maintenance:student_detail', args=[named_ticket.pk])).status_code,
            403,
        )

        # 5. Defensive render of ticket_list.html and ticket_detail.html for non-privileged roles
        rf = RequestFactory()
        for non_priv_user in (self.faculty, self.student_two):
            list_req = rf.get(list_url)
            list_req.user = non_priv_user
            rendered_list = render_to_string(
                'maintenance/ticket_list.html',
                {
                    'user': non_priv_user,
                    'tickets': [named_ticket, blank_ticket, ws_ticket],
                    'laboratories': [],
                    'status_choices': MaintenanceTicket.MaintenanceStatus.choices,
                    'category_choices': MaintenanceTicket.ProblemCategory.choices,
                },
                request=list_req,
            )
            self.assertIn('Asha Rao', rendered_list)
            self.assertIn('b2b2_blank_rep', rendered_list)
            self.assertIn('b2b2_ws_rep', rendered_list)
            for rep in (named_reporter, blank_reporter, ws_reporter):
                self.assertNotIn(rep.university_id, rendered_list)
                self.assertNotIn(rep.email, rendered_list)

            detail_req = rf.get(named_detail_url)
            detail_req.user = non_priv_user
            rendered_detail = render_to_string(
                'maintenance/ticket_detail.html',
                {
                    'user': non_priv_user,
                    'ticket': named_ticket,
                    'form': ComplaintStatusUpdateForm(current_status=named_ticket.status),
                    'is_terminal_status': False,
                },
                request=detail_req,
            )
            self.assertIn('Asha Rao', rendered_detail)
            self.assertNotIn(named_reporter.university_id, rendered_detail)
            self.assertNotIn(named_reporter.email, rendered_detail)

    def test_stage_6b2b3_ticket_severity_permissions_service_audit_ui_and_filter(self):
        def _latest_ticket_update_audit(ticket_obj):
            return (
                AuditLog.objects.filter(
                    target_model='MaintenanceTicket',
                    target_object_id=str(ticket_obj.pk),
                    action=AuditLog.AuditAction.UPDATE,
                )
                .order_by('-timestamp')
                .first()
            )

        # 1. Student submission creates tickets with default MEDIUM severity and ignores forged severity
        self.client.force_login(self.student_one)
        report_url = reverse('maintenance:report_problem')
        report_get = self.client.get(report_url)
        self.assertEqual(report_get.status_code, 200)
        self.assertNotContains(report_get, 'name="severity"')
        self.assertNotContains(report_get, 'id_severity')

        submit_resp = self.client.post(
            report_url,
            {
                'laboratory': str(self.lab_a.pk),
                'category': MaintenanceTicket.ProblemCategory.AC,
                'resource': '',
                'title': 'Default Severity AC Ticket',
                'description': 'Checking default MEDIUM severity.',
                'severity': MaintenanceTicket.Severity.CRITICAL,  # forged by student
            },
        )
        self.assertRedirects(submit_resp, reverse('maintenance:student_list'))
        ticket_a = MaintenanceTicket.objects.get(title='Default Severity AC Ticket')
        self.assertEqual(ticket_a.severity, MaintenanceTicket.Severity.MEDIUM)
        self.assertIsNone(ticket_a.status_updated_at)

        ticket_b = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_b,
            category=MaintenanceTicket.ProblemCategory.PROJECTOR,
            title='Lab B Severity Ticket',
            description='Cross-lab guard check.',
        )
        self.assertEqual(ticket_b.severity, MaintenanceTicket.Severity.MEDIUM)

        # Create tickets for all 4 severities in Lab A for badge + filter checks
        low_t = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.KEYBOARD_MOUSE,
            title='Low Sev Ticket',
            description='Minor label wear.',
        )
        med_t = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.INTERNET_WIFI,
            title='Medium Sev Ticket',
            description='Intermittent latency.',
        )
        high_t = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.DESKTOP,
            title='High Sev Ticket',
            description='System inoperable.',
        )
        crit_t = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.ELECTRICAL_POWER,
            title='Critical Sev Ticket',
            description='Sparking socket.',
        )

        detail_a = reverse('maintenance:ticket_detail', args=[ticket_a.pk])
        detail_b = reverse('maintenance:ticket_detail', args=[ticket_b.pk])
        list_url = reverse('maintenance:ticket_list')

        # 2. LAB_INCHARGE can update severity on assigned lab (severity-only preserves status_updated_at/resolved_at)
        self.client.force_login(self.incharge_a)
        update_maintenance_ticket_status(
            ticket=low_t,
            actor=self.incharge_a,
            status=low_t.status,
            severity=MaintenanceTicket.Severity.LOW,
        )
        update_maintenance_ticket_status(
            ticket=high_t,
            actor=self.incharge_a,
            status=high_t.status,
            severity=MaintenanceTicket.Severity.HIGH,
        )
        update_maintenance_ticket_status(
            ticket=crit_t,
            actor=self.incharge_a,
            status=crit_t.status,
            severity=MaintenanceTicket.Severity.CRITICAL,
        )

        audit_before = AuditLog.objects.count()
        ic_post = self.client.post(
            detail_a,
            {
                'status': ticket_a.status,
                'severity': MaintenanceTicket.Severity.HIGH,
                'resolution_remarks': '',
            },
            follow=True,
        )
        self.assertEqual(ic_post.status_code, 200)
        ticket_a.refresh_from_db()
        self.assertEqual(ticket_a.severity, MaintenanceTicket.Severity.HIGH)
        self.assertIsNone(ticket_a.status_updated_at)
        self.assertIsNone(ticket_a.resolved_at)
        self.assertEqual(AuditLog.objects.count(), audit_before + 1)
        sev_audit = _latest_ticket_update_audit(ticket_a)
        self.assertIsNotNone(sev_audit)
        self.assertEqual(sev_audit.action, AuditLog.AuditAction.UPDATE)
        self.assertEqual(sev_audit.changes.get('previous_severity'), MaintenanceTicket.Severity.MEDIUM)
        self.assertEqual(sev_audit.changes.get('new_severity'), MaintenanceTicket.Severity.HIGH)
        self.assertEqual(sev_audit.changes.get('previous_status'), MaintenanceTicket.MaintenanceStatus.OPEN)
        self.assertEqual(sev_audit.changes.get('new_status'), MaintenanceTicket.MaintenanceStatus.OPEN)

        # 9. Unchanged severity (HTTP + service) creates no duplicate audit event
        audit_noop = AuditLog.objects.count()
        noop_post = self.client.post(
            detail_a,
            {
                'status': ticket_a.status,
                'severity': MaintenanceTicket.Severity.HIGH,
                'resolution_remarks': '',
            },
            follow=True,
        )
        self.assertEqual(noop_post.status_code, 200)
        self.assertEqual(AuditLog.objects.count(), audit_noop)
        update_maintenance_ticket_status(
            ticket=ticket_a,
            actor=self.incharge_a,
            status=ticket_a.status,
            severity=MaintenanceTicket.Severity.HIGH,
        )
        self.assertEqual(AuditLog.objects.count(), audit_noop)

        # 3. LAB_INCHARGE cannot update another lab's ticket (HTTP 403 + service PermissionDenied)
        self.assertEqual(
            self.client.post(
                detail_b,
                {
                    'status': ticket_b.status,
                    'severity': MaintenanceTicket.Severity.CRITICAL,
                    'resolution_remarks': '',
                },
            ).status_code,
            403,
        )
        with self.assertRaises(PermissionDenied):
            update_maintenance_ticket_status(
                ticket=ticket_b,
                actor=self.incharge_a,
                status=ticket_b.status,
                severity=MaintenanceTicket.Severity.CRITICAL,
            )
        ticket_b.refresh_from_db()
        self.assertEqual(ticket_b.severity, MaintenanceTicket.Severity.MEDIUM)

        # 4. ADMIN can update severity (HTTP POST)
        self.client.force_login(self.admin)
        admin_post = self.client.post(
            detail_b,
            {
                'status': ticket_b.status,
                'severity': MaintenanceTicket.Severity.CRITICAL,
                'resolution_remarks': '',
            },
            follow=True,
        )
        self.assertEqual(admin_post.status_code, 200)
        ticket_b.refresh_from_db()
        self.assertEqual(ticket_b.severity, MaintenanceTicket.Severity.CRITICAL)
        admin_audit = _latest_ticket_update_audit(ticket_b)
        self.assertIsNotNone(admin_audit)
        self.assertEqual(admin_audit.actor_id, self.admin.pk)
        self.assertEqual(admin_audit.changes.get('previous_severity'), MaintenanceTicket.Severity.MEDIUM)
        self.assertEqual(admin_audit.changes.get('new_severity'), MaintenanceTicket.Severity.CRITICAL)

        # 5. Superuser can update severity (HTTP POST) with scoped AuditLog verification
        self.client.force_login(self.superuser)
        sup_post = self.client.post(
            detail_b,
            {
                'status': ticket_b.status,
                'severity': MaintenanceTicket.Severity.LOW,
                'resolution_remarks': '',
            },
            follow=True,
        )
        self.assertEqual(sup_post.status_code, 200)
        ticket_b.refresh_from_db()
        self.assertEqual(ticket_b.severity, MaintenanceTicket.Severity.LOW)
        sup_audit = _latest_ticket_update_audit(ticket_b)
        self.assertIsNotNone(sup_audit)
        self.assertEqual(sup_audit.actor_id, self.superuser.pk)
        self.assertEqual(sup_audit.changes.get('previous_severity'), MaintenanceTicket.Severity.CRITICAL)
        self.assertEqual(sup_audit.changes.get('new_severity'), MaintenanceTicket.Severity.LOW)

        # 6. FACULTY (even when designated department HOD) cannot update severity
        dept = self.lab_a.department
        dept.hod = self.faculty
        dept.save(update_fields=['hod'])
        self.client.force_login(self.faculty)
        self.assertEqual(
            self.client.post(
                detail_a,
                {
                    'status': ticket_a.status,
                    'severity': MaintenanceTicket.Severity.CRITICAL,
                    'resolution_remarks': '',
                },
            ).status_code,
            403,
        )
        with self.assertRaises(PermissionDenied):
            update_maintenance_ticket_status(
                ticket=ticket_a,
                actor=self.faculty,
                status=ticket_a.status,
                severity=MaintenanceTicket.Severity.CRITICAL,
            )
        fac_reports = self.client.get(reverse('maintenance:faculty_reports'))
        self.assertEqual(fac_reports.status_code, 200)
        self.assertNotContains(fac_reports, 'name="severity"')

        # 7. STUDENT cannot update severity (HTTP 403 + service PermissionDenied)
        self.client.force_login(self.student_one)
        self.assertEqual(
            self.client.post(
                detail_a,
                {
                    'status': ticket_a.status,
                    'severity': MaintenanceTicket.Severity.CRITICAL,
                    'resolution_remarks': '',
                },
            ).status_code,
            403,
        )
        with self.assertRaises(PermissionDenied):
            update_maintenance_ticket_status(
                ticket=ticket_a,
                actor=self.student_one,
                status=ticket_a.status,
                severity=MaintenanceTicket.Severity.CRITICAL,
            )
        stu_list = self.client.get(reverse('maintenance:student_list'))
        stu_detail = self.client.get(reverse('maintenance:student_detail', args=[ticket_a.pk]))
        self.assertNotContains(stu_list, 'name="severity"')
        self.assertNotContains(stu_detail, 'name="severity"')

        # 8. Invalid severity values are rejected (service + HTTP POST)
        self.client.force_login(self.incharge_a)
        audit_before_invalid = AuditLog.objects.count()
        for bad_sev in ('', 'EXTREME', 'high'):
            with self.assertRaises(ValidationError) as ctx:
                update_maintenance_ticket_status(
                    ticket=ticket_a,
                    actor=self.incharge_a,
                    status=ticket_a.status,
                    severity=bad_sev,
                )
            self.assertIn('severity', ctx.exception.message_dict)
        bad_post = self.client.post(
            detail_a,
            {
                'status': ticket_a.status,
                'severity': 'INVALID_LEVEL',
                'resolution_remarks': '',
            },
        )
        self.assertEqual(bad_post.status_code, 200)
        self.assertIn('severity', bad_post.context['form'].errors)
        ticket_a.refresh_from_db()
        self.assertEqual(ticket_a.severity, MaintenanceTicket.Severity.HIGH)
        self.assertEqual(AuditLog.objects.count(), audit_before_invalid)

        # 11. AuditLog failure rolls back severity update
        with patch('apps.maintenance.services.log_audit_event', side_effect=RuntimeError('audit boom')):
            with self.assertRaises(RuntimeError):
                update_maintenance_ticket_status(
                    ticket=ticket_a,
                    actor=self.incharge_a,
                    status=ticket_a.status,
                    severity=MaintenanceTicket.Severity.CRITICAL,
                )
        ticket_a.refresh_from_db()
        self.assertEqual(ticket_a.severity, MaintenanceTicket.Severity.HIGH)

        # 12. Severity badges render on ticket_list and ticket_detail for all 4 levels
        list_resp = self.client.get(list_url)
        self.assertEqual(list_resp.status_code, 200)
        for badge_class, badge_label in (
            ('bg-secondary', 'Low'),
            ('bg-info text-dark', 'Medium'),
            ('bg-warning text-dark', 'High'),
            ('bg-danger', 'Critical'),
        ):
            self.assertContains(list_resp, f'<span class="badge {badge_class} badge-status"')
            self.assertContains(list_resp, f'>{badge_label}</span>')

        for t_obj, badge_class, badge_label in (
            (low_t, 'bg-secondary', 'Low'),
            (med_t, 'bg-info text-dark', 'Medium'),
            (high_t, 'bg-warning text-dark', 'High'),
            (crit_t, 'bg-danger', 'Critical'),
        ):
            d_resp = self.client.get(reverse('maintenance:ticket_detail', args=[t_obj.pk]))
            self.assertEqual(d_resp.status_code, 200)
            self.assertContains(d_resp, f'<span class="badge {badge_class} badge-status">{badge_label}</span>')
            self.assertContains(d_resp, t_obj.get_severity_display())

        # 13. Defensive render_to_string: severity edit control is hidden for Student & Faculty
        rf = RequestFactory()
        for ro_user in (self.faculty, self.student_one):
            req = rf.get(detail_a)
            req.user = ro_user
            rendered = render_to_string(
                'maintenance/ticket_detail.html',
                {
                    'user': ro_user,
                    'ticket': ticket_a,
                    'form': ComplaintStatusUpdateForm(
                        current_status=ticket_a.status,
                        initial={'status': ticket_a.status, 'severity': ticket_a.severity},
                    ),
                    'is_terminal_status': False,
                },
                request=req,
            )
            self.assertNotIn('name="severity"', rendered)
            self.assertNotIn('name="status"', rendered)
            self.assertIn('Read-only view.', rendered)

        # 14. Valid ?severity= filtering works
        self.client.force_login(self.incharge_a)
        crit_filter = self.client.get(list_url, {'severity': MaintenanceTicket.Severity.CRITICAL})
        self.assertEqual(crit_filter.status_code, 200)
        self.assertEqual({t.pk for t in crit_filter.context['tickets']}, {crit_t.pk})

        high_filter = self.client.get(list_url, {'severity': MaintenanceTicket.Severity.HIGH})
        self.assertEqual(high_filter.status_code, 200)
        self.assertEqual({t.pk for t in high_filter.context['tickets']}, {ticket_a.pk, high_t.pk})

        # 15. Invalid ?severity= filtering is ignored safely (no error, all accessible tickets returned)
        invalid_filter = self.client.get(list_url, {'severity': 'UNKNOWN_SEV'})
        self.assertEqual(invalid_filter.status_code, 200)
        self.assertEqual(
            {t.pk for t in invalid_filter.context['tickets']},
            {ticket_a.pk, low_t.pk, med_t.pk, high_t.pk, crit_t.pk},
        )

        # 15b. Combined laboratory / category / status / severity filters and invalid severity with valid filters
        self.client.force_login(self.admin)
        combo_crit = self.client.get(
            list_url,
            {
                'laboratory': str(self.lab_a.pk),
                'category': MaintenanceTicket.ProblemCategory.ELECTRICAL_POWER,
                'status': MaintenanceTicket.MaintenanceStatus.OPEN,
                'severity': MaintenanceTicket.Severity.CRITICAL,
            },
        )
        self.assertEqual(combo_crit.status_code, 200)
        self.assertEqual({t.pk for t in combo_crit.context['tickets']}, {crit_t.pk})
        self.assertEqual(combo_crit.context['selected_laboratory'], str(self.lab_a.pk))
        self.assertEqual(combo_crit.context['selected_category'], MaintenanceTicket.ProblemCategory.ELECTRICAL_POWER)
        self.assertEqual(combo_crit.context['selected_status'], MaintenanceTicket.MaintenanceStatus.OPEN)
        self.assertEqual(combo_crit.context['selected_severity'], MaintenanceTicket.Severity.CRITICAL)

        combo_empty = self.client.get(
            list_url,
            {
                'laboratory': str(self.lab_b.pk),
                'severity': MaintenanceTicket.Severity.CRITICAL,
            },
        )
        self.assertEqual(combo_empty.status_code, 200)
        self.assertEqual(list(combo_empty.context['tickets']), [])

        combo_invalid_sev = self.client.get(
            list_url,
            {
                'laboratory': str(self.lab_a.pk),
                'category': MaintenanceTicket.ProblemCategory.DESKTOP,
                'status': MaintenanceTicket.MaintenanceStatus.OPEN,
                'severity': 'UNKNOWN_SEV',
            },
        )
        self.assertEqual(combo_invalid_sev.status_code, 200)
        self.assertEqual({t.pk for t in combo_invalid_sev.context['tickets']}, {high_t.pk})

        self.client.force_login(self.incharge_a)

        # 16. Status-only update (without severity arg) leaves severity unchanged and omits severity keys from audit
        status_only = update_maintenance_ticket_status(
            ticket=ticket_a,
            actor=self.incharge_a,
            status=MaintenanceTicket.MaintenanceStatus.IN_PROGRESS,
            resolution_remarks='Investigating fan.',
        )
        self.assertEqual(status_only.severity, MaintenanceTicket.Severity.HIGH)
        self.assertIsNotNone(status_only.status_updated_at)
        in_progress_ts = status_only.status_updated_at
        status_audit = _latest_ticket_update_audit(ticket_a)
        self.assertIsNotNone(status_audit)
        self.assertEqual(status_audit.changes.get('previous_status'), MaintenanceTicket.MaintenanceStatus.OPEN)
        self.assertEqual(status_audit.changes.get('new_status'), MaintenanceTicket.MaintenanceStatus.IN_PROGRESS)
        self.assertNotIn('previous_severity', status_audit.changes)
        self.assertNotIn('new_severity', status_audit.changes)

        # 16b. Non-terminal severity-only service update with omitted resolution_remarks preserves remarks and timestamp
        nt_sev_only = update_maintenance_ticket_status(
            ticket=ticket_a,
            actor=self.incharge_a,
            status=MaintenanceTicket.MaintenanceStatus.IN_PROGRESS,
            severity=MaintenanceTicket.Severity.CRITICAL,
        )
        ticket_a.refresh_from_db()
        self.assertEqual(nt_sev_only.severity, MaintenanceTicket.Severity.CRITICAL)
        self.assertEqual(ticket_a.severity, MaintenanceTicket.Severity.CRITICAL)
        self.assertEqual(ticket_a.resolution_remarks, 'Investigating fan.')
        self.assertEqual(ticket_a.status_updated_at, in_progress_ts)
        self.assertIsNone(ticket_a.resolved_at)
        nt_sev_audit = _latest_ticket_update_audit(ticket_a)
        self.assertIsNotNone(nt_sev_audit)
        self.assertEqual(nt_sev_audit.changes.get('previous_severity'), MaintenanceTicket.Severity.HIGH)
        self.assertEqual(nt_sev_audit.changes.get('new_severity'), MaintenanceTicket.Severity.CRITICAL)
        self.assertFalse(nt_sev_audit.changes.get('remarks_changed'))
        self.assertNotIn('resolution_remarks', nt_sev_audit.changes)

        # Combined status + severity transition into RESOLVED sets both + resolved_at cleanly
        resolved_resp = self.client.post(
            detail_a,
            {
                'status': MaintenanceTicket.MaintenanceStatus.RESOLVED,
                'severity': MaintenanceTicket.Severity.MEDIUM,
                'resolution_remarks': 'Replaced capacitor.',
            },
            follow=True,
        )
        self.assertEqual(resolved_resp.status_code, 200)
        ticket_a.refresh_from_db()
        self.assertEqual(ticket_a.status, MaintenanceTicket.MaintenanceStatus.RESOLVED)
        self.assertEqual(ticket_a.severity, MaintenanceTicket.Severity.MEDIUM)
        self.assertIsNotNone(ticket_a.resolved_at)
        orig_status_ts = ticket_a.status_updated_at
        orig_resolved_ts = ticket_a.resolved_at
        combo_audit = _latest_ticket_update_audit(ticket_a)
        self.assertIsNotNone(combo_audit)
        self.assertEqual(combo_audit.changes.get('previous_status'), MaintenanceTicket.MaintenanceStatus.IN_PROGRESS)
        self.assertEqual(combo_audit.changes.get('new_status'), MaintenanceTicket.MaintenanceStatus.RESOLVED)
        self.assertEqual(combo_audit.changes.get('previous_severity'), MaintenanceTicket.Severity.CRITICAL)
        self.assertEqual(combo_audit.changes.get('new_severity'), MaintenanceTicket.Severity.MEDIUM)

        # 16c. Resolved-ticket severity-only service update with omitted resolution_remarks preserves remarks & timestamps
        update_maintenance_ticket_status(
            ticket=ticket_a,
            actor=self.incharge_a,
            status=MaintenanceTicket.MaintenanceStatus.RESOLVED,
            severity=MaintenanceTicket.Severity.HIGH,
        )
        ticket_a.refresh_from_db()
        self.assertEqual(ticket_a.severity, MaintenanceTicket.Severity.HIGH)
        self.assertEqual(ticket_a.resolution_remarks, 'Replaced capacitor.')
        self.assertEqual(ticket_a.status_updated_at, orig_status_ts)
        self.assertEqual(ticket_a.resolved_at, orig_resolved_ts)
        res_sev_audit = _latest_ticket_update_audit(ticket_a)
        self.assertIsNotNone(res_sev_audit)
        self.assertEqual(res_sev_audit.changes.get('previous_severity'), MaintenanceTicket.Severity.MEDIUM)
        self.assertEqual(res_sev_audit.changes.get('new_severity'), MaintenanceTicket.Severity.HIGH)
        self.assertEqual(res_sev_audit.changes.get('previous_status'), MaintenanceTicket.MaintenanceStatus.RESOLVED)
        self.assertEqual(res_sev_audit.changes.get('new_status'), MaintenanceTicket.MaintenanceStatus.RESOLVED)
        self.assertFalse(res_sev_audit.changes.get('remarks_changed'))
        self.assertNotIn('resolution_remarks', res_sev_audit.changes)

        # 16d. Explicit '' resolution_remarks clearing on a terminal ticket is still rejected
        for explicit_blank in ('', '   \t\n  '):
            with self.assertRaises(ValidationError) as ctx:
                update_maintenance_ticket_status(
                    ticket=ticket_a,
                    actor=self.incharge_a,
                    status=MaintenanceTicket.MaintenanceStatus.RESOLVED,
                    resolution_remarks=explicit_blank,
                    severity=MaintenanceTicket.Severity.LOW,
                )
            self.assertIn('resolution_remarks', ctx.exception.message_dict)
        ticket_a.refresh_from_db()
        self.assertEqual(ticket_a.severity, MaintenanceTicket.Severity.HIGH)
        self.assertEqual(ticket_a.resolution_remarks, 'Replaced capacitor.')
        self.assertEqual(ticket_a.status_updated_at, orig_status_ts)
        self.assertEqual(ticket_a.resolved_at, orig_resolved_ts)

        # 16e. Resolved-ticket HTTP severity-only update preserves remarks and exact timestamps
        res_http = self.client.post(
            detail_a,
            {
                'status': MaintenanceTicket.MaintenanceStatus.RESOLVED,
                'severity': MaintenanceTicket.Severity.CRITICAL,
                'resolution_remarks': 'Replaced capacitor.',
            },
            follow=True,
        )
        self.assertEqual(res_http.status_code, 200)
        ticket_a.refresh_from_db()
        self.assertEqual(ticket_a.severity, MaintenanceTicket.Severity.CRITICAL)
        self.assertEqual(ticket_a.resolution_remarks, 'Replaced capacitor.')
        self.assertEqual(ticket_a.status_updated_at, orig_status_ts)
        self.assertEqual(ticket_a.resolved_at, orig_resolved_ts)
        res_http_audit = _latest_ticket_update_audit(ticket_a)
        self.assertIsNotNone(res_http_audit)
        self.assertEqual(res_http_audit.actor_id, self.incharge_a.pk)
        self.assertEqual(res_http_audit.changes.get('previous_severity'), MaintenanceTicket.Severity.HIGH)
        self.assertEqual(res_http_audit.changes.get('new_severity'), MaintenanceTicket.Severity.CRITICAL)
        self.assertFalse(res_http_audit.changes.get('remarks_changed'))

    def test_stage_6b2c_repair_history_portal_permissions_privacy_audit_and_queries(self):
        ticket_a = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.DESKTOP,
            title='PSU Replacement Ticket',
            description='Workstation fails to power on.',
        )
        ticket_b = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_b,
            category=MaintenanceTicket.ProblemCategory.AC,
            title='Lab B AC Ticket',
            description='Not cooling.',
        )
        detail_a = reverse('maintenance:ticket_detail', args=[ticket_a.pk])
        repair_add_a = reverse('maintenance:repair_add', args=[ticket_a.pk])
        repair_add_b = reverse('maintenance:repair_add', args=[ticket_b.pk])

        # No portal edit/delete routes exist for RepairHistory
        for missing_name in ('maintenance:repair_edit', 'maintenance:repair_delete'):
            with self.assertRaises(NoReverseMatch):
                reverse(missing_name, args=[ticket_a.pk])

        # Assign full name to incharge_a to confirm safe display name without USN/email
        self.incharge_a.first_name = 'Kiran'
        self.incharge_a.last_name = 'Desai'
        self.incharge_a.save(update_fields=['first_name', 'last_name'])

        payload = {
            'action_taken': 'Replaced 650W PSU',
            'parts_replaced': 'PSU-650-BIT',
            'repair_type': RepairHistory.RepairType.VENDOR,
            'technician_name': 'Apex Hardware',
            'labor_cost': '250.50',
            'parts_cost': '1749.50',
            'invoice_number': 'INV-6B2C-01',
            'completion_date': timezone.localdate().isoformat(),
            'post_repair_condition': 'GOOD',
            'verified_by': str(self.admin.pk),  # forged; must be ignored
            'total_cost': '9999.00',  # forged; must be recomputed
        }

        # STUDENT and FACULTY blocked from repair_add (HTTP 403 + service PermissionDenied)
        for blocked in (self.student_one, self.faculty):
            self.client.force_login(blocked)
            self.assertEqual(self.client.get(repair_add_a).status_code, 403)
            self.assertEqual(self.client.post(repair_add_a, payload).status_code, 403)
            with self.assertRaises(PermissionDenied):
                record_repair_history(
                    ticket=ticket_a,
                    actor=blocked,
                    action_taken='Unauthorized',
                    repair_type=RepairHistory.RepairType.INTERNAL,
                    technician_name='Nobody',
                    completion_date=timezone.localdate(),
                )

        # Cross-lab LAB_INCHARGE blocked (HTTP 403 + service PermissionDenied)
        self.client.force_login(self.incharge_b)
        self.assertEqual(self.client.get(repair_add_a).status_code, 403)
        self.assertEqual(self.client.post(repair_add_a, payload).status_code, 403)
        with self.assertRaises(PermissionDenied):
            record_repair_history(
                ticket=ticket_a,
                actor=self.incharge_b,
                action_taken='Cross-lab',
                repair_type=RepairHistory.RepairType.INTERNAL,
                technician_name='Nobody',
                completion_date=timezone.localdate(),
            )

        # Assigned LAB_INCHARGE views empty state and creates append-only RepairHistory entry
        self.client.force_login(self.incharge_a)
        empty_resp = self.client.get(detail_a)
        self.assertEqual(empty_resp.status_code, 200)
        self.assertContains(empty_resp, 'No repair history entries recorded for this complaint yet.')
        self.assertContains(empty_resp, 'Log Repair Entry')

        # Invalid/negative costs & blank required fields rejected cleanly
        bad_post = self.client.post(
            repair_add_a,
            {**payload, 'action_taken': '   ', 'labor_cost': '-5.00'},
        )
        self.assertEqual(bad_post.status_code, 200)
        self.assertIn('action_taken', bad_post.context['repair_form'].errors)
        self.assertIn('labor_cost', bad_post.context['repair_form'].errors)
        self.assertEqual(RepairHistory.objects.filter(ticket=ticket_a).count(), 0)

        with self.assertRaises(ValidationError) as ctx:
            record_repair_history(
                ticket=ticket_a,
                actor=self.incharge_a,
                action_taken='Bad cost',
                repair_type=RepairHistory.RepairType.INTERNAL,
                technician_name='Tech',
                completion_date=timezone.localdate(),
                labor_cost=Decimal('-1.00'),
            )
        self.assertIn('labor_cost', ctx.exception.message_dict)

        # AuditLog failure rolls back RepairHistory creation
        with patch('apps.maintenance.services.log_audit_event', side_effect=RuntimeError('audit fail')):
            with self.assertRaises(RuntimeError):
                record_repair_history(
                    ticket=ticket_a,
                    actor=self.incharge_a,
                    action_taken='Should Roll Back',
                    repair_type=RepairHistory.RepairType.INTERNAL,
                    technician_name='Tech',
                    completion_date=timezone.localdate(),
                )
        self.assertFalse(RepairHistory.objects.filter(action_taken='Should Roll Back').exists())

        # Valid POST creates record with server-side verified_by and computed total_cost
        create_resp = self.client.post(repair_add_a, payload, follow=True)
        self.assertRedirects(create_resp, detail_a)
        rec = RepairHistory.objects.get(ticket=ticket_a, action_taken='Replaced 650W PSU')
        self.assertEqual(rec.verified_by_id, self.incharge_a.pk)
        self.assertEqual(rec.total_cost, Decimal('2000.00'))
        self.assertContains(create_resp, '₹2000.00')
        self.assertContains(create_resp, 'INV-6B2C-01')
        self.assertContains(create_resp, 'Kiran Desai')
        self.assertNotContains(create_resp, self.student_one.university_id)
        self.assertNotContains(create_resp, self.student_one.email)

        audit = AuditLog.objects.get(
            target_model='RepairHistory',
            target_object_id=str(rec.pk),
            action=AuditLog.AuditAction.CREATE,
        )
        self.assertEqual(audit.actor_id, self.incharge_a.pk)
        self.assertEqual(audit.changes['event'], 'repair_history_recorded')
        self.assertEqual(audit.changes['total_cost'], '2000.00')
        self.assertNotIn(self.student_one.university_id, str(audit.changes))
        self.assertNotIn(self.student_one.email, str(audit.changes))

        # ADMIN and superuser can also append repair entries
        self.client.force_login(self.admin)
        with CaptureQueriesContext(connection) as q1:
            self.assertEqual(self.client.get(detail_a).status_code, 200)
        baseline_queries = len(q1)

        admin_add = self.client.post(
            repair_add_b,
            {**payload, 'action_taken': 'Admin Repair Entry', 'labor_cost': '100.00', 'parts_cost': '50.00'},
            follow=True,
        )
        self.assertEqual(admin_add.status_code, 200)
        self.assertEqual(
            RepairHistory.objects.get(ticket=ticket_b, action_taken='Admin Repair Entry').verified_by_id,
            self.admin.pk,
        )

        # Adding 2 more repairs with distinct verifiers does not increase detail query count (no N+1)
        record_repair_history(
            ticket=ticket_a,
            actor=self.admin,
            action_taken='Follow-up BIOS Check',
            repair_type=RepairHistory.RepairType.INTERNAL,
            technician_name='Admin Tech',
            completion_date=timezone.localdate(),
            labor_cost=Decimal('50.00'),
            parts_cost=Decimal('0.00'),
        )
        record_repair_history(
            ticket=ticket_a,
            actor=self.superuser,
            action_taken='Final Stress Test',
            repair_type=RepairHistory.RepairType.INTERNAL,
            technician_name='Super Tech',
            completion_date=timezone.localdate(),
            labor_cost=Decimal('25.00'),
            parts_cost=Decimal('0.00'),
        )
        with CaptureQueriesContext(connection) as q3:
            self.assertEqual(self.client.get(detail_a).status_code, 200)
        self.assertEqual(len(q3), baseline_queries)

        # Student & Faculty defensive render hides repair history, costs, and audit panel
        rf = RequestFactory()
        for ro_user in (self.student_one, self.faculty):
            req = rf.get(detail_a)
            req.user = ro_user
            rendered = render_to_string(
                'maintenance/ticket_detail.html',
                {
                    'user': ro_user,
                    'ticket': ticket_a,
                    'form': ComplaintStatusUpdateForm(current_status=ticket_a.status),
                    'is_terminal_status': False,
                },
                request=req,
            )
            self.assertNotIn('Repair History', rendered)
            self.assertNotIn('Log Repair Entry', rendered)
            self.assertNotIn('Total Cost:', rendered)
            self.assertNotIn('Recent Audit History', rendered)

    def test_stage_6b2c_audit_panel_privacy_cap_and_deleted_repair_entries(self):
        ticket = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.PROJECTOR,
            title='Audit Panel Ticket',
            description='Checking audit panel formatting and cap.',
        )
        detail_url = reverse('maintenance:ticket_detail', args=[ticket.pk])

        # Simulate legacy deleted-repair audit entry alongside repair creation to verify cap & formatting
        repair = record_repair_history(
            ticket=ticket,
            actor=self.incharge_a,
            action_taken='Temporary Lamp Swap',
            repair_type=RepairHistory.RepairType.VENDOR,
            technician_name='Vendor X',
            completion_date=timezone.localdate(),
            labor_cost=Decimal('100.00'),
            parts_cost=Decimal('400.00'),
        )
        AuditLog.objects.create(
            actor=self.admin,
            action=AuditLog.AuditAction.DELETE,
            target_model='RepairHistory',
            target_object_id=str(repair.pk),
            target_repr=str(repair),
            changes={
                'event': 'repair_history_admin_deleted',
                'source': 'django_admin',
                'ticket_number': ticket.ticket_number,
                'repair_type': repair.repair_type,
                'total_cost': str(repair.total_cost),
                'completion_date': repair.completion_date.isoformat(),
            },
        )
        repair.delete()
        self.assertFalse(RepairHistory.objects.filter(pk=repair.pk).exists())

        # Create enough audit events to exceed the 20-entry cap (1 create + 2 repair + 22 updates = 25)
        for i in range(22):
            AuditLog.objects.create(
                actor=self.admin,
                action=AuditLog.AuditAction.UPDATE,
                target_model='MaintenanceTicket',
                target_object_id=str(ticket.pk),
                target_repr=str(ticket),
                ip_address='203.0.113.77',
                changes={
                    'event': 'maintenance_ticket_updated',
                    'ticket_number': ticket.ticket_number,
                    'previous_status': 'OPEN',
                    'new_status': 'OPEN',
                    'remarks_changed': True,
                },
            )

        self.client.force_login(self.incharge_a)
        resp = self.client.get(detail_url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.context['recent_audit_entries']), 20)
        self.assertEqual(resp.context['audit_total_count'], 25)
        self.assertContains(resp, 'Latest 20 of 25')
        self.assertContains(resp, 'Resolution remarks updated')
        # No raw JSON, no IP address, no actor/reporter USN or email
        self.assertNotContains(resp, '203.0.113.77')
        self.assertNotContains(resp, "'event':")
        self.assertNotContains(resp, self.admin.university_id)
        self.assertNotContains(resp, self.admin.email)
        self.assertNotContains(resp, self.student_one.university_id)
        self.assertNotContains(resp, self.student_one.email)

        # Verify historical deleted repair audit entry appears when under cap on a fresh ticket
        t2 = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.AC,
            title='Deleted Repair Audit Visibility',
            description='Checking deleted repair entry.',
        )
        r2 = record_repair_history(
            ticket=t2,
            actor=self.incharge_a,
            action_taken='Deleted Soon',
            repair_type=RepairHistory.RepairType.INTERNAL,
            technician_name='Tech',
            completion_date=timezone.localdate(),
            labor_cost=Decimal('150.00'),
            parts_cost=Decimal('0.00'),
        )
        AuditLog.objects.create(
            actor=self.admin,
            action=AuditLog.AuditAction.DELETE,
            target_model='RepairHistory',
            target_object_id=str(r2.pk),
            target_repr=str(r2),
            changes={
                'event': 'repair_history_admin_deleted',
                'source': 'django_admin',
                'ticket_number': t2.ticket_number,
                'repair_type': r2.repair_type,
                'total_cost': str(r2.total_cost),
                'completion_date': r2.completion_date.isoformat(),
            },
        )
        r2.delete()
        self.client.force_login(self.incharge_a)
        r2_resp = self.client.get(reverse('maintenance:ticket_detail', args=[t2.pk]))
        self.assertContains(r2_resp, 'Repair deleted via Django Admin')
        self.assertContains(r2_resp, '₹150.00')

    def test_stage_6b2c_admin_severity_audit_and_row_locking(self):
        ticket = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.AC,
            title='Admin Severity Ticket',
            description='Testing admin severity audit payload.',
        )
        change_url = reverse('admin:maintenance_maintenanceticket_change', args=[ticket.pk])
        base_data = {
            'ticket_number': ticket.ticket_number,
            'laboratory': str(self.lab_a.pk),
            'category': ticket.category,
            'title': ticket.title,
            'description': ticket.description,
            'severity': MaintenanceTicket.Severity.CRITICAL,
            'status': ticket.status,
            'resolution_remarks': '',
            'repair_history-TOTAL_FORMS': '0',
            'repair_history-INITIAL_FORMS': '0',
            'repair_history-MIN_NUM_FORMS': '0',
            'repair_history-MAX_NUM_FORMS': '1000',
        }

        self.client.force_login(self.admin)
        with patch.object(
            MaintenanceTicket.objects,
            'select_for_update',
            wraps=MaintenanceTicket.objects.select_for_update,
        ) as lock_mock:
            resp = self.client.post(change_url, base_data)
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(lock_mock.called)

        sev_audit = (
            AuditLog.objects.filter(
                target_model='MaintenanceTicket',
                target_object_id=str(ticket.pk),
                action=AuditLog.AuditAction.UPDATE,
            )
            .order_by('-timestamp', '-id')
            .first()
        )
        self.assertIsNotNone(sev_audit)
        self.assertEqual(sev_audit.changes.get('previous_severity'), MaintenanceTicket.Severity.MEDIUM)
        self.assertEqual(sev_audit.changes.get('new_severity'), MaintenanceTicket.Severity.CRITICAL)

        # Updating title only (severity unchanged) omits previous_severity/new_severity
        title_resp = self.client.post(
            change_url,
            {**base_data, 'title': 'Admin Renamed Ticket'},
        )
        self.assertEqual(title_resp.status_code, 302)
        title_audit = (
            AuditLog.objects.filter(
                target_model='MaintenanceTicket',
                target_object_id=str(ticket.pk),
                action=AuditLog.AuditAction.UPDATE,
            )
            .order_by('-timestamp', '-id')
            .first()
        )
        self.assertNotIn('previous_severity', title_audit.changes)
        self.assertNotIn('new_severity', title_audit.changes)

    def test_stage_6b2c_search_and_pagination_scoping_and_edge_cases(self):
        other_dept = Department.objects.create(name='Civil Eng', code='CVL')
        other_lab = Laboratory.objects.create(
            department=other_dept,
            name='Survey Lab',
            code='CVL-LAB-201',
            building='Block C',
            room_number='201',
            seating_capacity=25,
            total_workstations=10,
            is_active=True,
        )

        # 24 direct tickets for student_one in lab_a + 1 resource-only ticket = 25
        bulk_tickets = [
            MaintenanceTicket(
                ticket_number=f'MNT-PAG-{idx:03d}',
                laboratory=self.lab_a,
                category=MaintenanceTicket.ProblemCategory.AC,
                reported_by=self.student_one,
                title=f'Batch AC Issue {idx:02d}',
                description='Batch pagination description',
                severity=(
                    MaintenanceTicket.Severity.HIGH
                    if idx % 2 == 0
                    else MaintenanceTicket.Severity.LOW
                ),
                status=MaintenanceTicket.MaintenanceStatus.OPEN,
            )
            for idx in range(1, 25)
        ]
        # 1 resource-only ticket in lab_a
        bulk_tickets.append(
            MaintenanceTicket(
                ticket_number='MNT-PAG-RES',
                laboratory=None,
                resource=self.res_a,
                category=MaintenanceTicket.ProblemCategory.DESKTOP,
                reported_by=self.student_one,
                title='Unique ResourceOnly Keyword',
                description='Derived lab search target',
                severity=MaintenanceTicket.Severity.CRITICAL,
                status=MaintenanceTicket.MaintenanceStatus.OPEN,
            )
        )
        # 1 ticket for student_two in lab_a
        bulk_tickets.append(
            MaintenanceTicket(
                ticket_number='MNT-PAG-S2',
                laboratory=self.lab_a,
                category=MaintenanceTicket.ProblemCategory.AC,
                reported_by=self.student_two,
                title='StudentTwo Private Secret',
                description='Should stay isolated from student_one.',
                severity=MaintenanceTicket.Severity.MEDIUM,
                status=MaintenanceTicket.MaintenanceStatus.OPEN,
            )
        )
        # 1 ticket in another department/lab
        bulk_tickets.append(
            MaintenanceTicket(
                ticket_number='MNT-PAG-OTH',
                laboratory=other_lab,
                category=MaintenanceTicket.ProblemCategory.AC,
                reported_by=self.student_two,
                title='OtherDept Secret Issue',
                description='Should stay isolated from AIML.',
                severity=MaintenanceTicket.Severity.HIGH,
                status=MaintenanceTicket.MaintenanceStatus.OPEN,
            )
        )
        MaintenanceTicket.objects.bulk_create(bulk_tickets)

        list_url = reverse('maintenance:ticket_list')
        stu_url = reverse('maintenance:student_list')
        fac_url = reverse('maintenance:faculty_reports')

        # 1. Manager list pagination, search, PII blocking, filter preservation, invalid ?page=
        self.client.force_login(self.incharge_a)
        p1 = self.client.get(list_url)
        p2 = self.client.get(list_url, {'page': 2})
        self.assertEqual(p1.status_code, 200)
        self.assertEqual(p2.status_code, 200)
        self.assertEqual(len(p1.context['tickets']), 20)
        self.assertEqual(len(p2.context['tickets']), 6)  # 25 student_one + 1 student_two
        self.assertEqual(p1.context['page_obj'].paginator.count, 26)
        self.assertContains(p1, '26 total')
        p1_pks = {t.pk for t in p1.context['tickets']}
        p2_pks = {t.pk for t in p2.context['tickets']}
        self.assertEqual(p1_pks & p2_pks, set())

        # Invalid ?page= returns HTTP 200 safely
        for bad_page in ('abc', '0', '-5', '999'):
            bp = self.client.get(list_url, {'page': bad_page})
            self.assertEqual(bp.status_code, 200)

        # Resource-only search matches resource/title/lab
        for q_term in ('Unique ResourceOnly', self.res_a.name, self.lab_a.name):
            sr = self.client.get(list_url, {'q': q_term})
            self.assertEqual(sr.status_code, 200)
            self.assertIn('MNT-PAG-RES', {t.ticket_number for t in sr.context['tickets']})

        # No PII oracle & no cross-lab leak via search
        for blocked_q in (
            self.student_one.email,
            self.student_one.university_id,
            'OtherDept Secret Issue',
        ):
            br = self.client.get(list_url, {'q': blocked_q})
            self.assertEqual(br.status_code, 200)
            self.assertEqual(list(br.context['tickets']), [])

        # Combined search + filters preserve params in pagination links
        combo = self.client.get(
            list_url,
            {
                'q': 'Batch AC',
                'laboratory': str(self.lab_a.pk),
                'category': MaintenanceTicket.ProblemCategory.AC,
                'severity': MaintenanceTicket.Severity.HIGH,
                'status': MaintenanceTicket.MaintenanceStatus.OPEN,
            },
        )
        self.assertEqual(combo.status_code, 200)
        self.assertEqual(combo.context['page_obj'].paginator.count, 12)

        # Verify pagination link preserves query parameters
        self.client.force_login(self.admin)
        admin_combo = self.client.get(
            list_url,
            {
                'q': 'Batch AC',
                'laboratory': str(self.lab_a.pk),
                'category': MaintenanceTicket.ProblemCategory.AC,
                'status': MaintenanceTicket.MaintenanceStatus.OPEN,
            },
        )
        self.assertEqual(admin_combo.status_code, 200)
        self.assertEqual(admin_combo.context['page_obj'].paginator.count, 24)
        self.assertContains(admin_combo, 'page=2')
        self.assertContains(admin_combo, 'q=Batch%20AC')
        self.assertContains(admin_combo, f'laboratory={self.lab_a.pk}')
        self.assertContains(admin_combo, 'category=AC')
        self.assertContains(admin_combo, 'status=OPEN')

        # 2. Student list search + pagination + asset_tag/cross-user isolation
        self.client.force_login(self.student_one)
        sp1 = self.client.get(stu_url)
        sp2 = self.client.get(stu_url, {'page': 2})
        self.assertEqual(len(sp1.context['complaints']), 20)
        self.assertEqual(len(sp2.context['complaints']), 5)
        self.assertContains(sp1, '25 total')
        self.assertContains(sp1, 'page=2')
        self.assertEqual(self.client.get(stu_url, {'page': 'invalid'}).status_code, 200)
        for blocked_q in ('StudentTwo Private Secret', self.res_a.asset_tag):
            self.assertEqual(list(self.client.get(stu_url, {'q': blocked_q}).context['complaints']), [])

        # 3. Faculty list search + pagination + cross-dept/asset_tag/PII isolation + full open count
        self.client.force_login(self.faculty)
        fp1 = self.client.get(fac_url)
        fp2 = self.client.get(fac_url, {'page': 2})
        self.assertEqual(len(fp1.context['complaints']), 20)
        self.assertEqual(len(fp2.context['complaints']), 6)
        self.assertEqual(fp2.context['department_labs'][0].open_tickets_count, 26)
        self.assertContains(fp1, '26 total')
        self.assertEqual(self.client.get(fac_url, {'page': '999'}).status_code, 200)
        filtered_fac = self.client.get(fac_url, {'q': 'Unique ResourceOnly'})
        self.assertEqual(len(filtered_fac.context['complaints']), 1)
        self.assertEqual(filtered_fac.context['department_labs'][0].open_tickets_count, 26)
        for blocked_q in ('OtherDept Secret Issue', self.res_a.asset_tag, self.student_one.university_id):
            self.assertEqual(list(self.client.get(fac_url, {'q': blocked_q}).context['complaints']), [])

    def test_stage_6b2c_corrections_form_actions_overflow_scrapped_search_admin_and_defense_in_depth(self):
        # Ticket linked to an IN_MAINTENANCE / DAMAGED resource to verify repair recording
        # remains append-only and never mutates ticket status or resource status/condition.
        self.res_a.status = Resource.ResourceStatus.IN_MAINTENANCE
        self.res_a.condition = Resource.Condition.DAMAGED
        self.res_a.save(update_fields=['status', 'condition'])

        ticket_a = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.PROJECTOR,
            resource=self.res_a,
            title='Corrections Repair Ticket',
            description='Testing form actions, overflow, scrapped lock, and defense in depth.',
        )
        detail_a = reverse('maintenance:ticket_detail', args=[ticket_a.pk])
        repair_add_a = reverse('maintenance:repair_add', args=[ticket_a.pk])

        # A. Explicit status-update form action preserved across GET detail, GET repair_add,
        # and invalid POST repair_add; status update still targets ticket_detail cleanly.
        self.client.force_login(self.incharge_a)
        detail_get = self.client.get(detail_a)
        self.assertEqual(detail_get.status_code, 200)
        self.assertContains(detail_get, f'action="{detail_a}"')
        self.assertContains(detail_get, f'action="{repair_add_a}"')

        repair_get = self.client.get(repair_add_a)
        self.assertEqual(repair_get.status_code, 200)
        self.assertTrue(repair_get.context['open_repair_form'])
        self.assertContains(repair_get, f'action="{detail_a}"')
        self.assertContains(repair_get, f'action="{repair_add_a}"')

        bad_repair_post = self.client.post(
            repair_add_a,
            {
                'action_taken': '   ',
                'repair_type': RepairHistory.RepairType.INTERNAL,
                'technician_name': 'Tech A',
                'labor_cost': '0.00',
                'parts_cost': '0.00',
                'completion_date': timezone.localdate().isoformat(),
                'post_repair_condition': 'GOOD',
            },
        )
        self.assertEqual(bad_repair_post.status_code, 200)
        self.assertTrue(bad_repair_post.context['open_repair_form'])
        self.assertIn('action_taken', bad_repair_post.context['repair_form'].errors)
        self.assertContains(bad_repair_post, f'action="{detail_a}"')

        status_post = self.client.post(
            detail_a,
            {
                'status': MaintenanceTicket.MaintenanceStatus.IN_PROGRESS,
                'severity': MaintenanceTicket.Severity.HIGH,
                'resolution_remarks': 'Testing status action after repair_add view.',
            },
            follow=True,
        )
        self.assertRedirects(status_post, detail_a)
        ticket_a.refresh_from_db()
        self.assertEqual(ticket_a.status, MaintenanceTicket.MaintenanceStatus.IN_PROGRESS)
        self.assertEqual(RepairHistory.objects.filter(ticket=ticket_a).count(), 0)

        # Design decisions 1 & 2: recording a repair leaves ticket and resource state unchanged,
        # and works cleanly at exact max total boundary Decimal('99999999.99').
        boundary_payload = {
            'action_taken': 'Major Overhaul At Max Boundary',
            'repair_type': RepairHistory.RepairType.VENDOR,
            'technician_name': 'Vendor Max',
            'labor_cost': '50000000.00',
            'parts_cost': '49999999.99',
            'completion_date': timezone.localdate().isoformat(),
            'post_repair_condition': 'GOOD',
        }
        max_resp = self.client.post(repair_add_a, boundary_payload, follow=True)
        self.assertRedirects(max_resp, detail_a)
        max_rec = RepairHistory.objects.get(ticket=ticket_a, action_taken='Major Overhaul At Max Boundary')
        self.assertEqual(max_rec.total_cost, Decimal('99999999.99'))
        ticket_a.refresh_from_db()
        self.res_a.refresh_from_db()
        self.assertEqual(ticket_a.status, MaintenanceTicket.MaintenanceStatus.IN_PROGRESS)
        self.assertIsNone(ticket_a.resolved_at)
        self.assertEqual(self.res_a.status, Resource.ResourceStatus.IN_MAINTENANCE)
        self.assertEqual(self.res_a.condition, Resource.Condition.DAMAGED)

        # B. Decimal overflow rejected at model, service, form, and admin layers (never DataError 500)
        overflow_cases = (
            (Decimal('100000000.00'), Decimal('0.00'), 'labor_cost'),
            (Decimal('0.00'), Decimal('100000000.00'), 'parts_cost'),
            (Decimal('50000000.00'), Decimal('50000000.00'), '__all__'),
            (Decimal('99999999.99'), Decimal('0.01'), '__all__'),
        )
        audit_before_overflow = AuditLog.objects.count()
        for bad_labor, bad_parts, expected_key in overflow_cases:
            model_rec = RepairHistory(
                ticket=ticket_a,
                action_taken='Overflow Model Check',
                repair_type=RepairHistory.RepairType.INTERNAL,
                technician_name='Tech',
                labor_cost=bad_labor,
                parts_cost=bad_parts,
                completion_date=timezone.localdate(),
                verified_by=self.incharge_a,
            )
            with self.assertRaises(ValidationError) as ctx_clean:
                model_rec.full_clean()
            self.assertIn(expected_key, ctx_clean.exception.message_dict)
            with self.assertRaises(ValidationError):
                model_rec.save()

            with self.assertRaises(ValidationError):
                record_repair_history(
                    ticket=ticket_a,
                    actor=self.incharge_a,
                    action_taken='Overflow Service Check',
                    repair_type=RepairHistory.RepairType.INTERNAL,
                    technician_name='Tech',
                    completion_date=timezone.localdate(),
                    labor_cost=bad_labor,
                    parts_cost=bad_parts,
                )

            http_overflow = self.client.post(
                repair_add_a,
                {
                    **boundary_payload,
                    'action_taken': 'Overflow HTTP Check',
                    'labor_cost': str(bad_labor),
                    'parts_cost': str(bad_parts),
                },
            )
            self.assertEqual(http_overflow.status_code, 200)
            self.assertTrue(http_overflow.context['repair_form'].errors)

        self.assertEqual(RepairHistory.objects.filter(ticket=ticket_a).count(), 1)
        self.assertEqual(AuditLog.objects.count(), audit_before_overflow)

        # Admin RepairHistory add also rejects combined total > 99999999.99 with HTTP 200 form error
        self.client.force_login(self.admin)
        audit_before_admin_overflow = AuditLog.objects.count()
        admin_overflow = self.client.post(
            reverse('admin:maintenance_repairhistory_add'),
            {
                'ticket': str(ticket_a.pk),
                'action_taken': 'Overflow Admin Check',
                'parts_replaced': '',
                'repair_type': RepairHistory.RepairType.INTERNAL,
                'technician_name': 'Tech',
                'labor_cost': '50000000.00',
                'parts_cost': '50000000.00',
                'invoice_number': '',
                'completion_date': timezone.localdate().isoformat(),
                'post_repair_condition': 'GOOD',
                'verified_by': str(self.incharge_a.pk),
            },
        )
        self.assertEqual(admin_overflow.status_code, 200)
        self.assertTrue(admin_overflow.context['adminform'].form.errors)
        self.assertEqual(RepairHistory.objects.filter(ticket=ticket_a).count(), 1)
        self.assertEqual(AuditLog.objects.count(), audit_before_admin_overflow)
        self.client.force_login(self.incharge_a)
        audit_before_db_err = AuditLog.objects.count()

        # DB IntegrityError / DataError converted safely to ValidationError; ProgrammingError propagates
        for db_exc in (
            IntegrityError('constraint violation'),
            DataError('numeric value out of range'),
        ):
            with patch.object(RepairHistory, 'save', side_effect=db_exc):
                with self.assertRaises(ValidationError):
                    record_repair_history(
                        ticket=ticket_a,
                        actor=self.incharge_a,
                        action_taken='DB Failure Conversion',
                        repair_type=RepairHistory.RepairType.INTERNAL,
                        technician_name='Tech',
                        completion_date=timezone.localdate(),
                    )
                resp_db_err = self.client.post(
                    repair_add_a,
                    {**boundary_payload, 'labor_cost': '10.00', 'parts_cost': '5.00'},
                )
                self.assertEqual(resp_db_err.status_code, 200)
                self.assertTrue(resp_db_err.context['repair_form'].non_field_errors())
        self.assertEqual(AuditLog.objects.count(), audit_before_db_err)

        with patch.object(RepairHistory, 'save', side_effect=ProgrammingError('column missing')):
            with self.assertRaises(ProgrammingError):
                record_repair_history(
                    ticket=ticket_a,
                    actor=self.incharge_a,
                    action_taken='Programming Error Propagates',
                    repair_type=RepairHistory.RepairType.INTERNAL,
                    technician_name='Tech',
                    completion_date=timezone.localdate(),
                )
        self.assertEqual(AuditLog.objects.count(), audit_before_db_err)

        # Design decision 3: SCRAPPED tickets block recording new repairs (while RESOLVED allows it)
        resolved_ticket = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.AC,
            title='Resolved With Post-Repair Invoice',
            description='Fixed.',
        )
        update_maintenance_ticket_status(
            ticket=resolved_ticket,
            actor=self.incharge_a,
            status=MaintenanceTicket.MaintenanceStatus.RESOLVED,
            resolution_remarks='Replaced capacitor.',
        )
        post_res_repair = record_repair_history(
            ticket=resolved_ticket,
            actor=self.incharge_a,
            action_taken='Final vendor invoice logged',
            repair_type=RepairHistory.RepairType.VENDOR,
            technician_name='Vendor Z',
            completion_date=timezone.localdate(),
        )
        self.assertEqual(post_res_repair.ticket_id, resolved_ticket.pk)

        scrapped_ticket = MaintenanceTicket.objects.create(
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.DESKTOP,
            reported_by=self.student_one,
            title='Scrapped Asset Ticket',
            description='Irreparable motherboard.',
            status=MaintenanceTicket.MaintenanceStatus.SCRAPPED,
            resolution_remarks='Decommissioned.',
        )
        audit_before_scrap = AuditLog.objects.count()
        with self.assertRaises(ValidationError):
            record_repair_history(
                ticket=scrapped_ticket,
                actor=self.incharge_a,
                action_taken='Should be blocked',
                repair_type=RepairHistory.RepairType.INTERNAL,
                technician_name='Tech',
                completion_date=timezone.localdate(),
            )
        scrap_detail = self.client.get(reverse('maintenance:ticket_detail', args=[scrapped_ticket.pk]))
        self.assertEqual(scrap_detail.status_code, 200)
        self.assertIsNone(scrap_detail.context['repair_form'])
        self.assertTrue(scrap_detail.context['is_scrapped_ticket'])
        self.assertNotContains(scrap_detail, 'Log Repair Entry')
        self.assertContains(scrap_detail, 'Repair logging disabled (Scrapped)')

        scrap_get = self.client.get(reverse('maintenance:repair_add', args=[scrapped_ticket.pk]))
        self.assertEqual(scrap_get.status_code, 200)
        self.assertIsNone(scrap_get.context['repair_form'])
        self.assertFalse(scrap_get.context['open_repair_form'])

        scrap_post = self.client.post(
            reverse('maintenance:repair_add', args=[scrapped_ticket.pk]),
            {**boundary_payload, 'labor_cost': '10.00', 'parts_cost': '0.00'},
        )
        self.assertEqual(scrap_post.status_code, 200)
        self.assertTrue(scrap_post.context['repair_form'].non_field_errors())
        self.assertEqual(RepairHistory.objects.filter(ticket=scrapped_ticket).count(), 0)
        self.assertEqual(AuditLog.objects.count(), audit_before_scrap)

        # C. Search consistency: mismatched laboratory/resource rows only match effective laboratory
        mismatched = MaintenanceTicket(
            ticket_number='MNT-6B2C-MISQ',
            laboratory=self.lab_a,
            resource=self.res_b,
            category=MaintenanceTicket.ProblemCategory.OTHER_FACILITIES,
            reported_by=self.student_one,
            title='Mismatched Lab Search Consistency',
            description='Direct lab is 721A; resource belongs to 721B.',
            status=MaintenanceTicket.MaintenanceStatus.OPEN,
        )
        MaintenanceTicket.objects.bulk_create([mismatched])
        mismatched = MaintenanceTicket.objects.get(ticket_number='MNT-6B2C-MISQ')

        # Manager search (both incharge_a and admin) for Lab B must NOT return mismatched ticket
        for mgr in (self.incharge_a, self.admin):
            self.client.force_login(mgr)
            for q_lab_b in (self.lab_b.name, self.lab_b.code):
                mgr_mis = self.client.get(reverse('maintenance:ticket_list'), {'q': q_lab_b})
                self.assertNotIn(mismatched.pk, {t.pk for t in mgr_mis.context['tickets']})
            mgr_hit = self.client.get(reverse('maintenance:ticket_list'), {'q': self.lab_a.code})
            self.assertIn(mismatched.pk, {t.pk for t in mgr_hit.context['tickets']})

        # Student and Faculty search for Lab B name must NOT return mismatched ticket
        self.client.force_login(self.student_one)
        stu_mis = self.client.get(reverse('maintenance:student_list'), {'q': self.lab_b.name})
        self.assertNotIn(mismatched.pk, {t.pk for t in stu_mis.context['complaints']})
        stu_hit = self.client.get(reverse('maintenance:student_list'), {'q': self.lab_a.name})
        self.assertIn(mismatched.pk, {t.pk for t in stu_hit.context['complaints']})

        self.client.force_login(self.faculty)
        fac_mis = self.client.get(reverse('maintenance:faculty_reports'), {'q': self.lab_b.name})
        self.assertNotIn(mismatched.pk, {t.pk for t in fac_mis.context['complaints']})
        fac_hit = self.client.get(reverse('maintenance:faculty_reports'), {'q': self.lab_a.name})
        self.assertIn(mismatched.pk, {t.pk for t in fac_hit.context['complaints']})

        # E. ticket_number editable on Admin add, read-only on Admin edit, preserving repair audit & append-only inline
        self.client.force_login(self.admin)
        add_get = self.client.get(reverse('admin:maintenance_maintenanceticket_add'))
        self.assertEqual(add_get.status_code, 200)
        self.assertContains(add_get, 'name="ticket_number"')

        deleted_repair = record_repair_history(
            ticket=ticket_a,
            actor=self.incharge_a,
            action_taken='Legacy Deleted Repair',
            repair_type=RepairHistory.RepairType.INTERNAL,
            technician_name='Tech D',
            completion_date=timezone.localdate(),
            labor_cost=Decimal('75.00'),
            parts_cost=Decimal('25.00'),
        )
        AuditLog.objects.create(
            actor=self.admin,
            action=AuditLog.AuditAction.DELETE,
            target_model='RepairHistory',
            target_object_id=str(deleted_repair.pk),
            target_repr=str(deleted_repair),
            changes={
                'event': 'repair_history_admin_deleted',
                'source': 'django_admin',
                'ticket_number': ticket_a.ticket_number,
                'repair_type': deleted_repair.repair_type,
                'total_cost': str(deleted_repair.total_cost),
                'completion_date': deleted_repair.completion_date.isoformat(),
            },
        )
        deleted_repair.delete()

        change_url = reverse('admin:maintenance_maintenanceticket_change', args=[ticket_a.pk])
        change_get = self.client.get(change_url)
        self.assertEqual(change_get.status_code, 200)
        self.assertNotContains(change_get, 'name="ticket_number"')

        orig_ticket_number = ticket_a.ticket_number
        forged_edit = self.client.post(
            change_url,
            {
                'ticket_number': 'MNT-TAMPERED-999',
                'laboratory': str(self.lab_a.pk),
                'category': ticket_a.category,
                'resource': str(self.res_a.pk),
                'reported_by': str(self.student_one.pk),
                'title': 'Renamed Without Changing Ticket Number',
                'description': ticket_a.description,
                'severity': ticket_a.severity,
                'status': ticket_a.status,
                'resolution_remarks': ticket_a.resolution_remarks,
                'repair_history-TOTAL_FORMS': '1',
                'repair_history-INITIAL_FORMS': '1',
                'repair_history-MIN_NUM_FORMS': '0',
                'repair_history-MAX_NUM_FORMS': '1000',
                'repair_history-0-id': str(max_rec.pk),
                'repair_history-0-ticket': str(ticket_a.pk),
            },
        )
        self.assertEqual(forged_edit.status_code, 302)
        ticket_a.refresh_from_db()
        self.assertEqual(ticket_a.ticket_number, orig_ticket_number)

        self.client.force_login(self.incharge_a)
        portal_after_edit = self.client.get(detail_a)
        self.assertContains(portal_after_edit, 'Repair deleted via Django Admin')
        self.assertContains(portal_after_edit, '₹100.00')

        # F. Defense in depth: _build_ticket_manage_context uses _user_can_manage_ticket /
        # user_can_manage_laboratory and hides sensitive panels for cross-lab or inactive users.
        inactive_ic = User.objects.create_user(
            username='b2c_inactive_ic',
            email='b2c_inactive_ic@college.edu',
            university_id='STF-B2C-INA',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            is_active=False,
            must_change_password=False,
        )
        self.lab_b.in_charge = inactive_ic
        self.lab_b.save(update_fields=['in_charge'])

        rf = RequestFactory()
        for unauthorized_mgr in (self.incharge_b, inactive_ic, self.faculty, self.student_one):
            ctx = _build_ticket_manage_context(ticket_a, unauthorized_mgr)
            self.assertFalse(ctx['can_manage_ticket'])
            self.assertEqual(ctx['repair_history_entries'], [])
            self.assertIsNone(ctx['repair_form'])
            self.assertEqual(ctx['recent_audit_entries'], [])
            self.assertEqual(ctx['audit_total_count'], 0)

            req = rf.get(detail_a)
            req.user = unauthorized_mgr
            rendered = render_to_string('maintenance/ticket_detail.html', ctx, request=req)
            self.assertNotIn('Repair History', rendered)
            self.assertNotIn('Recent Audit History', rendered)
            self.assertNotIn('Save Update', rendered)

    def test_batch_a_workstation_integration_scrapped_policy_and_privacy(self):
        desktop_a = Resource.objects.get(asset_tag='BIT-AIML-721A-01')
        desktop_b = Resource.objects.get(asset_tag='BIT-AIML-721B-01')
        decomm_res_a = Resource.objects.create(
            asset_tag='BIT-AIML-721A-DEC',
            name='Retired Batch PC',
            category=desktop_a.category,
            laboratory=self.lab_a,
            quantity=1,
            available_quantity=0,
            status=Resource.ResourceStatus.DECOMMISSIONED,
            condition=Resource.Condition.DAMAGED,
            storage_location='Scrap Store',
        )

        ws_a1 = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=desktop_a,
            code='WS-721A-01',
            hostname='ws721a-01.secret.local',
            ip_address='10.72.1.101',
            seat_location='Row 1 Seat 1',
            status=Workstation.OperationalStatus.OPERATIONAL,
        )
        ws_a_decomm = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=desktop_a,
            code='WS-721A-99',
            hostname='ws721a-99.secret.local',
            ip_address='10.72.1.199',
            seat_location='Row 9 Seat 9',
            status=Workstation.OperationalStatus.DECOMMISSIONED,
        )
        ws_b1 = Workstation.objects.create(
            laboratory=self.lab_b,
            resource=desktop_b,
            code='WS-721B-01',
            hostname='ws721b-01.secret.local',
            ip_address='10.72.2.101',
            seat_location='Row 1 Seat 1',
            status=Workstation.OperationalStatus.OPERATIONAL,
        )

        # 1. Model clean() and service validation: parity, derivation, and decommissioned rejection
        derived_ticket = MaintenanceTicket(
            category=MaintenanceTicket.ProblemCategory.DESKTOP,
            workstation=ws_a1,
            reported_by=self.student_one,
            title='Derived lab and resource',
            description='System slow.',
        )
        derived_ticket.full_clean(exclude=['ticket_number'])
        self.assertEqual(derived_ticket.laboratory_id, self.lab_a.pk)
        self.assertEqual(derived_ticket.resource_id, desktop_a.pk)

        svc_derived = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=None,
            workstation=ws_a1,
            category=MaintenanceTicket.ProblemCategory.DESKTOP,
            title='Service Derived WS Ticket',
            description='Boot failure.',
        )
        self.assertEqual(svc_derived.laboratory_id, self.lab_a.pk)
        self.assertEqual(svc_derived.resource_id, desktop_a.pk)
        self.assertEqual(svc_derived.workstation_id, ws_a1.pk)

        # Mismatched lab or mismatched resource rejected in clean() and create_maintenance_ticket()
        for kwargs, err_key in (
            ({'laboratory': self.lab_b, 'workstation': ws_a1}, 'workstation'),
            ({'laboratory': self.lab_a, 'resource': self.res_a, 'workstation': ws_a1}, 'resource'),
            ({'laboratory': self.lab_a, 'workstation': ws_a_decomm}, 'workstation'),
        ):
            bad_model = MaintenanceTicket(
                category=MaintenanceTicket.ProblemCategory.DESKTOP,
                reported_by=self.student_one,
                title='Invalid WS link',
                description='Should fail clean.',
                **kwargs,
            )
            with self.assertRaises(ValidationError) as m_ctx:
                bad_model.full_clean(exclude=['ticket_number'])
            self.assertIn(err_key, m_ctx.exception.message_dict)

            with self.assertRaises(ValidationError) as s_ctx:
                create_maintenance_ticket(
                    actor=self.student_one,
                    category=MaintenanceTicket.ProblemCategory.DESKTOP,
                    title='Invalid service WS link',
                    description='Should fail service.',
                    **kwargs,
                )
            self.assertIn(err_key, s_ctx.exception.message_dict)

        # Workstation FK uses on_delete=PROTECT
        with self.assertRaises(ProtectedError):
            ws_a1.delete()

        # Shared transition table is consistent between portal form choices, service, and Admin form
        for status_val in MaintenanceTicket.MaintenanceStatus.values:
            portal_form = ComplaintStatusUpdateForm(current_status=status_val)
            portal_choices = [choice[0] for choice in portal_form.fields['status'].choices]
            self.assertEqual(tuple(portal_choices), get_allowed_next_statuses(status_val))

        # Historical ticket already linked to a workstation stays editable & manageable after ws becomes DECOMMISSIONED
        ws_temp = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=desktop_a,
            code='WS-721A-50',
            seat_location='Row 5',
            status=Workstation.OperationalStatus.OPERATIONAL,
        )
        hist_ticket = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_a,
            workstation=ws_temp,
            category=MaintenanceTicket.ProblemCategory.DESKTOP,
            title='Retiring Workstation Ticket',
            description='Failing NIC.',
        )
        ws_temp.status = Workstation.OperationalStatus.DECOMMISSIONED
        ws_temp.save()
        hist_ticket.resolution_remarks = 'Workstation later retired.'
        hist_ticket.full_clean()
        update_maintenance_ticket_status(
            ticket=hist_ticket,
            actor=self.incharge_a,
            status=MaintenanceTicket.MaintenanceStatus.IN_PROGRESS,
            resolution_remarks='Inspecting historical ticket after decommissioning.',
        )
        self.client.force_login(self.admin)
        hist_admin_resp = self.client.post(
            reverse('admin:maintenance_maintenanceticket_change', args=[hist_ticket.pk]),
            {
                'ticket_number': hist_ticket.ticket_number,
                'laboratory': str(self.lab_a.pk),
                'category': hist_ticket.category,
                'resource': str(desktop_a.pk),
                'workstation': str(ws_temp.pk),
                'title': hist_ticket.title,
                'description': hist_ticket.description,
                'severity': hist_ticket.severity,
                'status': MaintenanceTicket.MaintenanceStatus.RESOLVED,
                'resolution_remarks': 'Closed after workstation decommissioned.',
                **self._admin_inline_mgmt_fields(),
            },
        )
        self.assertEqual(hist_admin_resp.status_code, 302)
        hist_ticket.refresh_from_db()
        self.assertEqual(hist_ticket.status, MaintenanceTicket.MaintenanceStatus.RESOLVED)
        self.assertEqual(hist_ticket.workstation_id, ws_temp.pk)

        # 2. Student form: DECOMMISSIONED resource & workstation excluded, preselect works, privacy enforced
        report_url = reverse('maintenance:report_problem')
        self.client.force_login(self.student_one)

        report_get = self.client.get(report_url)
        self.assertEqual(report_get.status_code, 200)
        self.assertContains(report_get, ws_a1.code)
        self.assertContains(report_get, 'Row 1 Seat 1')
        self.assertContains(report_get, 'syncResourceFromWorkstation')
        self.assertContains(report_get, 'resourceWasAutoSelected')
        self.assertNotContains(report_get, ws_a_decomm.code)
        self.assertNotContains(report_get, decomm_res_a.name)
        for secret in (
            ws_a1.hostname,
            str(ws_a1.ip_address),
            desktop_a.asset_tag,
            decomm_res_a.asset_tag,
        ):
            self.assertNotContains(report_get, secret)

        # Preselect ?workstation=<uuid> populates active ws_a1, lab, resource; decommissioned ignored
        pre_resp = self.client.get(f'{report_url}?workstation={ws_a1.pk}')
        self.assertEqual(pre_resp.status_code, 200)
        self.assertEqual(pre_resp.context['form'].initial.get('workstation'), ws_a1)
        self.assertEqual(pre_resp.context['form'].initial.get('laboratory'), self.lab_a)
        self.assertEqual(pre_resp.context['form'].initial.get('resource'), desktop_a)

        decomm_pre = self.client.get(f'{report_url}?workstation={ws_a_decomm.pk}')
        self.assertIsNone(decomm_pre.context['form'].initial.get('workstation'))

        # Tampered POST with DECOMMISSIONED resource or workstation or cross-lab workstation rejected
        for bad_post in (
            {
                'laboratory': str(self.lab_a.pk),
                'category': MaintenanceTicket.ProblemCategory.DESKTOP,
                'resource': str(decomm_res_a.pk),
                'title': 'Decommissioned Resource POST',
                'description': 'Blocked.',
            },
            {
                'laboratory': str(self.lab_a.pk),
                'category': MaintenanceTicket.ProblemCategory.DESKTOP,
                'workstation': str(ws_a_decomm.pk),
                'title': 'Decommissioned WS POST',
                'description': 'Blocked.',
            },
            {
                'laboratory': str(self.lab_a.pk),
                'category': MaintenanceTicket.ProblemCategory.DESKTOP,
                'workstation': str(ws_b1.pk),
                'title': 'Cross-lab WS POST',
                'description': 'Blocked.',
            },
        ):
            bad_r = self.client.post(report_url, bad_post)
            self.assertEqual(bad_r.status_code, 200)
            self.assertTrue(bad_r.context['form'].errors)

        # Manual mismatched resource vs workstation rejected server-side too
        mismatched_res_ws = self.client.post(
            report_url,
            {
                'laboratory': str(self.lab_a.pk),
                'category': MaintenanceTicket.ProblemCategory.DESKTOP,
                'resource': str(self.res_a.pk),
                'workstation': str(ws_a1.pk),
                'title': 'Mismatched manual resource + WS',
                'description': 'Blocked server-side.',
            },
        )
        self.assertEqual(mismatched_res_ws.status_code, 200)
        self.assertIn('resource', mismatched_res_ws.context['form'].errors)

        # Student valid submission with workstation (and omitted resource -> derived server-side)
        ok_ws_post = self.client.post(
            report_url,
            {
                'laboratory': str(self.lab_a.pk),
                'category': MaintenanceTicket.ProblemCategory.KEYBOARD_MOUSE,
                'workstation': str(ws_a1.pk),
                'title': 'Keyboard spacebar stuck on WS-721A-01',
                'description': 'Left shift and spacebar sticky.',
            },
            follow=True,
        )
        self.assertRedirects(ok_ws_post, reverse('maintenance:student_list'))
        created_ws_ticket = MaintenanceTicket.objects.get(title='Keyboard spacebar stuck on WS-721A-01')
        self.assertEqual(created_ws_ticket.workstation_id, ws_a1.pk)
        self.assertEqual(created_ws_ticket.resource_id, desktop_a.pk)

        stu_detail = self.client.get(reverse('maintenance:student_detail', args=[created_ws_ticket.pk]))
        self.assertEqual(stu_detail.status_code, 200)
        self.assertContains(stu_detail, ws_a1.code)
        self.assertContains(stu_detail, 'Row 1 Seat 1')
        self.assertNotContains(stu_detail, ws_a1.hostname)
        self.assertNotContains(stu_detail, str(ws_a1.ip_address))
        self.assertNotContains(stu_detail, desktop_a.asset_tag)
        self.assertNotContains(stu_detail, reverse('workstations:workstation_detail', args=[ws_a1.pk]))

        # 3. Manager ticket_detail and WorkstationDetailView cross-linking, scoping, and Faculty privacy
        resolved_ws_ticket = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_a,
            workstation=ws_a1,
            category=MaintenanceTicket.ProblemCategory.INSTALLED_SOFTWARE,
            title='CUDA driver outdated',
            description='Needs update.',
        )
        update_maintenance_ticket_status(
            ticket=resolved_ws_ticket,
            actor=self.incharge_a,
            status=MaintenanceTicket.MaintenanceStatus.RESOLVED,
            resolution_remarks='Updated NVIDIA driver.',
        )

        # Assigned LAB_INCHARGE and ADMIN see workstation link on ticket_detail & Manage links on workstation_detail
        ws_detail_url = reverse('workstations:workstation_detail', args=[ws_a1.pk])
        for mgr in (self.incharge_a, self.admin):
            self.client.force_login(mgr)
            t_det = self.client.get(reverse('maintenance:ticket_detail', args=[created_ws_ticket.pk]))
            self.assertEqual(t_det.status_code, 200)
            self.assertContains(t_det, ws_detail_url)
            self.assertContains(t_det, ws_a1.code)

            ws_det = self.client.get(ws_detail_url)
            self.assertEqual(ws_det.status_code, 200)
            self.assertContains(ws_det, created_ws_ticket.ticket_number)
            self.assertContains(ws_det, resolved_ws_ticket.ticket_number)
            self.assertEqual(ws_det.context['active_tickets_count'], 2)
            self.assertEqual(ws_det.context['historical_tickets_count'], 1)
            self.assertContains(ws_det, reverse('maintenance:ticket_detail', args=[created_ws_ticket.pk]))

        # Cross-lab In-Charge gets 404 on scoped workstation detail and 403 on ticket detail
        self.client.force_login(self.incharge_b)
        self.assertEqual(self.client.get(ws_detail_url).status_code, 404)
        self.assertEqual(
            self.client.get(reverse('maintenance:ticket_detail', args=[created_ws_ticket.pk])).status_code,
            403,
        )

        # Same-department Faculty receives NO linked-ticket information on workstation_detail
        self.client.force_login(self.faculty)
        fac_ws_det = self.client.get(ws_detail_url)
        self.assertEqual(fac_ws_det.status_code, 200)
        self.assertFalse(fac_ws_det.context['can_view_workstation_tickets'])
        self.assertEqual(fac_ws_det.context['workstation_tickets'], [])
        self.assertEqual(fac_ws_det.context['active_tickets_count'], 0)
        self.assertEqual(fac_ws_det.context['historical_tickets_count'], 0)
        self.assertNotContains(fac_ws_det, created_ws_ticket.ticket_number)
        self.assertNotContains(fac_ws_det, resolved_ws_ticket.ticket_number)
        self.assertNotContains(fac_ws_det, 'Maintenance Tickets')
        self.assertNotContains(fac_ws_det, reverse('maintenance:ticket_detail', args=[created_ws_ticket.pk]))
        self.assertNotContains(fac_ws_det, self.student_one.university_id)
        self.assertNotContains(fac_ws_det, self.student_one.email)

        # Assigned manager & Admin see workstation tickets WITHOUT exposing student reporter USN/email
        for mgr in (self.incharge_a, self.admin):
            self.client.force_login(mgr)
            mgr_ws_det = self.client.get(ws_detail_url)
            self.assertTrue(mgr_ws_det.context['can_view_workstation_tickets'])
            self.assertNotContains(mgr_ws_det, self.student_one.university_id)
            self.assertNotContains(mgr_ws_det, self.student_one.email)

        # Student receives 403 on workstation_detail
        self.client.force_login(self.student_one)
        self.assertEqual(self.client.get(ws_detail_url).status_code, 403)

        # Creating/updating/scrapping tickets does NOT automatically mutate Workstation.status
        ws_a1.refresh_from_db()
        self.assertEqual(ws_a1.status, Workstation.OperationalStatus.OPERATIONAL)

        # 4. IN_PROGRESS -> SCRAPPED in Django Admin and subsequent RepairHistory block
        self.client.force_login(self.admin)
        admin_ticket = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=self.lab_a,
            workstation=ws_a1,
            category=MaintenanceTicket.ProblemCategory.DESKTOP,
            title='Admin Scrap Transition Check',
            description='Motherboard dead.',
        )
        update_maintenance_ticket_status(
            ticket=admin_ticket,
            actor=self.admin,
            status=MaintenanceTicket.MaintenanceStatus.IN_PROGRESS,
            resolution_remarks='Inspecting board.',
        )
        admin_change_url = reverse('admin:maintenance_maintenanceticket_change', args=[admin_ticket.pk])
        # Admin IN_PROGRESS -> SCRAPPED without remarks fails
        admin_blank_scrap = self.client.post(
            admin_change_url,
            {
                'ticket_number': admin_ticket.ticket_number,
                'laboratory': str(self.lab_a.pk),
                'category': admin_ticket.category,
                'resource': str(desktop_a.pk),
                'workstation': str(ws_a1.pk),
                'title': admin_ticket.title,
                'description': admin_ticket.description,
                'severity': admin_ticket.severity,
                'status': MaintenanceTicket.MaintenanceStatus.SCRAPPED,
                'resolution_remarks': '   ',
                **self._admin_inline_mgmt_fields(),
            },
        )
        self.assertEqual(admin_blank_scrap.status_code, 200)
        self.assertIn('resolution_remarks', admin_blank_scrap.context['adminform'].form.errors)

        admin_ok_scrap = self.client.post(
            admin_change_url,
            {
                'ticket_number': admin_ticket.ticket_number,
                'laboratory': str(self.lab_a.pk),
                'category': admin_ticket.category,
                'resource': str(desktop_a.pk),
                'workstation': str(ws_a1.pk),
                'title': admin_ticket.title,
                'description': admin_ticket.description,
                'severity': admin_ticket.severity,
                'status': MaintenanceTicket.MaintenanceStatus.SCRAPPED,
                'resolution_remarks': 'Confirmed burnt motherboard.',
                **self._admin_inline_mgmt_fields(),
            },
        )
        self.assertEqual(admin_ok_scrap.status_code, 302)
        admin_ticket.refresh_from_db()
        self.assertEqual(admin_ticket.status, MaintenanceTicket.MaintenanceStatus.SCRAPPED)
        ws_a1.refresh_from_db()
        self.assertEqual(ws_a1.status, Workstation.OperationalStatus.OPERATIONAL)

        # RepairHistory.clean(), save(), RepairHistoryAdmin, and RepairHistoryInline all block SCRAPPED ticket
        scrap_repair = RepairHistory(
            ticket=admin_ticket,
            action_taken='Blocked repair',
            repair_type=RepairHistory.RepairType.INTERNAL,
            technician_name='Tech',
            completion_date=timezone.localdate(),
            verified_by=self.admin,
        )
        with self.assertRaises(ValidationError) as r_clean_ctx:
            scrap_repair.full_clean()
        self.assertIn('ticket', r_clean_ctx.exception.message_dict)
        with self.assertRaises(ValidationError):
            scrap_repair.save()

        scrap_admin_repair = self.client.post(
            reverse('admin:maintenance_repairhistory_add'),
            {
                'ticket': str(admin_ticket.pk),
                'action_taken': 'Admin Blocked Repair',
                'repair_type': RepairHistory.RepairType.INTERNAL,
                'technician_name': 'Tech',
                'labor_cost': '0.00',
                'parts_cost': '0.00',
                'completion_date': timezone.localdate().isoformat(),
                'post_repair_condition': 'GOOD',
                'verified_by': str(self.admin.pk),
            },
        )
        self.assertEqual(scrap_admin_repair.status_code, 200)
        self.assertIn('ticket', scrap_admin_repair.context['adminform'].form.errors)

        inline = RepairHistoryInline(MaintenanceTicket, admin.site)
        rf = RequestFactory()
        admin_req = rf.get('/admin/')
        admin_req.user = self.admin
        self.assertFalse(inline.has_add_permission(admin_req, admin_ticket))

        # Admin cannot create a brand-new ticket directly in SCRAPPED state even with remarks
        direct_scrap_create = self.client.post(
            reverse('admin:maintenance_maintenanceticket_add'),
            {
                'ticket_number': 'MNT-DIR-SCRAP',
                'laboratory': str(self.lab_a.pk),
                'category': MaintenanceTicket.ProblemCategory.DESKTOP,
                'title': 'Direct Admin Scrap',
                'description': 'Should fail status validation.',
                'severity': MaintenanceTicket.Severity.HIGH,
                'status': MaintenanceTicket.MaintenanceStatus.SCRAPPED,
                'resolution_remarks': 'Attempted direct scrap on create.',
                **self._admin_inline_mgmt_fields(),
            },
        )
        self.assertEqual(direct_scrap_create.status_code, 200)
        self.assertIn('status', direct_scrap_create.context['adminform'].form.errors)

        # Single composite index (workstation, status) without redundant single-column FK index
        ws_field = MaintenanceTicket._meta.get_field('workstation')
        self.assertFalse(ws_field.db_index)
        self.assertTrue(
            any(
                tuple(idx.fields) == ('workstation', 'status') and idx.name == 'idx_mnt_ws_status'
                for idx in MaintenanceTicket._meta.indexes
            )
        )

    def test_batch_a_workstation_only_ticket_faculty_and_detail_visibility(self):
        desktop_a = Resource.objects.get(asset_tag='BIT-AIML-721A-01')
        ws_a1 = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=desktop_a,
            code='WS-ONLY-01',
            seat_location='Row 2 Seat 4',
            status=Workstation.OperationalStatus.OPERATIONAL,
        )
        # Supported creation paths with laboratory=None and resource=None derive & populate both from workstation:
        # 1) Service layer
        svc_ws_only = create_maintenance_ticket(
            actor=self.student_one,
            laboratory=None,
            resource=None,
            workstation=ws_a1,
            category=MaintenanceTicket.ProblemCategory.DESKTOP,
            title='Service workstation-only ticket',
            description='Created with laboratory and resource unset.',
        )
        self.assertEqual(svc_ws_only.laboratory_id, self.lab_a.pk)
        self.assertEqual(svc_ws_only.resource_id, desktop_a.pk)

        # 2) Direct ORM create()
        orm_ws_only = MaintenanceTicket.objects.create(
            workstation=ws_a1,
            category=MaintenanceTicket.ProblemCategory.DESKTOP,
            reported_by=self.student_one,
            title='ORM workstation-only ticket',
            description='Direct ORM create with laboratory and resource unset.',
            severity=MaintenanceTicket.Severity.HIGH,
        )
        self.assertEqual(orm_ws_only.laboratory_id, self.lab_a.pk)
        self.assertEqual(orm_ws_only.resource_id, desktop_a.pk)

        # 3) Django Admin add form leaving laboratory & resource blank
        self.client.force_login(self.admin)
        admin_ws_add = self.client.post(
            reverse('admin:maintenance_maintenanceticket_add'),
            {
                'ticket_number': 'MNT-ADM-WS-ONLY',
                'category': MaintenanceTicket.ProblemCategory.DESKTOP,
                'workstation': str(ws_a1.pk),
                'title': 'Admin workstation-only ticket',
                'description': 'Created in Admin with only workstation selected.',
                'severity': MaintenanceTicket.Severity.MEDIUM,
                'status': MaintenanceTicket.MaintenanceStatus.OPEN,
                'resolution_remarks': '',
                **self._admin_inline_mgmt_fields(),
            },
        )
        self.assertEqual(admin_ws_add.status_code, 302)
        adm_ws_only = MaintenanceTicket.objects.get(ticket_number='MNT-ADM-WS-ONLY')
        self.assertEqual(adm_ws_only.laboratory_id, self.lab_a.pk)
        self.assertEqual(adm_ws_only.resource_id, desktop_a.pk)

        # Also verify bulk_create row with laboratory=None & resource=desktop_a (allowed by DB check constraint)
        MaintenanceTicket.objects.bulk_create([
            MaintenanceTicket(
                ticket_number='MNT-WS-ONLY-01',
                laboratory=None,
                resource=desktop_a,
                workstation=ws_a1,
                category=MaintenanceTicket.ProblemCategory.DESKTOP,
                reported_by=self.student_one,
                title='Workstation-only ticket',
                description='Bulk row without explicit laboratory.',
                severity=MaintenanceTicket.Severity.HIGH,
                status=MaintenanceTicket.MaintenanceStatus.OPEN,
            )
        ])
        ws_only_ticket = MaintenanceTicket.objects.get(ticket_number='MNT-WS-ONLY-01')
        self.assertIsNone(ws_only_ticket.laboratory_id)

        expected_pks = {svc_ws_only.pk, orm_ws_only.pk, adm_ws_only.pk, ws_only_ticket.pk}
        expected_numbers = (
            svc_ws_only.ticket_number,
            orm_ws_only.ticket_number,
            'MNT-ADM-WS-ONLY',
            'MNT-WS-ONLY-01',
        )

        # Assigned-department faculty sees all 4 tickets in dashboard & faculty reports with lab name
        self.client.force_login(self.faculty)
        fac_dash = self.client.get(reverse('core:faculty_dashboard'))
        self.assertEqual(fac_dash.status_code, 200)
        fac_dash_pks = {t.pk for t in fac_dash.context['relevant_complaints']}
        self.assertTrue(expected_pks.issubset(fac_dash_pks))
        for t_num in expected_numbers:
            self.assertContains(fac_dash, t_num)
        self.assertContains(fac_dash, self.lab_a.name)

        fac_reports = self.client.get(reverse('maintenance:faculty_reports'))
        self.assertEqual(fac_reports.status_code, 200)
        fac_rep_pks = {t.pk for t in fac_reports.context['complaints']}
        self.assertTrue(expected_pks.issubset(fac_rep_pks))
        for t_num in expected_numbers:
            self.assertContains(fac_reports, t_num)
        fac_search = self.client.get(reverse('maintenance:faculty_reports'), {'q': self.lab_a.name})
        self.assertTrue(expected_pks.issubset({t.pk for t in fac_search.context['complaints']}))

        # Faculty still receives NO linked tickets on WorkstationDetailView
        fac_ws_det = self.client.get(reverse('workstations:workstation_detail', args=[ws_a1.pk]))
        self.assertEqual(fac_ws_det.status_code, 200)
        self.assertFalse(fac_ws_det.context['can_view_workstation_tickets'])
        for t_num in expected_numbers:
            self.assertNotContains(fac_ws_det, t_num)

        # Unrelated faculty (another department AND unassigned department) sees zero tickets & 404 on ws_detail
        other_dept = Department.objects.create(
            name='Civil Engineering',
            code='CIV',
        )
        unrelated_faculty = User.objects.create_user(
            username='fac_unrelated',
            email='fac_unrelated@college.edu',
            university_id='FAC-CIV-01',
            password='Password123!',
            role=User.Role.FACULTY,
            department=other_dept,
            must_change_password=False,
        )
        unassigned_faculty = User.objects.create_user(
            username='fac_unassigned',
            email='fac_unassigned@college.edu',
            university_id='FAC-NONE-02',
            password='Password123!',
            role=User.Role.FACULTY,
            department=None,
            must_change_password=False,
        )
        for outsider in (unrelated_faculty, unassigned_faculty):
            self.client.force_login(outsider)
            out_dash = self.client.get(reverse('core:faculty_dashboard'))
            self.assertEqual(out_dash.status_code, 200)
            self.assertEqual(list(out_dash.context['relevant_complaints']), [])
            for t_num in expected_numbers:
                self.assertNotContains(out_dash, t_num)

            out_rep = self.client.get(reverse('maintenance:faculty_reports'))
            self.assertEqual(out_rep.status_code, 200)
            self.assertEqual(list(out_rep.context['complaints']), [])
            for t_num in expected_numbers:
                self.assertNotContains(out_rep, t_num)

            self.assertEqual(
                self.client.get(reverse('workstations:workstation_detail', args=[ws_a1.pk])).status_code,
                404,
            )

        # Assigned Lab In-Charge sees all 4 across workstation_detail, list, dashboard & manage
        self.client.force_login(self.incharge_a)
        ic_ws_det = self.client.get(reverse('workstations:workstation_detail', args=[ws_a1.pk]))
        self.assertEqual(ic_ws_det.status_code, 200)
        self.assertTrue(ic_ws_det.context['can_view_workstation_tickets'])
        self.assertTrue(expected_pks.issubset({t.pk for t in ic_ws_det.context['workstation_tickets']}))
        for t_num in expected_numbers:
            self.assertContains(ic_ws_det, t_num)

        ic_list = self.client.get(
            reverse('maintenance:ticket_list'),
            {'laboratory': str(self.lab_a.pk), 'q': self.lab_a.code},
        )
        self.assertTrue(expected_pks.issubset({t.pk for t in ic_list.context['tickets']}))

        ic_dash = self.client.get(reverse('core:lab_incharge_dashboard'))
        for t_num in expected_numbers:
            self.assertContains(ic_dash, t_num)
        self.assertContains(ic_dash, self.lab_a.name)

        # Unrelated cross-lab In-Charge cannot see or manage them
        self.client.force_login(self.incharge_b)
        other_ic_list = self.client.get(reverse('maintenance:ticket_list'))
        other_pks = {t.pk for t in other_ic_list.context['tickets']}
        self.assertTrue(expected_pks.isdisjoint(other_pks))
        for target_pk in (svc_ws_only.pk, ws_only_ticket.pk):
            self.assertEqual(
                self.client.get(reverse('maintenance:ticket_detail', args=[target_pk])).status_code,
                403,
            )
        self.assertEqual(
            self.client.get(reverse('workstations:workstation_detail', args=[ws_a1.pk])).status_code,
            404,
        )

    def test_batch_a_save_update_fields_consistency_and_semantics(self):
        desktop_a = Resource.objects.get(asset_tag='BIT-AIML-721A-01')
        desktop_b = Resource.objects.get(asset_tag='BIT-AIML-721B-01')
        desktop_a_alt = Resource.objects.create(
            asset_tag='BIT-AIML-721A-ALT-DT',
            name='Secondary Desktop Group 721A',
            category=desktop_a.category,
            laboratory=self.lab_a,
            quantity=2,
            available_quantity=2,
            status=Resource.ResourceStatus.AVAILABLE,
            condition=Resource.Condition.GOOD,
            storage_location='Room 721A',
        )

        ws_a1 = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=desktop_a,
            code='WS-UF-A1',
            seat_location='Row 1 Seat 1',
            status=Workstation.OperationalStatus.OPERATIONAL,
        )
        ws_a2 = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=desktop_a,
            code='WS-UF-A2',
            seat_location='Row 1 Seat 2',
            status=Workstation.OperationalStatus.OPERATIONAL,
        )
        ws_a_alt = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=desktop_a_alt,
            code='WS-UF-A-ALT',
            seat_location='Row 2 Seat 1',
            status=Workstation.OperationalStatus.OPERATIONAL,
        )
        ws_b1 = Workstation.objects.create(
            laboratory=self.lab_b,
            resource=desktop_b,
            code='WS-UF-B1',
            seat_location='Row 1 Seat 1',
            status=Workstation.OperationalStatus.OPERATIONAL,
        )

        ticket = MaintenanceTicket.objects.create(
            workstation=ws_a1,
            category=MaintenanceTicket.ProblemCategory.DESKTOP,
            reported_by=self.student_one,
            title='Original Ticket Title',
            description='Testing update_fields consistency.',
        )
        self.assertEqual(ticket.laboratory_id, self.lab_a.pk)
        self.assertEqual(ticket.resource_id, desktop_a.pk)

        # (a) Workstation-only updates that leave laboratory/resource inconsistent must fail
        # Cross-lab workstation without updating laboratory/resource
        ticket.workstation = ws_b1
        with self.assertRaises(ValidationError):
            ticket.save(update_fields=['workstation'])
        ticket.refresh_from_db()
        self.assertEqual((ticket.workstation_id, ticket.laboratory_id, ticket.resource_id), (ws_a1.pk, self.lab_a.pk, desktop_a.pk))

        # Mutating laboratory/resource in memory without including them in update_fields still fails
        ticket.workstation = ws_b1
        ticket.laboratory = self.lab_b
        ticket.resource = desktop_b
        with self.assertRaises(ValidationError):
            ticket.save(update_fields=['workstation'])
        ticket.refresh_from_db()
        self.assertEqual((ticket.workstation_id, ticket.laboratory_id, ticket.resource_id), (ws_a1.pk, self.lab_a.pk, desktop_a.pk))

        # Same-lab workstation belonging to a different resource group without updating resource
        ticket.workstation = ws_a_alt
        with self.assertRaises(ValidationError):
            ticket.save(update_fields=['workstation'])
        ticket.refresh_from_db()
        self.assertEqual((ticket.workstation_id, ticket.laboratory_id, ticket.resource_id), (ws_a1.pk, self.lab_a.pk, desktop_a.pk))

        # Attname 'workstation_id' in update_fields is also checked
        ticket.workstation_id = ws_b1.pk
        with self.assertRaises(ValidationError):
            ticket.save(update_fields=['workstation_id'])
        ticket.refresh_from_db()
        self.assertEqual(ticket.workstation_id, ws_a1.pk)

        # Deferred instance save (.only('id', 'workstation')) enforces the same check
        deferred_ws = MaintenanceTicket.objects.only('id', 'workstation').get(pk=ticket.pk)
        deferred_ws.workstation = ws_b1
        with self.assertRaises(ValidationError):
            deferred_ws.save()
        ticket.refresh_from_db()
        self.assertEqual(ticket.workstation_id, ws_a1.pk)

        # Lab-only ticket cannot assign a workstation via update_fields=['workstation'] while DB resource=None
        lab_only = MaintenanceTicket.objects.create(
            laboratory=self.lab_a,
            category=MaintenanceTicket.ProblemCategory.OTHER_FACILITIES,
            reported_by=self.student_one,
            title='Lab Only Ticket',
            description='No resource initially.',
        )
        lab_only.workstation = ws_a1
        with self.assertRaises(ValidationError):
            lab_only.save(update_fields=['workstation'])
        lab_only.refresh_from_db()
        self.assertIsNone(lab_only.workstation_id)
        self.assertIsNone(lab_only.resource_id)

        # Resource-only bulk row cannot assign a workstation via update_fields=['workstation'] while DB laboratory=None
        MaintenanceTicket.objects.bulk_create([
            MaintenanceTicket(
                ticket_number='MNT-UF-RES-ONLY',
                laboratory=None,
                resource=desktop_a,
                workstation=None,
                category=MaintenanceTicket.ProblemCategory.DESKTOP,
                reported_by=self.student_one,
                title='Resource Only Bulk Row',
                description='Bulk row without laboratory.',
            )
        ])
        res_only_bulk = MaintenanceTicket.objects.get(ticket_number='MNT-UF-RES-ONLY')
        res_only_bulk.workstation = ws_a1
        with self.assertRaises(ValidationError):
            res_only_bulk.save(update_fields=['workstation'])
        res_only_bulk.refresh_from_db()
        self.assertIsNone(res_only_bulk.workstation_id)
        self.assertIsNone(res_only_bulk.laboratory_id)

        # (b) Mismatched laboratory/resource via update_fields and full save() must fail
        for bad_mutate, fields in (
            (lambda t: setattr(t, 'laboratory', self.lab_b), ['laboratory']),
            (lambda t: setattr(t, 'laboratory', None), ['laboratory']),
            (lambda t: setattr(t, 'resource', self.res_a), ['resource']),
            (lambda t: setattr(t, 'resource', desktop_b), ['resource']),
            (lambda t: setattr(t, 'resource', None), ['resource']),
            (
                lambda t: (
                    setattr(t, 'workstation', ws_b1),  # dirty in memory, omitted from update_fields
                    setattr(t, 'laboratory', self.lab_b),
                    setattr(t, 'resource', desktop_b),
                ),
                ['laboratory', 'resource'],
            ),
            (
                lambda t: (
                    setattr(t, 'workstation', ws_a2),
                    setattr(t, 'laboratory', self.lab_b),
                    setattr(t, 'resource', desktop_a),
                ),
                ['workstation', 'laboratory', 'resource'],
            ),
        ):
            bad_mutate(ticket)
            with self.assertRaises(ValidationError):
                ticket.save(update_fields=fields)
            ticket.refresh_from_db()
            self.assertEqual(
                (ticket.workstation_id, ticket.laboratory_id, ticket.resource_id),
                (ws_a1.pk, self.lab_a.pk, desktop_a.pk),
            )

        # Equip-linked ticket without workstation rejects mismatched laboratory/resource
        equip_ticket = MaintenanceTicket.objects.create(
            laboratory=self.lab_a,
            resource=self.res_a,
            category=MaintenanceTicket.ProblemCategory.PROJECTOR,
            reported_by=self.student_one,
            title='Projector Ticket',
            description='No workstation.',
        )
        equip_ticket.laboratory = self.lab_b
        with self.assertRaises(ValidationError):
            equip_ticket.save(update_fields=['laboratory'])
        equip_ticket.refresh_from_db()
        self.assertEqual((equip_ticket.laboratory_id, equip_ticket.resource_id), (self.lab_a.pk, self.res_a.pk))

        equip_ticket.resource = self.res_b
        with self.assertRaises(ValidationError):
            equip_ticket.save(update_fields=['resource'])
        equip_ticket.refresh_from_db()
        self.assertEqual((equip_ticket.laboratory_id, equip_ticket.resource_id), (self.lab_a.pk, self.res_a.pk))

        # Dirty in-memory resource does not mask mismatched DB resource on laboratory-only update
        equip_ticket.resource = self.res_b
        equip_ticket.laboratory = self.lab_b
        with self.assertRaises(ValidationError):
            equip_ticket.save(update_fields=['laboratory'])
        equip_ticket.refresh_from_db()
        self.assertEqual((equip_ticket.laboratory_id, equip_ticket.resource_id), (self.lab_a.pk, self.res_a.pk))

        # Clearing both laboratory and resource fails validation and leaves DB CheckConstraint intact
        equip_ticket.laboratory = None
        equip_ticket.resource = None
        with self.assertRaises(ValidationError):
            equip_ticket.save(update_fields=['laboratory', 'resource'])
        equip_ticket.refresh_from_db()
        self.assertEqual((equip_ticket.laboratory_id, equip_ticket.resource_id), (self.lab_a.pk, self.res_a.pk))

        lab_only.laboratory = None
        with self.assertRaises(ValidationError):
            lab_only.save(update_fields=['laboratory'])
        lab_only.refresh_from_db()
        self.assertEqual(lab_only.laboratory_id, self.lab_a.pk)

        # Full save() without update_fields also rejects mismatched linkage
        bad_full = MaintenanceTicket(
            laboratory=self.lab_b,
            workstation=ws_a1,
            category=MaintenanceTicket.ProblemCategory.DESKTOP,
            reported_by=self.student_one,
            title='Bad Full Save',
            description='Should fail.',
        )
        with self.assertRaises(ValidationError):
            bad_full.save()

        # DB CheckConstraint chk_mnt_lab_or_resource_req remains enforced at database level
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                MaintenanceTicket.objects.bulk_create([
                    MaintenanceTicket(
                        ticket_number='MNT-UF-CHK-ORPHAN',
                        laboratory=None,
                        resource=None,
                        workstation=None,
                        category=MaintenanceTicket.ProblemCategory.OTHER_FACILITIES,
                        reported_by=self.student_one,
                        title='Orphan DB Row',
                        description='Violates chk_mnt_lab_or_resource_req.',
                    )
                ])

        # (c) Valid workstation updates and Django update_fields semantics
        # 1. Same-lab + same-resource workstation swap with update_fields=['workstation'] leaves dirty title/status unsaved
        ticket.workstation = ws_a2
        ticket.title = 'Unsaved Dirty Title'
        ticket.status = MaintenanceTicket.MaintenanceStatus.RESOLVED
        ticket.save(update_fields=['workstation'])
        ticket.refresh_from_db()
        self.assertEqual(ticket.workstation_id, ws_a2.pk)
        self.assertEqual(ticket.laboratory_id, self.lab_a.pk)
        self.assertEqual(ticket.resource_id, desktop_a.pk)
        self.assertEqual(ticket.title, 'Original Ticket Title')
        self.assertEqual(ticket.status, MaintenanceTicket.MaintenanceStatus.OPEN)

        # 2. Tuple, generator, and attname update_fields work cleanly
        ticket.workstation = ws_a1
        ticket.save(update_fields=('workstation',))
        ticket.refresh_from_db()
        self.assertEqual(ticket.workstation_id, ws_a1.pk)

        ticket.workstation_id = ws_a2.pk
        ticket.save(update_fields=(f for f in ['workstation_id']))
        ticket.refresh_from_db()
        self.assertEqual(ticket.workstation_id, ws_a2.pk)

        # 3. Valid cross-lab workstation reassignment when all 3 fields are updated together
        ticket.workstation = ws_b1
        ticket.laboratory = self.lab_b
        ticket.resource = desktop_b
        ticket.title = 'Still Unsaved Title'
        ticket.save(update_fields=['workstation', 'laboratory', 'resource'])
        ticket.refresh_from_db()
        self.assertEqual(ticket.workstation_id, ws_b1.pk)
        self.assertEqual(ticket.laboratory_id, self.lab_b.pk)
        self.assertEqual(ticket.resource_id, desktop_b.pk)
        self.assertEqual(ticket.title, 'Original Ticket Title')

        # 4. Assigning workstation + resource together on lab-only ticket (deriving None resource when included in update_fields)
        lab_only.workstation = ws_a1
        lab_only.resource = None
        lab_only.title = 'Unsaved Lab Only Title'
        lab_only.save(update_fields=['workstation', 'resource'])
        lab_only.refresh_from_db()
        self.assertEqual(lab_only.workstation_id, ws_a1.pk)
        self.assertEqual(lab_only.laboratory_id, self.lab_a.pk)
        self.assertEqual(lab_only.resource_id, desktop_a.pk)
        self.assertEqual(lab_only.title, 'Lab Only Ticket')

        # 5. Clearing workstation=None with update_fields=['workstation'] keeps consistent lab/resource
        ticket.workstation = None
        ticket.save(update_fields=['workstation'])
        ticket.refresh_from_db()
        self.assertIsNone(ticket.workstation_id)
        self.assertEqual(ticket.laboratory_id, self.lab_b.pk)
        self.assertEqual(ticket.resource_id, desktop_b.pk)

        # 6. Empty update_fields=[] is a pure no-op (zero queries, nothing persisted)
        ticket.title = 'Should Not Save On Empty'
        ticket.workstation = ws_a1
        with self.assertNumQueries(0):
            ticket.save(update_fields=[])
        ticket.refresh_from_db()
        self.assertEqual(ticket.title, 'Original Ticket Title')
        self.assertIsNone(ticket.workstation_id)

        # 7. Unrelated update_fields=['status'] ignores dirty in-memory linkage and works on legacy mismatched bulk rows
        MaintenanceTicket.objects.bulk_create([
            MaintenanceTicket(
                ticket_number='MNT-UF-LEGACY-MIS',
                laboratory=self.lab_a,
                resource=self.res_b,
                workstation=None,
                category=MaintenanceTicket.ProblemCategory.PROJECTOR,
                reported_by=self.student_one,
                title='Legacy Mismatched Row',
                description='Bulk row.',
            )
        ])
        legacy_mis = MaintenanceTicket.objects.get(ticket_number='MNT-UF-LEGACY-MIS')
        legacy_mis.status = MaintenanceTicket.MaintenanceStatus.IN_PROGRESS
        legacy_mis.workstation = ws_b1  # dirty in memory, not in update_fields
        legacy_mis.save(update_fields=['status'])
        legacy_mis.refresh_from_db()
        self.assertEqual(legacy_mis.status, MaintenanceTicket.MaintenanceStatus.IN_PROGRESS)
        self.assertIsNone(legacy_mis.workstation_id)

        # 8. Invalid field names in update_fields preserve Django ValueError
        with self.assertRaises(ValueError):
            ticket.save(update_fields=['workstation', 'nonexistent_field'])
