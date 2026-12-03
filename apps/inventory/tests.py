from django.core.management import call_command
from django.db.models import Sum
from django.test import TestCase
from django.urls import reverse

from apps.departments.models import Laboratory
from apps.inventory.models import InstalledSoftware, Resource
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
