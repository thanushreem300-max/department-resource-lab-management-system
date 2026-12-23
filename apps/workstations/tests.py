import json
import re
import threading
from unittest.mock import patch

from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.db import IntegrityError, connections, transaction
from django.db.models import ProtectedError
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from apps.core.models import AuditLog
from apps.departments.models import Department, Laboratory
from apps.inventory.models import Resource, ResourceCategory
from apps.users.models import User
from apps.workstations.forms import WorkstationStatusForm, WorkstationUpdateForm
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
    compute_workstations_compliance_map,
    confirm_workstation_os,
    create_software_requirement,
    evaluate_historical_compliance,
    generate_verification_checklist,
    get_verifier_display_name,
    is_requirement_applicable,
    reactivate_software_requirement,
    record_workstation_verification,
    replace_software_requirement,
    retire_software_requirement,
    summarize_workstation_compliance,
    update_software_requirement_notes,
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

    def test_verification_audit_logged_once_with_and_without_os_change_and_privacy(self):
        SoftwareRequirement.objects.create(
            laboratory=self.lab_a,
            applicable_os_family=SoftwareRequirement.ApplicableOS.ANY,
            software_name='Anaconda 3',
            expected_version='5.2.0',
            is_mandatory=True,
        )
        # Ensure sensitive workstation fields exist on record but never leak to Step 2B audit payloads
        self.ws_a.hostname = 'secret-host-721a'
        self.ws_a.ip_address = '10.10.21.55'
        self.ws_a.save(update_fields=['hostname', 'ip_address'])

        audit_before = AuditLog.objects.count()

        # First verification changes OS (UNSPECIFIED -> WINDOWS): 1 OS audit + 1 verification audit = 2
        v1 = record_workstation_verification(
            workstation=self.ws_a,
            actor=self.incharge_a,
            confirmed_os_family=Workstation.OSFamily.WINDOWS,
            submitted_items=[
                {
                    'software_name': 'Anaconda 3',
                    'installed_version': '5.2.0',
                    'result': SoftwareVerificationItem.CheckResult.INSTALLED,
                }
            ],
        )
        self.assertEqual(AuditLog.objects.count(), audit_before + 2)
        new_entries = list(AuditLog.objects.order_by('-timestamp')[:2])
        verif_entries = [
            e for e in new_entries if e.changes.get('event') == 'workstation_verification_recorded'
        ]
        os_entries = [e for e in new_entries if e.target_model == 'Workstation']
        self.assertEqual(len(verif_entries), 1)
        self.assertEqual(len(os_entries), 1)
        verif_audit = verif_entries[0]
        self.assertEqual(verif_audit.action, AuditLog.AuditAction.CREATE)
        self.assertEqual(verif_audit.target_model, 'WorkstationVerification')
        self.assertEqual(verif_audit.target_object_id, str(v1.pk))
        self.assertEqual(verif_audit.changes['laboratory'], self.lab_a.code)
        self.assertEqual(verif_audit.changes['workstation_code'], self.ws_a.code)
        self.assertEqual(verif_audit.changes['confirmed_os'], Workstation.OSFamily.WINDOWS)
        self.assertEqual(verif_audit.changes['overall_result'], WorkstationVerification.HistoricalResult.COMPLIANT)
        self.assertEqual(verif_audit.changes['item_count'], 1)
        serialized_verif = json.dumps(verif_audit.changes)
        self.assertNotIn('hostname', serialized_verif)
        self.assertNotIn('ip_address', serialized_verif)
        self.assertNotIn('secret-host-721a', serialized_verif)
        self.assertNotIn('10.10.21.55', serialized_verif)
        self.assertNotIn('license', serialized_verif.lower())

        # Second verification keeps same OS (WINDOWS -> WINDOWS): exactly 1 verification audit, 0 OS audits
        audit_before_second = AuditLog.objects.count()
        v2 = record_workstation_verification(
            workstation=self.ws_a,
            actor=self.incharge_a,
            confirmed_os_family=Workstation.OSFamily.WINDOWS,
            submitted_items=[
                {
                    'software_name': 'Anaconda 3',
                    'installed_version': '5.2.0',
                    'result': SoftwareVerificationItem.CheckResult.INSTALLED,
                }
            ],
        )
        self.assertEqual(AuditLog.objects.count(), audit_before_second + 1)
        latest_audit = AuditLog.objects.order_by('-timestamp').first()
        self.assertEqual(latest_audit.target_object_id, str(v2.pk))
        self.assertEqual(latest_audit.changes.get('event'), 'workstation_verification_recorded')

        # Failed verification leaves zero new audit records
        audit_before_fail = AuditLog.objects.count()
        with self.assertRaises(ValidationError):
            record_workstation_verification(
                workstation=self.ws_a,
                actor=self.incharge_a,
                confirmed_os_family=Workstation.OSFamily.LINUX,
                submitted_items=[],
            )
        self.assertEqual(AuditLog.objects.count(), audit_before_fail)
        self.ws_a.refresh_from_db()
        self.assertEqual(self.ws_a.os_family, Workstation.OSFamily.WINDOWS)

    def test_requirement_lifecycle_authorization_and_cross_lab_rejection(self):
        req_a = create_software_requirement(
            laboratory=self.lab_a,
            actor=self.incharge_a,
            software_name='Anaconda 3',
            expected_version='5.2.0',
        )
        req_retired = SoftwareRequirement.objects.create(
            laboratory=self.lab_a,
            software_name='Legacy Tool',
            is_active=False,
        )
        inactive_admin = User.objects.create_user(
            username='req_inactive_admin',
            email='req_inactive_admin@college.edu',
            university_id='ADM-REQ-INACT',
            password='Password123!',
            role=User.Role.ADMIN,
            is_active=False,
            must_change_password=False,
        )
        audit_before = AuditLog.objects.count()
        req_count_before = SoftwareRequirement.objects.count()

        for bad_actor in (
            None,
            AnonymousUser(),
            inactive_admin,
            self.student,
            self.faculty,
            self.incharge_b,
        ):
            with self.assertRaises(PermissionDenied):
                create_software_requirement(
                    laboratory=self.lab_a,
                    actor=bad_actor,
                    software_name='Unauthorized App',
                )
            with self.assertRaises(PermissionDenied):
                update_software_requirement_notes(
                    requirement=req_a,
                    actor=bad_actor,
                    notes='Tampered notes',
                )
            with self.assertRaises(PermissionDenied):
                retire_software_requirement(
                    requirement=req_a,
                    actor=bad_actor,
                )
            with self.assertRaises(PermissionDenied):
                reactivate_software_requirement(
                    requirement=req_retired,
                    actor=bad_actor,
                )
            with self.assertRaises(PermissionDenied):
                replace_software_requirement(
                    requirement=req_a,
                    actor=bad_actor,
                    expected_version='2024.10',
                )

        # Zero DB mutations and zero audit entries from rejected calls
        self.assertEqual(AuditLog.objects.count(), audit_before)
        self.assertEqual(SoftwareRequirement.objects.count(), req_count_before)
        req_a.refresh_from_db()
        req_retired.refresh_from_db()
        self.assertTrue(req_a.is_active)
        self.assertEqual(req_a.notes, '')
        self.assertFalse(req_retired.is_active)

    def test_create_software_requirement_validation_and_audit(self):
        projector_a = Resource.objects.get(asset_tag='BIT-AIML-721A-03')
        consumable_cat = ResourceCategory.objects.create(
            name='Service Consumables',
            slug='service-consumables',
            is_consumable=True,
        )
        consumable_a = Resource(
            asset_tag='TEST-SVC-CONS-01',
            name='SATA Cable',
            category=consumable_cat,
            laboratory=self.lab_a,
            quantity=3,
            available_quantity=3,
            storage_location='Room 721A',
        )
        consumable_a.save()

        audit_before = AuditLog.objects.count()
        with self.assertRaises(ValidationError) as ctx_blank:
            create_software_requirement(
                laboratory=self.lab_a,
                actor=self.admin,
                software_name='   ',
            )
        self.assertIn('software_name', ctx_blank.exception.message_dict)

        with self.assertRaises(ValidationError) as ctx_cross:
            create_software_requirement(
                laboratory=self.lab_a,
                actor=self.admin,
                software_name='Cross Lab Resource App',
                applicable_resource=self.res_b1,
            )
        self.assertIn('applicable_resource', ctx_cross.exception.message_dict)

        with self.assertRaises(ValidationError) as ctx_proj:
            create_software_requirement(
                laboratory=self.lab_a,
                actor=self.admin,
                software_name='Projector Driver',
                applicable_resource=projector_a,
            )
        self.assertIn('applicable_resource', ctx_proj.exception.message_dict)

        with self.assertRaises(ValidationError) as ctx_cons:
            create_software_requirement(
                laboratory=self.lab_a,
                actor=self.admin,
                software_name='Cable Tester',
                applicable_resource=consumable_a,
            )
        self.assertIn('applicable_resource', ctx_cons.exception.message_dict)

        with self.assertRaises(ValidationError) as ctx_os:
            create_software_requirement(
                laboratory=self.lab_a,
                actor=self.admin,
                software_name='Bad OS App',
                applicable_os_family='MACOS',
            )
        self.assertIn('applicable_os_family', ctx_os.exception.message_dict)

        self.assertEqual(AuditLog.objects.count(), audit_before)

        created = create_software_requirement(
            laboratory=self.lab_a,
            actor=self.superuser,
            software_name='  Power   BI   Desktop  ',
            expected_version='  2.138.1452.0  ',
            applicable_resource=self.res_a1,
            applicable_os_family=SoftwareRequirement.ApplicableOS.WINDOWS,
            is_mandatory=True,
            notes='  Install for BI lab.  ',
        )
        self.assertEqual(created.software_name, 'Power BI Desktop')
        self.assertEqual(created.expected_version, '2.138.1452.0')
        self.assertEqual(created.notes, 'Install for BI lab.')
        self.assertEqual(AuditLog.objects.count(), audit_before + 1)

        entry = AuditLog.objects.order_by('-timestamp').first()
        self.assertEqual(entry.action, AuditLog.AuditAction.CREATE)
        self.assertEqual(entry.target_model, 'SoftwareRequirement')
        self.assertEqual(entry.target_object_id, str(created.pk))
        self.assertEqual(entry.changes['event'], 'software_requirement_created')
        self.assertEqual(entry.changes['laboratory'], self.lab_a.code)
        self.assertEqual(entry.changes['software_name'], 'Power BI Desktop')
        self.assertEqual(entry.changes['expected_version'], '2.138.1452.0')
        self.assertEqual(entry.changes['applicable_resource_asset_tag'], self.res_a1.asset_tag)
        self.assertTrue(entry.changes['is_mandatory'])
        self.assertNotIn('license', json.dumps(entry.changes).lower())

        # Duplicate normalized name rejected without adding an audit record
        with self.assertRaises(ValidationError) as ctx_dup:
            create_software_requirement(
                laboratory=self.lab_a,
                actor=self.incharge_a,
                software_name='power bi desktop',
            )
        self.assertIn('software_name', ctx_dup.exception.message_dict)
        self.assertEqual(AuditLog.objects.count(), audit_before + 1)

    def test_update_notes_retire_reactivate_noop_and_duplicate_conflict(self):
        req = create_software_requirement(
            laboratory=self.lab_a,
            actor=self.incharge_a,
            software_name='MongoDB',
            expected_version='1.43.0',
            notes='Initial note',
        )
        verif = record_workstation_verification(
            workstation=self.ws_a,
            actor=self.incharge_a,
            confirmed_os_family=Workstation.OSFamily.LINUX,
            submitted_items=[
                {
                    'software_name': 'MongoDB',
                    'installed_version': '1.43.0',
                    'result': SoftwareVerificationItem.CheckResult.INSTALLED,
                }
            ],
        )

        # Notes update in place + no-op skip
        audit_before = AuditLog.objects.count()
        update_software_requirement_notes(
            requirement=req,
            actor=self.incharge_a,
            notes='  Updated note  ',
        )
        req.refresh_from_db()
        self.assertEqual(req.notes, 'Updated note')
        self.assertEqual(AuditLog.objects.count(), audit_before + 1)
        note_entry = AuditLog.objects.order_by('-timestamp').first()
        self.assertEqual(note_entry.action, AuditLog.AuditAction.UPDATE)
        self.assertEqual(note_entry.changes['event'], 'software_requirement_notes_updated')

        # Identical notes (modulo outer whitespace) are a no-op with no audit
        update_software_requirement_notes(
            requirement=req,
            actor=self.incharge_a,
            notes='  Updated note  ',
        )
        self.assertEqual(AuditLog.objects.count(), audit_before + 1)

        # Retire preserves verification snapshot + second retire is a no-op
        retire_software_requirement(
            requirement=req,
            actor=self.incharge_a,
            reason='Course revision',
        )
        req.refresh_from_db()
        self.assertFalse(req.is_active)
        self.assertEqual(AuditLog.objects.count(), audit_before + 2)
        self.assertEqual(
            AuditLog.objects.order_by('-timestamp').first().changes['event'],
            'software_requirement_retired',
        )
        self.assertTrue(
            SoftwareVerificationItem.objects.filter(verification=verif, requirement=req).exists()
        )

        retire_software_requirement(requirement=req, actor=self.incharge_a, reason='Repeat')
        self.assertEqual(AuditLog.objects.count(), audit_before + 2)

        # Reactivate when no duplicate exists + second reactivate is a no-op
        reactivate_software_requirement(requirement=req, actor=self.admin, reason='Restored')
        req.refresh_from_db()
        self.assertTrue(req.is_active)
        self.assertEqual(AuditLog.objects.count(), audit_before + 3)
        self.assertEqual(
            AuditLog.objects.order_by('-timestamp').first().changes['event'],
            'software_requirement_reactivated',
        )

        reactivate_software_requirement(requirement=req, actor=self.admin)
        self.assertEqual(AuditLog.objects.count(), audit_before + 3)

        # Duplicate conflict prevents reactivation without creating an audit record
        retire_software_requirement(requirement=req, actor=self.admin)
        create_software_requirement(
            laboratory=self.lab_a,
            actor=self.admin,
            software_name='mongodb',
            expected_version='7.0.0',
        )
        audit_before_conflict = AuditLog.objects.count()
        with self.assertRaises(ValidationError) as ctx_conflict:
            reactivate_software_requirement(requirement=req, actor=self.admin)
        self.assertIn('software_name', ctx_conflict.exception.message_dict)
        req.refresh_from_db()
        self.assertFalse(req.is_active)
        self.assertEqual(AuditLog.objects.count(), audit_before_conflict)

    def test_replace_requirement_atomic_success_noop_notes_only_and_rollback(self):
        req = create_software_requirement(
            laboratory=self.lab_a,
            actor=self.incharge_a,
            software_name='anaconda 3',
            expected_version='5.2.0',
            applicable_resource=self.res_a1,
            applicable_os_family=SoftwareRequirement.ApplicableOS.WINDOWS,
            is_mandatory=True,
            notes='Original note',
        )
        other_req = create_software_requirement(
            laboratory=self.lab_a,
            actor=self.incharge_a,
            software_name='Tableau',
            expected_version='2024.2',
        )

        # 1. Identical replacement is a no-op with no audit
        audit_before = AuditLog.objects.count()
        same_req = replace_software_requirement(
            requirement=req,
            actor=self.incharge_a,
        )
        self.assertEqual(same_req.pk, req.pk)
        self.assertEqual(AuditLog.objects.count(), audit_before)

        # 2. Notes-only replacement is rejected with ValidationError directing to update_software_requirement_notes()
        with self.assertRaises(ValidationError) as ctx_notes:
            replace_software_requirement(
                requirement=req,
                actor=self.incharge_a,
                notes='Different note only',
            )
        self.assertIn('update_software_requirement_notes', str(ctx_notes.exception))
        req.refresh_from_db()
        self.assertTrue(req.is_active)
        self.assertEqual(AuditLog.objects.count(), audit_before)

        # 3. Colliding software name rolls back the retirement atomically and leaves no audit
        with self.assertRaises(ValidationError) as ctx_dup:
            replace_software_requirement(
                requirement=req,
                actor=self.incharge_a,
                software_name='TABLEAU',
            )
        self.assertIn('software_name', ctx_dup.exception.message_dict)
        req.refresh_from_db()
        self.assertTrue(req.is_active)
        self.assertEqual(AuditLog.objects.count(), audit_before)
        self.assertEqual(other_req.is_active, True)

        # 4. Successful replacement: case-only rename + version bump + widen resource scope to None (lab-wide)
        replacement = replace_software_requirement(
            requirement=req,
            actor=self.incharge_a,
            software_name='Anaconda 3',
            expected_version='2024.10',
            applicable_resource=None,
            applicable_os_family=SoftwareRequirement.ApplicableOS.ANY,
            reason='Annual lab image upgrade',
        )
        req.refresh_from_db()
        self.assertFalse(req.is_active)
        self.assertTrue(replacement.is_active)
        self.assertNotEqual(replacement.pk, req.pk)
        self.assertEqual(replacement.software_name, 'Anaconda 3')
        self.assertEqual(replacement.expected_version, '2024.10')
        self.assertIsNone(replacement.applicable_resource_id)
        self.assertEqual(replacement.applicable_os_family, SoftwareRequirement.ApplicableOS.ANY)
        self.assertEqual(AuditLog.objects.count(), audit_before + 1)

        rep_audit = AuditLog.objects.order_by('-timestamp').first()
        self.assertEqual(rep_audit.action, AuditLog.AuditAction.UPDATE)
        self.assertEqual(rep_audit.target_model, 'SoftwareRequirement')
        self.assertEqual(rep_audit.target_object_id, str(replacement.pk))
        self.assertEqual(rep_audit.changes['event'], 'software_requirement_replaced')
        self.assertEqual(rep_audit.changes['retired_requirement_id'], str(req.pk))
        self.assertEqual(rep_audit.changes['replacement_requirement_id'], str(replacement.pk))
        self.assertEqual(rep_audit.changes['previous']['expected_version'], '5.2.0')
        self.assertEqual(rep_audit.changes['new']['expected_version'], '2024.10')
        self.assertEqual(rep_audit.changes['reason'], 'Annual lab image upgrade')

        # 5. Replacing an already retired requirement is rejected
        audit_before_retired = AuditLog.objects.count()
        with self.assertRaises(ValidationError) as ctx_retired:
            replace_software_requirement(
                requirement=req,
                actor=self.incharge_a,
                expected_version='2025.01',
            )
        self.assertIn('is_active', ctx_retired.exception.message_dict)
        self.assertEqual(AuditLog.objects.count(), audit_before_retired)

    def test_requirement_integrity_error_converted_to_validation_error(self):
        existing = create_software_requirement(
            laboratory=self.lab_a,
            actor=self.admin,
            software_name='Keil',
        )
        audit_before = AuditLog.objects.count()
        with patch(
            'apps.workstations.services._check_duplicate_active_requirement',
            return_value=None,
        ):
            with patch.object(
                SoftwareRequirement,
                'full_clean',
                return_value=None,
            ):
                with self.assertRaises(ValidationError) as ctx_create:
                    create_software_requirement(
                        laboratory=self.lab_a,
                        actor=self.admin,
                        software_name='keil',
                    )
                self.assertIn('software_name', ctx_create.exception.message_dict)
                self.assertEqual(AuditLog.objects.count(), audit_before)

        other = create_software_requirement(
            laboratory=self.lab_a,
            actor=self.admin,
            software_name='Xilinx',
        )
        retired_dup = SoftwareRequirement.objects.create(
            laboratory=self.lab_a,
            software_name='xilinx',
            is_active=False,
        )
        audit_before_rollback = AuditLog.objects.count()
        with patch(
            'apps.workstations.services._check_duplicate_active_requirement',
            return_value=None,
        ):
            with patch.object(SoftwareRequirement, 'full_clean', return_value=None):
                with self.assertRaises(ValidationError) as ctx_rollback:
                    replace_software_requirement(
                        requirement=existing,
                        actor=self.admin,
                        software_name='xilinx',
                        expected_version='14.7',
                    )
                self.assertIn('software_name', ctx_rollback.exception.message_dict)

                with self.assertRaises(ValidationError) as ctx_reactivate:
                    reactivate_software_requirement(
                        requirement=retired_dup,
                        actor=self.admin,
                    )
                self.assertIn('software_name', ctx_reactivate.exception.message_dict)
        existing.refresh_from_db()
        other.refresh_from_db()
        retired_dup.refresh_from_db()
        self.assertTrue(existing.is_active)
        self.assertTrue(other.is_active)
        self.assertFalse(retired_dup.is_active)
        self.assertEqual(AuditLog.objects.count(), audit_before_rollback)

    def test_batch_compliance_parity_query_cap_empty_zero_and_tiebreaker(self):
        # Empty list and empty generator -> 0 queries
        with self.assertNumQueries(0):
            self.assertEqual(compute_workstations_compliance_map([]), {})
        with self.assertNumQueries(0):
            self.assertEqual(compute_workstations_compliance_map(x for x in ()), {})

        # Build diverse states across BOTH labs (721A and 721B)
        # Lab A: mandatory ANY (Anaconda) + mandatory WINDOWS (Keil)
        create_software_requirement(
            laboratory=self.lab_a,
            actor=self.admin,
            software_name='Anaconda 3',
            expected_version='5.2.0',
            applicable_os_family=SoftwareRequirement.ApplicableOS.ANY,
            is_mandatory=True,
        )
        create_software_requirement(
            laboratory=self.lab_a,
            actor=self.admin,
            software_name='Keil',
            applicable_os_family=SoftwareRequirement.ApplicableOS.WINDOWS,
            is_mandatory=True,
        )
        # Lab B: optional only initially -> NOT_CONFIGURED / NO_REQUIREMENTS for ws_b
        create_software_requirement(
            laboratory=self.lab_b,
            actor=self.admin,
            software_name='Optional Viewer',
            is_mandatory=False,
        )

        ws_a_compliant = self.ws_a
        ws_a_non_compliant = self.ws_a_other_res
        ws_a_unverified = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=self.res_a1,
            code='721A-SVC-03',
        )
        ws_a_unresolved_os = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=self.res_a1,
            code='721A-SVC-04',
        )
        confirm_workstation_os(
            workstation=ws_a_unverified,
            actor=self.incharge_a,
            confirmed_os_family=Workstation.OSFamily.LINUX,
        )

        # Verify ws_a_compliant twice with identical timestamps to test deterministic -pk tie-breaker
        v_older = record_workstation_verification(
            workstation=ws_a_compliant,
            actor=self.incharge_a,
            confirmed_os_family=Workstation.OSFamily.WINDOWS,
            submitted_items=[
                {'software_name': 'Anaconda 3', 'result': SoftwareVerificationItem.CheckResult.MISSING},
                {'software_name': 'Keil', 'result': SoftwareVerificationItem.CheckResult.INSTALLED},
            ],
        )
        v_newer = record_workstation_verification(
            workstation=ws_a_compliant,
            actor=self.incharge_a,
            confirmed_os_family=Workstation.OSFamily.WINDOWS,
            submitted_items=[
                {
                    'software_name': 'Anaconda 3',
                    'installed_version': '5.2.0',
                    'result': SoftwareVerificationItem.CheckResult.INSTALLED,
                },
                {'software_name': 'Keil', 'result': SoftwareVerificationItem.CheckResult.INSTALLED},
            ],
        )
        fixed_ts = timezone.now()
        WorkstationVerification.objects.filter(pk__in=[v_older.pk, v_newer.pk]).update(
            verified_at=fixed_ts,
            created_at=fixed_ts,
        )
        expected_winner_pk = max(v_older.pk, v_newer.pk)

        record_workstation_verification(
            workstation=ws_a_non_compliant,
            actor=self.incharge_a,
            confirmed_os_family=Workstation.OSFamily.LINUX,
            submitted_items=[
                {'software_name': 'Anaconda 3', 'result': SoftwareVerificationItem.CheckResult.OUTDATED},
            ],
        )

        all_ws = [
            ws_a_compliant,
            ws_a_non_compliant,
            ws_a_unverified,
            ws_a_unresolved_os,
            self.ws_b,
        ]
        # Re-fetch materialized list fresh (simulating a single list view queryset)
        fresh_ws = list(
            Workstation.objects.filter(pk__in=[w.pk for w in all_ws]).order_by('code')
        )

        # Maximum 3 queries for the entire multi-lab batch
        with self.assertNumQueries(3):
            batch_map = compute_workstations_compliance_map(fresh_ws)

        self.assertEqual(set(batch_map.keys()), {w.pk for w in fresh_ws})

        # Exact parity with single-workstation compute_workstation_compliance()
        for ws in fresh_ws:
            single_res = compute_workstation_compliance(ws)
            self.assertEqual(batch_map[ws.pk], single_res)

        # Explicit state/reason assertions across every category
        self.assertEqual(batch_map[ws_a_compliant.pk].latest_verification.pk, expected_winner_pk)
        self.assertEqual(batch_map[ws_a_non_compliant.pk].state, ComplianceState.NON_COMPLIANT)
        self.assertEqual(batch_map[ws_a_non_compliant.pk].reason_code, ComplianceReason.REQUIREMENTS_UNSATISFIED)
        self.assertEqual(batch_map[ws_a_unverified.pk].state, ComplianceState.NOT_YET_VERIFIED)
        self.assertEqual(batch_map[ws_a_unverified.pk].reason_code, ComplianceReason.NO_VERIFICATION)
        self.assertEqual(batch_map[ws_a_unresolved_os.pk].state, ComplianceState.NOT_CONFIGURED)
        self.assertEqual(batch_map[ws_a_unresolved_os.pk].reason_code, ComplianceReason.OS_NOT_RECORDED)
        self.assertEqual(batch_map[self.ws_b.pk].state, ComplianceState.NOT_CONFIGURED)
        self.assertEqual(batch_map[self.ws_b.pk].reason_code, ComplianceReason.NO_REQUIREMENTS)

        # Generator input is materialized exactly once and yields identical map
        def ws_generator():
            yield from fresh_ws

        gen_map = compute_workstations_compliance_map(ws_generator())
        self.assertEqual(gen_map, batch_map)

    def test_compliance_summary_excludes_decommissioned_and_separates_statuses(self):
        create_software_requirement(
            laboratory=self.lab_a,
            actor=self.admin,
            software_name='Anaconda 3',
            expected_version='5.2.0',
            is_mandatory=True,
        )
        ws_op = self.ws_a
        ws_op.status = Workstation.OperationalStatus.OPERATIONAL
        ws_op.save(update_fields=['status'])

        ws_maint = self.ws_a_other_res
        ws_maint.status = Workstation.OperationalStatus.UNDER_MAINTENANCE
        ws_maint.save(update_fields=['status'])

        ws_oos = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=self.res_a1,
            code='721A-SUM-03',
            status=Workstation.OperationalStatus.OUT_OF_SERVICE,
        )
        ws_decomm = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=self.res_a1,
            code='721A-SUM-04',
            status=Workstation.OperationalStatus.DECOMMISSIONED,
        )
        # Lab B has no mandatory requirements -> NOT_CONFIGURED / NO_REQUIREMENTS
        ws_no_req = self.ws_b

        record_workstation_verification(
            workstation=ws_op,
            actor=self.incharge_a,
            confirmed_os_family=Workstation.OSFamily.WINDOWS,
            submitted_items=[
                {
                    'software_name': 'Anaconda 3',
                    'installed_version': '5.2.0',
                    'result': SoftwareVerificationItem.CheckResult.INSTALLED,
                }
            ],
        )
        record_workstation_verification(
            workstation=ws_maint,
            actor=self.incharge_a,
            confirmed_os_family=Workstation.OSFamily.LINUX,
            submitted_items=[
                {'software_name': 'Anaconda 3', 'result': SoftwareVerificationItem.CheckResult.MISSING}
            ],
        )

        workstations = [ws_op, ws_maint, ws_oos, ws_decomm, ws_no_req]
        summary = summarize_workstation_compliance(x for x in workstations)

        self.assertEqual(summary['total_input_count'], 5)
        self.assertEqual(summary['total_active_workstations'], 4)
        self.assertEqual(summary['decommissioned_excluded_count'], 1)
        self.assertEqual(summary['verified_active_count'], 2)
        self.assertNotIn('compliance_percentage', summary)

        self.assertEqual(summary['status_counts'][Workstation.OperationalStatus.OPERATIONAL], 1)
        self.assertEqual(summary['status_counts'][Workstation.OperationalStatus.UNDER_MAINTENANCE], 1)
        self.assertEqual(summary['status_counts'][Workstation.OperationalStatus.OUT_OF_SERVICE], 1)
        self.assertEqual(summary['status_counts'][Workstation.OperationalStatus.DECOMMISSIONED], 1)
        self.assertEqual(summary['status_counts'][Workstation.OperationalStatus.UNKNOWN], 1)

        self.assertEqual(summary['compliance_counts'][ComplianceState.COMPLIANT], 1)
        self.assertEqual(summary['compliance_counts'][ComplianceState.NON_COMPLIANT], 1)
        self.assertEqual(summary['compliance_counts'][ComplianceState.NOT_YET_VERIFIED], 1)
        self.assertEqual(summary['compliance_counts'][ComplianceState.NOT_CONFIGURED], 1)
        self.assertEqual(sum(summary['compliance_counts'].values()), 4)
        self.assertEqual(sum(summary['reason_counts'].values()), 4)

        # Reusing a precomputed compliance_map executes 0 queries
        precomputed = compute_workstations_compliance_map(workstations)
        with self.assertNumQueries(0):
            reused_summary = summarize_workstation_compliance(
                workstations,
                compliance_map=precomputed,
            )
        self.assertEqual(reused_summary, summary)

    def test_get_verifier_display_name_privacy_and_missing_account(self):
        self.assertEqual(get_verifier_display_name(None), 'account removed')

        self.incharge_a.first_name = 'Priya'
        self.incharge_a.last_name = 'Nair'
        self.incharge_a.save(update_fields=['first_name', 'last_name'])
        display_full = get_verifier_display_name(self.incharge_a)
        self.assertEqual(display_full, 'Priya Nair')
        self.assertNotIn(self.incharge_a.email, display_full)
        self.assertNotIn(self.incharge_a.university_id, display_full)

        self.incharge_b.first_name = ''
        self.incharge_b.last_name = ''
        self.incharge_b.save(update_fields=['first_name', 'last_name'])
        display_user = get_verifier_display_name(self.incharge_b)
        self.assertEqual(display_user, 'svc_incharge_b')
        self.assertNotIn(self.incharge_b.email, display_user)
        self.assertNotIn(self.incharge_b.university_id, display_user)


