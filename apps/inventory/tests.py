from decimal import Decimal
import datetime

from django.contrib import admin
from django.core.management import call_command
from django.db.models import Sum
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.db import connection
from django.urls import reverse

from apps.departments.models import Department, Laboratory
from apps.inventory.models import (
    ConsumableDisbursement,
    ConsumableItem,
    InstalledSoftware,
    Resource,
    ResourceCategory,
)
from apps.users.models import User


class InventoryCatalogAndSeedTests(TestCase):
    def setUp(self):
        call_command('seed_aiml_inventory')
        self.lab_a = Laboratory.objects.get(room_number='721A')
        self.lab_b = Laboratory.objects.get(room_number='721B')
        self.student = User.objects.create_user(
            username='inv_student',
            email='inv_student@college.edu',
            university_id='1BI22AI050',
            password='Password123!',
            role=User.Role.STUDENT,
            must_change_password=False,
        )
        self.faculty = User.objects.create_user(
            username='inv_faculty',
            email='inv_faculty@college.edu',
            university_id='FAC-INV-01',
            password='Password123!',
            role=User.Role.FACULTY,
            must_change_password=False,
        )
        self.incharge = User.objects.create_user(
            username='inv_incharge',
            email='inv_incharge@college.edu',
            university_id='STF-INV-01',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            must_change_password=False,
        )
        self.lab_a.in_charge = self.incharge
        self.lab_a.save(update_fields=['in_charge'])

        self.admin = User.objects.create_user(
            username='inv_admin',
            email='inv_admin@college.edu',
            university_id='ADM-INV-01',
            password='Password123!',
            role=User.Role.ADMIN,
            must_change_password=False,
        )

    def test_confirmed_desktop_and_physical_inventory_counts(self):
        desktops_721a = (
            Resource.objects.filter(laboratory__room_number='721A', name='Desktop Computer')
            .aggregate(total=Sum('quantity'))['total']
            or 0
        )
        desktops_721b = (
            Resource.objects.filter(laboratory__room_number='721B', name='Desktop Computer')
            .aggregate(total=Sum('quantity'))['total']
            or 0
        )
        self.assertEqual(desktops_721a, 41)
        self.assertEqual(desktops_721b, 27)
        self.assertEqual(desktops_721a + desktops_721b, 68)
        self.assertEqual(Resource.objects.aggregate(total=Sum('quantity'))['total'], 174)
        self.assertFalse(Resource.objects.filter(name__icontains='Arduino').exists())
        self.assertFalse(Resource.objects.filter(name__icontains='Raspberry').exists())

    def test_installed_software_does_not_increase_physical_asset_count(self):
        InstalledSoftware.objects.create(
            laboratory=self.lab_a,
            name='Python',
            version='3.12',
            license_type='Open Source',
        )
        self.client.force_login(self.admin)
        dash_resp = self.client.get(reverse('core:admin_dashboard'))
        self.assertEqual(dash_resp.status_code, 200)
        self.assertEqual(dash_resp.context['total_resources_count'], 174)

        catalog_resp = self.client.get(reverse('inventory:resource_list'))
        self.assertEqual(catalog_resp.status_code, 200)
        self.assertContains(catalog_resp, 'Python')
        self.assertEqual(catalog_resp.context['total_physical_units'], 174)

    def test_catalog_access_and_inventory_management_rbac(self):
        res_a = Resource.objects.get(asset_tag='BIT-AIML-721A-01')
        res_b = Resource.objects.get(asset_tag='BIT-AIML-721B-01')

        # Student can browse catalog without borrowing links, cannot edit inventory
        self.client.force_login(self.student)
        cat_student = self.client.get(reverse('inventory:resource_list'))
        self.assertEqual(cat_student.status_code, 200)
        self.assertContains(cat_student, 'Desktop Computer')
        self.assertNotContains(cat_student, 'Request Resource')
        self.assertEqual(self.client.get(reverse('inventory:resource_manage', args=[res_a.pk])).status_code, 403)

        # Faculty cannot modify inventory
        self.client.force_login(self.faculty)
        self.assertEqual(self.client.get(reverse('inventory:resource_manage', args=[res_a.pk])).status_code, 403)

        # Lab In-Charge can manage assigned lab_a inventory, forbidden on lab_b
        self.client.force_login(self.incharge)
        self.assertEqual(self.client.get(reverse('inventory:resource_manage', args=[res_a.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('inventory:resource_manage', args=[res_b.pk])).status_code, 403)

        # Admin can manage all labs
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse('inventory:resource_manage', args=[res_b.pk])).status_code, 200)

    def test_confirmed_installed_software_seeded_idempotently(self):
        # Running seed_aiml_inventory again must not duplicate software or change physical counts
        call_command('seed_aiml_inventory')

        self.assertEqual(InstalledSoftware.objects.count(), 17)
        self.assertEqual(InstalledSoftware.objects.filter(laboratory=self.lab_a).count(), 8)
        self.assertEqual(InstalledSoftware.objects.filter(laboratory=self.lab_b).count(), 9)
        self.assertEqual(Resource.objects.count(), 26)
        self.assertEqual(Resource.objects.aggregate(total=Sum('quantity'))['total'], 174)

        self.assertTrue(
            InstalledSoftware.objects.filter(
                laboratory=self.lab_a,
                name='Fedora',
                version='',
                notes='C/C++ and CG package',
            ).exists()
        )
        self.assertTrue(
            InstalledSoftware.objects.filter(
                laboratory=self.lab_b,
                name='Oracle',
                version='10G',
            ).exists()
        )
        self.assertTrue(
            InstalledSoftware.objects.filter(
                laboratory=self.lab_b,
                name='PSpice',
                version='',
            ).exists()
        )
        self.assertTrue(
            InstalledSoftware.objects.filter(
                laboratory=self.lab_b,
                name='Keil',
                version='',
            ).exists()
        )
        self.assertFalse(
            InstalledSoftware.objects.exclude(license_type='').exists()
        )

    def test_software_licensing_is_hidden_from_non_admin_roles(self):
        InstalledSoftware.objects.create(
            laboratory=self.lab_a,
            name='MATLAB',
            version='R2024a',
            license_type='Campus Volume',
            notes='Numerical computing suite',
        )

        # Student, Faculty, and Lab In-Charge must never receive licensing info in HTML, context, or admin routes
        for non_admin_user in (self.student, self.faculty, self.incharge):
            self.client.force_login(non_admin_user)
            for query in ('', f'?laboratory={self.lab_a.pk}', '?q=MATLAB'):
                response = self.client.get(reverse('inventory:resource_list') + query)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'MATLAB')
                self.assertContains(response, 'R2024a')
                self.assertContains(response, 'Numerical computing suite')
                self.assertNotContains(response, 'License Type')
                self.assertNotContains(response, 'Campus Volume')
                self.assertFalse(response.context['can_view_software_licensing'])
                sw_list = response.context['installed_software_list']
                expected_count = 9 if f'laboratory={self.lab_a.pk}' in query else 18
                self.assertEqual(len(sw_list), expected_count)
                for sw_entry in sw_list:
                    self.assertNotIn('license_type', sw_entry)

            admin_list_resp = self.client.get('/admin/inventory/installedsoftware/')
            self.assertIn(admin_list_resp.status_code, (302, 403))
            if admin_list_resp.status_code == 302:
                self.assertIn('/admin/login/', admin_list_resp['Location'])

        # Authorized Admin can still inspect licensing information
        self.client.force_login(self.admin)
        admin_catalog_resp = self.client.get(reverse('inventory:resource_list'))
        self.assertEqual(admin_catalog_resp.status_code, 200)
        self.assertTrue(admin_catalog_resp.context['can_view_software_licensing'])
        self.assertContains(admin_catalog_resp, 'License Type')
        self.assertContains(admin_catalog_resp, 'Campus Volume')
        matlab_entry = next(
            sw for sw in admin_catalog_resp.context['installed_software_list'] if sw['name'] == 'MATLAB'
        )
        self.assertEqual(matlab_entry['license_type'], 'Campus Volume')


