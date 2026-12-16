import threading

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import IntegrityError, connections, transaction
from django.db.models import ProtectedError
from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from apps.departments.models import Laboratory
from apps.inventory.models import Resource, ResourceCategory
from apps.users.models import User
from apps.workstations.models import (
    SoftwareRequirement,
    SoftwareVerificationItem,
    Workstation,
    WorkstationVerification,
    normalize_software_key,
    normalize_software_name,
    normalize_whitespace,
)


class WorkstationModelsAndConstraintsTests(TestCase):
    def setUp(self):
        call_command('seed_aiml_inventory')
        self.lab_a = Laboratory.objects.get(room_number='721A')
        self.lab_b = Laboratory.objects.get(room_number='721B')
        self.desktop_cat = ResourceCategory.objects.get(slug='computer-equipment')
        self.consumable_cat = ResourceCategory.objects.create(
            name='Lab Cables',
            slug='lab-cables',
            is_consumable=True,
        )

        # Dedicated small-quantity desktop groups in lab_a & lab_b for boundary capacity tests
        self.small_desktop_a = Resource.objects.create(
            asset_tag='TEST-721A-PC-PAIR',
            name='Desktop Computer',
            category=self.desktop_cat,
            laboratory=self.lab_a,
            brand='Dell',
            model_number='OptiPlex 5090',
            quantity=2,
            available_quantity=2,
            storage_location='Room 721A',
        )
        self.other_desktop_a = Resource.objects.get(asset_tag='BIT-AIML-721A-02')
        self.desktop_b = Resource.objects.get(asset_tag='BIT-AIML-721B-02')
        self.projector_a = Resource.objects.get(asset_tag='BIT-AIML-721A-03')
        self.consumable_res_a = Resource(
            asset_tag='TEST-721A-CONS-01',
            name='Patch Cord',
            category=self.consumable_cat,
            laboratory=self.lab_a,
            quantity=5,
            available_quantity=5,
            storage_location='Room 721A',
        )
        # Save fixture without clean() so we can assert Workstation/SoftwareRequirement reject consumable resources
        self.consumable_res_a.save()

        self.incharge = User.objects.create_user(
            username='ws_incharge',
            email='ws_incharge@college.edu',
            university_id='STF-WS-01',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            must_change_password=False,
        )
        self.lab_a.in_charge = self.incharge
        self.lab_a.save(update_fields=['in_charge'])

        self.admin = User.objects.create_user(
            username='ws_admin',
            email='ws_admin@college.edu',
            university_id='ADM-WS-01',
            password='Password123!',
            role=User.Role.ADMIN,
            must_change_password=False,
        )
        self.student = User.objects.create_user(
            username='ws_student',
            email='ws_student@college.edu',
            university_id='1BI22AI099',
            password='Password123!',
            role=User.Role.STUDENT,
            must_change_password=False,
        )
        self.superuser = User.objects.create_superuser(
            username='ws_superuser',
            email='ws_superuser@college.edu',
            university_id='SUP-WS-01',
            password='Password123!',
        )

    def test_workstation_defaults_to_unknown_status_and_unspecified_os(self):
        ws = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=self.small_desktop_a,
            code='721A-PC-01',
        )
        self.assertEqual(ws.status, Workstation.OperationalStatus.UNKNOWN)
        self.assertEqual(ws.os_family, Workstation.OSFamily.UNSPECIFIED)
        self.assertEqual(ws.hostname, '')
        self.assertIsNone(ws.ip_address)

    def test_case_insensitive_workstation_code_uniqueness_within_lab_and_cross_lab(self):
        Workstation.objects.create(
            laboratory=self.lab_a,
            resource=self.small_desktop_a,
            code='SHARED-PC-01',
        )
        # Same code in a different laboratory is allowed
        Workstation.objects.create(
            laboratory=self.lab_b,
            resource=self.desktop_b,
            code='SHARED-PC-01',
        )
        # Case-insensitive duplicate code in the same laboratory violates DB unique constraint
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Workstation.objects.create(
                    laboratory=self.lab_a,
                    resource=self.other_desktop_a,
                    code='shared-pc-01',
                )

    def test_workstation_objects_create_and_clean_enforce_resource_parity(self):
        # objects.create() rejects Resource from another laboratory
        with self.assertRaises(ValidationError) as ctx:
            Workstation.objects.create(
                laboratory=self.lab_a,
                resource=self.desktop_b,
                code='721A-PC-X1',
            )
        self.assertIn('resource', ctx.exception.message_dict)

        # objects.create() rejects wrong category (Projector)
        with self.assertRaises(ValidationError) as ctx:
            Workstation.objects.create(
                laboratory=self.lab_a,
                resource=self.projector_a,
                code='721A-PC-X2',
            )
        self.assertIn('resource', ctx.exception.message_dict)

        # objects.create() rejects consumable Resource
        with self.assertRaises(ValidationError) as ctx:
            Workstation.objects.create(
                laboratory=self.lab_a,
                resource=self.consumable_res_a,
                code='721A-PC-X3',
            )
        self.assertIn('resource', ctx.exception.message_dict)

        # SoftwareRequirement.objects.create() rejects invalid applicable_resource scope
        with self.assertRaises(ValidationError) as ctx:
            SoftwareRequirement.objects.create(
                laboratory=self.lab_a,
                applicable_resource=self.desktop_b,
                software_name='Anaconda 3',
            )
        self.assertIn('applicable_resource', ctx.exception.message_dict)

        with self.assertRaises(ValidationError) as ctx:
            SoftwareRequirement.objects.create(
                laboratory=self.lab_a,
                applicable_resource=self.projector_a,
                software_name='Projector Utility',
            )
        self.assertIn('applicable_resource', ctx.exception.message_dict)

        with self.assertRaises(ValidationError) as ctx:
            SoftwareRequirement.objects.create(
                laboratory=self.lab_a,
                applicable_resource=self.consumable_res_a,
                software_name='Cable Checker',
            )
        self.assertIn('applicable_resource', ctx.exception.message_dict)

    def test_resource_quantity_capacity_in_save_and_decommissioning_reactivation(self):
        ws1 = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=self.small_desktop_a,
            code='721A-CAP-01',
        )
        ws2 = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=self.small_desktop_a,
            code='721A-CAP-02',
            status=Workstation.OperationalStatus.UNDER_MAINTENANCE,
        )

        # Third active workstation via objects.create() exceeds Resource.quantity=2
        with self.assertRaises(ValidationError) as ctx:
            Workstation.objects.create(
                laboratory=self.lab_a,
                resource=self.small_desktop_a,
                code='721A-CAP-03',
            )
        self.assertIn('resource', ctx.exception.message_dict)

        # Decommissioning ws2 frees a capacity slot without changing Resource.quantity
        ws2.status = Workstation.OperationalStatus.DECOMMISSIONED
        ws2.save()
        self.small_desktop_a.refresh_from_db()
        self.assertEqual(self.small_desktop_a.quantity, 2)
        self.assertEqual(self.small_desktop_a.available_quantity, 2)

        # Replacement workstation now fits within Resource.quantity=2
        ws3 = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=self.small_desktop_a,
            code='721A-CAP-03',
        )
        self.assertEqual(ws3.status, Workstation.OperationalStatus.UNKNOWN)

        # Reactivating decommissioned ws2 while active count == 2 is rejected in save()
        ws2.status = Workstation.OperationalStatus.OPERATIONAL
        with self.assertRaises(ValidationError) as ctx:
            ws2.save()
        self.assertIn('resource', ctx.exception.message_dict)

        # Decommissioning ws1 frees capacity so ws2 can be reactivated cleanly
        ws1.status = Workstation.OperationalStatus.DECOMMISSIONED
        ws1.save()
        ws2.status = Workstation.OperationalStatus.OPERATIONAL
        ws2.save()

    def test_conditional_hostname_uniqueness_across_labs_and_decommission_reuse(self):
        ws1 = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=self.small_desktop_a,
            code='721A-HN-01',
            hostname='',
        )
        ws2 = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=self.small_desktop_a,
            code='721A-HN-02',
            hostname='',
        )
        self.assertEqual(ws1.hostname, '')
        self.assertEqual(ws2.hostname, '')

        ws1.hostname = 'AIML-721A-HOST01'
        ws1.save()

        # Case-insensitive duplicate active hostname in the same lab fails at PostgreSQL level
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Workstation.objects.create(
                    laboratory=self.lab_a,
                    resource=self.other_desktop_a,
                    code='721A-HN-03',
                    hostname='aiml-721a-host01',
                )

        # Same hostname in a different laboratory is allowed
        Workstation.objects.create(
            laboratory=self.lab_b,
            resource=self.desktop_b,
            code='721B-HN-01',
            hostname='AIML-721A-HOST01',
        )

        # After decommissioning ws1, an active workstation in lab_a can reuse the hostname
        ws1.status = Workstation.OperationalStatus.DECOMMISSIONED
        ws1.save()
        replacement = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=self.other_desktop_a,
            code='721A-HN-04',
            hostname='AIML-721A-HOST01',
        )
        self.assertEqual(replacement.hostname, 'AIML-721A-HOST01')

    def test_workstation_identity_locked_after_creation(self):
        ws = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=self.small_desktop_a,
            code='721A-LOCK-01',
        )

        ws.laboratory = self.lab_b
        with self.assertRaises(ValidationError) as ctx:
            ws.save()
        self.assertIn('laboratory', ctx.exception.message_dict)

        ws.refresh_from_db()
        ws.resource = self.other_desktop_a
        with self.assertRaises(ValidationError) as ctx:
            ws.save()
        self.assertIn('resource', ctx.exception.message_dict)

        ws.refresh_from_db()
        ws.status = Workstation.OperationalStatus.OPERATIONAL
        ws.seat_location = 'Row 1 Seat 1'
        ws.save()
        ws.refresh_from_db()
        self.assertEqual(ws.status, Workstation.OperationalStatus.OPERATIONAL)

    def test_active_software_requirement_uniqueness_including_null_resource_and_retirement(self):
        req1 = SoftwareRequirement.objects.create(
            laboratory=self.lab_a,
            applicable_resource=None,
            applicable_os_family=SoftwareRequirement.ApplicableOS.ANY,
            software_name='Anaconda 3',
            expected_version='5.2.0',
        )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                SoftwareRequirement.objects.create(
                    laboratory=self.lab_a,
                    applicable_resource=None,
                    applicable_os_family=SoftwareRequirement.ApplicableOS.ANY,
                    software_name='anaconda 3',
                )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                SoftwareRequirement.objects.create(
                    laboratory=self.lab_a,
                    applicable_resource=self.small_desktop_a,
                    applicable_os_family=SoftwareRequirement.ApplicableOS.LINUX,
                    software_name='ANACONDA 3',
                )

        dup_clean = SoftwareRequirement(
            laboratory=self.lab_a,
            applicable_resource=self.small_desktop_a,
            software_name='  anaconda   3  ',
        )
        with self.assertRaises(ValidationError) as ctx:
            dup_clean.full_clean()
        self.assertIn('software_name', ctx.exception.message_dict)

        SoftwareRequirement.objects.create(
            laboratory=self.lab_b,
            applicable_resource=None,
            software_name='Anaconda 3',
            expected_version='5.2.0',
        )

        req1.is_active = False
        req1.save()
        req_replacement = SoftwareRequirement.objects.create(
            laboratory=self.lab_a,
            applicable_resource=None,
            software_name='Anaconda 3',
            expected_version='2024.10',
        )
        self.assertTrue(req_replacement.is_active)
        self.assertFalse(SoftwareRequirement.objects.get(pk=req1.pk).is_active)

    def test_verification_snapshot_unspecified_os_rejected_by_postgresql_and_clean(self):
        ws = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=self.small_desktop_a,
            code='721A-OS-CHK-01',
        )
        verif_clean = WorkstationVerification(
            workstation=ws,
            verified_by=self.incharge,
            os_family_snapshot=Workstation.OSFamily.UNSPECIFIED,
            overall_result=WorkstationVerification.HistoricalResult.NOT_CONFIGURED,
        )
        with self.assertRaises(ValidationError) as ctx:
            verif_clean.full_clean()
        self.assertIn('os_family_snapshot', ctx.exception.message_dict)

        # Direct create() omitting clean() is still rejected by PostgreSQL CheckConstraint
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                WorkstationVerification.objects.create(
                    workstation=ws,
                    verified_by=self.incharge,
                    os_family_snapshot=Workstation.OSFamily.UNSPECIFIED,
                    overall_result=WorkstationVerification.HistoricalResult.NOT_CONFIGURED,
                )

    def test_nonempty_check_constraints_and_save_whitespace_only_rejection(self):
        ws = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=self.small_desktop_a,
            code='721A-CHK-01',
        )
        req = SoftwareRequirement.objects.create(
            laboratory=self.lab_a,
            software_name='MongoDB',
        )
        verif = WorkstationVerification.objects.create(
            workstation=ws,
            verified_by=self.incharge,
            os_family_snapshot=Workstation.OSFamily.LINUX,
            overall_result=WorkstationVerification.HistoricalResult.COMPLIANT,
        )

        # Whitespace-only code, software_name, and software_name_snapshot rejected on save()
        with self.assertRaises(ValidationError):
            Workstation.objects.create(
                laboratory=self.lab_a,
                resource=self.other_desktop_a,
                code='   ',
            )
        with self.assertRaises(ValidationError):
            SoftwareRequirement.objects.create(
                laboratory=self.lab_a,
                software_name='   ',
            )
        with self.assertRaises(ValidationError):
            SoftwareVerificationItem.objects.create(
                verification=verif,
                requirement=req,
                software_name_snapshot='   ',
                result=SoftwareVerificationItem.CheckResult.INSTALLED,
            )

        # Direct bulk_create bypassing save() is ALSO rejected by PostgreSQL CheckConstraints
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Workstation.objects.bulk_create([
                    Workstation(laboratory=self.lab_a, resource=self.other_desktop_a, code='')
                ])
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                SoftwareRequirement.objects.bulk_create([
                    SoftwareRequirement(laboratory=self.lab_a, software_name='')
                ])
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                SoftwareVerificationItem.objects.bulk_create([
                    SoftwareVerificationItem(
                        verification=verif,
                        requirement=req,
                        software_name_snapshot='',
                        result=SoftwareVerificationItem.CheckResult.INSTALLED,
                    )
                ])

    def test_verification_item_uniqueness_protect_immutability_and_verifier_protection(self):
        ws = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=self.small_desktop_a,
            code='721A-VER-01',
        )
        req = SoftwareRequirement.objects.create(
            laboratory=self.lab_a,
            software_name='MongoDB',
            expected_version='1.43.0',
        )
        req_other = SoftwareRequirement.objects.create(
            laboratory=self.lab_a,
            software_name='Tableau',
            expected_version='2024.2',
        )
        verif = WorkstationVerification.objects.create(
            workstation=ws,
            verified_by=self.incharge,
            os_family_snapshot=Workstation.OSFamily.WINDOWS,
            overall_result=WorkstationVerification.HistoricalResult.COMPLIANT,
            remarks='Initial inspection',
        )
        item = SoftwareVerificationItem.objects.create(
            verification=verif,
            requirement=req,
            software_name_snapshot='MongoDB',
            expected_version_snapshot='1.43.0',
            is_mandatory_snapshot=True,
            installed_version='1.43.0',
            result=SoftwareVerificationItem.CheckResult.INSTALLED,
        )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                SoftwareVerificationItem.objects.create(
                    verification=verif,
                    requirement=req,
                    software_name_snapshot='MongoDB Copy',
                    result=SoftwareVerificationItem.CheckResult.INSTALLED,
                )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                SoftwareVerificationItem.objects.create(
                    verification=verif,
                    requirement=req_other,
                    software_name_snapshot='mongodb',
                    result=SoftwareVerificationItem.CheckResult.INSTALLED,
                )

        verif.remarks = 'Attempted tamper'
        with self.assertRaises(ValidationError):
            verif.save()
        with self.assertRaises(ValidationError):
            verif.delete()

        item.result = SoftwareVerificationItem.CheckResult.MISSING
        with self.assertRaises(ValidationError):
            item.save()
        with self.assertRaises(ValidationError):
            item.delete()

        with self.assertRaises(ProtectedError):
            self.incharge.delete()
        with self.assertRaises(ProtectedError):
            ws.delete()
        with self.assertRaises(ProtectedError):
            req.delete()
        with self.assertRaises(ProtectedError):
            self.small_desktop_a.delete()
        with self.assertRaises(ProtectedError):
            self.lab_a.delete()
        with self.assertRaises(ProtectedError):
            WorkstationVerification.objects.filter(pk=verif.pk).delete()

        # SoftwareVerificationItem rejects requirement from another laboratory
        req_b = SoftwareRequirement.objects.create(
            laboratory=self.lab_b,
            software_name='Cross Lab App',
        )
        with self.assertRaises(ValidationError) as ctx:
            SoftwareVerificationItem.objects.create(
                verification=verif,
                requirement=req_b,
                software_name_snapshot='Cross Lab App',
                result=SoftwareVerificationItem.CheckResult.INSTALLED,
            )
        self.assertIn('requirement', ctx.exception.message_dict)

        bad_item = SoftwareVerificationItem(
            verification=verif,
            requirement=req_b,
            software_name_snapshot='Cross Lab App',
            result=SoftwareVerificationItem.CheckResult.INSTALLED,
        )
        with self.assertRaises(ValidationError) as ctx_clean:
            bad_item.full_clean()
        self.assertIn('requirement', ctx_clean.exception.message_dict)

        self.incharge.is_active = False
        self.incharge.save(update_fields=['is_active'])
        self.assertTrue(WorkstationVerification.objects.filter(pk=verif.pk).exists())

    def test_normalization_helpers_and_model_save_normalization_preserve_case(self):
        self.assertEqual(normalize_whitespace('  Dell   OptiPlex  '), 'Dell OptiPlex')
        self.assertEqual(normalize_software_name('  Power   BI   Desktop '), 'Power BI Desktop')
        self.assertEqual(normalize_software_key('  Power   BI   Desktop '), 'power bi desktop')

        ws = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=self.small_desktop_a,
            code='  721A-PC-N1  ',
            hostname='  AIML-WS   01  ',
            seat_location='  Row   2   Seat  4 ',
        )
        self.assertEqual(ws.code, '721A-PC-N1')
        self.assertEqual(ws.hostname, 'AIML-WS 01')
        self.assertEqual(ws.seat_location, 'Row 2 Seat 4')

        ws.save()
        ws.refresh_from_db()
        self.assertEqual(ws.code, '721A-PC-N1')
        self.assertEqual(ws.hostname, 'AIML-WS 01')

        # save(update_fields=...) persists normalized values on Workstation
        ws.hostname = '  AIML-WS   02  '
        ws.save(update_fields=['hostname'])
        ws.refresh_from_db()
        self.assertEqual(ws.hostname, 'AIML-WS 02')

        ws.code = '  721A-PC   N2  '
        ws.save(update_fields=['code'])
        ws.refresh_from_db()
        self.assertEqual(ws.code, '721A-PC N2')

        req = SoftwareRequirement.objects.create(
            laboratory=self.lab_a,
            software_name='  Power   BI   Desktop  ',
            expected_version='  2.138.1452.0  ',
        )
        self.assertEqual(req.software_name, 'Power BI Desktop')
        self.assertEqual(req.expected_version, '2.138.1452.0')
        req.save()
        req.refresh_from_db()
        self.assertEqual(req.software_name, 'Power BI Desktop')

        # save(update_fields=...) persists normalized values on SoftwareRequirement
        req.software_name = '  VS   Code  '
        req.save(update_fields=['software_name'])
        req.refresh_from_db()
        self.assertEqual(req.software_name, 'VS Code')

        req.expected_version = '  1.95   LTS  '
        req.save(update_fields=['expected_version'])
        req.refresh_from_db()
        self.assertEqual(req.expected_version, '1.95 LTS')

        # Ordinary save() on an existing SoftwareRequirement also rejects invalid applicable_resource
        req.applicable_resource = self.desktop_b
        with self.assertRaises(ValidationError) as ctx_req_save:
            req.save()
        self.assertIn('applicable_resource', ctx_req_save.exception.message_dict)
        req.refresh_from_db()
        self.assertIsNone(req.applicable_resource)

        verif = WorkstationVerification.objects.create(
            workstation=ws,
            verified_by=self.incharge,
            os_family_snapshot=Workstation.OSFamily.WINDOWS,
            overall_result=WorkstationVerification.HistoricalResult.COMPLIANT,
        )
        item = SoftwareVerificationItem.objects.create(
            verification=verif,
            requirement=req,
            software_name_snapshot='  Power   BI   Desktop  ',
            expected_version_snapshot='  2.138.1452.0 ',
            installed_version='  2.138.1452.0 ',
            result=SoftwareVerificationItem.CheckResult.INSTALLED,
        )
        self.assertEqual(item.software_name_snapshot, 'Power BI Desktop')
        self.assertEqual(item.expected_version_snapshot, '2.138.1452.0')
        self.assertEqual(item.installed_version, '2.138.1452.0')

        # Verify save() does NOT call full_clean() automatically: duplicate active SoftwareRequirement skips clean()
        # in save() and hits PostgreSQL IntegrityError rather than clean()'s ValidationError.
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                SoftwareRequirement.objects.create(
                    laboratory=self.lab_a,
                    software_name='vs code',
                )

    def test_django_admin_permissions_scoping_and_delete_protection(self):
        ws_a = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=self.small_desktop_a,
            code='721A-ADM-01',
        )
        ws_b = Workstation.objects.create(
            laboratory=self.lab_b,
            resource=self.desktop_b,
            code='721B-ADM-01',
        )
        req_a = SoftwareRequirement.objects.create(
            laboratory=self.lab_a,
            software_name='Git',
        )
        req_b = SoftwareRequirement.objects.create(
            laboratory=self.lab_b,
            software_name='Oracle',
        )
        verif_a = WorkstationVerification.objects.create(
            workstation=ws_a,
            verified_by=self.incharge,
            os_family_snapshot=Workstation.OSFamily.LINUX,
            overall_result=WorkstationVerification.HistoricalResult.COMPLIANT,
        )
        verif_b = WorkstationVerification.objects.create(
            workstation=ws_b,
            verified_by=self.admin,
            os_family_snapshot=Workstation.OSFamily.WINDOWS,
            overall_result=WorkstationVerification.HistoricalResult.COMPLIANT,
        )
        item_a = SoftwareVerificationItem.objects.create(
            verification=verif_a,
            requirement=req_a,
            software_name_snapshot='Git',
            result=SoftwareVerificationItem.CheckResult.INSTALLED,
        )
        item_b = SoftwareVerificationItem.objects.create(
            verification=verif_b,
            requirement=req_b,
            software_name_snapshot='Oracle',
            result=SoftwareVerificationItem.CheckResult.INSTALLED,
        )

        # Student has no Admin access
        self.client.force_login(self.student)
        self.assertEqual(self.client.get(reverse('admin:workstations_workstation_changelist')).status_code, 302)

        # LAB_INCHARGE: scoped changelists & scoped laboratory filter sidebar (no unassigned lab leak)
        self.client.force_login(self.incharge)
        ws_changelist = self.client.get(reverse('admin:workstations_workstation_changelist'))
        self.assertEqual(ws_changelist.status_code, 200)
        self.assertContains(ws_changelist, ws_a.code)
        self.assertNotContains(ws_changelist, ws_b.code)
        self.assertContains(ws_changelist, self.lab_a.code)
        self.assertNotContains(ws_changelist, self.lab_b.code)
        self.assertNotContains(ws_changelist, self.lab_b.name)

        req_changelist = self.client.get(reverse('admin:workstations_softwarerequirement_changelist'))
        self.assertEqual(req_changelist.status_code, 200)
        self.assertContains(req_changelist, req_a.software_name)
        self.assertNotContains(req_changelist, req_b.software_name)
        self.assertContains(req_changelist, self.lab_a.code)
        self.assertNotContains(req_changelist, self.lab_b.code)
        self.assertNotContains(req_changelist, self.lab_b.name)

        # LAB_INCHARGE cannot access unassigned lab_b records via direct Admin object URLs
        self.assertEqual(
            self.client.get(reverse('admin:workstations_workstation_change', args=[ws_b.pk])).status_code,
            302,
        )
        self.assertEqual(
            self.client.get(reverse('admin:workstations_workstation_change', args=[ws_a.pk])).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(reverse('admin:workstations_softwarerequirement_change', args=[req_b.pk])).status_code,
            302,
        )
        self.assertEqual(
            self.client.get(reverse('admin:workstations_softwarerequirement_change', args=[req_a.pk])).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(reverse('admin:workstations_workstationverification_change', args=[verif_b.pk])).status_code,
            302,
        )
        self.assertEqual(
            self.client.get(reverse('admin:workstations_workstationverification_change', args=[verif_a.pk])).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(reverse('admin:workstations_softwareverificationitem_change', args=[item_b.pk])).status_code,
            302,
        )
        self.assertEqual(
            self.client.get(reverse('admin:workstations_softwareverificationitem_change', args=[item_a.pk])).status_code,
            200,
        )

        # LAB_INCHARGE cannot POST Workstation creation using unassigned lab_b or desktop_b
        add_ws_bad_lab = self.client.post(
            reverse('admin:workstations_workstation_add'),
            {
                'laboratory': str(self.lab_b.pk),
                'resource': str(self.desktop_b.pk),
                'code': '721B-FORGED-01',
                'os_family': Workstation.OSFamily.UNSPECIFIED,
                'status': Workstation.OperationalStatus.UNKNOWN,
            },
        )
        self.assertEqual(add_ws_bad_lab.status_code, 200)
        self.assertFalse(Workstation.objects.filter(code='721B-FORGED-01').exists())

        add_ws_bad_res = self.client.post(
            reverse('admin:workstations_workstation_add'),
            {
                'laboratory': str(self.lab_a.pk),
                'resource': str(self.desktop_b.pk),
                'code': '721A-FORGED-02',
                'os_family': Workstation.OSFamily.UNSPECIFIED,
                'status': Workstation.OperationalStatus.UNKNOWN,
            },
        )
        self.assertEqual(add_ws_bad_res.status_code, 200)
        self.assertFalse(Workstation.objects.filter(code='721A-FORGED-02').exists())

        # LAB_INCHARGE cannot POST SoftwareRequirement creation using unassigned lab_b or desktop_b
        add_req_bad_lab = self.client.post(
            reverse('admin:workstations_softwarerequirement_add'),
            {
                'laboratory': str(self.lab_b.pk),
                'applicable_os_family': SoftwareRequirement.ApplicableOS.ANY,
                'software_name': 'Forged Lab App',
                'is_mandatory': 'on',
                'is_active': 'on',
            },
        )
        self.assertEqual(add_req_bad_lab.status_code, 200)
        self.assertFalse(SoftwareRequirement.objects.filter(software_name='Forged Lab App').exists())

        add_req_bad_res = self.client.post(
            reverse('admin:workstations_softwarerequirement_add'),
            {
                'laboratory': str(self.lab_a.pk),
                'applicable_resource': str(self.desktop_b.pk),
                'applicable_os_family': SoftwareRequirement.ApplicableOS.ANY,
                'software_name': 'Forged Resource App',
                'is_mandatory': 'on',
                'is_active': 'on',
            },
        )
        self.assertEqual(add_req_bad_res.status_code, 200)
        self.assertFalse(SoftwareRequirement.objects.filter(software_name='Forged Resource App').exists())

        # LAB_INCHARGE cannot alter laboratory or resource via Workstation Admin POST edit (readonly_fields lock)
        edit_ws_post = self.client.post(
            reverse('admin:workstations_workstation_change', args=[ws_a.pk]),
            {
                'laboratory': str(self.lab_b.pk),
                'resource': str(self.desktop_b.pk),
                'code': ws_a.code,
                'hostname': 'LAB721A-EDITED',
                'os_family': Workstation.OSFamily.LINUX,
                'status': Workstation.OperationalStatus.OPERATIONAL,
                'seat_location': 'Seat 1',
            },
        )
        self.assertEqual(edit_ws_post.status_code, 302)
        ws_a.refresh_from_db()
        self.assertEqual(ws_a.laboratory_id, self.lab_a.pk)
        self.assertEqual(ws_a.resource_id, self.small_desktop_a.pk)
        self.assertEqual(ws_a.status, Workstation.OperationalStatus.OPERATIONAL)

        # Delete blocked for LAB_INCHARGE on Workstation, SoftwareRequirement, and verification models
        self.assertEqual(
            self.client.get(reverse('admin:workstations_workstation_delete', args=[ws_a.pk])).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(reverse('admin:workstations_softwarerequirement_delete', args=[req_a.pk])).status_code,
            403,
        )

        # ADMIN & superuser retain full multi-lab visibility and read-only verification history
        for privileged_user in (self.admin, self.superuser):
            self.client.force_login(privileged_user)
            admin_ws_list = self.client.get(reverse('admin:workstations_workstation_changelist'))
            self.assertEqual(admin_ws_list.status_code, 200)
            self.assertContains(admin_ws_list, ws_a.code)
            self.assertContains(admin_ws_list, ws_b.code)
            self.assertContains(admin_ws_list, self.lab_a.code)
            self.assertContains(admin_ws_list, self.lab_b.code)

            admin_req_list = self.client.get(reverse('admin:workstations_softwarerequirement_changelist'))
            self.assertEqual(admin_req_list.status_code, 200)
            self.assertContains(admin_req_list, req_a.software_name)
            self.assertContains(admin_req_list, req_b.software_name)

            self.assertEqual(
                self.client.get(reverse('admin:workstations_workstation_delete', args=[ws_a.pk])).status_code,
                403,
            )
            self.assertEqual(
                self.client.get(reverse('admin:workstations_softwarerequirement_delete', args=[req_a.pk])).status_code,
                403,
            )

            # Verification models strictly read-only even on POST requests
            self.assertEqual(
                self.client.get(reverse('admin:workstations_workstationverification_changelist')).status_code,
                200,
            )
            self.assertEqual(
                self.client.post(
                    reverse('admin:workstations_workstationverification_change', args=[verif_a.pk]),
                    {'remarks': 'Admin tamper attempt'},
                ).status_code,
                403,
            )
            verif_a.refresh_from_db()
            self.assertEqual(verif_a.remarks, '')
            self.assertEqual(
                self.client.get(reverse('admin:workstations_workstationverification_add')).status_code,
                403,
            )
            self.assertEqual(
                self.client.get(reverse('admin:workstations_workstationverification_delete', args=[verif_a.pk])).status_code,
                403,
            )
            self.assertEqual(
                self.client.get(reverse('admin:workstations_softwareverificationitem_add')).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    reverse('admin:workstations_softwareverificationitem_change', args=[item_a.pk]),
                    {'result': SoftwareVerificationItem.CheckResult.MISSING},
                ).status_code,
                403,
            )
            item_a.refresh_from_db()
            self.assertEqual(item_a.result, SoftwareVerificationItem.CheckResult.INSTALLED)
            self.assertEqual(
                self.client.get(reverse('admin:workstations_softwareverificationitem_delete', args=[item_a.pk])).status_code,
                403,
            )


