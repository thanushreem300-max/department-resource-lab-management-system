from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from apps.departments.models import Laboratory
from apps.inventory.models import Resource
from apps.maintenance.models import MaintenanceTicket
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