class StudentCategoryInventoryTests(TestCase):
    """Tests for Student category-based catalog, category detail cards, privacy, and efficiency."""

    def setUp(self):
        call_command('seed_aiml_inventory')
        self.dept = Department.objects.get(code='AIML')
        self.lab_a = Laboratory.objects.get(room_number='721A')
        self.lab_b = Laboratory.objects.get(room_number='721B')
        self.cat_computers = ResourceCategory.objects.get(slug='computer-equipment')
        self.cat_electronics = ResourceCategory.objects.get(slug='electronics-embedded-equipment')
        self.consumable_cat = ResourceCategory.objects.create(
            name='Lab Consumables',
            slug='lab-consumables',
            description='Consumable supplies',
            is_consumable=True,
        )

        self.student = User.objects.create_user(
            username='cat_student',
            email='cat_student@college.edu',
            university_id='1BI22AI701',
            password='Password123!',
            role=User.Role.STUDENT,
            department=self.dept,
            must_change_password=False,
        )
        self.faculty = User.objects.create_user(
            username='cat_faculty',
            email='cat_faculty@college.edu',
            university_id='FAC-CAT-01',
            password='Password123!',
            role=User.Role.FACULTY,
            department=self.dept,
            must_change_password=False,
        )
        self.incharge = User.objects.create_user(
            username='cat_incharge',
            email='cat_incharge@college.edu',
            university_id='STF-CAT-01',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            department=self.dept,
            must_change_password=False,
        )
        self.admin = User.objects.create_user(
            username='cat_admin',
            email='cat_admin@college.edu',
            university_id='ADM-CAT-01',
            password='Password123!',
            role=User.Role.ADMIN,
            department=self.dept,
            must_change_password=False,
        )

        # Attach sensitive admin-only fields to verify they never leak to Students.
        self.sensitive_res = Resource.objects.get(asset_tag='BIT-AIML-721A-01')
        self.sensitive_res.serial_number = 'SN-SECRET-998877'
        self.sensitive_res.purchase_cost = Decimal('123456.78')
        self.sensitive_res.purchase_date = datetime.date(2024, 1, 15)
        self.sensitive_res.warranty_expiry = datetime.date(2027, 1, 15)
        self.sensitive_res.storage_location = 'Locked Cabinet Z-9'
        self.sensitive_res.save()

    def test_student_catalog_category_landing_privacy_and_collapsed_software(self):
        InstalledSoftware.objects.create(
            laboratory=self.lab_a,
            name='MATLAB',
            version='R2024a',
            license_type='Campus Volume',
            notes='Lab numerical suite',
        )
        self.client.force_login(self.student)
        resp = self.client.get(reverse('inventory:resource_list'))
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, 'inventory/student_catalog.html')

        self.assertFalse(resp.context['is_student_filtered'])
        self.assertEqual(resp.context['resource_cards'], [])
        summaries = resp.context['category_summaries']
        self.assertEqual(len(summaries), 6)
        self.assertEqual(sum(c['record_count'] for c in summaries), 26)
        self.assertEqual(sum(c['total_units'] for c in summaries), 174)
        self.assertEqual(sum(c['available_units'] for c in summaries), 174)
        self.assertEqual(resp.context['categories_count'], 6)
        self.assertEqual(resp.context['total_physical_units'], 174)
        self.assertEqual(resp.context['available_physical_units'], 174)

        # Software accordion stays collapsed by default with zero licensing data.
        self.assertContains(resp, 'id="installedSoftwareCollapse"')
        self.assertContains(resp, 'accordion-collapse collapse')
        self.assertNotContains(resp, 'accordion-collapse collapse show')
        self.assertNotContains(resp, 'License Type')
        self.assertNotContains(resp, 'Campus Volume')

        # Sensitive operational/financial fields are hidden from Students.
        for secret in (
            'BIT-AIML-721A-01',
            'SN-SECRET-998877',
            '123456.78',
            'Locked Cabinet Z-9',
            'Request Resource',
            '/manage/',
        ):
            self.assertNotContains(resp, secret)

    def test_student_catalog_filters_search_and_malformed_uuid_handling(self):
        self.client.force_login(self.student)
        url = reverse('inventory:resource_list')

        # Lab filter keeps category card mode and excludes categories absent from Lab A.
        lab_a_resp = self.client.get(url, {'laboratory': str(self.lab_a.pk)})
        self.assertEqual(lab_a_resp.status_code, 200)
        self.assertFalse(lab_a_resp.context['is_student_filtered'])
        lab_a_slugs = {c['slug'] for c in lab_a_resp.context['category_summaries']}
        self.assertIn('computer-equipment', lab_a_slugs)
        self.assertNotIn('electronics-embedded-equipment', lab_a_slugs)
        self.assertNotIn('printers-peripherals', lab_a_slugs)

        # Keyword search switches to paginated resource cards.
        search_resp = self.client.get(url, {'q': 'Oscilloscope'})
        self.assertEqual(search_resp.status_code, 200)
        self.assertTrue(search_resp.context['is_student_filtered'])
        self.assertEqual(len(search_resp.context['resource_cards']), 1)
        self.assertEqual(search_resp.context['resource_cards'][0]['name'], 'Oscilloscope')

        # Students cannot probe internal asset tags via search.
        tag_probe = self.client.get(url, {'q': 'BIT-AIML-721A-01'})
        self.assertEqual(tag_probe.status_code, 200)
        self.assertEqual(tag_probe.context['resource_cards'], [])

        # Category slug filter works cleanly.
        slug_resp = self.client.get(url, {'category': 'computer-equipment'})
        self.assertEqual(slug_resp.status_code, 200)
        self.assertTrue(slug_resp.context['is_student_filtered'])
        self.assertEqual(slug_resp.context['total_physical_units'], 68)

        # Malformed UUID and unknown category fail safely (HTTP 200, no 500).
        bad_lab = self.client.get(url, {'laboratory': 'not-a-uuid'})
        self.assertEqual(bad_lab.status_code, 200)
        self.assertTrue(bad_lab.context['invalid_laboratory'])
        self.assertEqual(bad_lab.context['category_summaries'], [])

        bad_cat = self.client.get(url, {'category': 'does-not-exist'})
        self.assertEqual(bad_cat.status_code, 200)
        self.assertEqual(bad_cat.context['resource_cards'], [])

    def test_category_detail_cards_filters_pagination_and_404s(self):
        # Add 10 extra electronics items (total 20 in category -> 2 pages at 12/page).
        for idx in range(1, 11):
            Resource.objects.create(
                name=f'Sensor Module {idx:02d}',
                asset_tag=f'BIT-TEST-EL-{idx:02d}',
                category=self.cat_electronics,
                laboratory=self.lab_b,
                brand='TestBrand',
                model_number=f'TM-{idx:02d}',
                specifications={'summary': f'Test spec {idx}'},
                quantity=2,
                available_quantity=2 if idx % 2 == 0 else 0,
                status=Resource.ResourceStatus.AVAILABLE if idx % 2 == 0 else Resource.ResourceStatus.IN_MAINTENANCE,
                condition=Resource.Condition.GOOD,
                storage_location='Hidden Shelf',
            )

        self.client.force_login(self.student)
        detail_url = reverse('inventory:category_detail', args=['electronics-embedded-equipment'])

        # Page 1 shows 12 cards; totals aggregate all 20 records.
        p1 = self.client.get(detail_url)
        self.assertEqual(p1.status_code, 200)
        self.assertTemplateUsed(p1, 'inventory/category_detail.html')
        self.assertTrue(p1.context['is_paginated'])
        self.assertEqual(len(p1.context['resource_cards']), 12)
        self.assertEqual(p1.context['matching_records_count'], 20)
        self.assertNotContains(p1, 'BIT-TEST-EL-01')
        self.assertNotContains(p1, 'Hidden Shelf')

        # Page 2 shows remaining 8 cards and preserves active query parameters.
        filtered_p1 = self.client.get(
            detail_url,
            {'laboratory': str(self.lab_b.pk), 'availability': 'available', 'q': 'Sensor'},
        )
        self.assertEqual(filtered_p1.status_code, 200)
        self.assertEqual(filtered_p1.context['matching_records_count'], 5)

        unavail_resp = self.client.get(detail_url, {'availability': 'unavailable'})
        self.assertEqual(unavail_resp.status_code, 200)
        self.assertEqual(unavail_resp.context['matching_records_count'], 5)

        # Pagination link preserves query parameters when > 12 match.
        p1_with_lab = self.client.get(detail_url, {'laboratory': str(self.lab_b.pk)})
        self.assertContains(p1_with_lab, f'page=2&amp;laboratory={self.lab_b.pk}')
        p2 = self.client.get(detail_url, {'page': 2, 'laboratory': str(self.lab_b.pk)})
        self.assertEqual(p2.status_code, 200)
        self.assertEqual(len(p2.context['resource_cards']), 8)

        # Malformed laboratory UUID returns HTTP 200 safely.
        bad_lab = self.client.get(detail_url, {'laboratory': 'invalid-uuid'})
        self.assertEqual(bad_lab.status_code, 200)
        self.assertTrue(bad_lab.context['invalid_laboratory'])
        self.assertEqual(bad_lab.context['resource_cards'], [])

        # Unknown and consumable category slugs return 404.
        self.assertEqual(
            self.client.get(reverse('inventory:category_detail', args=['nonexistent-cat'])).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(reverse('inventory:category_detail', args=[self.consumable_cat.slug])).status_code,
            404,
        )

    def test_inactive_laboratory_excluded_from_available_unit_counts(self):
        inactive_lab = Laboratory.objects.create(
            department=self.dept,
            name='Closed Lab',
            code='AIML-LAB-CLOSED',
            building='Block Z',
            room_number='999',
            seating_capacity=10,
            total_workstations=10,
            is_active=False,
        )
        Resource.objects.create(
            name='Stored Desktop',
            asset_tag='BIT-CLOSED-01',
            category=self.cat_computers,
            laboratory=inactive_lab,
            quantity=10,
            available_quantity=10,
            status=Resource.ResourceStatus.AVAILABLE,
            condition=Resource.Condition.GOOD,
            storage_location='Room 999',
        )

        self.client.force_login(self.student)
        landing = self.client.get(reverse('inventory:resource_list'))
        self.assertEqual(landing.status_code, 200)
        self.assertEqual(landing.context['total_physical_units'], 184)
        self.assertEqual(landing.context['available_physical_units'], 174)

        comp_cat = next(c for c in landing.context['category_summaries'] if c['slug'] == 'computer-equipment')
        self.assertEqual(comp_cat['total_units'], 78)
        self.assertEqual(comp_cat['available_units'], 68)
        self.assertContains(landing, 'Closed Lab (999)')
        self.assertContains(landing, 'badge bg-secondary ms-1">Inactive</span>')

        detail = self.client.get(reverse('inventory:category_detail', args=['computer-equipment']))
        self.assertEqual(detail.context['total_physical_units'], 78)
        self.assertEqual(detail.context['available_physical_units'], 68)
        closed_card = next(c for c in detail.context['resource_cards'] if c['name'] == 'Stored Desktop')
        self.assertFalse(closed_card['is_available'])
        self.assertEqual(closed_card['available_quantity'], 0)
        self.assertEqual(closed_card['status_label'], 'Lab Inactive')

    def test_active_lab_zero_available_quantity_displays_unavailable_badge(self):
        Resource.objects.create(
            name='Zero-Stock Workstation Batch',
            asset_tag='BIT-ZERO-01',
            category=self.cat_computers,
            laboratory=self.lab_a,
            quantity=5,
            available_quantity=0,
            status=Resource.ResourceStatus.AVAILABLE,
            condition=Resource.Condition.GOOD,
            storage_location='Room 721A',
        )

        self.client.force_login(self.student)
        detail = self.client.get(
            reverse('inventory:category_detail', args=['computer-equipment']),
            {'q': 'Zero-Stock Workstation Batch'},
        )
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(len(detail.context['resource_cards']), 1)
        card = detail.context['resource_cards'][0]
        self.assertFalse(card['is_available'])
        self.assertEqual(card['available_quantity'], 0)
        self.assertEqual(card['total_quantity'], 5)
        self.assertEqual(card['status_label'], 'Unavailable')
        self.assertContains(detail, '<span class="badge bg-danger badge-status flex-shrink-0">Not Available</span>', html=True)
        self.assertNotContains(detail, 'BIT-ZERO-01')

        # Also appears under Currently Unavailable filter (and not Available Only)
        unavail = self.client.get(
            reverse('inventory:category_detail', args=['computer-equipment']),
            {'q': 'Zero-Stock Workstation Batch', 'availability': 'unavailable'},
        )
        self.assertEqual(len(unavail.context['resource_cards']), 1)
        avail = self.client.get(
            reverse('inventory:category_detail', args=['computer-equipment']),
            {'q': 'Zero-Stock Workstation Batch', 'availability': 'available'},
        )
        self.assertEqual(avail.context['resource_cards'], [])

    def test_non_student_roles_and_anonymous_preserved_and_no_n_plus_one(self):
        # Anonymous redirects to login on both catalog and category detail.
        self.assertEqual(self.client.get(reverse('inventory:resource_list')).status_code, 302)
        self.assertEqual(
            self.client.get(reverse('inventory:category_detail', args=['computer-equipment'])).status_code,
            302,
        )

        # Faculty, Lab In-Charge, and Admin keep the existing resource_list.html experience.
        for staff_user in (self.faculty, self.incharge, self.admin):
            self.client.force_login(staff_user)
            resp = self.client.get(reverse('inventory:resource_list'))
            self.assertEqual(resp.status_code, 200)
            self.assertTemplateUsed(resp, 'inventory/resource_list.html')
            self.assertContains(resp, 'BIT-AIML-721A-01')

        # Student category landing query count stays constant when extra resources are added (no N+1).
        self.client.force_login(self.student)
        with CaptureQueriesContext(connection) as q_before:
            self.client.get(reverse('inventory:resource_list'))

        for idx in range(5):
            Resource.objects.create(
                name=f'Extra Device {idx}',
                asset_tag=f'BIT-EXTRA-{idx:02d}',
                category=self.cat_computers,
                laboratory=self.lab_a,
                quantity=1,
                available_quantity=1,
                status=Resource.ResourceStatus.AVAILABLE,
                condition=Resource.Condition.GOOD,
                storage_location='Room 721A',
            )

        with CaptureQueriesContext(connection) as q_after:
            self.client.get(reverse('inventory:resource_list'))

        self.assertEqual(len(q_after), len(q_before))