class WorkstationCapacityConcurrencyTests(TransactionTestCase):
    def setUp(self):
        call_command('seed_aiml_inventory')
        self.lab_a = Laboratory.objects.get(room_number='721A')
        self.desktop_cat = ResourceCategory.objects.get(slug='computer-equipment')
        self.single_desktop = Resource.objects.create(
            asset_tag='TEST-721A-CONC-01',
            name='Desktop Computer',
            category=self.desktop_cat,
            laboratory=self.lab_a,
            quantity=1,
            available_quantity=1,
            storage_location='Room 721A',
        )

    def test_concurrent_workstation_creation_respects_resource_quantity_under_row_lock(self):
        barrier = threading.Barrier(2)
        outcomes = []
        lock = threading.Lock()

        def worker(idx):
            try:
                barrier.wait(timeout=5)
                Workstation.objects.create(
                    laboratory=self.lab_a,
                    resource=self.single_desktop,
                    code=f'721A-CONC-{idx}',
                )
                with lock:
                    outcomes.append('created')
            except ValidationError:
                with lock:
                    outcomes.append('rejected')
            except Exception as exc:
                with lock:
                    outcomes.append(f'error:{type(exc).__name__}:{exc}')
            finally:
                connections.close_all()

        t1 = threading.Thread(target=worker, args=(1,))
        t2 = threading.Thread(target=worker, args=(2,))
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)

        self.assertEqual(outcomes.count('created'), 1, outcomes)
        self.assertEqual(outcomes.count('rejected'), 1, outcomes)
        self.assertEqual(
            Workstation.objects.filter(resource=self.single_desktop).count(),
            1,
        )
        self.single_desktop.refresh_from_db()
        self.assertEqual(self.single_desktop.quantity, 1)
        self.assertEqual(self.single_desktop.available_quantity, 1)

    def test_concurrent_workstation_reactivation_respects_resource_quantity_under_row_lock(self):
        ws1 = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=self.single_desktop,
            code='721A-REAC-01',
            status=Workstation.OperationalStatus.DECOMMISSIONED,
        )
        ws2 = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=self.single_desktop,
            code='721A-REAC-02',
            status=Workstation.OperationalStatus.DECOMMISSIONED,
        )
        barrier = threading.Barrier(2)
        outcomes = []
        lock = threading.Lock()

        def worker(ws_pk):
            try:
                ws = Workstation.objects.get(pk=ws_pk)
                ws.status = Workstation.OperationalStatus.OPERATIONAL
                barrier.wait(timeout=5)
                ws.save()
                with lock:
                    outcomes.append('reactivated')
            except ValidationError:
                with lock:
                    outcomes.append('rejected')
            except Exception as exc:
                with lock:
                    outcomes.append(f'error:{type(exc).__name__}:{exc}')
            finally:
                connections.close_all()

        t1 = threading.Thread(target=worker, args=(ws1.pk,))
        t2 = threading.Thread(target=worker, args=(ws2.pk,))
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)

        self.assertEqual(outcomes.count('reactivated'), 1, outcomes)
        self.assertEqual(outcomes.count('rejected'), 1, outcomes)
        self.assertEqual(
            Workstation.objects.filter(
                resource=self.single_desktop,
                status=Workstation.OperationalStatus.OPERATIONAL,
            ).count(),
            1,
        )
        self.assertEqual(
            Workstation.objects.filter(
                resource=self.single_desktop,
                status=Workstation.OperationalStatus.DECOMMISSIONED,
            ).count(),
            1,
        )
        self.single_desktop.refresh_from_db()
        self.assertEqual(self.single_desktop.quantity, 1)
        self.assertEqual(self.single_desktop.available_quantity, 1)