class SoftwareRequirementConcurrencyTests(TransactionTestCase):
    def setUp(self):
        call_command('seed_aiml_inventory')
        self.lab_a = Laboratory.objects.get(room_number='721A')
        self.admin = User.objects.create_user(
            username='sw_conc_admin',
            email='sw_conc_admin@college.edu',
            university_id='ADM-SW-CONC',
            password='Password123!',
            role=User.Role.ADMIN,
            must_change_password=False,
        )

    def test_concurrent_requirement_create_allows_only_one_and_converts_integrity_error(self):
        barrier = threading.Barrier(2)
        outcomes = []
        lock = threading.Lock()

        def worker(name_variant):
            try:
                barrier.wait(timeout=5)
                req = create_software_requirement(
                    laboratory=self.lab_a,
                    actor=self.admin,
                    software_name=name_variant,
                )
                with lock:
                    outcomes.append(('ok', req.pk))
            except ValidationError as exc:
                with lock:
                    outcomes.append(('validation_error', str(exc)))
            except Exception as exc:
                with lock:
                    outcomes.append(('unexpected', type(exc).__name__, str(exc)))
            finally:
                connections.close_all()

        t1 = threading.Thread(target=worker, args=('Anaconda 3',))
        t2 = threading.Thread(target=worker, args=('anaconda 3',))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        self.assertFalse(t1.is_alive(), "First worker thread did not finish.")
        self.assertFalse(t2.is_alive(), "Second worker thread did not finish.")

        self.assertEqual(
            SoftwareRequirement.objects.filter(
                laboratory=self.lab_a,
                is_active=True,
                software_name__iexact='anaconda 3',
            ).count(),
            1,
        )
        statuses = sorted(item[0] for item in outcomes)
        self.assertEqual(statuses, ['ok', 'validation_error'])
        self.assertEqual(
            AuditLog.objects.filter(
                target_model='SoftwareRequirement',
                changes__event='software_requirement_created',
            ).count(),
            1,
        )