class InventoryAdminSecurityTests(TestCase):
    def setUp(self):
        self.student = User.objects.create_user(
            username='adminsec_student',
            email='adminsec_student@college.edu',
            university_id='SEC-STU-01',
            password='Password123!',
            role=User.Role.STUDENT,
            must_change_password=False,
        )
        self.faculty = User.objects.create_user(
            username='adminsec_faculty',
            email='adminsec_faculty@college.edu',
            university_id='SEC-FAC-01',
            password='Password123!',
            role=User.Role.FACULTY,
            must_change_password=False,
        )
        self.incharge = User.objects.create_user(
            username='adminsec_incharge',
            email='adminsec_incharge@college.edu',
            university_id='SEC-LAB-01',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            must_change_password=False,
        )
        self.admin_user = User.objects.create_user(
            username='adminsec_admin',
            email='adminsec_admin@college.edu',
            university_id='SEC-ADM-01',
            password='Password123!',
            role=User.Role.ADMIN,
            must_change_password=False,
        )
        self.inactive_admin = User.objects.create_user(
            username='adminsec_inactive',
            email='adminsec_inactive@college.edu',
            university_id='SEC-ADM-02',
            password='Password123!',
            role=User.Role.ADMIN,
            must_change_password=False,
        )
        self.inactive_admin.is_active = False
        self.inactive_admin.save(update_fields=['is_active'])

        self.superuser = User.objects.create_superuser(
            username='adminsec_superuser',
            email='adminsec_superuser@college.edu',
            university_id='SEC-SUP-01',
            password='Password123!',
        )
        self.inactive_superuser = User.objects.create_superuser(
            username='adminsec_inactive_superuser',
            email='adminsec_inactive_superuser@college.edu',
            university_id='SEC-SUP-02',
            password='Password123!',
        )
        self.inactive_superuser.is_active = False
        self.inactive_superuser.save(update_fields=['is_active'])

        self.models = (
            ResourceCategory,
            Resource,
            InstalledSoftware,
            ConsumableItem,
            ConsumableDisbursement,
        )

    def test_only_active_admin_can_access_inventory_admin_permissions(self):
        denied_users = (
            self.student,
            self.faculty,
            self.incharge,
            self.inactive_admin,
        )

        for model in self.models:
            model_admin = admin.site._registry[model]

            for user in denied_users:
                with self.subTest(model=model.__name__, user=user.username):
                    request = type('Request', (), {'user': user})()
                    self.assertFalse(model_admin.has_module_permission(request))
                    self.assertFalse(model_admin.has_view_permission(request))
                    self.assertFalse(model_admin.has_add_permission(request))
                    self.assertFalse(model_admin.has_change_permission(request))
                    self.assertFalse(model_admin.has_delete_permission(request))

    def test_active_admin_has_expected_inventory_admin_permissions(self):
        for model in self.models:
            model_admin = admin.site._registry[model]
            request = type('Request', (), {'user': self.admin_user})()

            with self.subTest(model=model.__name__):
                self.assertTrue(model_admin.has_module_permission(request))
                self.assertTrue(model_admin.has_view_permission(request))

                if model is ConsumableDisbursement:
                    self.assertFalse(model_admin.has_add_permission(request))
                    self.assertFalse(model_admin.has_change_permission(request))
                    self.assertFalse(model_admin.has_delete_permission(request))
                else:
                    self.assertTrue(model_admin.has_add_permission(request))
                    self.assertTrue(model_admin.has_change_permission(request))
                    self.assertTrue(model_admin.has_delete_permission(request))

    def test_direct_inventory_admin_changelists_reject_non_admin_roles(self):
        users = (
            self.student,
            self.faculty,
            self.incharge,
            self.inactive_admin,
        )

        for model in self.models:
            url = reverse(
                f'admin:{model._meta.app_label}_{model._meta.model_name}_changelist'
            )

            for user in users:
                with self.subTest(model=model.__name__, user=user.username):
                    self.client.force_login(user)
                    response = self.client.get(url)
                    self.assertNotEqual(response.status_code, 200)

    def test_active_admin_can_open_inventory_admin_changelists(self):
        self.client.force_login(self.admin_user)

        for model in self.models:
            url = reverse(
                f'admin:{model._meta.app_label}_{model._meta.model_name}_changelist'
            )

            with self.subTest(model=model.__name__):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)

    def test_active_superuser_has_expected_inventory_admin_permissions(self):
        for model in self.models:
            model_admin = admin.site._registry[model]
            request = type('Request', (), {'user': self.superuser})()

            with self.subTest(model=model.__name__):
                self.assertTrue(model_admin.has_module_permission(request))
                self.assertTrue(model_admin.has_view_permission(request))

                if model is ConsumableDisbursement:
                    self.assertFalse(model_admin.has_add_permission(request))
                    self.assertFalse(model_admin.has_change_permission(request))
                    self.assertFalse(model_admin.has_delete_permission(request))
                else:
                    self.assertTrue(model_admin.has_add_permission(request))
                    self.assertTrue(model_admin.has_change_permission(request))
                    self.assertTrue(model_admin.has_delete_permission(request))

    def test_inactive_superuser_is_denied_inventory_admin_permissions(self):
        for model in self.models:
            model_admin = admin.site._registry[model]
            request = type('Request', (), {'user': self.inactive_superuser})()

            with self.subTest(model=model.__name__):
                self.assertFalse(model_admin.has_module_permission(request))
                self.assertFalse(model_admin.has_view_permission(request))
                self.assertFalse(model_admin.has_add_permission(request))
                self.assertFalse(model_admin.has_change_permission(request))
                self.assertFalse(model_admin.has_delete_permission(request))

    def test_active_superuser_can_open_inventory_admin_changelists(self):
        self.client.force_login(self.superuser)

        for model in self.models:
            url = reverse(
                f'admin:{model._meta.app_label}_{model._meta.model_name}_changelist'
            )

            with self.subTest(model=model.__name__):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)

    def test_inactive_superuser_cannot_open_inventory_admin_changelists(self):
        self.client.force_login(self.inactive_superuser)

        for model in self.models:
            url = reverse(
                f'admin:{model._meta.app_label}_{model._meta.model_name}_changelist'
            )

            with self.subTest(model=model.__name__):
                response = self.client.get(url)
                self.assertNotEqual(response.status_code, 200)


