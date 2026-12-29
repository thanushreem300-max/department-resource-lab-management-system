from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError
from django.test import TestCase
from django.urls import reverse

from apps.core.models import AuditLog
from apps.departments.models import Department
from apps.facilities.models import (
    DepartmentFacilityRequest,
    DepartmentFacilityRequestHistory,
)
from apps.facilities.services import (
    add_facility_admin_remarks,
    create_facility_request,
    transition_facility_request,
)
from apps.inventory.models import Resource, ResourceCategory
from apps.users.models import User


class DepartmentFacilitiesManagementTests(TestCase):
    def setUp(self):
        self.dept_aiml = Department.objects.create(
            name='Artificial Intelligence & Machine Learning',
            code='AIML',
        )
        self.dept_cse = Department.objects.create(
            name='Computer Science & Engineering',
            code='CSE',
        )
        self.student = User.objects.create_user(
            username='fac_test_student',
            email='fac_student@college.edu',
            university_id='FAC-STU-01',
            password='Password123!',
            role=User.Role.STUDENT,
            department=self.dept_aiml,
            must_change_password=False,
        )
        self.faculty = User.objects.create_user(
            username='fac_test_faculty',
            email='fac_faculty@college.edu',
            university_id='FAC-FAC-01',
            password='Password123!',
            role=User.Role.FACULTY,
            department=self.dept_aiml,
            must_change_password=False,
        )
        self.incharge = User.objects.create_user(
            username='fac_test_incharge',
            email='fac_incharge@college.edu',
            university_id='FAC-LAB-01',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            department=self.dept_aiml,
            must_change_password=False,
        )
        self.admin_aiml = User.objects.create_user(
            username='fac_test_admin',
            email='fac_admin@college.edu',
            university_id='FAC-ADM-01',
            password='Password123!',
            role=User.Role.ADMIN,
            department=self.dept_aiml,
            must_change_password=False,
        )
        self.admin_cse = User.objects.create_user(
            username='fac_test_admin_cse',
            email='fac_admin_cse@college.edu',
            university_id='FAC-ADM-02',
            password='Password123!',
            role=User.Role.ADMIN,
            department=self.dept_cse,
            must_change_password=False,
        )

    def test_cleaning_essentials_strictly_excluded(self):
        forbidden = ('cleaning', 'dustbin', 'tissue', 'handwash', 'mop', 'sanitiz')
        for val, label in DepartmentFacilityRequest.Category.choices:
            combined = f'{val} {label}'.lower()
            for term in forbidden:
                self.assertNotIn(term, combined)

    def test_quantity_gte_1_enforced_by_service_and_db_constraint(self):
        with self.assertRaises(ValidationError):
            create_facility_request(
                actor=self.faculty,
                category=DepartmentFacilityRequest.Category.FURNITURE,
                item_name='Ergonomic Chair',
                quantity=0,
                location_type=DepartmentFacilityRequest.LocationType.STAFFROOM,
                reason='Broken chair replacement',
            )
        with self.assertRaises(IntegrityError):
            DepartmentFacilityRequest.objects.create(
                department=self.dept_aiml,
                requested_by=self.faculty,
                category=DepartmentFacilityRequest.Category.FURNITURE,
                item_name='Ergonomic Chair',
                quantity=0,
                location_type=DepartmentFacilityRequest.LocationType.STAFFROOM,
                reason='Direct DB check',
            )

    def test_faculty_and_lab_incharge_can_submit_and_view_own_requests_only(self):
        self.client.force_login(self.faculty)
        resp = self.client.post(
            reverse('facilities:request_create'),
            {
                'category': DepartmentFacilityRequest.Category.FURNITURE,
                'item_name': 'Faculty Staffroom Chairs',
                'quantity': 4,
                'location_type': DepartmentFacilityRequest.LocationType.STAFFROOM,
                'location_detail': 'Staffroom 1',
                'reason': 'Additional seating for new faculty',
            },
        )
        self.assertEqual(resp.status_code, 302)
        fac_req = DepartmentFacilityRequest.objects.get(item_name='Faculty Staffroom Chairs')
        self.assertEqual(fac_req.status, DepartmentFacilityRequest.Status.PENDING)
        self.assertEqual(fac_req.department, self.dept_aiml)

        # Lab In-Charge submits their own request
        self.client.force_login(self.incharge)
        resp2 = self.client.post(
            reverse('facilities:request_create'),
            {
                'category': DepartmentFacilityRequest.Category.ELECTRICAL_FACILITIES,
                'item_name': 'Heavy Duty Extension Boards',
                'quantity': 3,
                'location_type': DepartmentFacilityRequest.LocationType.OTHER,
                'location_detail': 'Department Seminar Hall',
                'reason': 'Projector and laptop power distribution',
            },
        )
        self.assertEqual(resp2.status_code, 302)
        lab_req = DepartmentFacilityRequest.objects.get(item_name='Heavy Duty Extension Boards')

        # Requester isolation: Lab In-Charge cannot view Faculty's request
        self.assertEqual(
            self.client.get(reverse('facilities:request_detail', args=[fac_req.pk])).status_code,
            404,
        )
        # Lab In-Charge can view own request
        own_resp = self.client.get(reverse('facilities:request_detail', args=[lab_req.pk]))
        self.assertEqual(own_resp.status_code, 200)
        self.assertContains(own_resp, 'Heavy Duty Extension Boards')

        # Faculty requester dashboard shows only Faculty's request
        self.client.force_login(self.faculty)
        dash = self.client.get(reverse('facilities:requester_dashboard'))
        self.assertEqual(dash.status_code, 200)
        self.assertContains(dash, 'Faculty Staffroom Chairs')
        self.assertNotContains(dash, 'Heavy Duty Extension Boards')

    def test_students_and_unauthorized_direct_urls_blocked(self):
        req = create_facility_request(
            actor=self.faculty,
            category=DepartmentFacilityRequest.Category.STATIONERY,
            item_name='Whiteboard Markers',
            quantity=10,
            location_type=DepartmentFacilityRequest.LocationType.CLASSROOM,
            reason='Semester lectures',
        )

        # Student denied across all facilities routes
        self.client.force_login(self.student)
        for url in (
            reverse('facilities:requester_dashboard'),
            reverse('facilities:request_create'),
            reverse('facilities:admin_dashboard'),
            reverse('facilities:request_detail', args=[req.pk]),
        ):
            self.assertEqual(self.client.get(url).status_code, 403)

        # Faculty & Lab In-Charge denied Admin dashboard and Admin action POSTs
        for actor in (self.faculty, self.incharge):
            self.client.force_login(actor)
            self.assertEqual(self.client.get(reverse('facilities:admin_dashboard')).status_code, 403)
            self.assertEqual(self.client.post(reverse('facilities:request_approve', args=[req.pk])).status_code, 403)
            self.assertEqual(
                self.client.post(reverse('facilities:request_reject', args=[req.pk]), {'rejection_reason': 'No'}).status_code,
                403,
            )

        # Department isolation: CSE Admin cannot see or manage AIML request
        self.client.force_login(self.admin_cse)
        self.assertEqual(self.client.get(reverse('facilities:request_detail', args=[req.pk])).status_code, 404)
        with self.assertRaises(PermissionDenied):
            transition_facility_request(
                actor=self.admin_cse,
                request_id=req.pk,
                target_status=DepartmentFacilityRequest.Status.APPROVED,
            )

    def test_admin_workflow_transitions_remarks_history_and_audit_logs(self):
        req = create_facility_request(
            actor=self.faculty,
            category=DepartmentFacilityRequest.Category.WATER_FACILITIES,
            item_name='Water Purifier Servicing',
            quantity=1,
            location_type=DepartmentFacilityRequest.LocationType.DEPARTMENT_OFFICE,
            reason='Annual filter replacement due',
        )

        self.client.force_login(self.admin_aiml)
        admin_dash = self.client.get(reverse('facilities:admin_dashboard'))
        self.assertEqual(admin_dash.status_code, 200)
        self.assertContains(admin_dash, 'Water Purifier Servicing')

        # Invalid transition PENDING -> FULFILLED prevented
        with self.assertRaises(ValidationError):
            transition_facility_request(
                actor=self.admin_aiml,
                request_id=req.pk,
                target_status=DepartmentFacilityRequest.Status.FULFILLED,
            )

        # Approve
        self.client.post(
            reverse('facilities:request_approve', args=[req.pk]),
            {'admin_remarks': 'Approved for vendor visit.'},
        )
        req.refresh_from_db()
        self.assertEqual(req.status, DepartmentFacilityRequest.Status.APPROVED)

        # Add remarks
        add_facility_admin_remarks(
            actor=self.admin_aiml,
            request_id=req.pk,
            admin_remarks='Vendor scheduled for Friday.',
        )

        # Move to In Progress
        self.client.post(
            reverse('facilities:request_in_progress', args=[req.pk]),
            {'admin_remarks': 'Technician on site.'},
        )
        req.refresh_from_db()
        self.assertEqual(req.status, DepartmentFacilityRequest.Status.IN_PROGRESS)

        # Mark Fulfilled
        self.client.post(
            reverse('facilities:request_fulfill', args=[req.pk]),
            {'admin_remarks': 'Filters replaced and water tested.'},
        )
        req.refresh_from_db()
        self.assertEqual(req.status, DepartmentFacilityRequest.Status.FULFILLED)
        self.assertIsNotNone(req.fulfilled_at)

        # Cannot transition from terminal FULFILLED
        with self.assertRaises(ValidationError):
            transition_facility_request(
                actor=self.admin_aiml,
                request_id=req.pk,
                target_status=DepartmentFacilityRequest.Status.IN_PROGRESS,
            )

        # Complete history & audit logs recorded
        history = list(req.history_entries.values_list('to_status', flat=True))
        self.assertEqual(history, ['PENDING', 'APPROVED', 'APPROVED', 'IN_PROGRESS', 'FULFILLED'])
        self.assertGreaterEqual(
            AuditLog.objects.filter(target_model='DepartmentFacilityRequest', target_object_id=str(req.pk)).count(),
            5,
        )

        # Does not touch inventory models
        self.assertEqual(Resource.objects.count(), 0)
        self.assertEqual(ResourceCategory.objects.count(), 0)

    def test_admin_reject_requires_reason(self):
        req = create_facility_request(
            actor=self.incharge,
            category=DepartmentFacilityRequest.Category.OTHER_ESSENTIALS,
            item_name='Wall Clock',
            quantity=2,
            location_type=DepartmentFacilityRequest.LocationType.CLASSROOM,
            reason='Replace non-working clocks',
        )
        with self.assertRaises(ValidationError):
            transition_facility_request(
                actor=self.admin_aiml,
                request_id=req.pk,
                target_status=DepartmentFacilityRequest.Status.REJECTED,
                rejection_reason='   ',
            )

        self.client.force_login(self.admin_aiml)
        self.client.post(
            reverse('facilities:request_reject', args=[req.pk]),
            {'rejection_reason': 'Already stocked in department store.'},
        )
        req.refresh_from_db()
        self.assertEqual(req.status, DepartmentFacilityRequest.Status.REJECTED)
        self.assertEqual(req.rejection_reason, 'Already stocked in department store.')