class WorkstationWebViewsAndFormsTests(TestCase):
    def setUp(self):
        call_command('seed_aiml_inventory')
        self.dept_aiml = Department.objects.get(code='AIML')
        self.lab_a = Laboratory.objects.get(room_number='721A')
        self.lab_b = Laboratory.objects.get(room_number='721B')
        self.desktop_cat = ResourceCategory.objects.get(slug='computer-equipment')
        self.consumable_cat = ResourceCategory.objects.create(
            name='Web Test Cables',
            slug='web-test-cables',
            is_consumable=True,
        )

        self.dept_other = Department.objects.create(
            name='Department of Computer Science & Engineering',
            code='CSE',
        )
        self.lab_other_dept = Laboratory.objects.create(
            department=self.dept_other,
            name='CSE Systems Lab',
            code='CSE-LAB-101',
            building='Main Block',
            room_number='101',
            seating_capacity=20,
            total_workstations=20,
            is_active=True,
        )

        self.res_a1 = Resource.objects.get(asset_tag='BIT-AIML-721A-01')
        self.desktop_b = Resource.objects.get(asset_tag='BIT-AIML-721B-02')
        self.projector_a = Resource.objects.get(asset_tag='BIT-AIML-721A-03')

        self.small_desktop_a = Resource.objects.create(
            asset_tag='WEB-721A-PC-PAIR',
            name='Desktop Computer',
            category=self.desktop_cat,
            laboratory=self.lab_a,
            brand='Dell',
            model_number='OptiPlex 5090',
            quantity=2,
            available_quantity=2,
            storage_location='Room 721A',
        )
        self.unbranded_desktop_a = Resource.objects.create(
            asset_tag='WEB-721A-UNBRANDED',
            name='Desktop Computer',
            category=self.desktop_cat,
            laboratory=self.lab_a,
            brand='',
            model_number='',
            brand_model='',
            quantity=3,
            available_quantity=3,
            storage_location='Room 721A',
        )
        self.desktop_other_dept = Resource.objects.create(
            asset_tag='CSE-101-PC-01',
            name='Desktop Computer',
            category=self.desktop_cat,
            laboratory=self.lab_other_dept,
            quantity=5,
            available_quantity=5,
            storage_location='Room 101',
        )
        self.consumable_res_a = Resource(
            asset_tag='WEB-721A-CONS-01',
            name='LAN Patch Cord',
            category=self.consumable_cat,
            laboratory=self.lab_a,
            quantity=10,
            available_quantity=10,
            storage_location='Room 721A',
        )
        self.consumable_res_a.save()

        self.incharge_a = User.objects.create_user(
            username='web_incharge_a',
            email='web_incharge_a@college.edu',
            university_id='STF-WEB-01',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            department=self.dept_aiml,
            must_change_password=False,
        )
        self.lab_a.in_charge = self.incharge_a
        self.lab_a.save(update_fields=['in_charge'])

        self.incharge_b = User.objects.create_user(
            username='web_incharge_b',
            email='web_incharge_b@college.edu',
            university_id='STF-WEB-02',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            department=self.dept_aiml,
            must_change_password=False,
        )
        self.lab_b.in_charge = self.incharge_b
        self.lab_b.save(update_fields=['in_charge'])

        self.admin = User.objects.create_user(
            username='web_admin',
            email='web_admin@college.edu',
            university_id='ADM-WEB-01',
            password='Password123!',
            role=User.Role.ADMIN,
            department=self.dept_aiml,
            must_change_password=False,
        )
        self.superuser = User.objects.create_superuser(
            username='web_superuser',
            email='web_superuser@college.edu',
            university_id='SUP-WEB-01',
            password='Password123!',
        )
        self.faculty_aiml = User.objects.create_user(
            username='web_faculty_aiml',
            email='web_faculty_aiml@college.edu',
            university_id='FAC-WEB-01',
            password='Password123!',
            role=User.Role.FACULTY,
            department=self.dept_aiml,
            must_change_password=False,
        )
        self.faculty_hod = User.objects.create_user(
            username='web_faculty_hod',
            email='web_faculty_hod@college.edu',
            university_id='FAC-HOD-01',
            password='Password123!',
            role=User.Role.FACULTY,
            department=self.dept_aiml,
            must_change_password=False,
        )
        self.dept_aiml.hod = self.faculty_hod
        self.dept_aiml.save(update_fields=['hod'])

        self.faculty_no_dept = User.objects.create_user(
            username='web_faculty_nodept',
            email='web_faculty_nodept@college.edu',
            university_id='FAC-NONE-01',
            password='Password123!',
            role=User.Role.FACULTY,
            department=None,
            must_change_password=False,
        )
        self.student = User.objects.create_user(
            username='web_student',
            email='web_student@college.edu',
            university_id='1BI22AI201',
            password='Password123!',
            role=User.Role.STUDENT,
            department=self.dept_aiml,
            must_change_password=False,
        )

        self.ws_a = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=self.res_a1,
            code='721A-WEB-01',
            hostname='secret-host-721a.internal',
            ip_address='10.200.72.55',
            seat_location='Row 1 Seat 1',
            status=Workstation.OperationalStatus.OPERATIONAL,
        )
        self.ws_b = Workstation.objects.create(
            laboratory=self.lab_b,
            resource=self.desktop_b,
            code='721B-WEB-01',
            hostname='host-721b.internal',
            ip_address='10.200.72.99',
            seat_location='Row 2 Seat 3',
            status=Workstation.OperationalStatus.UNKNOWN,
        )
        self.ws_other_dept = Workstation.objects.create(
            laboratory=self.lab_other_dept,
            resource=self.desktop_other_dept,
            code='CSE-101-PC-01',
        )

    def _extract_resources_json(self, response):
        html = response.content.decode('utf-8')
        match = re.search(
            r'<script id="workstation-resources-data" type="application/json">(.*?)</script>',
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(match, "Expected json_script payload 'workstation-resources-data' in HTML.")
        return json.loads(match.group(1))

    def test_role_and_url_permission_matrix_and_auth_redirects(self):
        list_url = reverse('workstations:workstation_list')
        create_url = reverse('workstations:workstation_create')
        detail_a_url = reverse('workstations:workstation_detail', args=[self.ws_a.pk])
        edit_a_url = reverse('workstations:workstation_edit', args=[self.ws_a.pk])
        status_a_url = reverse('workstations:workstation_status', args=[self.ws_a.pk])
        detail_b_url = reverse('workstations:workstation_detail', args=[self.ws_b.pk])
        edit_b_url = reverse('workstations:workstation_edit', args=[self.ws_b.pk])
        status_b_url = reverse('workstations:workstation_status', args=[self.ws_b.pk])

        all_urls = (list_url, create_url, detail_a_url, edit_a_url, status_a_url)

        # Anonymous users redirect to login on GET and POST
        self.client.logout()
        login_url = reverse('users:login')
        for url in all_urls:
            resp = self.client.get(url)
            self.assertRedirects(resp, f"{login_url}?next={url}")
        for write_url in (create_url, edit_a_url, status_a_url):
            resp = self.client.post(write_url, {})
            self.assertRedirects(resp, f"{login_url}?next={write_url}")

        # Users with must_change_password=True redirect to password change and do not see sidebar link
        pw_change_url = reverse('users:password_change')
        for user_obj in (self.admin, self.incharge_a, self.faculty_aiml):
            user_obj.must_change_password = True
            user_obj.save(update_fields=['must_change_password'])
            self.client.force_login(user_obj)
            for url in all_urls:
                self.assertRedirects(self.client.get(url), pw_change_url, fetch_redirect_response=False)
            pw_page = self.client.get(pw_change_url)
            self.assertEqual(pw_page.status_code, 200)
            self.assertNotContains(pw_page, f'href="{list_url}"')
            user_obj.must_change_password = False
            user_obj.save(update_fields=['must_change_password'])

        # Student: 403 on all 5 URLs and sidebar link hidden
        self.client.force_login(self.student)
        for url in all_urls:
            self.assertEqual(self.client.get(url).status_code, 403)
        for write_url in (create_url, edit_a_url, status_a_url):
            self.assertEqual(self.client.post(write_url, {}).status_code, 403)
        student_dash = self.client.get(reverse('core:student_dashboard'))
        self.assertEqual(student_dash.status_code, 200)
        self.assertNotContains(student_dash, f'href="{list_url}"')

        # Faculty: list and same-department detail allowed; create/edit/status denied; cross-dept detail 404
        self.client.force_login(self.faculty_aiml)
        faculty_list = self.client.get(list_url)
        self.assertEqual(faculty_list.status_code, 200)
        self.assertContains(faculty_list, f'href="{list_url}"')
        self.assertEqual(self.client.get(detail_a_url).status_code, 200)
        self.assertEqual(
            self.client.get(reverse('workstations:workstation_detail', args=[self.ws_other_dept.pk])).status_code,
            404,
        )
        for denied_url in (create_url, edit_a_url, status_a_url):
            self.assertEqual(self.client.get(denied_url).status_code, 403)
            self.assertEqual(self.client.post(denied_url, {}).status_code, 403)

        # Assigned Lab In-Charge: Lab A allowed; Lab B denied
        self.client.force_login(self.incharge_a)
        for allowed_url in all_urls:
            resp = self.client.get(allowed_url)
            self.assertEqual(resp.status_code, 200)
        self.assertContains(self.client.get(list_url), f'href="{list_url}"')
        for lab_b_url in (detail_b_url, edit_b_url, status_b_url):
            self.assertEqual(self.client.get(lab_b_url).status_code, 404)

        # Unassigned Lab In-Charge for Lab A (assigned to Lab B): Lab A denied
        self.client.force_login(self.incharge_b)
        for lab_a_url in (detail_a_url, edit_a_url, status_a_url):
            self.assertEqual(self.client.get(lab_a_url).status_code, 404)

        # Admin and superuser: all 5 URLs permitted across both labs
        for privileged_user in (self.admin, self.superuser):
            self.client.force_login(privileged_user)
            for url in (list_url, create_url, detail_a_url, edit_a_url, status_a_url, detail_b_url, edit_b_url, status_b_url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_cross_lab_object_access_idor_and_audit_isolation(self):
        self.client.force_login(self.incharge_a)
        audit_before = AuditLog.objects.count()
        ws_b_before = (
            self.ws_b.code,
            self.ws_b.hostname,
            self.ws_b.ip_address,
            self.ws_b.seat_location,
            self.ws_b.status,
            self.ws_b.os_family,
            self.ws_b.laboratory_id,
            self.ws_b.resource_id,
        )

        # Cross-lab GETs denied
        self.assertEqual(
            self.client.get(reverse('workstations:workstation_detail', args=[self.ws_b.pk])).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(reverse('workstations:workstation_edit', args=[self.ws_b.pk])).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(reverse('workstations:workstation_status', args=[self.ws_b.pk])).status_code,
            404,
        )

        # Forged cross-lab edit and status POSTs denied without DB or AuditLog mutation
        edit_resp = self.client.post(
            reverse('workstations:workstation_edit', args=[self.ws_b.pk]),
            {
                'code': '721B-HIJACKED',
                'hostname': 'hijacked-host',
                'ip_address': '10.9.9.9',
                'seat_location': 'Hijacked Seat',
            },
        )
        self.assertEqual(edit_resp.status_code, 404)

        status_resp = self.client.post(
            reverse('workstations:workstation_status', args=[self.ws_b.pk]),
            {
                'status': Workstation.OperationalStatus.DECOMMISSIONED,
                'audit_reason': 'Unauthorized decommission attempt',
            },
        )
        self.assertEqual(status_resp.status_code, 404)

        # Cross-lab registration POST by Lab-In-Charge A rejected
        create_resp = self.client.post(
            reverse('workstations:workstation_create'),
            {
                'laboratory': str(self.lab_b.pk),
                'resource': str(self.desktop_b.pk),
                'code': '721B-FORGED-REG',
                'status': Workstation.OperationalStatus.UNKNOWN,
            },
        )
        self.assertEqual(create_resp.status_code, 200)
        self.assertFalse(Workstation.objects.filter(code='721B-FORGED-REG').exists())

        self.ws_b.refresh_from_db()
        self.assertEqual(
            (
                self.ws_b.code,
                self.ws_b.hostname,
                self.ws_b.ip_address,
                self.ws_b.seat_location,
                self.ws_b.status,
                self.ws_b.os_family,
                self.ws_b.laboratory_id,
                self.ws_b.resource_id,
            ),
            ws_b_before,
        )
        self.assertEqual(AuditLog.objects.count(), audit_before)

    def test_forged_input_and_invalid_resource_categories_rejected(self):
        self.client.force_login(self.admin)

        # 1. Inject os_family into registration POST -> must remain UNSPECIFIED
        reg_resp = self.client.post(
            reverse('workstations:workstation_create'),
            {
                'laboratory': str(self.lab_a.pk),
                'resource': str(self.res_a1.pk),
                'code': '721A-OS-INJ',
                'hostname': 'host-os-inj',
                'ip_address': '10.200.72.60',
                'os_family': Workstation.OSFamily.LINUX,
                'status': Workstation.OperationalStatus.UNKNOWN,
                'seat_location': 'Row 3 Seat 1',
            },
        )
        created_ws = Workstation.objects.get(code='721A-OS-INJ')
        self.assertRedirects(reg_resp, reverse('workstations:workstation_detail', args=[created_ws.pk]))
        self.assertEqual(created_ws.os_family, Workstation.OSFamily.UNSPECIFIED)

        # 2. Inject laboratory, resource, os_family, and status into edit POST -> protected fields unchanged
        edit_resp = self.client.post(
            reverse('workstations:workstation_edit', args=[created_ws.pk]),
            {
                'laboratory': str(self.lab_b.pk),
                'resource': str(self.desktop_b.pk),
                'os_family': Workstation.OSFamily.WINDOWS,
                'status': Workstation.OperationalStatus.DECOMMISSIONED,
                'code': '721A-OS-INJ-EDITED',
                'hostname': 'host-os-inj-edited',
                'ip_address': '10.200.72.61',
                'seat_location': 'Row 3 Seat 2',
            },
        )
        self.assertRedirects(edit_resp, reverse('workstations:workstation_detail', args=[created_ws.pk]))
        created_ws.refresh_from_db()
        self.assertEqual(created_ws.laboratory_id, self.lab_a.pk)
        self.assertEqual(created_ws.resource_id, self.res_a1.pk)
        self.assertEqual(created_ws.os_family, Workstation.OSFamily.UNSPECIFIED)
        self.assertEqual(created_ws.status, Workstation.OperationalStatus.UNKNOWN)
        self.assertEqual(created_ws.code, '721A-OS-INJ-EDITED')
        self.assertEqual(created_ws.hostname, 'host-os-inj-edited')

        # 3. Cross-lab, non-desktop category, and consumable Resources rejected on registration
        audit_before_invalid = AuditLog.objects.count()
        ws_count_before = Workstation.objects.count()
        for idx, bad_resource in enumerate((self.desktop_b, self.projector_a, self.consumable_res_a), start=1):
            bad_resp = self.client.post(
                reverse('workstations:workstation_create'),
                {
                    'laboratory': str(self.lab_a.pk),
                    'resource': str(bad_resource.pk),
                    'code': f'721A-BADRES-{idx}',
                    'status': Workstation.OperationalStatus.UNKNOWN,
                },
            )
            self.assertEqual(bad_resp.status_code, 200)
            self.assertIn('resource', bad_resp.context['form'].errors)
        self.assertEqual(Workstation.objects.count(), ws_count_before)
        self.assertEqual(AuditLog.objects.count(), audit_before_invalid)

    def test_faculty_privacy_readonly_and_hod_designation_isolation(self):
        # Create an audit entry on ws_a so we prove Recent Audit History is withheld from Faculty
        self.client.force_login(self.admin)
        self.client.post(
            reverse('workstations:workstation_edit', args=[self.ws_a.pk]),
            {
                'code': self.ws_a.code,
                'hostname': self.ws_a.hostname,
                'ip_address': self.ws_a.ip_address,
                'seat_location': 'Row 1 Seat 9',
            },
        )

        list_url = reverse('workstations:workstation_list')
        detail_url = reverse('workstations:workstation_detail', args=[self.ws_a.pk])
        create_url = reverse('workstations:workstation_create')
        edit_url = reverse('workstations:workstation_edit', args=[self.ws_a.pk])
        status_url = reverse('workstations:workstation_status', args=[self.ws_a.pk])

        # Regular Faculty and HOD-designated Faculty (still role=FACULTY) share strict read-only, privacy-safe view
        for faculty_user in (self.faculty_aiml, self.faculty_hod):
            self.client.force_login(faculty_user)

            list_resp = self.client.get(list_url)
            self.assertEqual(list_resp.status_code, 200)
            self.assertContains(list_resp, self.ws_a.code)
            self.assertContains(list_resp, 'placeholder="Code, seat, tag, or lab..."')
            self.assertNotContains(list_resp, '<th>Hostname</th>')
            self.assertNotContains(list_resp, self.ws_a.hostname)
            self.assertNotContains(list_resp, str(self.ws_a.ip_address))
            self.assertNotContains(list_resp, 'Register Workstation')
            self.assertNotContains(list_resp, create_url)
            self.assertNotContains(list_resp, edit_url)
            self.assertNotContains(list_resp, status_url)
            self.assertNotContains(list_resp, 'Provision User')

            # Faculty cannot discover hostnames via ?q= search
            host_probe_resp = self.client.get(list_url, {'q': 'secret-host-721a'})
            self.assertEqual(host_probe_resp.status_code, 200)
            self.assertEqual(list(host_probe_resp.context['workstations']), [])
            self.assertContains(host_probe_resp, 'colspan="7"')

            detail_resp = self.client.get(detail_url)
            self.assertEqual(detail_resp.status_code, 200)
            self.assertContains(detail_resp, self.ws_a.code)
            self.assertFalse(detail_resp.context['can_manage_workstation'])
            self.assertEqual(list(detail_resp.context['recent_audit_logs']), [])
            self.assertNotContains(detail_resp, '<dt class="col-sm-4 text-muted mb-2">Hostname</dt>')
            self.assertNotContains(detail_resp, '<dt class="col-sm-4 text-muted mb-2">IP Address</dt>')
            self.assertNotContains(detail_resp, self.ws_a.hostname)
            self.assertNotContains(detail_resp, str(self.ws_a.ip_address))
            self.assertNotContains(detail_resp, 'Recent Audit History')
            self.assertNotContains(detail_resp, 'Edit Details')
            self.assertNotContains(detail_resp, 'Change Status')
            self.assertNotContains(detail_resp, edit_url)
            self.assertNotContains(detail_resp, status_url)

            for write_url in (create_url, edit_url, status_url):
                self.assertEqual(self.client.get(write_url).status_code, 403)
                self.assertEqual(self.client.post(write_url, {}).status_code, 403)

        # Admin and assigned Lab In-Charge retain hostname/IP visibility and hostname search
        for manager_user in (self.admin, self.incharge_a):
            self.client.force_login(manager_user)
            mgr_list = self.client.get(list_url, {'q': 'secret-host-721a'})
            self.assertEqual(mgr_list.status_code, 200)
            self.assertEqual(list(mgr_list.context['workstations']), [self.ws_a])
            self.assertContains(mgr_list, '<th>Hostname</th>')
            self.assertContains(mgr_list, self.ws_a.hostname)
            self.assertContains(mgr_list, str(self.ws_a.ip_address))

            mgr_detail = self.client.get(detail_url)
            self.assertEqual(mgr_detail.status_code, 200)
            self.assertContains(mgr_detail, self.ws_a.hostname)
            self.assertContains(mgr_detail, str(self.ws_a.ip_address))

        # Faculty without an assigned department sees zero workstation records
        self.client.force_login(self.faculty_no_dept)
        no_dept_list = self.client.get(list_url)
        self.assertEqual(no_dept_list.status_code, 200)
        self.assertEqual(no_dept_list.context['total_workstations'], 0)
        self.assertContains(no_dept_list, 'colspan="7"')
        self.assertNotContains(no_dept_list, self.ws_a.code)
        self.assertEqual(self.client.get(detail_url).status_code, 404)

    def test_status_reason_requirements_and_noop_audit_behavior(self):
        self.client.force_login(self.incharge_a)
        status_url = reverse('workstations:workstation_status', args=[self.ws_a.pk])
        detail_url = reverse('workstations:workstation_detail', args=[self.ws_a.pk])

        # Blank or whitespace reason rejected for DECOMMISSIONED and OUT_OF_SERVICE
        for critical_status in (
            Workstation.OperationalStatus.DECOMMISSIONED,
            Workstation.OperationalStatus.OUT_OF_SERVICE,
        ):
            for blank_reason in ('', '   '):
                audit_before = AuditLog.objects.count()
                resp = self.client.post(
                    status_url,
                    {'status': critical_status, 'audit_reason': blank_reason},
                )
                self.assertEqual(resp.status_code, 200)
                self.assertIn('audit_reason', resp.context['form'].errors)
                self.ws_a.refresh_from_db()
                self.assertEqual(self.ws_a.status, Workstation.OperationalStatus.OPERATIONAL)
                self.assertEqual(AuditLog.objects.count(), audit_before)

        # Blank reason allowed for non-critical transitions (e.g., UNDER_MAINTENANCE, OPERATIONAL)
        audit_before = AuditLog.objects.count()
        maint_resp = self.client.post(
            status_url,
            {'status': Workstation.OperationalStatus.UNDER_MAINTENANCE, 'audit_reason': ''},
        )
        self.assertRedirects(maint_resp, detail_url)
        self.ws_a.refresh_from_db()
        self.assertEqual(self.ws_a.status, Workstation.OperationalStatus.UNDER_MAINTENANCE)
        self.assertEqual(AuditLog.objects.count(), audit_before + 1)
        maint_log = AuditLog.objects.order_by('-timestamp').first()
        self.assertEqual(maint_log.changes.get('new_status'), Workstation.OperationalStatus.UNDER_MAINTENANCE)
        self.assertNotIn('reason', maint_log.changes)

        # No-op status submission does not create an audit entry
        noop_resp = self.client.post(
            status_url,
            {'status': Workstation.OperationalStatus.UNDER_MAINTENANCE, 'audit_reason': 'Same status'},
        )
        self.assertRedirects(noop_resp, detail_url)
        self.assertEqual(AuditLog.objects.count(), audit_before + 1)

        # Non-empty reason accepted and recorded for OUT_OF_SERVICE and DECOMMISSIONED
        oos_resp = self.client.post(
            status_url,
            {'status': Workstation.OperationalStatus.OUT_OF_SERVICE, 'audit_reason': 'Motherboard failure'},
        )
        self.assertRedirects(oos_resp, detail_url)
        self.assertEqual(AuditLog.objects.count(), audit_before + 2)
        oos_log = AuditLog.objects.order_by('-timestamp').first()
        self.assertEqual(oos_log.changes.get('reason'), 'Motherboard failure')

        # Unchanged critical status (OUT_OF_SERVICE -> OUT_OF_SERVICE) allows blank reason as a no-op
        oos_noop = self.client.post(
            status_url,
            {'status': Workstation.OperationalStatus.OUT_OF_SERVICE, 'audit_reason': ''},
        )
        self.assertRedirects(oos_noop, detail_url)
        self.assertEqual(AuditLog.objects.count(), audit_before + 2)

        # Actual transition OUT_OF_SERVICE -> DECOMMISSIONED still rejects blank reason
        decomm_blank = self.client.post(
            status_url,
            {'status': Workstation.OperationalStatus.DECOMMISSIONED, 'audit_reason': '   '},
        )
        self.assertEqual(decomm_blank.status_code, 200)
        self.assertIn('audit_reason', decomm_blank.context['form'].errors)
        self.ws_a.refresh_from_db()
        self.assertEqual(self.ws_a.status, Workstation.OperationalStatus.OUT_OF_SERVICE)
        self.assertEqual(AuditLog.objects.count(), audit_before + 2)

        decomm_resp = self.client.post(
            status_url,
            {'status': Workstation.OperationalStatus.DECOMMISSIONED, 'audit_reason': 'End of lifecycle'},
        )
        self.assertRedirects(decomm_resp, detail_url)
        self.assertEqual(AuditLog.objects.count(), audit_before + 3)
        decomm_log = AuditLog.objects.order_by('-timestamp').first()
        self.assertEqual(decomm_log.changes.get('new_status'), Workstation.OperationalStatus.DECOMMISSIONED)
        self.assertEqual(decomm_log.changes.get('reason'), 'End of lifecycle')

        # Unchanged critical status (DECOMMISSIONED -> DECOMMISSIONED) allows blank reason as a no-op
        decomm_noop = self.client.post(
            status_url,
            {'status': Workstation.OperationalStatus.DECOMMISSIONED, 'audit_reason': ''},
        )
        self.assertRedirects(decomm_noop, detail_url)
        self.assertEqual(AuditLog.objects.count(), audit_before + 3)

    def test_http_capacity_decommission_reactivation_and_hostname_reuse(self):
        self.client.force_login(self.incharge_a)
        create_url = reverse('workstations:workstation_create')

        # Fill capacity (quantity=2) through registration view
        self.client.post(
            create_url,
            {
                'laboratory': str(self.lab_a.pk),
                'resource': str(self.small_desktop_a.pk),
                'code': '721A-HCAP-01',
                'hostname': 'reusable-host-01',
                'status': Workstation.OperationalStatus.OPERATIONAL,
            },
        )
        self.client.post(
            create_url,
            {
                'laboratory': str(self.lab_a.pk),
                'resource': str(self.small_desktop_a.pk),
                'code': '721A-HCAP-02',
                'hostname': 'fixed-host-02',
                'status': Workstation.OperationalStatus.UNKNOWN,
            },
        )
        ws1 = Workstation.objects.get(code='721A-HCAP-01')
        ws2 = Workstation.objects.get(code='721A-HCAP-02')

        # Exceeding Resource.quantity fails cleanly without creating workstation
        overflow_resp = self.client.post(
            create_url,
            {
                'laboratory': str(self.lab_a.pk),
                'resource': str(self.small_desktop_a.pk),
                'code': '721A-HCAP-03',
                'status': Workstation.OperationalStatus.UNKNOWN,
            },
        )
        self.assertEqual(overflow_resp.status_code, 200)
        self.assertIn('resource', overflow_resp.context['form'].errors)
        self.assertFalse(Workstation.objects.filter(code='721A-HCAP-03').exists())

        # Decommissioning ws1 frees capacity slot & releases hostname without altering Resource quantities
        self.client.post(
            reverse('workstations:workstation_status', args=[ws1.pk]),
            {'status': Workstation.OperationalStatus.DECOMMISSIONED, 'audit_reason': 'Replaced unit'},
        )
        ws1.refresh_from_db()
        self.assertEqual(ws1.status, Workstation.OperationalStatus.DECOMMISSIONED)
        self.small_desktop_a.refresh_from_db()
        self.assertEqual(self.small_desktop_a.quantity, 2)
        self.assertEqual(self.small_desktop_a.available_quantity, 2)

        # Replacement workstation on small_desktop_a uses a distinct hostname so capacity isolation is unambiguous
        reg_ws3 = self.client.post(
            create_url,
            {
                'laboratory': str(self.lab_a.pk),
                'resource': str(self.small_desktop_a.pk),
                'code': '721A-HCAP-03',
                'hostname': 'replacement-host-03',
                'status': Workstation.OperationalStatus.OPERATIONAL,
            },
        )
        ws3 = Workstation.objects.get(code='721A-HCAP-03')
        self.assertRedirects(reg_ws3, reverse('workstations:workstation_detail', args=[ws3.pk]))

        # Reactivating ws1 while small_desktop_a is at capacity (2/2) fails strictly on capacity
        audit_before_react_fail = AuditLog.objects.count()
        react_cap_fail = self.client.post(
            reverse('workstations:workstation_status', args=[ws1.pk]),
            {'status': Workstation.OperationalStatus.OPERATIONAL, 'audit_reason': 'Try reactivate at cap'},
        )
        self.assertEqual(react_cap_fail.status_code, 200)
        self.assertTrue(react_cap_fail.context['form'].non_field_errors())
        self.assertContains(react_cap_fail, 'cannot exceed resource quantity')
        ws1.refresh_from_db()
        self.assertEqual(ws1.status, Workstation.OperationalStatus.DECOMMISSIONED)
        self.assertEqual(AuditLog.objects.count(), audit_before_react_fail)

        # Hostname reuse after decommissioning succeeds on another resource group with free capacity
        reg_ws4 = self.client.post(
            create_url,
            {
                'laboratory': str(self.lab_a.pk),
                'resource': str(self.res_a1.pk),
                'code': '721A-HCAP-04',
                'hostname': 'reusable-host-01',
                'status': Workstation.OperationalStatus.OPERATIONAL,
            },
        )
        ws4 = Workstation.objects.get(code='721A-HCAP-04')
        self.assertRedirects(reg_ws4, reverse('workstations:workstation_detail', args=[ws4.pk]))

        # Decommission ws2 to free capacity (1/2); reactivating ws1 now fails strictly on hostname conflict
        self.client.post(
            reverse('workstations:workstation_status', args=[ws2.pk]),
            {'status': Workstation.OperationalStatus.DECOMMISSIONED, 'audit_reason': 'Free slot'},
        )
        react_host_fail = self.client.post(
            reverse('workstations:workstation_status', args=[ws1.pk]),
            {'status': Workstation.OperationalStatus.OPERATIONAL, 'audit_reason': 'Try reactivate with dup host'},
        )
        self.assertEqual(react_host_fail.status_code, 200)
        self.assertIn('status', react_host_fail.context['form'].errors)
        ws1.refresh_from_db()
        self.assertEqual(ws1.status, Workstation.OperationalStatus.DECOMMISSIONED)

        # Decommission ws4 to release hostname too -> reactivation of ws1 succeeds
        self.client.post(
            reverse('workstations:workstation_status', args=[ws4.pk]),
            {'status': Workstation.OperationalStatus.DECOMMISSIONED, 'audit_reason': 'Release hostname'},
        )
        react_ok = self.client.post(
            reverse('workstations:workstation_status', args=[ws1.pk]),
            {'status': Workstation.OperationalStatus.OPERATIONAL, 'audit_reason': 'Restored to service'},
        )
        self.assertRedirects(react_ok, reverse('workstations:workstation_detail', args=[ws1.pk]))
        ws1.refresh_from_db()
        self.assertEqual(ws1.status, Workstation.OperationalStatus.OPERATIONAL)

        self.small_desktop_a.refresh_from_db()
        self.assertEqual(self.small_desktop_a.quantity, 2)
        self.assertEqual(self.small_desktop_a.available_quantity, 2)

    def test_audit_logging_for_create_edit_and_noops(self):
        self.client.force_login(self.incharge_a)
        audit_start = AuditLog.objects.count()

        # Successful registration creates CREATE AuditLog
        reg_resp = self.client.post(
            reverse('workstations:workstation_create'),
            {
                'laboratory': str(self.lab_a.pk),
                'resource': str(self.res_a1.pk),
                'code': '721A-AUD-01',
                'hostname': 'aud-host-01',
                'ip_address': '10.200.72.80',
                'status': Workstation.OperationalStatus.UNKNOWN,
                'seat_location': 'Row 4 Seat 1',
            },
        )
        ws = Workstation.objects.get(code='721A-AUD-01')
        self.assertRedirects(reg_resp, reverse('workstations:workstation_detail', args=[ws.pk]))
        self.assertEqual(AuditLog.objects.count(), audit_start + 1)
        create_log = AuditLog.objects.order_by('-timestamp').first()
        self.assertEqual(create_log.action, AuditLog.AuditAction.CREATE)
        self.assertEqual(create_log.actor, self.incharge_a)
        self.assertEqual(create_log.target_object_id, str(ws.pk))
        self.assertEqual(create_log.changes.get('event'), 'workstation_registered')
        self.assertEqual(create_log.changes.get('workstation_code'), '721A-AUD-01')

        # Actual edit creates UPDATE AuditLog with changed fields delta
        edit_url = reverse('workstations:workstation_edit', args=[ws.pk])
        edit_resp = self.client.post(
            edit_url,
            {
                'code': '721A-AUD-01',
                'hostname': 'aud-host-01-updated',
                'ip_address': '10.200.72.81',
                'seat_location': 'Row 4 Seat 1',
            },
        )
        self.assertRedirects(edit_resp, reverse('workstations:workstation_detail', args=[ws.pk]))
        self.assertEqual(AuditLog.objects.count(), audit_start + 2)
        update_log = AuditLog.objects.order_by('-timestamp').first()
        self.assertEqual(update_log.action, AuditLog.AuditAction.UPDATE)
        self.assertEqual(update_log.changes.get('event'), 'workstation_updated')
        self.assertEqual(
            update_log.changes.get('fields'),
            {
                'hostname': {'old': 'aud-host-01', 'new': 'aud-host-01-updated'},
                'ip_address': {'old': '10.200.72.80', 'new': '10.200.72.81'},
            },
        )

        # No-op edit does not create an AuditLog entry
        noop_edit_resp = self.client.post(
            edit_url,
            {
                'code': '721A-AUD-01',
                'hostname': 'aud-host-01-updated',
                'ip_address': '10.200.72.81',
                'seat_location': 'Row 4 Seat 1',
            },
        )
        self.assertRedirects(noop_edit_resp, reverse('workstations:workstation_detail', args=[ws.pk]))
        self.assertEqual(AuditLog.objects.count(), audit_start + 2)

        # Failed edit (blank code) creates no AuditLog entry
        bad_edit_resp = self.client.post(
            edit_url,
            {
                'code': '   ',
                'hostname': 'aud-host-01-updated',
                'ip_address': '10.200.72.81',
                'seat_location': 'Row 4 Seat 1',
            },
        )
        self.assertEqual(bad_edit_resp.status_code, 200)
        self.assertEqual(AuditLog.objects.count(), audit_start + 2)

    def test_rendering_all_pages_empty_optional_fields_and_em_dash_output(self):
        empty_ws = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=self.unbranded_desktop_a,
            code='721A-EMPTY-01',
            hostname='',
            ip_address=None,
            seat_location='',
            status=Workstation.OperationalStatus.UNKNOWN,
        )
        self.client.force_login(self.admin)

        list_resp = self.client.get(reverse('workstations:workstation_list'))
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, '721A-EMPTY-01')
        self.assertNotContains(list_resp, '&amp;mdash;')
        self.assertContains(list_resp, '<td class="small"><span class="text-muted">&mdash;</span></td>', html=True)

        detail_resp = self.client.get(reverse('workstations:workstation_detail', args=[empty_ws.pk]))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, '721A-EMPTY-01')
        self.assertNotContains(detail_resp, '&amp;mdash;')
        self.assertContains(
            detail_resp,
            '<dt class="col-sm-4 text-muted mb-2">Hostname</dt><dd class="col-sm-8 mb-2">—</dd>',
            html=True,
        )
        self.assertContains(
            detail_resp,
            '<dt class="col-sm-4 text-muted mb-2">IP Address</dt><dd class="col-sm-8 mb-2">—</dd>',
            html=True,
        )
        self.assertContains(
            detail_resp,
            '<dt class="col-sm-4 text-muted mb-2">Seat / Bench Location</dt><dd class="col-sm-8 mb-2">—</dd>',
            html=True,
        )
        self.assertContains(
            detail_resp,
            '<dt class="col-sm-5 text-muted mb-2">Brand / Model</dt><dd class="col-sm-7 mb-2">—</dd>',
            html=True,
        )
        self.assertContains(detail_resp, f"1 / {self.unbranded_desktop_a.quantity} active slots used")
        self.assertContains(detail_resp, f"{self.unbranded_desktop_a.quantity - 1} available for registration")
        self.assertContains(detail_resp, 'No audit log entries recorded for this workstation yet.')

        # Faculty view of empty_ws hides Hostname/IP rows while still rendering em dashes for Seat and Brand/Model
        self.client.force_login(self.faculty_aiml)
        faculty_detail = self.client.get(reverse('workstations:workstation_detail', args=[empty_ws.pk]))
        self.assertEqual(faculty_detail.status_code, 200)
        self.assertNotContains(faculty_detail, '<dt class="col-sm-4 text-muted mb-2">Hostname</dt>')
        self.assertNotContains(faculty_detail, '<dt class="col-sm-4 text-muted mb-2">IP Address</dt>')
        self.assertContains(
            faculty_detail,
            '<dt class="col-sm-4 text-muted mb-2">Seat / Bench Location</dt><dd class="col-sm-8 mb-2">—</dd>',
            html=True,
        )
        self.assertContains(
            faculty_detail,
            '<dt class="col-sm-5 text-muted mb-2">Brand / Model</dt><dd class="col-sm-7 mb-2">—</dd>',
            html=True,
        )
        self.client.force_login(self.admin)

        create_resp = self.client.get(reverse('workstations:workstation_create'))
        self.assertEqual(create_resp.status_code, 200)
        self.assertContains(create_resp, 'Register Workstation')
        self.assertNotContains(create_resp, 'name="os_family"')

        edit_resp = self.client.get(reverse('workstations:workstation_edit', args=[empty_ws.pk]))
        self.assertEqual(edit_resp.status_code, 200)
        self.assertContains(edit_resp, f'Edit Workstation {empty_ws.code}')
        self.assertContains(edit_resp, 'name="code"')
        self.assertNotContains(edit_resp, 'name="laboratory"')
        self.assertNotContains(edit_resp, 'name="resource"')

        status_resp = self.client.get(reverse('workstations:workstation_status', args=[empty_ws.pk]))
        self.assertEqual(status_resp.status_code, 200)
        self.assertContains(status_resp, f'Change Status: {empty_ws.code}')
        self.assertContains(status_resp, 'name="status"')
        self.assertContains(status_resp, 'name="audit_reason"')

    def test_list_filters_invalid_uuids_and_registration_dropdown_json_script(self):
        self.client.force_login(self.admin)
        list_url = reverse('workstations:workstation_list')

        # Valid search + multi-filter retains selected state and filters rows accurately
        filtered = self.client.get(
            list_url,
            {
                'q': 'secret-host',
                'laboratory': str(self.lab_a.pk),
                'resource': str(self.res_a1.pk),
                'status': Workstation.OperationalStatus.OPERATIONAL,
                'os_family': Workstation.OSFamily.UNSPECIFIED,
            },
        )
        self.assertEqual(filtered.status_code, 200)
        self.assertEqual(list(filtered.context['workstations']), [self.ws_a])
        self.assertContains(filtered, 'value="secret-host"')
        self.assertContains(filtered, f'value="{self.lab_a.pk}" selected')
        self.assertContains(filtered, f'value="{self.res_a1.pk}" selected')
        self.assertContains(filtered, f'value="{Workstation.OperationalStatus.OPERATIONAL}" selected')
        self.assertContains(filtered, f'value="{Workstation.OSFamily.UNSPECIFIED}" selected')

        # Invalid UUID filters return empty table cleanly; invalid status/OS are ignored without errors
        bad_lab_filter = self.client.get(list_url, {'laboratory': 'not-a-uuid'})
        self.assertEqual(bad_lab_filter.status_code, 200)
        self.assertEqual(list(bad_lab_filter.context['workstations']), [])

        bad_res_filter = self.client.get(list_url, {'resource': 'not-a-uuid'})
        self.assertEqual(bad_res_filter.status_code, 200)
        self.assertEqual(list(bad_res_filter.context['workstations']), [])

        bad_choice_filter = self.client.get(list_url, {'status': 'INVALID', 'os_family': 'SOLARIS'})
        self.assertEqual(bad_choice_filter.status_code, 200)
        self.assertEqual(bad_choice_filter.context['total_workstations'], 3)

        # Lab preselection and json_script data on registration form for Admin vs Lab In-Charge A
        create_url = reverse('workstations:workstation_create')
        preselect_admin = self.client.get(create_url, {'laboratory': str(self.lab_a.pk)})
        self.assertEqual(preselect_admin.status_code, 200)
        self.assertEqual(preselect_admin.context['form'].initial.get('laboratory'), self.lab_a)
        res_qs_admin = preselect_admin.context['form'].fields['resource'].queryset
        self.assertTrue(all(r.laboratory_id == self.lab_a.pk for r in res_qs_admin))
        admin_json = self._extract_resources_json(preselect_admin)
        admin_json_ids = {item['id'] for item in admin_json}
        self.assertIn(str(self.res_a1.pk), admin_json_ids)
        self.assertIn(str(self.desktop_b.pk), admin_json_ids)
        self.assertNotIn(str(self.projector_a.pk), admin_json_ids)
        self.assertNotIn(str(self.consumable_res_a.pk), admin_json_ids)

        # Lab In-Charge A: json_script includes only Lab A desktop resources; tampered ?laboratory=lab_b ignored
        self.client.force_login(self.incharge_a)
        tampered_preselect = self.client.get(create_url, {'laboratory': str(self.lab_b.pk)})
        self.assertEqual(tampered_preselect.status_code, 200)
        self.assertIsNone(tampered_preselect.context['form'].initial.get('laboratory'))
        incharge_json = self._extract_resources_json(tampered_preselect)
        self.assertTrue(all(item['laboratory_id'] == str(self.lab_a.pk) for item in incharge_json))
        self.assertFalse(any(item['id'] == str(self.desktop_b.pk) for item in incharge_json))

        # Bound POST with blank code preserves Lab A resource choices and keeps selected resource
        bound_err_resp = self.client.post(
            create_url,
            {
                'laboratory': str(self.lab_a.pk),
                'resource': str(self.res_a1.pk),
                'code': '   ',
                'status': Workstation.OperationalStatus.UNKNOWN,
            },
        )
        self.assertEqual(bound_err_resp.status_code, 200)
        bound_res_qs = bound_err_resp.context['form'].fields['resource'].queryset
        self.assertTrue(bound_res_qs.filter(pk=self.res_a1.pk).exists())
        self.assertTrue(all(r.laboratory_id == self.lab_a.pk for r in bound_res_qs))

        # Bound POST with forged/invalid laboratory fails closed to empty resource queryset
        forged_bound_resp = self.client.post(
            create_url,
            {
                'laboratory': str(self.lab_b.pk),
                'resource': str(self.desktop_b.pk),
                'code': '721B-BOUND-FAIL',
                'status': Workstation.OperationalStatus.UNKNOWN,
            },
        )
        self.assertEqual(forged_bound_resp.status_code, 200)
        self.assertEqual(forged_bound_resp.context['form'].fields['resource'].queryset.count(), 0)

    def test_update_and_status_forms_remap_excluded_field_model_errors_without_valueerror(self):
        ws1 = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=self.small_desktop_a,
            code='721A-MAP-01',
            status=Workstation.OperationalStatus.OPERATIONAL,
        )
        Workstation.objects.create(
            laboratory=self.lab_a,
            resource=self.small_desktop_a,
            code='721A-MAP-02',
            status=Workstation.OperationalStatus.OPERATIONAL,
        )

        # Simulate capacity excess on an existing resource so Workstation.clean() raises ValidationError({'resource': ...})
        Resource.objects.filter(pk=self.small_desktop_a.pk).update(quantity=1)
        ws1.refresh_from_db()

        update_form = WorkstationUpdateForm(
            data={
                'code': ws1.code,
                'hostname': ws1.hostname,
                'ip_address': '',
                'seat_location': 'Row 9 Seat 1',
            },
            instance=ws1,
            actor=self.incharge_a,
        )
        self.assertFalse(update_form.is_valid())
        self.assertTrue(any('cannot exceed resource quantity' in msg for msg in update_form.non_field_errors()))

        self.client.force_login(self.incharge_a)
        edit_resp = self.client.post(
            reverse('workstations:workstation_edit', args=[ws1.pk]),
            {
                'code': ws1.code,
                'hostname': '',
                'ip_address': '',
                'seat_location': 'Row 9 Seat 1',
            },
        )
        self.assertEqual(edit_resp.status_code, 200)
        self.assertTrue(edit_resp.context['form'].non_field_errors())

        # Also test excluded 'laboratory' and 'resource' model errors on WorkstationUpdateForm
        mismatched_ws = Workstation.objects.get(pk=ws1.pk)
        mismatched_ws.laboratory = self.lab_b
        mismatch_form = WorkstationUpdateForm(
            data={
                'code': mismatched_ws.code,
                'hostname': '',
                'ip_address': '',
                'seat_location': '',
            },
            instance=mismatched_ws,
            actor=self.admin,
        )
        self.assertFalse(mismatch_form.is_valid())
        non_field_text = ' '.join(mismatch_form.non_field_errors())
        self.assertIn('laboratory cannot be changed', non_field_text)

        # StatusForm reactivating DECOMMISSIONED workstation when resource is at capacity maps 'resource' safely
        ws1.status = Workstation.OperationalStatus.DECOMMISSIONED
        ws1.save()
        status_form = WorkstationStatusForm(
            data={
                'status': Workstation.OperationalStatus.OPERATIONAL,
                'audit_reason': 'Attempt reactivation',
            },
            instance=ws1,
            actor=self.incharge_a,
        )
        self.assertFalse(status_form.is_valid())
        self.assertTrue(any('cannot exceed resource quantity' in msg for msg in status_form.non_field_errors()))