class StudentInventoryAvailabilityFilterTests(TestCase):
    def setUp(self):
        self.dept = Department.objects.create(
            name='Artificial Intelligence & Machine Learning',
            code='AIML',
        )
        self.lab_a = Laboratory.objects.create(
            department=self.dept,
            name='John McCarthy Lab',
            code='AIML-721A',
            building='Main',
            room_number='721A',
            is_active=True,
        )
        self.lab_b = Laboratory.objects.create(
            department=self.dept,
            name='A.M. Turing Lab',
            code='AIML-721B',
            building='Main',
            room_number='721B',
            is_active=True,
        )
        self.student = User.objects.create_user(
            username='avail_student',
            email='avail_student@college.edu',
            university_id='AVAIL-STU-01',
            password='Password123!',
            role=User.Role.STUDENT,
            department=self.dept,
            must_change_password=False,
        )
        self.cat_comp = ResourceCategory.objects.create(
            name='Computer Equipment',
            slug='computer-equipment',
            is_consumable=False,
        )
        self.cat_av = ResourceCategory.objects.create(
            name='Audio Visual Equipment',
            slug='audio-visual-equipment',
            is_consumable=False,
        )
        self.res_avail_a = Resource.objects.create(
            asset_tag='TAG-AVAIL-01',
            name='RTX Workstation',
            category=self.cat_comp,
            laboratory=self.lab_a,
            brand='Dell',
            model_number='Precision 7920',
            quantity=5,
            available_quantity=3,
            status=Resource.ResourceStatus.AVAILABLE,
            storage_location='Rack A1',
        )
        self.res_unavail_a = Resource.objects.create(
            asset_tag='TAG-UNAVAIL-01',
            name='Broken Oscilloscope',
            category=self.cat_av,
            laboratory=self.lab_a,
            brand='Tektronix',
            model_number='TBS1052B',
            quantity=2,
            available_quantity=0,
            status=Resource.ResourceStatus.IN_MAINTENANCE,
            storage_location='Rack B2',
        )
        self.res_unavail_b = Resource.objects.create(
            asset_tag='TAG-UNAVAIL-02',
            name='Reserved Projector',
            category=self.cat_av,
            laboratory=self.lab_b,
            brand='Epson',
            model_number='EB-X41',
            quantity=1,
            available_quantity=0,
            status=Resource.ResourceStatus.RESERVED,
            storage_location='Rack C1',
        )
        self.client.force_login(self.student)

    def test_unfiltered_preserves_category_first_catalogue(self):
        resp = self.client.get(reverse('inventory:resource_list'))
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.context['is_student_filtered'])
        self.assertContains(resp, 'Browse by Category')
        self.assertContains(resp, 'Computer Equipment')
        self.assertContains(resp, 'Audio Visual Equipment')

    def test_availability_filters_and_badges_on_student_catalog(self):
        url = reverse('inventory:resource_list')

        # All Resources
        resp_all = self.client.get(url, {'availability': 'all'})
        self.assertEqual(resp_all.status_code, 200)
        self.assertTrue(resp_all.context['is_student_filtered'])
        self.assertContains(resp_all, 'RTX Workstation')
        self.assertContains(resp_all, 'Broken Oscilloscope')
        self.assertContains(resp_all, 'Reserved Projector')
        self.assertContains(resp_all, 'badge bg-success badge-status')
        self.assertContains(resp_all, 'badge bg-danger badge-status')
        self.assertContains(resp_all, 'Not Available')

        # Available only
        resp_avail = self.client.get(url, {'availability': 'available'})
        self.assertContains(resp_avail, 'RTX Workstation')
        self.assertNotContains(resp_avail, 'Broken Oscilloscope')
        self.assertNotContains(resp_avail, 'Reserved Projector')

        # Not Available only
        resp_unavail = self.client.get(url, {'availability': 'unavailable'})
        self.assertNotContains(resp_unavail, 'RTX Workstation')
        self.assertContains(resp_unavail, 'Broken Oscilloscope')
        self.assertContains(resp_unavail, 'Reserved Projector')

    def test_availability_combines_with_search_category_and_lab_filters_and_preserves_privacy(self):
        url = reverse('inventory:resource_list')

        # Combine availability=unavailable + laboratory=lab_a
        resp_lab = self.client.get(url, {'availability': 'unavailable', 'laboratory': str(self.lab_a.pk)})
        self.assertContains(resp_lab, 'Broken Oscilloscope')
        self.assertNotContains(resp_lab, 'Reserved Projector')
        self.assertNotContains(resp_lab, 'RTX Workstation')

        # Combine availability=unavailable + category + search q
        resp_combo = self.client.get(url, {
            'availability': 'unavailable',
            'category': 'audio-visual-equipment',
            'q': 'Projector',
        })
        self.assertContains(resp_combo, 'Reserved Projector')
        self.assertNotContains(resp_combo, 'Broken Oscilloscope')

        # Category detail page also uses Available / Not Available badges
        cat_resp = self.client.get(
            reverse('inventory:category_detail', args=['audio-visual-equipment']),
            {'availability': 'unavailable'},
        )
        self.assertEqual(cat_resp.status_code, 200)
        self.assertContains(cat_resp, 'badge bg-danger badge-status')
        self.assertContains(cat_resp, 'Not Available')

        # Student privacy: asset tags never exposed and cannot be probed via search
        self.assertNotContains(resp_lab, 'TAG-UNAVAIL-01')
        tag_probe = self.client.get(url, {'q': 'TAG-AVAIL-01', 'availability': 'all'})
        self.assertNotContains(tag_probe, 'RTX Workstation')
