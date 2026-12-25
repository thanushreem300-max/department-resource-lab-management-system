from unittest.mock import patch

from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from apps.core.models import AuditLog
from apps.departments.models import Laboratory
from apps.inventory.models import Resource, ResourceCategory
from apps.maintenance.admin import MaintenanceTicketAdminForm
from apps.maintenance.models import MaintenanceTicket
from apps.maintenance.services import (
    TERMINAL_TICKET_STATUSES,
    create_maintenance_ticket,
    get_allowed_next_statuses,
    update_maintenance_ticket_status,
)
from apps.users.models import User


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

        # Confirm SCRAPPED is not an allowed destination from any non-terminal status
        non_terminal_statuses = [
            s for s in MaintenanceTicket.MaintenanceStatus.values
            if s not in TERMINAL_TICKET_STATUSES
        ]
        for non_term_status in non_terminal_statuses:
            self.assertNotIn(
                MaintenanceTicket.MaintenanceStatus.SCRAPPED,
                get_allowed_next_statuses(non_term_status),
            )
            ticket = MaintenanceTicket.objects.create(
                laboratory=self.lab_a,
                category=MaintenanceTicket.ProblemCategory.OTHER_FACILITIES,
                reported_by=self.student_one,
                title=f'No scrap from {non_term_status}',
                description='Testing SCRAPPED reachability.',
                status=non_term_status,
            )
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
            self.assertEqual(ticket.status, non_term_status)
            self.assertEqual(AuditLog.objects.count(), audit_before)