class SoftwareRequirementWebViewsAndFormsTests(TestCase):
    def setUp(self):
        call_command('seed_aiml_inventory')
        self.dept_aiml = Department.objects.get(code='AIML')
        self.lab_a = Laboratory.objects.get(room_number='721A')
        self.lab_b = Laboratory.objects.get(room_number='721B')
        self.desktop_cat = ResourceCategory.objects.get(slug='computer-equipment')
        self.consumable_cat = ResourceCategory.objects.create(
            name='Req Web Cables',
            slug='req-web-cables',
            is_consumable=True,
        )

        self.dept_other = Department.objects.create(
            name='Department of Computer Science & Engineering',
            code='CSE',
        )
        self.lab_other_dept = Laboratory.objects.create(
            department=self.dept_other,
            name='CSE Systems Lab',
            code='CSE-LAB-101',
            building='Main Block',
            room_number='101',
            seating_capacity=20,
            total_workstations=20,
            is_active=True,
        )

        self.res_a1 = Resource.objects.get(asset_tag='BIT-AIML-721A-01')
        self.res_a2 = Resource.objects.get(asset_tag='BIT-AIML-721A-02')
        self.desktop_b = Resource.objects.get(asset_tag='BIT-AIML-721B-02')
        self.projector_a = Resource.objects.get(asset_tag='BIT-AIML-721A-03')
        self.consumable_a = Resource(
            asset_tag='REQ-WEB-CONS-01',
            name='USB Hub',
            category=self.consumable_cat,
            laboratory=self.lab_a,
            quantity=5,
            available_quantity=5,
            storage_location='Room 721A',
        )
        self.consumable_a.save()

        self.incharge_a = User.objects.create_user(
            username='req_incharge_a',
            email='req_incharge_a@college.edu',
            university_id='STF-REQ-A',
            first_name='Asha',
            last_name='Rao',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            department=self.dept_aiml,
            must_change_password=False,
        )
        self.lab_a.in_charge = self.incharge_a
        self.lab_a.save(update_fields=['in_charge'])

        self.incharge_b = User.objects.create_user(
            username='req_incharge_b',
            email='req_incharge_b@college.edu',
            university_id='STF-REQ-B',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            department=self.dept_aiml,
            must_change_password=False,
        )
        self.lab_b.in_charge = self.incharge_b
        self.lab_b.save(update_fields=['in_charge'])

        self.admin = User.objects.create_user(
            username='req_admin',
            email='req_admin@college.edu',
            university_id='ADM-REQ-01',
            password='Password123!',
            role=User.Role.ADMIN,
            department=self.dept_aiml,
            must_change_password=False,
        )
        self.superuser = User.objects.create_superuser(
            username='req_super',
            email='req_super@college.edu',
            university_id='SUP-REQ-01',
            password='Password123!',
        )
        self.faculty_aiml = User.objects.create_user(
            username='req_faculty_aiml',
            email='req_faculty_aiml@college.edu',
            university_id='FAC-REQ-01',
            password='Password123!',
            role=User.Role.FACULTY,
            department=self.dept_aiml,
            must_change_password=False,
        )
        self.faculty_hod = User.objects.create_user(
            username='req_faculty_hod',
            email='req_faculty_hod@college.edu',
            university_id='FAC-REQ-HOD',
            password='Password123!',
            role=User.Role.FACULTY,
            department=self.dept_aiml,
            must_change_password=False,
        )
        self.dept_aiml.hod = self.faculty_hod
        self.dept_aiml.save(update_fields=['hod'])

        self.faculty_no_dept = User.objects.create_user(
            username='req_faculty_nodept',
            email='req_faculty_nodept@college.edu',
            university_id='FAC-REQ-NONE',
            password='Password123!',
            role=User.Role.FACULTY,
            department=None,
            must_change_password=False,
        )
        self.student = User.objects.create_user(
            username='req_student',
            email='req_student@college.edu',
            university_id='1BI22AI222',
            password='Password123!',
            role=User.Role.STUDENT,
            department=self.dept_aiml,
            must_change_password=False,
        )

        self.req_a_active = create_software_requirement(
            laboratory=self.lab_a,
            actor=self.incharge_a,
            software_name='Anaconda 3',
            expected_version='5.2.0',
            applicable_resource=self.res_a1,
            applicable_os_family=SoftwareRequirement.ApplicableOS.WINDOWS,
            is_mandatory=True,
            notes='Initial install note',
        )
        self.req_a_retired = SoftwareRequirement.objects.create(
            laboratory=self.lab_a,
            software_name='Old Python 2',
            expected_version='2.7.18',
            applicable_os_family=SoftwareRequirement.ApplicableOS.LINUX,
            is_mandatory=False,
            is_active=False,
            notes='Retired legacy runtime',
        )
        self.req_b_active = create_software_requirement(
            laboratory=self.lab_b,
            actor=self.incharge_b,
            software_name='Keil',
            expected_version='5.38',
            applicable_os_family=SoftwareRequirement.ApplicableOS.WINDOWS,
            is_mandatory=True,
        )
        self.req_other_dept = create_software_requirement(
            laboratory=self.lab_other_dept,
            actor=self.admin,
            software_name='Wireshark',
            expected_version='4.2.0',
        )

        # Workstation with sensitive hostname/IP to confirm no leak in requirement views
        self.ws_a = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=self.res_a1,
            code='721A-REQ-WS01',
            hostname='secret-ws-host-721a',
            ip_address='10.20.30.40',
        )

    def _extract_json_script(self, response, script_id):
        content = response.content.decode('utf-8')
        match = re.search(
            rf'<script id="{re.escape(script_id)}" type="application/json">(.*?)</script>',
            content,
            re.DOTALL,
        )
        self.assertIsNotNone(match, f"Expected json_script #{script_id} in response")
        return json.loads(match.group(1))

    def test_authorization_matrix_and_hod_no_dept_isolation(self):
        all_urls = [
            reverse('workstations:requirement_list'),
            reverse('workstations:requirement_create'),
            reverse('workstations:requirement_detail', args=[self.req_a_active.pk]),
            reverse('workstations:requirement_notes', args=[self.req_a_active.pk]),
            reverse('workstations:requirement_retire', args=[self.req_a_active.pk]),
            reverse('workstations:requirement_reactivate', args=[self.req_a_retired.pk]),
            reverse('workstations:requirement_replace', args=[self.req_a_active.pk]),
        ]
        # Anonymous redirects to login
        for url in all_urls:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 302)
            self.assertIn(reverse('users:login'), resp['Location'])

        # Student receives 403 on all requirement URLs
        self.client.force_login(self.student)
        for url in all_urls:
            self.assertEqual(self.client.get(url).status_code, 403)

        # Faculty (including HOD) can read own department, 403 on mutations
        for fac in (self.faculty_aiml, self.faculty_hod):
            self.client.force_login(fac)
            list_resp = self.client.get(reverse('workstations:requirement_list'))
            self.assertEqual(list_resp.status_code, 200)
            self.assertContains(list_resp, 'Anaconda 3')
            self.assertContains(list_resp, 'Keil')
            self.assertNotContains(list_resp, 'Wireshark')
            self.assertEqual(
                self.client.get(
                    reverse('workstations:requirement_detail', args=[self.req_a_active.pk])
                ).status_code,
                200,
            )
            self.assertEqual(
                self.client.get(
                    reverse('workstations:requirement_detail', args=[self.req_other_dept.pk])
                ).status_code,
                404,
            )
            for write_url in (
                reverse('workstations:requirement_create'),
                reverse('workstations:requirement_notes', args=[self.req_a_active.pk]),
                reverse('workstations:requirement_retire', args=[self.req_a_active.pk]),
                reverse('workstations:requirement_reactivate', args=[self.req_a_retired.pk]),
                reverse('workstations:requirement_replace', args=[self.req_a_active.pk]),
            ):
                self.assertEqual(self.client.get(write_url).status_code, 403)
                self.assertEqual(self.client.post(write_url, {}).status_code, 403)

        # Faculty without department gets empty list and 404 on detail
        self.client.force_login(self.faculty_no_dept)
        empty_resp = self.client.get(reverse('workstations:requirement_list'))
        self.assertEqual(empty_resp.status_code, 200)
        self.assertEqual(empty_resp.context['total_requirements'], 0)
        self.assertNotContains(empty_resp, 'Anaconda 3')
        self.assertEqual(
            self.client.get(
                reverse('workstations:requirement_detail', args=[self.req_a_active.pk])
            ).status_code,
            404,
        )

        # Admin and superuser can access all laboratories
        for mgr in (self.admin, self.superuser):
            self.client.force_login(mgr)
            resp = self.client.get(reverse('workstations:requirement_list'))
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, 'Anaconda 3')
            self.assertContains(resp, 'Keil')
            self.assertContains(resp, 'Wireshark')
            self.assertEqual(
                self.client.get(
                    reverse('workstations:requirement_detail', args=[self.req_other_dept.pk])
                ).status_code,
                200,
            )

    def test_cross_lab_idor_and_forged_post_rejection(self):
        self.client.force_login(self.incharge_a)

        # Cross-lab GET/POST on lab B requirement returns 404
        for name in (
            'requirement_detail',
            'requirement_notes',
            'requirement_retire',
            'requirement_reactivate',
            'requirement_replace',
        ):
            url = reverse(f'workstations:{name}', args=[self.req_b_active.pk])
            self.assertEqual(self.client.get(url).status_code, 404)
            if name != 'requirement_detail':
                self.assertEqual(self.client.post(url, {}).status_code, 404)

        audit_before = AuditLog.objects.count()
        count_before = SoftwareRequirement.objects.count()

        # Forged lab B ID on create rejected
        forged_lab = self.client.post(
            reverse('workstations:requirement_create'),
            {
                'laboratory': str(self.lab_b.pk),
                'software_name': 'Forged Lab App',
                'applicable_os_family': SoftwareRequirement.ApplicableOS.ANY,
                'is_mandatory': 'on',
            },
        )
        self.assertEqual(forged_lab.status_code, 200)
        self.assertTrue(forged_lab.context['form'].errors)

        # Forged lab B desktop resource on create in lab A rejected
        forged_res = self.client.post(
            reverse('workstations:requirement_create'),
            {
                'laboratory': str(self.lab_a.pk),
                'applicable_resource': str(self.desktop_b.pk),
                'software_name': 'Forged Res App',
                'applicable_os_family': SoftwareRequirement.ApplicableOS.ANY,
                'is_mandatory': 'on',
            },
        )
        self.assertEqual(forged_res.status_code, 200)
        self.assertIn('applicable_resource', forged_res.context['form'].errors)

        # Forged lab B resource on replace in lab A rejected
        forged_rep = self.client.post(
            reverse('workstations:requirement_replace', args=[self.req_a_active.pk]),
            {
                'software_name': 'Anaconda 3',
                'expected_version': '2024.10',
                'applicable_resource': str(self.desktop_b.pk),
                'applicable_os_family': SoftwareRequirement.ApplicableOS.WINDOWS,
                'is_mandatory': 'on',
            },
        )
        self.assertEqual(forged_rep.status_code, 200)
        self.assertIn('applicable_resource', forged_rep.context['form'].errors)

        self.assertEqual(SoftwareRequirement.objects.count(), count_before)
        self.assertEqual(AuditLog.objects.count(), audit_before)

    def test_create_requirement_workflows_validation_and_json_script(self):
        self.client.force_login(self.incharge_a)

        # GET with ?laboratory preselection and scoped json_script resources
        get_resp = self.client.get(
            reverse('workstations:requirement_create') + f'?laboratory={self.lab_a.pk}'
        )
        self.assertEqual(get_resp.status_code, 200)
        resources_json = self._extract_json_script(get_resp, 'requirement-resources-data')
        res_ids = {item['id'] for item in resources_json}
        self.assertIn(str(self.res_a1.pk), res_ids)
        self.assertIn(str(self.res_a2.pk), res_ids)
        self.assertNotIn(str(self.desktop_b.pk), res_ids)
        self.assertNotIn(str(self.projector_a.pk), res_ids)
        self.assertNotIn(str(self.consumable_a.pk), res_ids)

        audit_before = AuditLog.objects.count()

        # Blank name, projector, consumable, and duplicate normalized name rejected
        for payload in (
            {
                'laboratory': str(self.lab_a.pk),
                'software_name': '   ',
                'applicable_os_family': SoftwareRequirement.ApplicableOS.ANY,
            },
            {
                'laboratory': str(self.lab_a.pk),
                'software_name': 'Projector App',
                'applicable_resource': str(self.projector_a.pk),
                'applicable_os_family': SoftwareRequirement.ApplicableOS.ANY,
            },
            {
                'laboratory': str(self.lab_a.pk),
                'software_name': 'Cable App',
                'applicable_resource': str(self.consumable_a.pk),
                'applicable_os_family': SoftwareRequirement.ApplicableOS.ANY,
            },
            {
                'laboratory': str(self.lab_a.pk),
                'software_name': 'anaconda 3',
                'applicable_os_family': SoftwareRequirement.ApplicableOS.ANY,
            },
        ):
            bad_resp = self.client.post(reverse('workstations:requirement_create'), payload)
            self.assertEqual(bad_resp.status_code, 200)
            self.assertTrue(bad_resp.context['form'].errors)
        self.assertEqual(AuditLog.objects.count(), audit_before)

        # Valid laboratory-wide requirement
        resp_wide = self.client.post(
            reverse('workstations:requirement_create'),
            {
                'laboratory': str(self.lab_a.pk),
                'software_name': '  MongoDB  ',
                'expected_version': ' 1.43.0 ',
                'applicable_resource': '',
                'applicable_os_family': SoftwareRequirement.ApplicableOS.LINUX,
                'is_mandatory': 'on',
                'notes': 'Lab-wide DB engine',
            },
        )
        created_wide = SoftwareRequirement.objects.get(
            laboratory=self.lab_a,
            software_name='MongoDB',
        )
        self.assertRedirects(
            resp_wide,
            reverse('workstations:requirement_detail', args=[created_wide.pk]),
        )
        self.assertIsNone(created_wide.applicable_resource_id)
        self.assertEqual(created_wide.expected_version, '1.43.0')

        # Valid desktop-resource-scoped requirement
        resp_scoped = self.client.post(
            reverse('workstations:requirement_create'),
            {
                'laboratory': str(self.lab_a.pk),
                'software_name': 'Tableau',
                'expected_version': '2024.2',
                'applicable_resource': str(self.res_a2.pk),
                'applicable_os_family': SoftwareRequirement.ApplicableOS.WINDOWS,
                'notes': 'OptiPlex 7010 only',
            },
        )
        created_scoped = SoftwareRequirement.objects.get(
            laboratory=self.lab_a,
            software_name='Tableau',
        )
        self.assertRedirects(
            resp_scoped,
            reverse('workstations:requirement_detail', args=[created_scoped.pk]),
        )
        self.assertEqual(created_scoped.applicable_resource_id, self.res_a2.pk)
        self.assertFalse(created_scoped.is_mandatory)
        self.assertEqual(AuditLog.objects.count(), audit_before + 2)

    def test_list_filters_summary_counts_and_malformed_uuid(self):
        self.client.force_login(self.admin)
        url = reverse('workstations:requirement_list')

        # Default lifecycle is ALL (shows both active and retired)
        resp_all = self.client.get(url)
        self.assertEqual(resp_all.status_code, 200)
        self.assertEqual(resp_all.context['selected_lifecycle'], 'all')
        self.assertEqual(resp_all.context['total_requirements'], 4)
        self.assertEqual(resp_all.context['active_requirements'], 3)
        self.assertEqual(resp_all.context['mandatory_requirements'], 3)
        self.assertEqual(resp_all.context['optional_requirements'], 0)
        self.assertEqual(resp_all.context['retired_requirements'], 1)
        self.assertContains(resp_all, 'Anaconda 3')
        self.assertContains(resp_all, 'Old Python 2')

        # Lifecycle filters
        resp_active = self.client.get(url, {'lifecycle': 'active'})
        self.assertContains(resp_active, 'Anaconda 3')
        self.assertNotContains(resp_active, 'Old Python 2')

        resp_retired = self.client.get(url, {'lifecycle': 'retired'})
        self.assertContains(resp_retired, 'Old Python 2')
        self.assertNotContains(resp_retired, 'Anaconda 3')

        # Mandatory / optional filter
        resp_opt = self.client.get(url, {'requirement_level': 'optional'})
        self.assertContains(resp_opt, 'Old Python 2')
        self.assertNotContains(resp_opt, 'Anaconda 3')

        resp_mand = self.client.get(url, {'requirement_level': 'mandatory'})
        self.assertContains(resp_mand, 'Anaconda 3')
        self.assertNotContains(resp_mand, 'Old Python 2')

        # Laboratory, OS, and search filters (software, version, lab code/name, asset tag)
        self.assertNotContains(
            self.client.get(url, {'laboratory': str(self.lab_a.pk)}),
            'Keil',
        )
        resp_os = self.client.get(url, {'os_family': 'LINUX'})
        self.assertContains(resp_os, 'Old Python 2')
        self.assertNotContains(resp_os, 'Anaconda 3')

        for q, expected, excluded in (
            ('Anaconda', 'Anaconda 3', 'Keil'),
            ('5.38', 'Keil', 'Anaconda 3'),
            ('721B', 'Keil', 'Anaconda 3'),
            ('Turing', 'Keil', 'Anaconda 3'),
            ('BIT-AIML-721A-01', 'Anaconda 3', 'Keil'),
        ):
            r = self.client.get(url, {'q': q})
            self.assertContains(r, expected)
            self.assertNotContains(r, excluded)

        # Malformed UUID returns 200 with empty list (no 500)
        bad_uuid_resp = self.client.get(url, {'laboratory': 'not-a-valid-uuid'})
        self.assertEqual(bad_uuid_resp.status_code, 200)
        self.assertEqual(len(bad_uuid_resp.context['requirements']), 0)

    def test_faculty_privacy_and_manager_audit_actor_privacy(self):
        self.client.force_login(self.faculty_aiml)
        detail_url = reverse('workstations:requirement_detail', args=[self.req_a_active.pk])
        resp_fac = self.client.get(detail_url)
        self.assertEqual(resp_fac.status_code, 200)
        self.assertNotIn('recent_audit_entries', resp_fac.context)
        self.assertNotIn('replacement_requirement', resp_fac.context)
        self.assertNotContains(resp_fac, 'Recent Audit History')
        self.assertNotContains(resp_fac, 'Update Notes')
        self.assertNotContains(resp_fac, 'Replace Policy')
        self.assertNotContains(resp_fac, 'Retire')
        self.assertNotContains(resp_fac, 'license_type')
        self.assertNotContains(resp_fac, 'secret-ws-host-721a')
        self.assertNotContains(resp_fac, '10.20.30.40')

        # Manager sees audit history with safe actor display name (no email / USN in audit context or table)
        self.client.force_login(self.incharge_a)
        resp_mgr = self.client.get(detail_url)
        self.assertEqual(resp_mgr.status_code, 200)
        self.assertIn('recent_audit_entries', resp_mgr.context)
        audit_entries = resp_mgr.context['recent_audit_entries']
        self.assertTrue(audit_entries)
        for entry in audit_entries:
            self.assertEqual(entry['actor_display'], 'Asha Rao')
            self.assertNotIn(self.incharge_a.email, entry['actor_display'])
            self.assertNotIn(self.incharge_a.university_id, entry['actor_display'])

        # Scope HTML privacy check to the audit table so the logged-in user's own navbar ID is preserved
        mgr_html = resp_mgr.content.decode('utf-8')
        audit_match = re.search(
            r'Recent Audit History.*?<table[^>]*>(.*?)</table>',
            mgr_html,
            re.DOTALL,
        )
        self.assertIsNotNone(audit_match, "Expected Recent Audit History table in manager response")
        audit_table_html = audit_match.group(1)
        self.assertIn('Asha Rao', audit_table_html)
        self.assertNotIn(self.incharge_a.email, audit_table_html)
        self.assertNotIn(self.incharge_a.university_id, audit_table_html)
        self.assertNotContains(resp_mgr, self.incharge_a.email)

    def test_notes_update_active_and_retired_and_noop_skip(self):
        self.client.force_login(self.incharge_a)
        for req in (self.req_a_active, self.req_a_retired):
            notes_url = reverse('workstations:requirement_notes', args=[req.pk])
            get_resp = self.client.get(notes_url)
            self.assertContains(
                get_resp,
                'Do not enter passwords, licence keys, or personal contact details in technical notes.',
            )

            audit_before = AuditLog.objects.count()
            # No-op submission creates no audit entry
            noop_resp = self.client.post(notes_url, {'notes': req.notes}, follow=True)
            self.assertEqual(noop_resp.status_code, 200)
            self.assertEqual(AuditLog.objects.count(), audit_before)
            self.assertContains(noop_resp, 'No changes detected')

            # Changed notes creates 1 audit entry and leaves policy untouched
            old_name, old_ver = req.software_name, req.expected_version
            old_active, old_mand = req.is_active, req.is_mandatory
            upd_resp = self.client.post(
                notes_url,
                {'notes': '  Updated operational guidance  '},
                follow=True,
            )
            self.assertEqual(upd_resp.status_code, 200)
            req.refresh_from_db()
            self.assertEqual(req.notes, 'Updated operational guidance')
            self.assertEqual(req.software_name, old_name)
            self.assertEqual(req.expected_version, old_ver)
            self.assertEqual(req.is_active, old_active)
            self.assertEqual(req.is_mandatory, old_mand)
            self.assertEqual(AuditLog.objects.count(), audit_before + 1)

    def test_retire_and_reactivate_confirmation_preservation_and_conflicts(self):
        verif = record_workstation_verification(
            workstation=self.ws_a,
            actor=self.incharge_a,
            confirmed_os_family=Workstation.OSFamily.WINDOWS,
            submitted_items=[
                {
                    'software_name': 'Anaconda 3',
                    'installed_version': '5.2.0',
                    'result': SoftwareVerificationItem.CheckResult.INSTALLED,
                }
            ],
        )
        self.client.force_login(self.incharge_a)

        # GET confirmation page does not mutate data
        retire_url = reverse('workstations:requirement_retire', args=[self.req_a_active.pk])
        audit_before = AuditLog.objects.count()
        self.assertEqual(self.client.get(retire_url).status_code, 200)
        self.req_a_active.refresh_from_db()
        self.assertTrue(self.req_a_active.is_active)
        self.assertEqual(AuditLog.objects.count(), audit_before)

        # POST retires and preserves verification snapshot
        self.client.post(retire_url, {'reason': 'Upgrade planned'}, follow=True)
        self.req_a_active.refresh_from_db()
        self.assertFalse(self.req_a_active.is_active)
        self.assertEqual(AuditLog.objects.count(), audit_before + 1)
        self.assertTrue(
            SoftwareVerificationItem.objects.filter(
                verification=verif,
                requirement=self.req_a_active,
            ).exists()
        )

        # Repeated retire is a no-op
        noop_retire = self.client.post(retire_url, {'reason': 'Repeat'}, follow=True)
        self.assertContains(noop_retire, 'already retired')
        self.assertEqual(AuditLog.objects.count(), audit_before + 1)

        # Duplicate active-name conflict prevents reactivation
        create_software_requirement(
            laboratory=self.lab_a,
            actor=self.incharge_a,
            software_name='anaconda 3',
            expected_version='2024.10',
        )
        reactivate_url = reverse('workstations:requirement_reactivate', args=[self.req_a_active.pk])
        audit_before_conflict = AuditLog.objects.count()
        conflict_resp = self.client.post(reactivate_url, {'reason': 'Restore old'})
        self.assertEqual(conflict_resp.status_code, 200)
        non_field_errors = conflict_resp.context['form'].non_field_errors()
        self.assertTrue(
            any(
                "An active software requirement for 'Anaconda 3' already exists in this laboratory." in msg
                for msg in non_field_errors
            ),
            f"Expected duplicate active requirement error in non_field_errors, got: {non_field_errors}",
        )
        self.assertContains(
            conflict_resp,
            'already exists in this laboratory',
        )
        self.req_a_active.refresh_from_db()
        self.assertFalse(self.req_a_active.is_active)
        self.assertEqual(AuditLog.objects.count(), audit_before_conflict)

        # Reactivate retired requirement without conflict succeeds; repeat is no-op
        react_ok_url = reverse('workstations:requirement_reactivate', args=[self.req_a_retired.pk])
        self.client.get(react_ok_url)
        self.req_a_retired.refresh_from_db()
        self.assertFalse(self.req_a_retired.is_active)

        self.client.post(react_ok_url, {'reason': 'Legacy batch needed'}, follow=True)
        self.req_a_retired.refresh_from_db()
        self.assertTrue(self.req_a_retired.is_active)
        audit_after_react = AuditLog.objects.count()
        self.assertEqual(audit_after_react, audit_before_conflict + 1)

        noop_react = self.client.post(react_ok_url, {}, follow=True)
        self.assertContains(noop_react, 'already active')
        self.assertEqual(AuditLog.objects.count(), audit_after_react)

    def test_replace_workflow_widening_notes_only_noop_and_replacement_history_link(self):
        self.client.force_login(self.incharge_a)
        replace_url = reverse('workstations:requirement_replace', args=[self.req_a_active.pk])

        # Identical replacement is a no-op (no new row, no audit)
        audit_before = AuditLog.objects.count()
        count_before = SoftwareRequirement.objects.count()
        noop_resp = self.client.post(
            replace_url,
            {
                'software_name': self.req_a_active.software_name,
                'expected_version': self.req_a_active.expected_version,
                'applicable_resource': str(self.req_a_active.applicable_resource_id),
                'applicable_os_family': self.req_a_active.applicable_os_family,
                'is_mandatory': 'on',
                'notes': self.req_a_active.notes,
            },
            follow=True,
        )
        self.assertContains(noop_resp, 'No changes detected')
        self.assertEqual(SoftwareRequirement.objects.count(), count_before)
        self.assertEqual(AuditLog.objects.count(), audit_before)

        # Notes-only replacement rejected and directs user to Notes
        notes_only_resp = self.client.post(
            replace_url,
            {
                'software_name': self.req_a_active.software_name,
                'expected_version': self.req_a_active.expected_version,
                'applicable_resource': str(self.req_a_active.applicable_resource_id),
                'applicable_os_family': self.req_a_active.applicable_os_family,
                'is_mandatory': 'on',
                'notes': 'Only changed note',
            },
        )
        self.assertEqual(notes_only_resp.status_code, 200)
        self.assertIn('update_software_requirement_notes', str(notes_only_resp.context['form'].errors))
        self.assertEqual(SoftwareRequirement.objects.count(), count_before)
        self.assertEqual(AuditLog.objects.count(), audit_before)

        # Policy replacement widening resource scope to lab-wide (None) succeeds & redirects to new detail
        ok_resp = self.client.post(
            replace_url,
            {
                'software_name': 'Anaconda 3',
                'expected_version': '2024.10',
                'applicable_resource': '',
                'applicable_os_family': SoftwareRequirement.ApplicableOS.ANY,
                'is_mandatory': 'on',
                'notes': 'Upgraded lab-wide',
                'reason': 'Annual refresh',
            },
        )
        self.req_a_active.refresh_from_db()
        self.assertFalse(self.req_a_active.is_active)
        replacement = SoftwareRequirement.objects.get(
            laboratory=self.lab_a,
            software_name='Anaconda 3',
            is_active=True,
        )
        self.assertIsNone(replacement.applicable_resource_id)
        self.assertEqual(replacement.expected_version, '2024.10')
        self.assertRedirects(
            ok_resp,
            reverse('workstations:requirement_detail', args=[replacement.pk]),
        )
        self.assertEqual(AuditLog.objects.count(), audit_before + 1)

        # Retired requirement cannot be replaced (GET notice + POST rejected)
        get_retired = self.client.get(replace_url)
        self.assertContains(get_retired, 'currently retired and cannot be replaced')
        post_retired = self.client.post(
            replace_url,
            {
                'software_name': 'Anaconda 3',
                'expected_version': '2025.01',
                'applicable_resource': '',
                'applicable_os_family': SoftwareRequirement.ApplicableOS.ANY,
                'is_mandatory': 'on',
            },
        )
        self.assertEqual(post_retired.status_code, 200)
        self.assertTrue(post_retired.context['form'].non_field_errors() or post_retired.context['form'].errors)

        # Manager sees replacement history link on retired requirement detail pointing to replacement
        old_detail_url = reverse('workstations:requirement_detail', args=[self.req_a_active.pk])
        new_detail_url = reverse('workstations:requirement_detail', args=[replacement.pk])
        mgr_old_detail = self.client.get(old_detail_url)
        self.assertContains(mgr_old_detail, 'View Replacement Policy')
        self.assertContains(mgr_old_detail, f'href="{new_detail_url}"')

        # Faculty does NOT see replacement history link or replacement_requirement context
        self.client.force_login(self.faculty_aiml)
        fac_old_detail = self.client.get(old_detail_url)
        self.assertNotIn('replacement_requirement', fac_old_detail.context)
        self.assertNotContains(fac_old_detail, 'View Replacement Policy')

    def test_sidebar_navigation_visibility_and_active_state(self):
        req_url = reverse('workstations:requirement_list')
        ws_url = reverse('workstations:workstation_list')

        for user in (self.faculty_aiml, self.incharge_a, self.admin):
            self.client.force_login(user)
            req_resp = self.client.get(req_url)
            self.assertContains(req_resp, f'href="{req_url}"')
            html_req = req_resp.content.decode('utf-8')
            self.assertRegex(
                html_req,
                rf'class="nav-link drlms-nav-link active"\s+href="{re.escape(req_url)}"',
            )
            self.assertNotRegex(
                html_req,
                rf'class="nav-link drlms-nav-link active"\s+href="{re.escape(ws_url)}"',
            )

            ws_resp = self.client.get(ws_url)
            html_ws = ws_resp.content.decode('utf-8')
            self.assertRegex(
                html_ws,
                rf'class="nav-link drlms-nav-link active"\s+href="{re.escape(ws_url)}"',
            )
            self.assertNotRegex(
                html_ws,
                rf'class="nav-link drlms-nav-link active"\s+href="{re.escape(req_url)}"',
            )

        self.client.force_login(self.student)
        student_dash = self.client.get(reverse('core:student_dashboard'))
        self.assertNotContains(student_dash, f'href="{req_url}"')


