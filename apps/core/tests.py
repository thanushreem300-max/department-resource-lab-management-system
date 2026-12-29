import os
import subprocess
import sys
import tempfile
import warnings
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from django.db import IntegrityError, connection, transaction
from django.template.loader import render_to_string
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from drlms_project import settings as project_settings
from apps.core.context_processors import institutional_context
from apps.departments.models import Department, Laboratory
from apps.inventory.models import Resource, ResourceCategory
from apps.maintenance.models import MaintenanceTicket
from apps.maintenance.services import TERMINAL_TICKET_STATUSES
from apps.users.models import User
from apps.workstations.models import Workstation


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
        self.assertContains(resp, 'Department Not Assigned')
        self.assertNotContains(resp, 'Dept. of Artificial Intelligence &amp; Machine Learning')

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


class FacultyDepartmentScopingTests(TestCase):
    def setUp(self):
        self.dept_aiml = Department.objects.create(
            name='Artificial Intelligence & Machine Learning',
            code='AIML',
        )
        self.dept_cse = Department.objects.create(
            name='Computer Science & Engineering',
            code='CSE',
        )
        self.lab_aiml = Laboratory.objects.create(
            department=self.dept_aiml,
            name='John McCarthy Laboratory',
            code='AIML-LAB-721A',
            building='Block A',
            room_number='721A',
            seating_capacity=30,
            total_workstations=30,
            is_active=True,
        )
        self.lab_cse = Laboratory.objects.create(
            department=self.dept_cse,
            name='Alan Kay Laboratory',
            code='CSE-LAB-301',
            building='Block B',
            room_number='301',
            seating_capacity=30,
            total_workstations=30,
            is_active=True,
        )
        self.student = User.objects.create_user(
            username='core_sc_student',
            email='core_sc_student@college.edu',
            university_id='1BI22AI501',
            password='Password123!',
            role=User.Role.STUDENT,
            department=self.dept_aiml,
            must_change_password=False,
        )
        self.faculty_no_dept = User.objects.create_user(
            username='core_sc_fac_none',
            email='core_sc_fac_none@college.edu',
            university_id='FAC-SC-NONE',
            password='Password123!',
            role=User.Role.FACULTY,
            department=None,
            must_change_password=False,
        )
        self.faculty_aiml = User.objects.create_user(
            username='core_sc_fac_aiml',
            email='core_sc_fac_aiml@college.edu',
            university_id='FAC-SC-AIML',
            password='Password123!',
            role=User.Role.FACULTY,
            department=self.dept_aiml,
            must_change_password=False,
        )
        self.faculty_cse = User.objects.create_user(
            username='core_sc_fac_cse',
            email='core_sc_fac_cse@college.edu',
            university_id='FAC-SC-CSE',
            password='Password123!',
            role=User.Role.FACULTY,
            department=self.dept_cse,
            must_change_password=False,
        )
        self.incharge_aiml = User.objects.create_user(
            username='core_sc_incharge',
            email='core_sc_incharge@college.edu',
            university_id='STF-SC-AIML',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            department=self.dept_aiml,
            must_change_password=False,
        )
        self.lab_aiml.in_charge = self.incharge_aiml
        self.lab_aiml.save(update_fields=['in_charge'])
        self.admin = User.objects.create_user(
            username='core_sc_admin',
            email='core_sc_admin@college.edu',
            university_id='ADM-SC-01',
            password='Password123!',
            role=User.Role.ADMIN,
            must_change_password=False,
        )

        self.aiml_open = MaintenanceTicket.objects.create(
            laboratory=self.lab_aiml,
            category=MaintenanceTicket.ProblemCategory.AC,
            reported_by=self.student,
            title='AIML Open AC Issue',
            description='Not cooling.',
            status=MaintenanceTicket.MaintenanceStatus.OPEN,
        )
        self.aiml_resolved = MaintenanceTicket.objects.create(
            laboratory=self.lab_aiml,
            category=MaintenanceTicket.ProblemCategory.PROJECTOR,
            reported_by=self.student,
            title='AIML Resolved Projector Issue',
            description='Replaced HDMI cable.',
            status=MaintenanceTicket.MaintenanceStatus.RESOLVED,
            resolution_remarks='Replaced cable.',
        )
        self.aiml_unable = MaintenanceTicket.objects.create(
            laboratory=self.lab_aiml,
            category=MaintenanceTicket.ProblemCategory.INTERNET_WIFI,
            reported_by=self.student,
            title='AIML Unable Wi-Fi Issue',
            description='ISP outage.',
            status=MaintenanceTicket.MaintenanceStatus.UNABLE_TO_RESOLVE,
            resolution_remarks='External outage.',
        )
        self.aiml_scrapped = MaintenanceTicket.objects.create(
            laboratory=self.lab_aiml,
            category=MaintenanceTicket.ProblemCategory.DESKTOP,
            reported_by=self.student,
            title='AIML Scrapped Asset',
            description='Board failed.',
            status=MaintenanceTicket.MaintenanceStatus.SCRAPPED,
            resolution_remarks='Scrapped.',
        )
        self.cse_open = MaintenanceTicket.objects.create(
            laboratory=self.lab_cse,
            category=MaintenanceTicket.ProblemCategory.AC,
            reported_by=self.student,
            title='CSE Open AC Issue',
            description='Remote missing.',
            status=MaintenanceTicket.MaintenanceStatus.IN_PROGRESS,
        )

    def test_faculty_without_department_sees_no_department_data_on_dashboard(self):
        self.client.force_login(self.faculty_no_dept)
        resp = self.client.get(reverse('core:faculty_dashboard'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Department Not Assigned')
        self.assertContains(resp, 'Your account is not assigned to a department')
        self.assertEqual(list(resp.context['department_labs']), [])
        self.assertEqual(resp.context['department_labs_count'], 0)
        self.assertEqual(list(resp.context['relevant_complaints']), [])
        self.assertEqual(resp.context['open_complaints_count'], 0)
        self.assertEqual(resp.context['total_complaints_count'], 0)
        self.assertNotContains(resp, self.lab_aiml.name)
        self.assertNotContains(resp, self.aiml_open.ticket_number)
        self.assertNotContains(resp, self.cse_open.ticket_number)

        fac_reports = self.client.get(reverse('maintenance:faculty_reports'))
        self.assertEqual(fac_reports.status_code, 200)
        self.assertFalse(fac_reports.context['has_department'])
        self.assertContains(fac_reports, 'Your account is not assigned to a department')

    def test_batch_a_dashboard_and_managed_labs_navigation_and_privacy(self):
        ws_list_url = reverse('workstations:workstation_list')
        req_list_url = reverse('workstations:requirement_list')

        self.client.force_login(self.admin)
        admin_dash = self.client.get(reverse('core:admin_dashboard'))
        self.assertEqual(admin_dash.status_code, 200)
        self.assertContains(admin_dash, ws_list_url)
        self.assertContains(admin_dash, req_list_url)

        admin_labs = self.client.get(reverse('departments:managed_labs'))
        self.assertEqual(admin_labs.status_code, 200)
        self.assertContains(admin_labs, f'{ws_list_url}?laboratory={self.lab_aiml.pk}')
        self.assertContains(admin_labs, f'{req_list_url}?laboratory={self.lab_aiml.pk}')

        self.client.force_login(self.incharge_aiml)
        ic_dash = self.client.get(reverse('core:lab_incharge_dashboard'))
        self.assertEqual(ic_dash.status_code, 200)
        self.assertContains(ic_dash, ws_list_url)
        self.assertContains(ic_dash, req_list_url)
        self.assertContains(ic_dash, 'Low Stock Alerts')
        self.assertContains(ic_dash, 'Artificial Intelligence &amp; Machine Learning')

        incharge_no_dept = User.objects.create_user(
            username='core_ic_nodept',
            email='core_ic_nodept@college.edu',
            university_id='STF-SC-NONE',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            department=None,
            must_change_password=False,
        )
        self.client.force_login(incharge_no_dept)
        ic_no_dept_dash = self.client.get(reverse('core:lab_incharge_dashboard'))
        self.assertEqual(ic_no_dept_dash.status_code, 200)
        self.assertContains(ic_no_dept_dash, 'Department Not Assigned')
        self.assertNotContains(ic_no_dept_dash, 'Dept. of Artificial Intelligence &amp; Machine Learning')

        self.client.force_login(self.incharge_aiml)

        ic_labs = self.client.get(reverse('departments:managed_labs'))
        self.assertContains(ic_labs, f'{ws_list_url}?laboratory={self.lab_aiml.pk}')
        self.assertContains(ic_labs, f'{req_list_url}?laboratory={self.lab_aiml.pk}')
        self.assertNotContains(ic_labs, str(self.lab_cse.pk))

        self.client.force_login(self.faculty_aiml)
        fac_dash = self.client.get(reverse('core:faculty_dashboard'))
        self.assertEqual(fac_dash.status_code, 200)
        self.assertContains(fac_dash, ws_list_url)
        self.assertContains(fac_dash, req_list_url)
        self.assertNotContains(fac_dash, reverse('workstations:workstation_create'))
        self.assertNotContains(fac_dash, reverse('workstations:requirement_create'))
        self.assertNotContains(fac_dash, 'Your account is not assigned to a department')

        self.client.force_login(self.student)
        stu_dash = self.client.get(reverse('core:student_dashboard'))
        self.assertEqual(stu_dash.status_code, 200)
        self.assertNotContains(stu_dash, ws_list_url)
        self.assertNotContains(stu_dash, req_list_url)

    def test_faculty_with_department_sees_only_own_department_dashboard_data(self):
        self.client.force_login(self.faculty_aiml)
        aiml_resp = self.client.get(reverse('core:faculty_dashboard'))
        self.assertEqual(aiml_resp.status_code, 200)
        self.assertEqual([lab.pk for lab in aiml_resp.context['department_labs']], [self.lab_aiml.pk])
        self.assertEqual(aiml_resp.context['department_labs_count'], 1)
        self.assertEqual(aiml_resp.context['open_complaints_count'], 1)
        self.assertEqual(aiml_resp.context['total_complaints_count'], 4)
        self.assertContains(aiml_resp, self.aiml_open.ticket_number)
        self.assertNotContains(aiml_resp, self.cse_open.ticket_number)
        self.assertNotContains(aiml_resp, self.lab_cse.name)

        self.client.force_login(self.faculty_cse)
        cse_resp = self.client.get(reverse('core:faculty_dashboard'))
        self.assertEqual(cse_resp.status_code, 200)
        self.assertEqual([lab.pk for lab in cse_resp.context['department_labs']], [self.lab_cse.pk])
        self.assertEqual(cse_resp.context['department_labs_count'], 1)
        self.assertEqual(cse_resp.context['open_complaints_count'], 1)
        self.assertEqual(cse_resp.context['total_complaints_count'], 1)
        self.assertContains(cse_resp, self.cse_open.ticket_number)
        self.assertNotContains(cse_resp, self.aiml_open.ticket_number)
        self.assertNotContains(cse_resp, self.lab_aiml.name)

    def test_dashboards_reuse_terminal_ticket_statuses_for_open_counts(self):
        self.assertEqual(
            set(TERMINAL_TICKET_STATUSES),
            {
                MaintenanceTicket.MaintenanceStatus.RESOLVED,
                MaintenanceTicket.MaintenanceStatus.UNABLE_TO_RESOLVE,
                MaintenanceTicket.MaintenanceStatus.SCRAPPED,
            },
        )

        self.client.force_login(self.student)
        s_resp = self.client.get(reverse('core:student_dashboard'))
        self.assertEqual(s_resp.context['open_complaints_count'], 2)
        self.assertEqual(s_resp.context['resolved_complaints_count'], 1)
        self.assertEqual(s_resp.context['total_complaints_count'], 5)

        self.client.force_login(self.incharge_aiml)
        ic_resp = self.client.get(reverse('core:lab_incharge_dashboard'))
        self.assertEqual(ic_resp.context['open_tickets_count'], 1)

        self.client.force_login(self.admin)
        a_resp = self.client.get(reverse('core:admin_dashboard'))
        self.assertEqual(a_resp.context['open_tickets_count'], 2)
        self.assertEqual(a_resp.context['total_tickets_count'], 5)

    def test_lab_incharge_dashboard_renders_open_tickets_and_protects_privacy(self):
        self.client.force_login(self.incharge_aiml)
        resp = self.client.get(reverse('core:lab_incharge_dashboard'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Open Maintenance Tickets')
        self.assertContains(resp, self.aiml_open.ticket_number)
        self.assertContains(resp, self.aiml_open.title)
        self.assertContains(resp, self.lab_aiml.name)
        self.assertContains(resp, reverse('maintenance:ticket_detail', args=[self.aiml_open.pk]))
        self.assertContains(resp, reverse('maintenance:ticket_list'))
        self.assertContains(resp, 'View All (1)')
        self.assertContains(resp, 'Manage')

        # Terminal tickets and unassigned-lab tickets are excluded
        for excluded in (self.aiml_resolved, self.aiml_unable, self.aiml_scrapped, self.cse_open):
            self.assertNotContains(resp, excluded.ticket_number)
            self.assertNotContains(resp, excluded.title)

        # Reporter USN and email are not exposed on the Lab In-Charge dashboard
        self.assertNotContains(resp, self.student.university_id)
        self.assertNotContains(resp, self.student.email)

    def test_lab_incharge_dashboard_open_tickets_empty_state(self):
        incharge_empty = User.objects.create_user(
            username='core_sc_ic_empty',
            email='core_sc_ic_empty@college.edu',
            university_id='STF-SC-EMPTY',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            department=self.dept_cse,
            must_change_password=False,
        )
        self.client.force_login(incharge_empty)
        resp = self.client.get(reverse('core:lab_incharge_dashboard'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Open Maintenance Tickets')
        self.assertContains(resp, 'View All (0)')
        self.assertContains(resp, 'No open maintenance tickets for your assigned laboratories.')

    def _create_lab_resources_and_cse_incharge(self):
        category, _ = ResourceCategory.objects.get_or_create(
            slug='computer-equipment',
            defaults={'name': 'Computer Equipment'},
        )
        res_aiml = Resource.objects.create(
            name='AIML Workstation',
            asset_tag='BIT-AIML-6B2C1-01',
            category=category,
            laboratory=self.lab_aiml,
            quantity=1,
            available_quantity=1,
            status=Resource.ResourceStatus.AVAILABLE,
            condition=Resource.Condition.GOOD,
            storage_location='Room 721A',
        )
        res_cse = Resource.objects.create(
            name='CSE Workstation',
            asset_tag='BIT-CSE-6B2C1-01',
            category=category,
            laboratory=self.lab_cse,
            quantity=1,
            available_quantity=1,
            status=Resource.ResourceStatus.AVAILABLE,
            condition=Resource.Condition.GOOD,
            storage_location='Room 301',
        )
        incharge_cse = User.objects.create_user(
            username='core_sc_ic_cse',
            email='core_sc_ic_cse@college.edu',
            university_id='STF-SC-CSE',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            department=self.dept_cse,
            must_change_password=False,
        )
        self.lab_cse.in_charge = incharge_cse
        self.lab_cse.save(update_fields=['in_charge'])
        return res_aiml, res_cse, incharge_cse

    def test_mismatched_lab_and_resource_ticket_follows_effective_laboratory(self):
        _res_aiml, res_cse, incharge_cse = self._create_lab_resources_and_cse_incharge()
        MaintenanceTicket.objects.bulk_create([
            MaintenanceTicket(
                ticket_number='MNT-6B2C1-MIS',
                laboratory=self.lab_aiml,
                resource=res_cse,
                category=MaintenanceTicket.ProblemCategory.DESKTOP,
                reported_by=self.student,
                title='Mismatched Lab/Resource Dashboard Ticket',
                description='Direct lab is AIML; resource belongs to CSE.',
                status=MaintenanceTicket.MaintenanceStatus.OPEN,
            ),
        ])

        # AIML faculty sees and counts the mismatched row (direct laboratory takes precedence)
        self.client.force_login(self.faculty_aiml)
        aiml_fac_resp = self.client.get(reverse('core:faculty_dashboard'))
        self.assertEqual(aiml_fac_resp.status_code, 200)
        self.assertEqual(aiml_fac_resp.context['open_complaints_count'], 2)
        self.assertEqual(aiml_fac_resp.context['total_complaints_count'], 5)
        self.assertContains(aiml_fac_resp, 'MNT-6B2C1-MIS')

        # CSE faculty must NOT see or count the mismatched row
        self.client.force_login(self.faculty_cse)
        cse_fac_resp = self.client.get(reverse('core:faculty_dashboard'))
        self.assertEqual(cse_fac_resp.status_code, 200)
        self.assertEqual(cse_fac_resp.context['open_complaints_count'], 1)
        self.assertEqual(cse_fac_resp.context['total_complaints_count'], 1)
        self.assertNotContains(cse_fac_resp, 'MNT-6B2C1-MIS')

        # AIML in-charge sees and counts the mismatched row
        self.client.force_login(self.incharge_aiml)
        aiml_ic_resp = self.client.get(reverse('core:lab_incharge_dashboard'))
        self.assertEqual(aiml_ic_resp.status_code, 200)
        self.assertEqual(aiml_ic_resp.context['open_tickets_count'], 2)
        self.assertContains(aiml_ic_resp, 'MNT-6B2C1-MIS')

        # CSE in-charge must NOT see or count the mismatched row
        self.client.force_login(incharge_cse)
        cse_ic_resp = self.client.get(reverse('core:lab_incharge_dashboard'))
        self.assertEqual(cse_ic_resp.status_code, 200)
        self.assertEqual(cse_ic_resp.context['open_tickets_count'], 1)
        self.assertNotContains(cse_ic_resp, 'MNT-6B2C1-MIS')

    def test_resource_only_ticket_renders_resource_laboratory_without_n_plus_one(self):
        res_aiml, _res_cse, _incharge_cse = self._create_lab_resources_and_cse_incharge()

        def _bulk_add_resource_only(ticket_number, title):
            MaintenanceTicket.objects.bulk_create([
                MaintenanceTicket(
                    ticket_number=ticket_number,
                    laboratory=None,
                    resource=res_aiml,
                    category=MaintenanceTicket.ProblemCategory.DESKTOP,
                    reported_by=self.student,
                    title=title,
                    description='Direct laboratory is NULL; derived from resource.',
                    status=MaintenanceTicket.MaintenanceStatus.OPEN,
                ),
            ])

        _bulk_add_resource_only('MNT-6B2C1-RO1', 'Resource Only Ticket 1')

        # Verify fallback rendering and baseline query counts with 1 resource-only ticket
        targets = [
            (self.student, reverse('core:student_dashboard')),
            (self.faculty_aiml, reverse('core:faculty_dashboard')),
            (self.incharge_aiml, reverse('core:lab_incharge_dashboard')),
            (self.faculty_aiml, reverse('maintenance:faculty_reports')),
            (self.student, reverse('maintenance:student_list')),
        ]
        baseline_queries = {}
        for user, url in targets:
            self.client.force_login(user)
            with CaptureQueriesContext(connection) as ctx:
                resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, 'MNT-6B2C1-RO1')
            self.assertContains(resp, self.lab_aiml.name)
            row_start = resp.content.decode().find('MNT-6B2C1-RO1')
            row_end = resp.content.decode().find('</tr>', row_start)
            self.assertIn(self.lab_aiml.name, resp.content.decode()[row_start:row_end])
            baseline_queries[url] = len(ctx)

        # Verify counts on dashboards and faculty reports
        self.client.force_login(self.faculty_aiml)
        fac_dash = self.client.get(reverse('core:faculty_dashboard'))
        self.assertEqual(fac_dash.context['open_complaints_count'], 2)
        self.assertEqual(fac_dash.context['total_complaints_count'], 5)
        fac_reports = self.client.get(reverse('maintenance:faculty_reports'))
        self.assertEqual(fac_reports.context['department_labs'][0].open_tickets_count, 2)

        self.client.force_login(self.incharge_aiml)
        ic_dash = self.client.get(reverse('core:lab_incharge_dashboard'))
        self.assertEqual(ic_dash.context['open_tickets_count'], 2)

        # Add 2 more resource-only tickets and verify query counts do NOT grow (no N+1)
        _bulk_add_resource_only('MNT-6B2C1-RO2', 'Resource Only Ticket 2')
        _bulk_add_resource_only('MNT-6B2C1-RO3', 'Resource Only Ticket 3')
        for user, url in targets:
            self.client.force_login(user)
            with CaptureQueriesContext(connection) as ctx:
                resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(len(ctx), baseline_queries[url], msg=f'Query count grew for {url}')

    def test_student_dashboard_workstation_fallback_and_privacy(self):
        category, _ = ResourceCategory.objects.get_or_create(
            slug='computer-equipment',
            defaults={'name': 'Computer Equipment'},
        )
        desktop_aiml = Resource.objects.create(
            name='Student Dash Desktop',
            asset_tag='BIT-AIML-SD-01',
            category=category,
            laboratory=self.lab_aiml,
            quantity=2,
            available_quantity=2,
            status=Resource.ResourceStatus.AVAILABLE,
            condition=Resource.Condition.GOOD,
            storage_location='Room 721A',
        )
        ws_aiml = Workstation.objects.create(
            laboratory=self.lab_aiml,
            resource=desktop_aiml,
            code='WS-SD-01',
            hostname='ws-sd-01.secret.local',
            ip_address='10.72.9.101',
            seat_location='Row 1 Seat 1',
            status=Workstation.OperationalStatus.OPERATIONAL,
        )

        # Existing student dashboard behavior renders pre-existing complaints cleanly
        self.client.force_login(self.student)
        dash_url = reverse('core:student_dashboard')
        baseline_resp = self.client.get(dash_url)
        self.assertEqual(baseline_resp.status_code, 200)
        baseline_html = baseline_resp.content.decode()
        row_start = baseline_html.find(self.aiml_open.ticket_number)
        self.assertNotEqual(row_start, -1)
        row_end = baseline_html.find('</tr>', row_start)
        self.assertIn(self.lab_aiml.name, baseline_html[row_start:row_end])

        # DB constraint chk_mnt_lab_or_resource_req forbids both laboratory=None and resource=None
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                MaintenanceTicket.objects.bulk_create([
                    MaintenanceTicket(
                        ticket_number='MNT-SD-WS-BOTH-NULL',
                        laboratory=None,
                        resource=None,
                        workstation=ws_aiml,
                        category=MaintenanceTicket.ProblemCategory.DESKTOP,
                        reported_by=self.student,
                        title='Both Null Workstation Ticket',
                        description='Blocked by chk_mnt_lab_or_resource_req.',
                        status=MaintenanceTicket.MaintenanceStatus.OPEN,
                    )
                ])

        # ORM workstation-only create populates laboratory & resource automatically
        orm_ws_ticket = MaintenanceTicket.objects.create(
            workstation=ws_aiml,
            category=MaintenanceTicket.ProblemCategory.DESKTOP,
            reported_by=self.student,
            title='ORM Workstation Ticket',
            description='Workstation monitor flicker.',
            status=MaintenanceTicket.MaintenanceStatus.OPEN,
        )
        self.assertEqual(orm_ws_ticket.laboratory_id, self.lab_aiml.pk)
        self.assertEqual(orm_ws_ticket.resource_id, desktop_aiml.pk)

        # Null-laboratory workstation row (resource set as required by chk_mnt_lab_or_resource_req)
        MaintenanceTicket.objects.bulk_create([
            MaintenanceTicket(
                ticket_number='MNT-SD-WS-NULLLAB',
                laboratory=None,
                resource=desktop_aiml,
                workstation=ws_aiml,
                category=MaintenanceTicket.ProblemCategory.KEYBOARD_MOUSE,
                reported_by=self.student,
                title='Null Lab Workstation Ticket',
                description='Keyboard issue on workstation.',
                status=MaintenanceTicket.MaintenanceStatus.OPEN,
            )
        ])

        # Student dashboard displays workstation tickets with lab name without exposing sensitive fields
        resp = self.client.get(dash_url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['total_complaints_count'], 7)
        self.assertEqual(resp.context['open_complaints_count'], 4)
        html = resp.content.decode()
        for ticket_num in (orm_ws_ticket.ticket_number, 'MNT-SD-WS-NULLLAB'):
            row_start = html.find(ticket_num)
            self.assertNotEqual(row_start, -1, msg=f'Missing {ticket_num} in student dashboard')
            row_end = html.find('</tr>', row_start)
            self.assertIn(self.lab_aiml.name, html[row_start:row_end])

        for secret in (ws_aiml.hostname, str(ws_aiml.ip_address), desktop_aiml.asset_tag):
            self.assertNotIn(secret, html)

        # Directly exercise the defensive {% elif item.workstation %} branch (laboratory=None, resource=None)
        ws_only_render = MaintenanceTicket(
            ticket_number='MNT-SD-WS-DEF',
            laboratory=None,
            resource=None,
            workstation=ws_aiml,
            category=MaintenanceTicket.ProblemCategory.DESKTOP,
            reported_by=self.student,
            title='Defensive Workstation Only Render',
            description='Tests elif item.workstation template branch.',
            status=MaintenanceTicket.MaintenanceStatus.OPEN,
        )
        no_lab_render = MaintenanceTicket(
            ticket_number='MNT-SD-NONE-DEF',
            laboratory=None,
            resource=None,
            workstation=None,
            category=MaintenanceTicket.ProblemCategory.OTHER_FACILITIES,
            reported_by=self.student,
            title='Defensive No Lab Fallback',
            description='Tests else em-dash fallback.',
            status=MaintenanceTicket.MaintenanceStatus.OPEN,
        )
        rf = RequestFactory()
        req = rf.get(dash_url)
        req.user = self.student
        rendered = render_to_string(
            'dashboards/student_dashboard.html',
            {
                'user': self.student,
                'recent_complaints': [ws_only_render, no_lab_render],
                'total_complaints_count': 2,
                'open_complaints_count': 2,
                'resolved_complaints_count': 0,
                'recent_reservations': [],
                'reservations_count': 0,
                'available_resources_count': 2,
            },
            request=req,
        )
        ws_row_start = rendered.find('MNT-SD-WS-DEF')
        ws_row_end = rendered.find('</tr>', ws_row_start)
        self.assertIn(self.lab_aiml.name, rendered[ws_row_start:ws_row_end])
        none_row_start = rendered.find('MNT-SD-NONE-DEF')
        none_row_end = rendered.find('</tr>', none_row_start)
        self.assertIn('—', rendered[none_row_start:none_row_end])
        for secret in (ws_aiml.hostname, str(ws_aiml.ip_address), desktop_aiml.asset_tag):
            self.assertNotIn(secret, rendered)


class InstitutionalContextAndSettingsTests(TestCase):
    def test_institutional_context_omits_unused_labs_query_and_preserves_branding(self):
        aiml = Department.objects.create(
            name='Artificial Intelligence & Machine Learning',
            code='AIML',
        )
        req = RequestFactory().get('/')

        with CaptureQueriesContext(connection) as q_baseline:
            ctx = institutional_context(req)
        self.assertEqual(len(q_baseline), 1)
        self.assertEqual(ctx['institution_name'], 'Bangalore Institute of Technology')
        self.assertEqual(ctx['institution_short'], 'BIT')
        self.assertEqual(ctx['portal_department'], aiml)
        self.assertNotIn('portal_department_labs', ctx)

        # Adding active/inactive laboratories must not trigger extra queries in context processor
        Laboratory.objects.create(
            department=aiml,
            name='Lab One',
            code='AIML-CTX-1',
            building='Main',
            room_number='701',
            is_active=True,
        )
        Laboratory.objects.create(
            department=aiml,
            name='Lab Two',
            code='AIML-CTX-2',
            building='Main',
            room_number='702',
            is_active=False,
        )
        with CaptureQueriesContext(connection) as q_with_labs:
            ctx_after = institutional_context(req)
        self.assertEqual(len(q_with_labs), 1)
        self.assertEqual(ctx_after['portal_department'], aiml)

        # Falls back cleanly when AIML does not exist without querying Laboratory
        aiml.delete()
        Department.objects.create(name='Computer Science', code='CSE')
        with CaptureQueriesContext(connection) as q_fallback:
            ctx_fallback = institutional_context(req)
        self.assertEqual(len(q_fallback), 2)
        self.assertEqual(ctx_fallback['portal_department'].code, 'CSE')
        self.assertNotIn('portal_department_labs', ctx_fallback)

    def test_production_settings_validation_and_env_controls(self):
        # DEBUG safely defaults to False when unset
        self.assertFalse(project_settings.resolve_debug({}))
        self.assertTrue(project_settings.resolve_debug({'DEBUG': 'True'}))
        self.assertFalse(project_settings.resolve_debug({'DEBUG': 'False'}))
        with self.assertRaises(ImproperlyConfigured):
            project_settings.resolve_debug({'DEBUG': 'maybe'})

        # Missing, blank, short (< 50), low-diversity, or placeholder SECRET_KEY fails closed when DEBUG=False
        for bad_secret in (
            None,
            '',
            '   ',
            'short-secret',
            'A1b!c2D@e3F#g4H$i5J%k6L^m7N&o8P*q9R0s1T',
            'x' * 50,
            'abab' * 13,
            'insecure-development-secret-key-change-in-production',
            'dev-insecure-secret-key-with-extra-entropy-123456789012',
            'ChAnGe-Me-to-a-secure-random-secret-key-in-production-1234',
            'replace-with-random-key-1234567890abcdefghijklmnopqrstuvwxyz',
            'django-insecure-temporary-value-1234567890123456789012345678',
        ):
            env = {} if bad_secret is None else {'SECRET_KEY': bad_secret}
            with self.assertRaises(ImproperlyConfigured):
                project_settings.resolve_secret_key(env, debug=False, running_tests=False)

        strong_secret = '9kP!mZ2#qL7@vR4$wX8^nB3&cF6*hJ1%tY5+dG0~pS9_uK4=mN'
        self.assertGreaterEqual(len(strong_secret), 50)
        self.assertGreaterEqual(len(set(strong_secret)), 5)
        self.assertEqual(
            project_settings.resolve_secret_key(
                {'SECRET_KEY': strong_secret},
                debug=False,
                running_tests=False,
            ),
            strong_secret,
        )

        # Missing or unsafe wildcard ALLOWED_HOSTS fails closed when DEBUG=False
        for bad_hosts in (
            {},
            {'ALLOWED_HOSTS': ''},
            {'ALLOWED_HOSTS': '*'},
            {'ALLOWED_HOSTS': '*.bit.edu.in'},
            {'ALLOWED_HOSTS': '.'},
            {'ALLOWED_HOSTS': 'drlms.edu,*'},
        ):
            with self.assertRaises(ImproperlyConfigured):
                project_settings.resolve_allowed_hosts(bad_hosts, debug=False, running_tests=False)

        # Unsafe wildcard ALLOWED_HOSTS is also rejected during test execution
        for bad_test_hosts in ('*', '*.bit.edu.in', '.', 'localhost,*'):
            with self.assertRaises(ImproperlyConfigured):
                project_settings.resolve_allowed_hosts(
                    {'ALLOWED_HOSTS': bad_test_hosts},
                    debug=False,
                    running_tests=True,
                )

        self.assertEqual(
            project_settings.resolve_allowed_hosts(
                {'ALLOWED_HOSTS': 'drlms.bit.edu.in, .lab.bit.edu.in, 10.10.1.5'},
                debug=False,
                running_tests=False,
            ),
            ['drlms.bit.edu.in', '.lab.bit.edu.in', '10.10.1.5'],
        )

        # Django test runner keeps testserver/localhost available even under production ALLOWED_HOSTS
        test_hosts = project_settings.resolve_allowed_hosts(
            {'ALLOWED_HOSTS': 'drlms.bit.edu.in'},
            debug=False,
            running_tests=True,
        )
        self.assertIn('drlms.bit.edu.in', test_hosts)
        self.assertIn('testserver', test_hosts)

        # CSRF trusted origins parsing and scheme validation
        self.assertEqual(
            project_settings.resolve_csrf_trusted_origins(
                {'CSRF_TRUSTED_ORIGINS': 'https://drlms.bit.edu.in, https://*.bit.edu.in:8443'}
            ),
            ['https://drlms.bit.edu.in', 'https://*.bit.edu.in:8443'],
        )
        for bad_origin in (
            'drlms.bit.edu.in',
            'ftp://drlms.bit.edu.in',
            'https://',
            'https://drlms.bit.edu.in/',
            'https://drlms.bit.edu.in/app',
            'https://drlms.bit.edu.in?q=1',
        ):
            with self.assertRaises(ImproperlyConfigured):
                project_settings.resolve_csrf_trusted_origins({'CSRF_TRUSTED_ORIGINS': bad_origin})

        # HTTPS, conservative HSTS subdomain default, proxy headers, and validation
        prod_sec = project_settings.resolve_security_settings({}, debug=False, running_tests=False)
        self.assertTrue(prod_sec['SECURE_SSL_REDIRECT'])
        self.assertTrue(prod_sec['SESSION_COOKIE_SECURE'])
        self.assertTrue(prod_sec['CSRF_COOKIE_SECURE'])
        self.assertEqual(prod_sec['SECURE_HSTS_SECONDS'], 31536000)
        self.assertFalse(prod_sec['SECURE_HSTS_INCLUDE_SUBDOMAINS'])
        self.assertFalse(prod_sec['SECURE_HSTS_PRELOAD'])
        self.assertIsNone(prod_sec['SECURE_PROXY_SSL_HEADER'])

        proxy_sec = project_settings.resolve_security_settings(
            {
                'USE_X_FORWARDED_PROTO': 'True',
                'USE_X_FORWARDED_HOST': 'True',
                'SECURE_HSTS_INCLUDE_SUBDOMAINS': 'True',
                'SECURE_HSTS_PRELOAD': 'True',
                'SECURE_SSL_REDIRECT': 'False',
            },
            debug=False,
            running_tests=False,
        )
        self.assertEqual(proxy_sec['SECURE_PROXY_SSL_HEADER'], ('HTTP_X_FORWARDED_PROTO', 'https'))
        self.assertTrue(proxy_sec['USE_X_FORWARDED_HOST'])
        self.assertTrue(proxy_sec['SECURE_HSTS_INCLUDE_SUBDOMAINS'])
        self.assertTrue(proxy_sec['SECURE_HSTS_PRELOAD'])
        self.assertFalse(proxy_sec['SECURE_SSL_REDIRECT'])

        for bad_hsts in ('-1', '-3600', 'not-an-int'):
            with self.assertRaises(ImproperlyConfigured):
                project_settings.resolve_security_settings(
                    {'SECURE_HSTS_SECONDS': bad_hsts},
                    debug=False,
                    running_tests=False,
                )
            with self.assertRaises(ImproperlyConfigured):
                project_settings.resolve_security_settings(
                    {'SECURE_HSTS_SECONDS': bad_hsts},
                    debug=False,
                    running_tests=True,
                )

        # Test runner keeps HTTP client calls working even when production HTTPS flags are set in env
        test_sec = project_settings.resolve_security_settings(
            {
                'SECURE_SSL_REDIRECT': 'True',
                'SESSION_COOKIE_SECURE': 'True',
                'CSRF_COOKIE_SECURE': 'True',
                'SECURE_HSTS_SECONDS': '31536000',
                'SECURE_HSTS_INCLUDE_SUBDOMAINS': 'True',
            },
            debug=False,
            running_tests=True,
        )
        self.assertFalse(test_sec['SECURE_SSL_REDIRECT'])
        self.assertFalse(test_sec['SESSION_COOKIE_SECURE'])
        self.assertFalse(test_sec['CSRF_COOKIE_SECURE'])
        self.assertEqual(test_sec['SECURE_HSTS_SECONDS'], 0)
        self.assertFalse(test_sec['SECURE_HSTS_INCLUDE_SUBDOMAINS'])

        # Path overrides align with shared deployment directories without changing defaults
        self.assertEqual(
            project_settings.resolve_path_setting('STATIC_ROOT', project_settings.BASE_DIR / 'staticfiles', {}),
            project_settings.BASE_DIR / 'staticfiles',
        )
        self.assertEqual(
            project_settings.resolve_path_setting(
                'MEDIA_ROOT',
                project_settings.BASE_DIR / 'media',
                {'MEDIA_ROOT': '/opt/drlms/shared/media'},
            ),
            Path('/opt/drlms/shared/media'),
        )

        # Logging validation, auto-created writable parent directory, and fallback on unusable LOG_FILE
        console_log = project_settings.resolve_logging_config({})
        self.assertIn('console', console_log['handlers'])
        self.assertNotIn('file', console_log['handlers'])

        with self.assertRaises(ImproperlyConfigured):
            project_settings.resolve_logging_config({'DJANGO_LOG_LEVEL': 'VERBOSE'})

        with tempfile.TemporaryDirectory() as tmpdir:
            missing_parent_log = Path(tmpdir) / 'nested_logs' / 'drlms.log'
            file_log = project_settings.resolve_logging_config(
                {'LOG_FILE': str(missing_parent_log), 'DJANGO_LOG_LEVEL': 'warning'}
            )
            self.assertTrue(missing_parent_log.parent.is_dir())
            self.assertIn('file', file_log['handlers'])
            self.assertEqual(file_log['handlers']['file']['filename'], str(missing_parent_log))
            self.assertEqual(file_log['loggers']['apps']['level'], 'WARNING')

            blocker = Path(tmpdir) / 'blocker_file'
            blocker.write_text('not a directory', encoding='utf-8')
            unusable_log = blocker / 'sub' / 'drlms.log'
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter('always')
                fallback_log = project_settings.resolve_logging_config({'LOG_FILE': str(unusable_log)})
            self.assertNotIn('file', fallback_log['handlers'])
            self.assertEqual(fallback_log['handlers'].keys(), {'console'})
            self.assertTrue(any('LOG_FILE' in str(item.message) for item in caught))

    def test_test_mode_detection_dotenv_isolation_and_prod_subprocess_startup(self):
        # Legitimate Django test commands including leading management options
        for argv in (
            ['manage.py', 'test'],
            ['/opt/drlms/current/manage.py', '--settings=drlms_project.settings', 'test'],
            ['manage.py', '--settings', 'drlms_project.settings', '-v', '2', 'test', 'apps.core'],
            ['/opt/drlms/venv/lib/python3.12/site-packages/django/__main__.py', 'test'],
        ):
            self.assertTrue(project_settings.is_running_django_tests(argv), msg=f'Expected True for {argv}')

        # Non-Django entrypoints or non-test management commands must NOT activate test mode
        for argv in (
            [],
            ['manage.py'],
            ['manage.py', 'check', '--deploy'],
            ['manage.py', 'runserver', 'test'],
            ['/opt/drlms/venv/bin/gunicorn', 'test'],
            ['gunicorn', 'drlms_project.wsgi:application', 'test'],
            ['scripts/worker.py', 'test'],
            ['-c', 'test'],
        ):
            self.assertFalse(project_settings.is_running_django_tests(argv), msg=f'Expected False for {argv}')

        # Stray BASE_DIR / .env must not load under production env or non-Django server entrypoints
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            (base / '.env').write_text('DEBUG=True\n', encoding='utf-8')

            self.assertIsNone(
                project_settings.load_project_env(
                    base,
                    env={},
                    argv=['/opt/drlms/venv/bin/gunicorn', 'drlms_project.wsgi:application'],
                )
            )
            self.assertIsNone(
                project_settings.load_project_env(
                    base,
                    env={'DJANGO_ENV': 'production'},
                    argv=['manage.py', 'check'],
                )
            )
            with self.assertRaises(ImproperlyConfigured):
                project_settings.load_project_env(
                    base,
                    env={'ENV_FILE': str(base / 'missing.env')},
                    argv=['manage.py', 'check'],
                )

            probe_env = {}
            old_debug = os.environ.get('DEBUG')
            try:
                os.environ.pop('DEBUG', None)
                loaded = project_settings.load_project_env(base, env=probe_env, argv=['manage.py', 'runserver'])
                self.assertEqual(loaded, base / '.env')
            finally:
                if old_debug is None:
                    os.environ.pop('DEBUG', None)
                else:
                    os.environ['DEBUG'] = old_debug

        # Real subprocess startup checks verify fail-closed import without relying on RUNNING_TESTS
        strong_secret = '9kP!mZ2#qL7@vR4$wX8^nB3&cF6*hJ1%tY5+dG0~pS9_uK4=mN'
        base_sub_env = {
            'PATH': os.environ.get('PATH', ''),
            'PYTHONPATH': str(project_settings.BASE_DIR),
        }

        def _import_settings(extra_env, extra_argv=()):
            env = {**base_sub_env, **extra_env}
            return subprocess.run(
                [
                    sys.executable,
                    '-c',
                    (
                        'import drlms_project.settings as s; '
                        'print(s.DEBUG, s.SESSION_COOKIE_SECURE, s.SECURE_HSTS_INCLUDE_SUBDOMAINS)'
                    ),
                    *extra_argv,
                ],
                cwd=str(project_settings.BASE_DIR),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )

        # Even inside BASE_DIR (where dev .env may exist), importing without manage.py ignores .env & fails closed
        no_env_res = _import_settings({'DJANGO_ENV': 'production'})
        self.assertNotEqual(no_env_res.returncode, 0)
        self.assertIn('ImproperlyConfigured', no_env_res.stderr)

        non_cli_res = _import_settings({})
        self.assertNotEqual(non_cli_res.returncode, 0)
        self.assertIn('ImproperlyConfigured', non_cli_res.stderr)

        # Arbitrary argv[1]='test' under -c cannot bypass production SECRET_KEY checks
        bypass_attempt = _import_settings({'DEBUG': 'False'}, extra_argv=('test',))
        self.assertNotEqual(bypass_attempt.returncode, 0)
        self.assertIn('ImproperlyConfigured', bypass_attempt.stderr)

        bad_prod_cases = [
            {'DEBUG': 'False', 'SECRET_KEY': 'too-short', 'ALLOWED_HOSTS': 'drlms.bit.edu.in'},
            {'DEBUG': 'False', 'SECRET_KEY': 'x' * 50, 'ALLOWED_HOSTS': 'drlms.bit.edu.in'},
            {'DEBUG': 'False', 'SECRET_KEY': strong_secret, 'ALLOWED_HOSTS': '*'},
            {
                'DEBUG': 'False',
                'SECRET_KEY': strong_secret,
                'ALLOWED_HOSTS': 'drlms.bit.edu.in',
                'CSRF_TRUSTED_ORIGINS': 'drlms.bit.edu.in',
            },
            {
                'DEBUG': 'False',
                'SECRET_KEY': strong_secret,
                'ALLOWED_HOSTS': 'drlms.bit.edu.in',
                'SECURE_HSTS_SECONDS': '-5',
            },
            {
                'DEBUG': 'False',
                'SECRET_KEY': strong_secret,
                'ALLOWED_HOSTS': 'drlms.bit.edu.in',
                'DJANGO_LOG_LEVEL': 'TRACE',
            },
        ]
        for env_case in bad_prod_cases:
            res = _import_settings(env_case)
            self.assertNotEqual(res.returncode, 0, msg=f'Expected failure for {env_case}')
            self.assertIn('ImproperlyConfigured', res.stderr)

        valid_prod = _import_settings({
            'DJANGO_ENV': 'production',
            'DEBUG': 'False',
            'SECRET_KEY': strong_secret,
            'ALLOWED_HOSTS': 'drlms.bit.edu.in',
            'CSRF_TRUSTED_ORIGINS': 'https://drlms.bit.edu.in',
        })
        self.assertEqual(valid_prod.returncode, 0, msg=valid_prod.stderr)
        self.assertEqual(valid_prod.stdout.strip(), 'False True False')


class StudentDashboardAvailabilitySummaryTests(TestCase):
    def setUp(self):
        from apps.departments.models import Department, Laboratory
        from apps.inventory.models import Resource, ResourceCategory
        from apps.users.models import User

        self.dept = Department.objects.create(name='AI & ML', code='AIML')
        self.lab_active = Laboratory.objects.create(
            department=self.dept,
            name='Active Lab',
            code='AIML-721A',
            building='Main',
            room_number='721A',
            is_active=True,
        )
        self.lab_inactive = Laboratory.objects.create(
            department=self.dept,
            name='Inactive Lab',
            code='AIML-721B',
            building='Main',
            room_number='721B',
            is_active=False,
        )
        self.cat = ResourceCategory.objects.create(
            name='Computer Equipment',
            slug='computer-equipment',
            is_consumable=False,
        )
        self.student = User.objects.create_user(
            username='dash_student',
            email='dash_student@college.edu',
            university_id='DASH-STU-01',
            password='Password123!',
            role=User.Role.STUDENT,
            department=self.dept,
            must_change_password=False,
        )
        # 3 available, 2 unavailable in active lab
        Resource.objects.create(
            asset_tag='TAG-DASH-1',
            name='Desktop Group A',
            category=self.cat,
            laboratory=self.lab_active,
            quantity=5,
            available_quantity=3,
            status=Resource.ResourceStatus.AVAILABLE,
            storage_location='Rack 1',
        )
        # 4 in maintenance (unavailable)
        Resource.objects.create(
            asset_tag='TAG-DASH-2',
            name='Desktop Group B',
            category=self.cat,
            laboratory=self.lab_active,
            quantity=4,
            available_quantity=0,
            status=Resource.ResourceStatus.IN_MAINTENANCE,
            storage_location='Rack 2',
        )
        # 2 in inactive lab (unavailable to students)
        Resource.objects.create(
            asset_tag='TAG-DASH-3',
            name='Desktop Group C',
            category=self.cat,
            laboratory=self.lab_inactive,
            quantity=2,
            available_quantity=2,
            status=Resource.ResourceStatus.AVAILABLE,
            storage_location='Rack 3',
        )

    def test_student_dashboard_displays_matching_available_and_not_available_counts(self):
        self.client.force_login(self.student)
        dash = self.client.get(reverse('core:student_dashboard'))
        self.assertEqual(dash.status_code, 200)
        self.assertEqual(dash.context['available_resources_count'], 3)
        self.assertEqual(dash.context['unavailable_resources_count'], 8)
        self.assertContains(dash, 'Available Assets')
        self.assertContains(dash, 'Not Available Assets')
        self.assertContains(dash, 'badge bg-success badge-status')
        self.assertContains(dash, 'badge bg-danger badge-status')
        self.assertNotContains(dash, 'TAG-DASH-1')

        # Matches Inventory Catalog totals
        cat_resp = self.client.get(reverse('inventory:resource_list'))
        self.assertEqual(cat_resp.status_code, 200)
        self.assertEqual(cat_resp.context['available_physical_units'], 3)
        self.assertEqual(cat_resp.context['total_physical_units'], 11)


class StudentDashboardSoftwareGuidanceTests(TestCase):
    def setUp(self):
        from apps.departments.models import Department
        from apps.users.models import User

        self.dept = Department.objects.create(name='AI & ML', code='AIML')
        self.student = User.objects.create_user(
            username='guide_student',
            email='guide_student@college.edu',
            university_id='GUIDE-STU-01',
            password='Password123!',
            role=User.Role.STUDENT,
            department=self.dept,
            must_change_password=False,
        )
        self.faculty = User.objects.create_user(
            username='guide_faculty',
            email='guide_faculty@college.edu',
            university_id='GUIDE-FAC-01',
            password='Password123!',
            role=User.Role.FACULTY,
            department=self.dept,
            must_change_password=False,
        )
        self.incharge = User.objects.create_user(
            username='guide_incharge',
            email='guide_incharge@college.edu',
            university_id='GUIDE-LAB-01',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            department=self.dept,
            must_change_password=False,
        )
        self.admin = User.objects.create_user(
            username='guide_admin',
            email='guide_admin@college.edu',
            university_id='GUIDE-ADM-01',
            password='Password123!',
            role=User.Role.ADMIN,
            department=self.dept,
            must_change_password=False,
        )

    def test_video_file_exists_and_student_dashboard_renders_guidance(self):
        from django.conf import settings

        video_file = settings.BASE_DIR / 'static' / 'videos' / 'jupyter-notebook-installation.mp4'
        self.assertTrue(video_file.is_file())
        self.assertGreater(video_file.stat().st_size, 0)

        self.client.force_login(self.student)
        resp = self.client.get(reverse('core:student_dashboard'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Guidance to Install Software')
        self.assertContains(resp, 'Jupyter Notebook Installation')
        self.assertContains(resp, 'Watch this demonstration to learn how to install Jupyter Notebook.')
        self.assertContains(resp, 'videos/jupyter-notebook-installation.mp4')
        self.assertContains(resp, '<video ')
        self.assertContains(resp, 'controls')
        self.assertNotContains(resp, 'autoplay')

    def test_other_portals_do_not_show_student_software_guidance(self):
        for actor, url_name in (
            (self.faculty, 'core:faculty_dashboard'),
            (self.incharge, 'core:lab_incharge_dashboard'),
            (self.admin, 'core:admin_dashboard'),
        ):
            self.client.force_login(actor)
            resp = self.client.get(reverse(url_name))
            self.assertEqual(resp.status_code, 200)
            self.assertNotContains(resp, 'Guidance to Install Software')
            self.assertNotContains(resp, 'jupyter-notebook-installation.mp4')
