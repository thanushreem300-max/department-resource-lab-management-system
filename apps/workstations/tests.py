import threading

from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.db import IntegrityError, connections, transaction
from django.db.models import ProtectedError
from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from apps.core.models import AuditLog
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
from apps.workstations.services import (
    ComplianceReason,
    ComplianceState,
    compute_workstation_compliance,
    confirm_workstation_os,
    evaluate_historical_compliance,
    generate_verification_checklist,
    is_requirement_applicable,
    record_workstation_verification,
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


class WorkstationServicesAndComplianceTests(TestCase):
    def setUp(self):
        call_command('seed_aiml_inventory')
        self.lab_a = Laboratory.objects.get(room_number='721A')
        self.lab_b = Laboratory.objects.get(room_number='721B')
        self.res_a1 = Resource.objects.get(asset_tag='BIT-AIML-721A-01')
        self.res_a2 = Resource.objects.get(asset_tag='BIT-AIML-721A-02')
        self.res_b1 = Resource.objects.get(asset_tag='BIT-AIML-721B-01')

        self.incharge_a = User.objects.create_user(
            username='svc_incharge_a',
            email='svc_incharge_a@college.edu',
            university_id='STF-SVC-01',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            must_change_password=False,
        )
        self.lab_a.in_charge = self.incharge_a
        self.lab_a.save(update_fields=['in_charge'])

        self.incharge_b = User.objects.create_user(
            username='svc_incharge_b',
            email='svc_incharge_b@college.edu',
            university_id='STF-SVC-02',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            must_change_password=False,
        )
        self.lab_b.in_charge = self.incharge_b
        self.lab_b.save(update_fields=['in_charge'])

        self.admin = User.objects.create_user(
            username='svc_admin',
            email='svc_admin@college.edu',
            university_id='ADM-SVC-01',
            password='Password123!',
            role=User.Role.ADMIN,
            must_change_password=False,
        )
        self.superuser = User.objects.create_superuser(
            username='svc_super',
            email='svc_super@college.edu',
            university_id='SUP-SVC-01',
            password='Password123!',
        )
        self.faculty = User.objects.create_user(
            username='svc_faculty',
            email='svc_faculty@college.edu',
            university_id='FAC-SVC-01',
            password='Password123!',
            role=User.Role.FACULTY,
            must_change_password=False,
        )
        self.student = User.objects.create_user(
            username='svc_student',
            email='svc_student@college.edu',
            university_id='1BI22AI150',
            password='Password123!',
            role=User.Role.STUDENT,
            must_change_password=False,
        )

        self.ws_a = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=self.res_a1,
            code='721A-SVC-01',
        )
        self.ws_a_other_res = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=self.res_a2,
            code='721A-SVC-32',
        )
        self.ws_b = Workstation.objects.create(
            laboratory=self.lab_b,
            resource=self.res_b1,
            code='721B-SVC-01',
        )

    def test_authorization_enforced_for_os_confirmation_and_verification(self):
        # Assigned Lab In-Charge, Admin, and Superuser allowed
        ws = confirm_workstation_os(
            workstation=self.ws_a,
            actor=self.incharge_a,
            confirmed_os_family=Workstation.OSFamily.WINDOWS,
        )
        self.assertEqual(ws.os_family, Workstation.OSFamily.WINDOWS)

        confirm_workstation_os(
            workstation=self.ws_b,
            actor=self.admin,
            confirmed_os_family=Workstation.OSFamily.LINUX,
        )
        confirm_workstation_os(
            workstation=self.ws_b,
            actor=self.superuser,
            confirmed_os_family=Workstation.OSFamily.DUAL_BOOT,
        )

        # Unauthorized actors denied on OS confirmation and verification
        inactive_admin = User.objects.create_user(
            username='svc_inactive_admin',
            email='svc_inactive_admin@college.edu',
            university_id='ADM-INACT-01',
            password='Password123!',
            role=User.Role.ADMIN,
            is_active=False,
            must_change_password=False,
        )
        for bad_actor in (
            None,
            AnonymousUser(),
            self.student,
            self.faculty,
            self.incharge_b,
            inactive_admin,
        ):
            with self.assertRaises(PermissionDenied):
                confirm_workstation_os(
                    workstation=self.ws_a,
                    actor=bad_actor,
                    confirmed_os_family=Workstation.OSFamily.LINUX,
                )
            with self.assertRaises(PermissionDenied):
                record_workstation_verification(
                    workstation=self.ws_a,
                    actor=bad_actor,
                    confirmed_os_family=Workstation.OSFamily.LINUX,
                    submitted_items=[],
                )

    def test_os_confirmation_audit_logging_noop_skip_and_atomic_rollback(self):
        initial_audit_count = AuditLog.objects.count()

        # Confirm OS from UNSPECIFIED -> WINDOWS logs exact AuditLog entry
        confirm_workstation_os(
            workstation=self.ws_a,
            actor=self.incharge_a,
            confirmed_os_family=Workstation.OSFamily.WINDOWS,
        )
        self.assertEqual(AuditLog.objects.count(), initial_audit_count + 1)
        entry = AuditLog.objects.order_by('-timestamp').first()
        self.assertEqual(entry.actor, self.incharge_a)
        self.assertEqual(entry.action, AuditLog.AuditAction.UPDATE)
        self.assertEqual(entry.target_model, 'Workstation')
        self.assertEqual(entry.target_object_id, str(self.ws_a.pk))
        self.assertEqual(
            entry.changes,
            {
                'workstation_code': '721A-SVC-01',
                'previous_os': Workstation.OSFamily.UNSPECIFIED,
                'new_os': Workstation.OSFamily.WINDOWS,
            },
        )

        # Re-confirming identical OS does not add a duplicate AuditLog entry
        confirm_workstation_os(
            workstation=self.ws_a,
            actor=self.incharge_a,
            confirmed_os_family=Workstation.OSFamily.WINDOWS,
        )
        self.assertEqual(AuditLog.objects.count(), initial_audit_count + 1)

        # Failed verification rolls back BOTH OS update and AuditLog entry atomically
        SoftwareRequirement.objects.create(
            laboratory=self.lab_b,
            software_name='Anaconda 3',
            is_mandatory=True,
        )
        audit_before_fail = AuditLog.objects.count()
        verif_before_fail = WorkstationVerification.objects.count()
        with self.assertRaises(ValidationError):
            record_workstation_verification(
                workstation=self.ws_b,
                actor=self.incharge_b,
                confirmed_os_family=Workstation.OSFamily.LINUX,
                submitted_items=[],  # missing required Anaconda 3
            )
        self.ws_b.refresh_from_db()
        self.assertEqual(self.ws_b.os_family, Workstation.OSFamily.UNSPECIFIED)
        self.assertEqual(AuditLog.objects.count(), audit_before_fail)
        self.assertEqual(WorkstationVerification.objects.count(), verif_before_fail)

        # Decommissioned workstation rejected
        self.ws_b.status = Workstation.OperationalStatus.DECOMMISSIONED
        self.ws_b.save()
        with self.assertRaises(ValidationError):
            confirm_workstation_os(
                workstation=self.ws_b,
                actor=self.admin,
                confirmed_os_family=Workstation.OSFamily.LINUX,
            )

    def test_server_checklist_generation_scoping_and_applicability(self):
        req_any = SoftwareRequirement.objects.create(
            laboratory=self.lab_a,
            applicable_os_family=SoftwareRequirement.ApplicableOS.ANY,
            software_name='Anaconda 3',
            expected_version='5.2.0',
            is_mandatory=True,
        )
        req_win_opt = SoftwareRequirement.objects.create(
            laboratory=self.lab_a,
            applicable_os_family=SoftwareRequirement.ApplicableOS.WINDOWS,
            software_name='Tableau',
            expected_version='2024.2',
            is_mandatory=False,
        )
        req_linux = SoftwareRequirement.objects.create(
            laboratory=self.lab_a,
            applicable_os_family=SoftwareRequirement.ApplicableOS.LINUX,
            software_name='GCC Toolchain',
            is_mandatory=True,
        )
        req_res2_only = SoftwareRequirement.objects.create(
            laboratory=self.lab_a,
            applicable_resource=self.res_a2,
            applicable_os_family=SoftwareRequirement.ApplicableOS.ANY,
            software_name='Power BI Desktop',
            is_mandatory=True,
        )
        SoftwareRequirement.objects.create(
            laboratory=self.lab_a,
            software_name='Retired Software',
            is_active=False,
        )
        SoftwareRequirement.objects.create(
            laboratory=self.lab_b,
            software_name='Keil',
            is_mandatory=True,
        )

        # UNSPECIFIED rejected by checklist generator and OS-specific applicability
        with self.assertRaises(ValidationError):
            generate_verification_checklist(self.ws_a, confirmed_os_family=Workstation.OSFamily.UNSPECIFIED)
        self.assertFalse(is_requirement_applicable(req_win_opt, self.ws_a))
        self.assertTrue(is_requirement_applicable(req_any, self.ws_a))

        # WINDOWS checklist for ws_a (res_a1): includes Anaconda + optional Tableau; excludes Linux, res_a2, retired, lab_b
        win_list = generate_verification_checklist(self.ws_a, confirmed_os_family=Workstation.OSFamily.WINDOWS)
        self.assertEqual([r.pk for r in win_list], [req_any.pk, req_win_opt.pk])

        # LINUX checklist for ws_a (res_a1): includes Anaconda + GCC Toolchain
        linux_list = generate_verification_checklist(self.ws_a, confirmed_os_family=Workstation.OSFamily.LINUX)
        self.assertEqual([r.pk for r in linux_list], [req_any.pk, req_linux.pk])

        # DUAL_BOOT checklist for ws_a_other_res (res_a2): includes ANY, WINDOWS, LINUX, and res_a2-scoped req
        dual_list = generate_verification_checklist(
            self.ws_a_other_res,
            confirmed_os_family=Workstation.OSFamily.DUAL_BOOT,
        )
        self.assertEqual(
            {r.pk for r in dual_list},
            {req_any.pk, req_linux.pk, req_res2_only.pk, req_win_opt.pk},
        )

    def test_strict_submitted_checklist_validation(self):
        SoftwareRequirement.objects.create(
            laboratory=self.lab_a,
            software_name='Anaconda 3',
            expected_version='5.2.0',
            is_mandatory=True,
        )
        SoftwareRequirement.objects.create(
            laboratory=self.lab_a,
            software_name='Tableau',
            is_mandatory=False,
        )
        req_linux = SoftwareRequirement.objects.create(
            laboratory=self.lab_a,
            applicable_os_family=SoftwareRequirement.ApplicableOS.LINUX,
            software_name='GCC Toolchain',
            is_mandatory=True,
        )

        # Missing mandatory item rejected
        with self.assertRaises(ValidationError):
            record_workstation_verification(
                workstation=self.ws_a,
                actor=self.incharge_a,
                confirmed_os_family=Workstation.OSFamily.WINDOWS,
                submitted_items=[
                    {'software_name': 'Tableau', 'result': SoftwareVerificationItem.CheckResult.INSTALLED},
                ],
            )

        # Missing optional item rejected
        with self.assertRaises(ValidationError):
            record_workstation_verification(
                workstation=self.ws_a,
                actor=self.incharge_a,
                confirmed_os_family=Workstation.OSFamily.WINDOWS,
                submitted_items=[
                    {'software_name': 'Anaconda 3', 'result': SoftwareVerificationItem.CheckResult.INSTALLED},
                ],
            )

        # Duplicate normalized names rejected
        with self.assertRaises(ValidationError):
            record_workstation_verification(
                workstation=self.ws_a,
                actor=self.incharge_a,
                confirmed_os_family=Workstation.OSFamily.WINDOWS,
                submitted_items=[
                    {'software_name': 'Anaconda 3', 'result': SoftwareVerificationItem.CheckResult.INSTALLED},
                    {'software_name': '  anaconda   3  ', 'result': SoftwareVerificationItem.CheckResult.INSTALLED},
                    {'software_name': 'Tableau', 'result': SoftwareVerificationItem.CheckResult.INSTALLED},
                ],
            )

        # Extra / inapplicable item rejected even if browser injects an unrelated requirement_id
        with self.assertRaises(ValidationError):
            record_workstation_verification(
                workstation=self.ws_a,
                actor=self.incharge_a,
                confirmed_os_family=Workstation.OSFamily.WINDOWS,
                submitted_items=[
                    {'software_name': 'Anaconda 3', 'result': SoftwareVerificationItem.CheckResult.INSTALLED},
                    {'software_name': 'Tableau', 'result': SoftwareVerificationItem.CheckResult.INSTALLED},
                    {
                        'requirement_id': str(req_linux.pk),
                        'software_name': 'GCC Toolchain',
                        'result': SoftwareVerificationItem.CheckResult.INSTALLED,
                    },
                ],
            )

        # Invalid CheckResult rejected
        with self.assertRaises(ValidationError):
            record_workstation_verification(
                workstation=self.ws_a,
                actor=self.incharge_a,
                confirmed_os_family=Workstation.OSFamily.WINDOWS,
                submitted_items=[
                    {'software_name': 'Anaconda 3', 'result': 'NOT_APPLICABLE'},
                    {'software_name': 'Tableau', 'result': SoftwareVerificationItem.CheckResult.INSTALLED},
                ],
            )

        # Whitespace and case-insensitive normalization succeeds and stores canonical snapshot names
        verif = record_workstation_verification(
            workstation=self.ws_a,
            actor=self.incharge_a,
            confirmed_os_family=Workstation.OSFamily.WINDOWS,
            submitted_items=[
                {
                    'software_name': '  anaconda   3  ',
                    'installed_version': '  5.2.0  ',
                    'result': SoftwareVerificationItem.CheckResult.INSTALLED,
                },
                {
                    'software_name': '  TABLEAU ',
                    'result': SoftwareVerificationItem.CheckResult.MISSING,
                },
            ],
        )
        self.assertEqual(verif.overall_result, WorkstationVerification.HistoricalResult.COMPLIANT)
        self.assertEqual(verif.os_family_snapshot, Workstation.OSFamily.WINDOWS)
        names = set(verif.items.values_list('software_name_snapshot', flat=True))
        self.assertEqual(names, {'Anaconda 3', 'Tableau'})

    def test_current_compliance_states_reason_codes_and_unresolved_os_scenario(self):
        # 1. Zero mandatory requirements -> NOT_CONFIGURED / NO_REQUIREMENTS
        SoftwareRequirement.objects.create(
            laboratory=self.lab_a,
            software_name='Optional Tool',
            is_mandatory=False,
        )
        res_no_req = compute_workstation_compliance(self.ws_a)
        self.assertEqual(res_no_req.state, ComplianceState.NOT_CONFIGURED)
        self.assertEqual(res_no_req.reason_code, ComplianceReason.NO_REQUIREMENTS)

        # 2. Only ANY mandatory requirement + UNSPECIFIED OS -> NOT_YET_VERIFIED / NO_VERIFICATION
        SoftwareRequirement.objects.create(
            laboratory=self.lab_a,
            applicable_os_family=SoftwareRequirement.ApplicableOS.ANY,
            software_name='Anaconda 3',
            expected_version='5.2.0',
            is_mandatory=True,
        )
        res_unverified = compute_workstation_compliance(self.ws_a)
        self.assertEqual(res_unverified.state, ComplianceState.NOT_YET_VERIFIED)
        self.assertEqual(res_unverified.reason_code, ComplianceReason.NO_VERIFICATION)

        # Record Anaconda as installed before Keil is added, or test UNSPECIFIED OS with Keil WINDOWS:
        # 3. Critical scenario: Anaconda (ANY, mandatory, INSTALLED) + Keil (WINDOWS, mandatory) + OS UNSPECIFIED
        SoftwareRequirement.objects.create(
            laboratory=self.lab_b,
            applicable_os_family=SoftwareRequirement.ApplicableOS.ANY,
            software_name='Anaconda 3',
            expected_version='5.2.0',
            is_mandatory=True,
        )
        # First verify Anaconda on ws_b only while Keil isn't there yet? Instead create a historical verification
        # item and check both historical evaluator & current compliance with ws_b OS reset to UNSPECIFIED:
        hist_state, hist_reason = evaluate_historical_compliance(
            os_family_snapshot=Workstation.OSFamily.UNSPECIFIED,
            items=[
                {'is_mandatory_snapshot': True, 'result': SoftwareVerificationItem.CheckResult.INSTALLED}
            ],
            has_os_scoped_mandatory=True,
        )
        self.assertEqual(hist_state, ComplianceState.NOT_CONFIGURED)
        self.assertEqual(hist_reason, ComplianceReason.OS_NOT_RECORDED)

        SoftwareRequirement.objects.create(
            laboratory=self.lab_a,
            applicable_os_family=SoftwareRequirement.ApplicableOS.WINDOWS,
            software_name='Keil',
            is_mandatory=True,
        )
        res_unresolved = compute_workstation_compliance(self.ws_a)
        self.assertEqual(res_unresolved.state, ComplianceState.NOT_CONFIGURED)
        self.assertEqual(res_unresolved.reason_code, ComplianceReason.OS_NOT_RECORDED)
        self.assertNotEqual(res_unresolved.state, ComplianceState.COMPLIANT)

        # Even if a WorkstationVerification existed for ws_a with Anaconda INSTALLED, adding Keil while
        # ws_a.os_family is UNSPECIFIED still yields NOT_CONFIGURED / OS_NOT_RECORDED
        # (test directly via compute_workstation_compliance on confirmed LINUX -> COMPLIANT, then UNSPECIFIED -> OS_NOT_RECORDED)
        verif_linux = record_workstation_verification(
            workstation=self.ws_a,
            actor=self.incharge_a,
            confirmed_os_family=Workstation.OSFamily.LINUX,
            submitted_items=[
                {'software_name': 'Anaconda 3', 'installed_version': '5.2.0', 'result': 'INSTALLED'},
                {'software_name': 'Optional Tool', 'result': 'MISSING'},
            ],
        )
        self.assertEqual(verif_linux.overall_result, WorkstationVerification.HistoricalResult.COMPLIANT)
        res_linux = compute_workstation_compliance(self.ws_a)
        self.assertEqual(res_linux.state, ComplianceState.COMPLIANT)
        self.assertEqual(res_linux.reason_code, ComplianceReason.ALL_REQUIREMENTS_SATISFIED)

        # Confirming OS back to UNSPECIFIED directly on ws_a (simulating unconfirmed record) still blocks COMPLIANT
        Workstation.objects.filter(pk=self.ws_a.pk).update(os_family=Workstation.OSFamily.UNSPECIFIED)
        self.ws_a.refresh_from_db()
        res_still_blocked = compute_workstation_compliance(self.ws_a)
        self.assertEqual(res_still_blocked.state, ComplianceState.NOT_CONFIGURED)
        self.assertEqual(res_still_blocked.reason_code, ComplianceReason.OS_NOT_RECORDED)

        # Confirm LINUX workstation in lab_b where ONLY WINDOWS mandatory requirement exists -> NO_REQUIREMENTS
        SoftwareRequirement.objects.create(
            laboratory=self.lab_b,
            applicable_os_family=SoftwareRequirement.ApplicableOS.WINDOWS,
            software_name='Keil',
            is_mandatory=True,
        )
        # Deactivate Anaconda in lab_b so only WINDOWS Keil remains in lab_b
        SoftwareRequirement.objects.filter(laboratory=self.lab_b, software_name='Anaconda 3').update(is_active=False)
        confirm_workstation_os(
            workstation=self.ws_b,
            actor=self.incharge_b,
            confirmed_os_family=Workstation.OSFamily.LINUX,
        )
        res_b_linux = compute_workstation_compliance(self.ws_b)
        self.assertEqual(res_b_linux.state, ComplianceState.NOT_CONFIGURED)
        self.assertEqual(res_b_linux.reason_code, ComplianceReason.NO_REQUIREMENTS)

    def test_compliance_unsatisfied_transitions_version_bumps_and_historical_preservation(self):
        req_anaconda = SoftwareRequirement.objects.create(
            laboratory=self.lab_a,
            applicable_os_family=SoftwareRequirement.ApplicableOS.ANY,
            software_name='Anaconda 3',
            expected_version='5.2.0',
            is_mandatory=True,
        )
        req_opt = SoftwareRequirement.objects.create(
            laboratory=self.lab_a,
            applicable_os_family=SoftwareRequirement.ApplicableOS.ANY,
            software_name='Tableau',
            is_mandatory=False,
        )

        # 1. OUTDATED mandatory -> NON_COMPLIANT (v1)
        v1 = record_workstation_verification(
            workstation=self.ws_a,
            actor=self.incharge_a,
            confirmed_os_family=Workstation.OSFamily.WINDOWS,
            submitted_items=[
                {'software_name': 'Anaconda 3', 'result': SoftwareVerificationItem.CheckResult.OUTDATED},
                {'software_name': 'Tableau', 'result': SoftwareVerificationItem.CheckResult.MISSING},
            ],
        )
        self.assertEqual(v1.overall_result, WorkstationVerification.HistoricalResult.NON_COMPLIANT)
        self.assertEqual(compute_workstation_compliance(self.ws_a).state, ComplianceState.NON_COMPLIANT)

        # 2. Second verification (v2) with INSTALLED mandatory + NOT_CHECKED optional -> COMPLIANT; v1 untouched
        v2 = record_workstation_verification(
            workstation=self.ws_a,
            actor=self.incharge_a,
            confirmed_os_family=Workstation.OSFamily.WINDOWS,
            submitted_items=[
                {
                    'software_name': 'Anaconda 3',
                    'installed_version': '5.2.0',
                    'result': SoftwareVerificationItem.CheckResult.INSTALLED,
                },
                {'software_name': 'Tableau', 'result': SoftwareVerificationItem.CheckResult.NOT_CHECKED},
            ],
        )
        v1.refresh_from_db()
        self.assertEqual(v1.overall_result, WorkstationVerification.HistoricalResult.NON_COMPLIANT)
        self.assertEqual(v2.overall_result, WorkstationVerification.HistoricalResult.COMPLIANT)
        res_v2 = compute_workstation_compliance(self.ws_a)
        self.assertEqual(res_v2.state, ComplianceState.COMPLIANT)
        self.assertEqual(res_v2.latest_verification.pk, v2.pk)

        # 3. Changing expected_version makes current compliance NON_COMPLIANT without altering v2 snapshot
        req_anaconda.expected_version = '2024.10'
        req_anaconda.save()
        res_ver_bump = compute_workstation_compliance(self.ws_a)
        self.assertEqual(res_ver_bump.state, ComplianceState.NON_COMPLIANT)
        self.assertEqual(res_ver_bump.reason_code, ComplianceReason.REQUIREMENTS_UNSATISFIED)
        self.assertEqual(res_ver_bump.unsatisfied_requirements, ('Anaconda 3',))
        v2.refresh_from_db()
        self.assertEqual(v2.overall_result, WorkstationVerification.HistoricalResult.COMPLIANT)
        self.assertEqual(
            v2.items.get(software_name_snapshot='Anaconda 3').expected_version_snapshot,
            '5.2.0',
        )

        # 4. Retiring req_anaconda + replacing with matching active 5.2.0 restores compliance,
        #    while adding a new mandatory requirement (MongoDB) omitted from v2 marks NON_COMPLIANT
        req_anaconda.is_active = False
        req_anaconda.save()
        SoftwareRequirement.objects.create(
            laboratory=self.lab_a,
            applicable_os_family=SoftwareRequirement.ApplicableOS.ANY,
            software_name='Anaconda 3',
            expected_version='5.2.0',
            is_mandatory=True,
        )
        self.assertEqual(compute_workstation_compliance(self.ws_a).state, ComplianceState.COMPLIANT)

        req_mongo = SoftwareRequirement.objects.create(
            laboratory=self.lab_a,
            applicable_os_family=SoftwareRequirement.ApplicableOS.ANY,
            software_name='MongoDB',
            is_mandatory=True,
        )
        res_new_req = compute_workstation_compliance(self.ws_a)
        self.assertEqual(res_new_req.state, ComplianceState.NON_COMPLIANT)
        self.assertEqual(res_new_req.unsatisfied_requirements, ('MongoDB',))

        # Retiring MongoDB removes it from current compliance
        req_mongo.is_active = False
        req_mongo.save()
        self.assertEqual(compute_workstation_compliance(self.ws_a).state, ComplianceState.COMPLIANT)

        # 5. Changing workstation OS after v2 without re-verification makes current compliance NON_COMPLIANT
        confirm_workstation_os(
            workstation=self.ws_a,
            actor=self.incharge_a,
            confirmed_os_family=Workstation.OSFamily.DUAL_BOOT,
        )
        res_os_changed = compute_workstation_compliance(self.ws_a)
        self.assertEqual(res_os_changed.state, ComplianceState.NON_COMPLIANT)
        self.assertEqual(res_os_changed.reason_code, ComplianceReason.REQUIREMENTS_UNSATISFIED)

        # 6. Historical evaluator distinguishes empty mandatory checklist from NO_VERIFICATION and rejects invalid values
        self.assertEqual(
            evaluate_historical_compliance(os_family_snapshot=Workstation.OSFamily.WINDOWS, items=[]),
            (ComplianceState.NOT_CONFIGURED, ComplianceReason.NO_REQUIREMENTS),
        )
        self.assertEqual(
            evaluate_historical_compliance(
                os_family_snapshot=Workstation.OSFamily.WINDOWS,
                items=[{'is_mandatory_snapshot': True, 'result': 'UNEXPECTED'}],
            ),
            (ComplianceState.NON_COMPLIANT, ComplianceReason.REQUIREMENTS_UNSATISFIED),
        )
        req_opt.is_mandatory = True
        req_opt.save()
        v2.refresh_from_db()
        self.assertFalse(v2.items.get(software_name_snapshot='Tableau').is_mandatory_snapshot)