class WorkstationVerificationWebViewsAndFormsTests(TestCase):
    def setUp(self):
        call_command('seed_aiml_inventory')
        self.dept_aiml = Department.objects.get(code='AIML')
        self.lab_a = Laboratory.objects.get(room_number='721A')
        self.lab_b = Laboratory.objects.get(room_number='721B')
        self.res_a1 = Resource.objects.get(asset_tag='BIT-AIML-721A-01')
        self.res_a2 = Resource.objects.get(asset_tag='BIT-AIML-721A-02')
        self.res_b1 = Resource.objects.get(asset_tag='BIT-AIML-721B-01')

        self.incharge_a = User.objects.create_user(
            username='verif_incharge_a',
            email='verif_incharge_a@college.edu',
            university_id='STF-VER-A',
            first_name='Meera',
            last_name='Kulkarni',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            department=self.dept_aiml,
            must_change_password=False,
        )
        self.lab_a.in_charge = self.incharge_a
        self.lab_a.save(update_fields=['in_charge'])

        self.incharge_b = User.objects.create_user(
            username='verif_incharge_b',
            email='verif_incharge_b@college.edu',
            university_id='STF-VER-B',
            password='Password123!',
            role=User.Role.LAB_INCHARGE,
            department=self.dept_aiml,
            must_change_password=False,
        )
        self.lab_b.in_charge = self.incharge_b
        self.lab_b.save(update_fields=['in_charge'])

        self.admin = User.objects.create_user(
            username='verif_admin',
            email='verif_admin@college.edu',
            university_id='ADM-VER-01',
            password='Password123!',
            role=User.Role.ADMIN,
            department=self.dept_aiml,
            must_change_password=False,
        )
        self.superuser = User.objects.create_superuser(
            username='verif_super',
            email='verif_super@college.edu',
            university_id='SUP-VER-01',
            password='Password123!',
        )
        self.faculty_aiml = User.objects.create_user(
            username='verif_faculty',
            email='verif_faculty@college.edu',
            university_id='FAC-VER-01',
            password='Password123!',
            role=User.Role.FACULTY,
            department=self.dept_aiml,
            must_change_password=False,
        )
        self.faculty_hod = User.objects.create_user(
            username='verif_hod',
            email='verif_hod@college.edu',
            university_id='FAC-VER-HOD',
            password='Password123!',
            role=User.Role.FACULTY,
            department=self.dept_aiml,
            must_change_password=False,
        )
        self.dept_aiml.hod = self.faculty_hod
        self.dept_aiml.save(update_fields=['hod'])

        self.faculty_no_dept = User.objects.create_user(
            username='verif_nodept',
            email='verif_nodept@college.edu',
            university_id='FAC-VER-NONE',
            password='Password123!',
            role=User.Role.FACULTY,
            department=None,
            must_change_password=False,
        )
        self.student = User.objects.create_user(
            username='verif_student',
            email='verif_student@college.edu',
            university_id='1BI22AI333',
            password='Password123!',
            role=User.Role.STUDENT,
            department=self.dept_aiml,
            must_change_password=False,
        )

        self.ws_a1 = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=self.res_a1,
            code='721A-VUI-01',
            hostname='secret-vui-host-01',
            ip_address='10.30.40.1',
            status=Workstation.OperationalStatus.OPERATIONAL,
        )
        self.ws_a2 = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=self.res_a2,
            code='721A-VUI-02',
            hostname='secret-vui-host-02',
            ip_address='10.30.40.2',
            status=Workstation.OperationalStatus.OPERATIONAL,
        )
        self.ws_a_decomm = Workstation.objects.create(
            laboratory=self.lab_a,
            resource=self.res_a1,
            code='721A-VUI-DC',
            status=Workstation.OperationalStatus.DECOMMISSIONED,
        )
        self.ws_b1 = Workstation.objects.create(
            laboratory=self.lab_b,
            resource=self.res_b1,
            code='721B-VUI-01',
            hostname='secret-vui-host-b1',
            ip_address='10.30.50.1',
            status=Workstation.OperationalStatus.OPERATIONAL,
        )

        self.req_any = create_software_requirement(
            laboratory=self.lab_a,
            actor=self.incharge_a,
            software_name='Anaconda 3',
            expected_version='5.2.0',
            applicable_os_family=SoftwareRequirement.ApplicableOS.ANY,
            is_mandatory=True,
        )
        self.req_win_opt = create_software_requirement(
            laboratory=self.lab_a,
            actor=self.incharge_a,
            software_name='Tableau',
            expected_version='2024.2',
            applicable_os_family=SoftwareRequirement.ApplicableOS.WINDOWS,
            is_mandatory=False,
        )
        self.req_linux_mand = create_software_requirement(
            laboratory=self.lab_a,
            actor=self.incharge_a,
            software_name='GCC Toolchain',
            applicable_os_family=SoftwareRequirement.ApplicableOS.LINUX,
            is_mandatory=True,
        )

    def _build_valid_post_payload(self, get_resp, confirmed_os, item_overrides=None, remarks=''):
        token = get_resp.context['checklist_token']
        payload = {
            'confirmed_os_family': confirmed_os,
            'checklist_token': token,
            'remarks': remarks,
        }
        overrides = item_overrides or {}
        for row in get_resp.context['checklist_rows']:
            req = row['requirement']
            prefix = f'item_{req.pk}'
            item_data = overrides.get(
                req.pk,
                {
                    'result': SoftwareVerificationItem.CheckResult.INSTALLED,
                    'installed_version': req.expected_version,
                    'remarks': '',
                },
            )
            payload[f'{prefix}-result'] = item_data['result']
            payload[f'{prefix}-installed_version'] = item_data.get('installed_version', '')
            payload[f'{prefix}-remarks'] = item_data.get('remarks', '')
        return payload

    def test_permissions_faculty_privacy_and_cross_workstation_snapshot_isolation(self):
        verif_a1 = record_workstation_verification(
            workstation=self.ws_a1,
            actor=self.incharge_a,
            confirmed_os_family=Workstation.OSFamily.WINDOWS,
            submitted_items=[
                {
                    'software_name': 'Anaconda 3',
                    'installed_version': '5.2.0',
                    'result': SoftwareVerificationItem.CheckResult.INSTALLED,
                },
                {
                    'software_name': 'Tableau',
                    'result': SoftwareVerificationItem.CheckResult.MISSING,
                },
            ],
            remarks='Checked bench 1',
        )
        verif_b1 = record_workstation_verification(
            workstation=self.ws_b1,
            actor=self.incharge_b,
            confirmed_os_family=Workstation.OSFamily.LINUX,
            submitted_items=[],
        )

        verify_url_a = reverse('workstations:workstation_verify', args=[self.ws_a1.pk])
        snap_url_a = reverse('workstations:verification_detail', args=[self.ws_a1.pk, verif_a1.pk])
        verify_url_b = reverse('workstations:workstation_verify', args=[self.ws_b1.pk])
        snap_url_b = reverse('workstations:verification_detail', args=[self.ws_b1.pk, verif_b1.pk])

        # Anonymous redirects to login
        for url in (verify_url_a, snap_url_a):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 302)
            self.assertIn(reverse('users:login'), resp['Location'])

        # Student receives 403
        self.client.force_login(self.student)
        self.assertEqual(self.client.get(verify_url_a).status_code, 403)
        self.assertEqual(self.client.post(verify_url_a, {}).status_code, 403)
        self.assertEqual(self.client.get(snap_url_a).status_code, 403)

        # Faculty (including HOD): read-only, no Verify button, no hostname/IP/audit/email/USN
        for fac in (self.faculty_aiml, self.faculty_hod):
            self.client.force_login(fac)
            self.assertEqual(self.client.get(verify_url_a).status_code, 403)
            self.assertEqual(self.client.post(verify_url_a, {}).status_code, 403)

            list_resp = self.client.get(reverse('workstations:workstation_list'))
            self.assertEqual(list_resp.status_code, 200)
            self.assertNotContains(list_resp, verify_url_a)
            self.assertNotContains(list_resp, 'secret-vui-host-01')
            self.assertNotContains(list_resp, '10.30.40.1')

            detail_resp = self.client.get(
                reverse('workstations:workstation_detail', args=[self.ws_a1.pk])
            )
            self.assertEqual(detail_resp.status_code, 200)
            self.assertContains(detail_resp, 'Meera Kulkarni')
            self.assertNotContains(detail_resp, 'Verify Workstation')
            self.assertNotContains(detail_resp, 'secret-vui-host-01')
            self.assertNotContains(detail_resp, '10.30.40.1')
            self.assertNotContains(detail_resp, 'Recent Audit History')
            self.assertNotContains(detail_resp, self.incharge_a.email)
            self.assertNotContains(detail_resp, self.incharge_a.university_id)

            snap_resp = self.client.get(snap_url_a)
            self.assertEqual(snap_resp.status_code, 200)
            self.assertContains(snap_resp, 'Meera Kulkarni')
            self.assertContains(snap_resp, 'Anaconda 3')
            self.assertNotContains(snap_resp, 'secret-vui-host-01')
            self.assertNotContains(snap_resp, '10.30.40.1')
            self.assertNotContains(snap_resp, self.incharge_a.email)
            self.assertNotContains(snap_resp, self.incharge_a.university_id)

        # Faculty without department gets empty list and 404 on detail/snapshot
        self.client.force_login(self.faculty_no_dept)
        empty_list = self.client.get(reverse('workstations:workstation_list'))
        self.assertEqual(empty_list.status_code, 200)
        self.assertEqual(empty_list.context['total_workstations'], 0)
        self.assertEqual(self.client.get(snap_url_a).status_code, 404)

        # Lab In-Charge A cannot access lab B verify or snapshot, or pair ws_a1 with verif_b1
        self.client.force_login(self.incharge_a)
        self.assertEqual(self.client.get(verify_url_b).status_code, 404)
        self.assertEqual(self.client.post(verify_url_b, {}).status_code, 404)
        self.assertEqual(self.client.get(snap_url_b).status_code, 404)
        self.assertEqual(
            self.client.get(
                reverse('workstations:verification_detail', args=[self.ws_a1.pk, verif_b1.pk])
            ).status_code,
            404,
        )
        # Cross-workstation within same lab also returns 404
        self.assertEqual(
            self.client.get(
                reverse('workstations:verification_detail', args=[self.ws_a2.pk, verif_a1.pk])
            ).status_code,
            404,
        )

        # Admin and superuser can access both labs
        for mgr in (self.admin, self.superuser):
            self.client.force_login(mgr)
            self.assertEqual(self.client.get(verify_url_a).status_code, 200)
            self.assertEqual(self.client.get(verify_url_b).status_code, 200)
            self.assertEqual(self.client.get(snap_url_a).status_code, 200)
            self.assertEqual(self.client.get(snap_url_b).status_code, 200)

    def test_os_selection_checklist_regeneration_submission_and_audit(self):
        self.client.force_login(self.incharge_a)
        verify_url = reverse('workstations:workstation_verify', args=[self.ws_a1.pk])

        # Initial GET on UNSPECIFIED OS shows OS selector only (no checklist yet)
        init_resp = self.client.get(verify_url)
        self.assertEqual(init_resp.status_code, 200)
        self.assertIsNone(init_resp.context['selected_os'])
        self.assertEqual(init_resp.context['checklist_rows'], [])

        # Selecting WINDOWS loads Anaconda 3 + Tableau (excludes GCC Toolchain)
        win_resp = self.client.get(verify_url, {'os_family': 'WINDOWS'})
        win_names = {r['requirement'].software_name for r in win_resp.context['checklist_rows']}
        self.assertEqual(win_names, {'Anaconda 3', 'Tableau'})

        # Changing OS to LINUX regenerates checklist (Anaconda 3 + GCC Toolchain; excludes Tableau)
        linux_resp = self.client.get(verify_url, {'os_family': 'LINUX'})
        linux_names = {r['requirement'].software_name for r in linux_resp.context['checklist_rows']}
        self.assertEqual(linux_names, {'Anaconda 3', 'GCC Toolchain'})

        # Invalid OS query param ignored safely
        bad_os_resp = self.client.get(verify_url, {'os_family': 'UNSPECIFIED'})
        self.assertEqual(bad_os_resp.status_code, 200)
        self.assertIsNone(bad_os_resp.context['selected_os'])

        # Submit valid WINDOWS verification (OS changes UNSPECIFIED -> WINDOWS -> 2 audits)
        audit_before = AuditLog.objects.count()
        payload = self._build_valid_post_payload(
            win_resp,
            Workstation.OSFamily.WINDOWS,
            item_overrides={
                self.req_any.pk: {
                    'result': SoftwareVerificationItem.CheckResult.INSTALLED,
                    'installed_version': '5.2.0',
                    'remarks': 'Verified OK',
                },
                self.req_win_opt.pk: {
                    'result': SoftwareVerificationItem.CheckResult.NOT_CHECKED,
                    'installed_version': '',
                    'remarks': 'Optional',
                },
            },
            remarks='Initial Windows inspection',
        )
        post_resp = self.client.post(verify_url, payload)
        self.assertRedirects(
            post_resp,
            reverse('workstations:workstation_detail', args=[self.ws_a1.pk]),
        )
        self.ws_a1.refresh_from_db()
        self.assertEqual(self.ws_a1.os_family, Workstation.OSFamily.WINDOWS)
        self.assertEqual(AuditLog.objects.count(), audit_before + 2)

        # Detail page displays Compliant, latest verification, safe verifier name, and snapshot link
        detail_resp = self.client.get(
            reverse('workstations:workstation_detail', args=[self.ws_a1.pk])
        )
        self.assertContains(detail_resp, 'Compliant')
        self.assertContains(detail_resp, 'Meera Kulkarni')
        self.assertContains(detail_resp, 'Initial Windows inspection')

        # Re-opening verify defaults to existing confirmed OS (WINDOWS)
        reopen_resp = self.client.get(verify_url)
        self.assertEqual(reopen_resp.context['selected_os'], Workstation.OSFamily.WINDOWS)

    def test_tampered_fields_missing_result_and_stale_checklist_rejected(self):
        self.client.force_login(self.incharge_a)
        verify_url = reverse('workstations:workstation_verify', args=[self.ws_a1.pk])
        get_resp = self.client.get(verify_url, {'os_family': 'WINDOWS'})
        verif_before = WorkstationVerification.objects.count()
        audit_before = AuditLog.objects.count()

        # Forged UNSPECIFIED OS on POST rejected
        bad_os_post = self.client.post(
            verify_url,
            {'confirmed_os_family': Workstation.OSFamily.UNSPECIFIED},
        )
        self.assertEqual(bad_os_post.status_code, 200)
        self.assertEqual(WorkstationVerification.objects.count(), verif_before)

        # Missing required result field rejected
        missing_payload = self._build_valid_post_payload(get_resp, Workstation.OSFamily.WINDOWS)
        missing_payload[f'item_{self.req_any.pk}-result'] = ''
        missing_resp = self.client.post(verify_url, missing_payload)
        self.assertEqual(missing_resp.status_code, 200)
        self.assertEqual(WorkstationVerification.objects.count(), verif_before)
        self.assertEqual(AuditLog.objects.count(), audit_before)

        # Tampered policy fields (software_name, expected_version, is_mandatory, requirement_id) ignored
        tampered_payload = self._build_valid_post_payload(get_resp, Workstation.OSFamily.WINDOWS)
        tampered_payload['software_name'] = 'Evil Fake App'
        tampered_payload[f'item_{self.req_any.pk}-software_name'] = 'Tampered Name'
        tampered_payload[f'item_{self.req_any.pk}-expected_version'] = '0.0.1'
        tampered_payload[f'item_{self.req_any.pk}-is_mandatory'] = 'false'
        tampered_payload[f'item_{self.req_any.pk}-requirement_id'] = '00000000-0000-0000-0000-000000000000'
        tampered_resp = self.client.post(verify_url, tampered_payload)
        self.assertRedirects(
            tampered_resp,
            reverse('workstations:workstation_detail', args=[self.ws_a1.pk]),
        )
        created = WorkstationVerification.objects.get(workstation=self.ws_a1)
        snap_names = set(created.items.values_list('software_name_snapshot', flat=True))
        self.assertEqual(snap_names, {'Anaconda 3', 'Tableau'})
        anaconda_item = created.items.get(software_name_snapshot='Anaconda 3')
        self.assertEqual(anaconda_item.expected_version_snapshot, '5.2.0')
        self.assertTrue(anaconda_item.is_mandatory_snapshot)

        # Stale policy: modify requirement after GET -> old token rejected and refreshed checklist shown
        stale_get = self.client.get(verify_url, {'os_family': 'WINDOWS'})
        stale_payload = self._build_valid_post_payload(stale_get, Workstation.OSFamily.WINDOWS)
        create_software_requirement(
            laboratory=self.lab_a,
            actor=self.incharge_a,
            software_name='MongoDB',
            applicable_os_family=SoftwareRequirement.ApplicableOS.WINDOWS,
            is_mandatory=True,
        )
        verif_before_stale = WorkstationVerification.objects.count()
        audit_before_stale = AuditLog.objects.count()
        stale_post = self.client.post(verify_url, stale_payload)
        self.assertEqual(stale_post.status_code, 200)
        self.assertContains(stale_post, 'Software requirements changed since this checklist was loaded')
        self.assertContains(stale_post, 'MongoDB')
        self.assertEqual(WorkstationVerification.objects.count(), verif_before_stale)
        self.assertEqual(AuditLog.objects.count(), audit_before_stale)

    def test_decommissioned_blocked_and_empty_checklist_allowed(self):
        self.client.force_login(self.incharge_a)

        # Decommissioned workstation blocked on GET and forged POST
        dc_url = reverse('workstations:workstation_verify', args=[self.ws_a_decomm.pk])
        dc_get = self.client.get(dc_url)
        self.assertEqual(dc_get.status_code, 200)
        self.assertContains(dc_get, 'cannot be verified')
        self.assertNotContains(dc_get, 'Record Verification Snapshot')

        verif_before = WorkstationVerification.objects.count()
        dc_post = self.client.post(
            dc_url,
            {'confirmed_os_family': Workstation.OSFamily.WINDOWS, 'checklist_token': 'any'},
        )
        self.assertEqual(dc_post.status_code, 200)
        self.assertEqual(WorkstationVerification.objects.count(), verif_before)

        # Empty checklist in Lab B (logged in as assigned incharge_b) confirms OS and records NOT_CONFIGURED snapshot
        self.client.force_login(self.incharge_b)
        b_url = reverse('workstations:workstation_verify', args=[self.ws_b1.pk])
        b_get = self.client.get(b_url, {'os_family': 'LINUX'})
        self.assertTrue(b_get.context['checklist_empty'])
        self.assertContains(b_get, 'Requirements Not Configured')
        b_payload = self._build_valid_post_payload(
            b_get,
            Workstation.OSFamily.LINUX,
            remarks='No policies configured yet',
        )
        b_post = self.client.post(b_url, b_payload)
        self.assertRedirects(
            b_post,
            reverse('workstations:workstation_detail', args=[self.ws_b1.pk]),
        )
        self.ws_b1.refresh_from_db()
        self.assertEqual(self.ws_b1.os_family, Workstation.OSFamily.LINUX)
        verif = WorkstationVerification.objects.get(workstation=self.ws_b1)
        self.assertEqual(verif.overall_result, WorkstationVerification.HistoricalResult.NOT_CONFIGURED)

    def test_list_compliance_summary_filtering_and_query_efficiency(self):
        # Set ws_a1 -> COMPLIANT, ws_a2 -> NON_COMPLIANT, ws_b1 -> NOT_CONFIGURED, ws_a_decomm -> excluded
        record_workstation_verification(
            workstation=self.ws_a1,
            actor=self.incharge_a,
            confirmed_os_family=Workstation.OSFamily.WINDOWS,
            submitted_items=[
                {
                    'software_name': 'Anaconda 3',
                    'installed_version': '5.2.0',
                    'result': SoftwareVerificationItem.CheckResult.INSTALLED,
                },
                {'software_name': 'Tableau', 'result': SoftwareVerificationItem.CheckResult.MISSING},
            ],
        )
        record_workstation_verification(
            workstation=self.ws_a2,
            actor=self.incharge_a,
            confirmed_os_family=Workstation.OSFamily.LINUX,
            submitted_items=[
                {'software_name': 'Anaconda 3', 'result': SoftwareVerificationItem.CheckResult.MISSING},
                {'software_name': 'GCC Toolchain', 'result': SoftwareVerificationItem.CheckResult.INSTALLED},
            ],
        )

        self.client.force_login(self.admin)
        list_url = reverse('workstations:workstation_list')
        resp = self.client.get(list_url)
        self.assertEqual(resp.status_code, 200)
        summary = resp.context['compliance_summary']
        self.assertEqual(summary['total_active_workstations'], 3)
        self.assertEqual(summary['decommissioned_excluded_count'], 1)
        self.assertEqual(summary['compliance_counts']['COMPLIANT'], 1)
        self.assertEqual(summary['compliance_counts']['NON_COMPLIANT'], 1)
        self.assertEqual(summary['compliance_counts']['NOT_CONFIGURED'], 1)

        # ?compliance= filter works and excludes decommissioned
        comp_resp = self.client.get(list_url, {'compliance': 'COMPLIANT'})
        self.assertEqual([w.pk for w in comp_resp.context['workstations']], [self.ws_a1.pk])

        non_comp_resp = self.client.get(list_url, {'compliance': 'NON_COMPLIANT'})
        self.assertEqual([w.pk for w in non_comp_resp.context['workstations']], [self.ws_a2.pk])

        # Unsatisfied mandatory name shown on NON_COMPLIANT detail page
        nc_detail = self.client.get(
            reverse('workstations:workstation_detail', args=[self.ws_a2.pk])
        )
        self.assertContains(nc_detail, 'Non-compliant')
        self.assertContains(nc_detail, 'Anaconda 3')

        # Query count stays constant when additional verified/unverified workstations are added
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as ctx_small:
            self.client.get(list_url)

        for idx in range(3, 7):
            Workstation.objects.create(
                laboratory=self.lab_a,
                resource=self.res_a1,
                code=f'721A-QRY-0{idx}',
                status=Workstation.OperationalStatus.OPERATIONAL,
            )

        with CaptureQueriesContext(connection) as ctx_larger:
            self.client.get(list_url)

        self.assertEqual(len(ctx_larger), len(ctx_small))
