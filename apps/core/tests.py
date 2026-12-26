from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.departments.models import Department, Laboratory
from apps.inventory.models import Resource, ResourceCategory
from apps.maintenance.models import MaintenanceTicket
from apps.maintenance.services import TERMINAL_TICKET_STATUSES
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
        self.assertEqual(list(resp.context['department_labs']), [])
        self.assertEqual(resp.context['department_labs_count'], 0)
        self.assertEqual(list(resp.context['relevant_complaints']), [])
        self.assertEqual(resp.context['open_complaints_count'], 0)
        self.assertEqual(resp.context['total_complaints_count'], 0)
        self.assertNotContains(resp, self.lab_aiml.name)
        self.assertNotContains(resp, self.aiml_open.ticket_number)
        self.assertNotContains(resp, self.cse_open.ticket_number)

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
