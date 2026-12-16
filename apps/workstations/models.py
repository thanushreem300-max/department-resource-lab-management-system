import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Q
from django.db.models.functions import Lower

from apps.inventory.models import Resource


DESKTOP_CATEGORY_SLUG = 'computer-equipment'


def normalize_whitespace(value):
    """Trim outer whitespace and collapse repeated internal whitespace without altering case."""
    return ' '.join((value or '').split())


def normalize_software_name(value):
    """Normalize a software display name while preserving case."""
    return normalize_whitespace(value)


def normalize_software_key(value):
    """Return canonical whitespace-normalized, case-folded comparison key."""
    return normalize_whitespace(value).casefold()


def _validate_desktop_resource_parity(resource_obj, laboratory_id, field_name='resource'):
    """Shared parity validator ensuring a linked Resource is a non-consumable desktop in the same lab."""
    if resource_obj.laboratory_id != laboratory_id:
        raise ValidationError({
            field_name: "Linked resource must belong to the same laboratory."
        })
    if resource_obj.category.is_consumable or resource_obj.category.slug != DESKTOP_CATEGORY_SLUG:
        raise ValidationError({
            field_name: "Linked resource must belong to the non-consumable computer-equipment category."
        })


class Workstation(models.Model):
    """Individual physical laboratory workstation linked to an existing desktop Resource group."""

    class OSFamily(models.TextChoices):
        UNSPECIFIED = 'UNSPECIFIED', 'Not Recorded'
        WINDOWS = 'WINDOWS', 'Windows'
        LINUX = 'LINUX', 'Linux'
        DUAL_BOOT = 'DUAL_BOOT', 'Windows & Linux (Dual Boot)'

    class OperationalStatus(models.TextChoices):
        UNKNOWN = 'UNKNOWN', 'Unknown / Pending Inspection'
        OPERATIONAL = 'OPERATIONAL', 'Operational'
        UNDER_MAINTENANCE = 'UNDER_MAINTENANCE', 'Under Maintenance'
        OUT_OF_SERVICE = 'OUT_OF_SERVICE', 'Out of Service'
        DECOMMISSIONED = 'DECOMMISSIONED', 'Decommissioned / Retired'

    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
        help_text="Unique identifier (UUIDv4)",
    )
    laboratory = models.ForeignKey(
        'departments.Laboratory',
        on_delete=models.PROTECT,
        related_name='workstations',
        verbose_name="Laboratory",
    )
    resource = models.ForeignKey(
        'inventory.Resource',
        on_delete=models.PROTECT,
        related_name='workstations',
        verbose_name="Linked Desktop Resource",
    )
    code = models.CharField(
        max_length=30,
        verbose_name="Workstation Code",
    )
    hostname = models.CharField(
        max_length=100,
        blank=True,
        default='',
        verbose_name="Hostname",
    )
    ip_address = models.GenericIPAddressField(
        null=True,
        blank=True,
        verbose_name="IP Address",
    )
    os_family = models.CharField(
        max_length=20,
        choices=OSFamily.choices,
        default=OSFamily.UNSPECIFIED,
        verbose_name="Operating System Family",
    )
    status = models.CharField(
        max_length=25,
        choices=OperationalStatus.choices,
        default=OperationalStatus.UNKNOWN,
        verbose_name="Operational Status",
    )
    seat_location = models.CharField(
        max_length=100,
        blank=True,
        default='',
        verbose_name="Seat / Bench Location",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'workstations_workstation'
        ordering = ['laboratory__code', 'code']
        verbose_name = 'Workstation'
        verbose_name_plural = 'Workstations'
        constraints = [
            models.UniqueConstraint(
                Lower('code'),
                'laboratory',
                name='unique_ws_lab_code_ci',
            ),
            models.UniqueConstraint(
                Lower('hostname'),
                'laboratory',
                condition=~Q(hostname='') & ~Q(status='DECOMMISSIONED'),
                name='unique_active_ws_hostname_lab',
            ),
            models.CheckConstraint(
                condition=~Q(code=''),
                name='chk_ws_code_nonempty',
            ),
        ]
        indexes = [
            models.Index(fields=['laboratory', 'status'], name='idx_ws_lab_status'),
            models.Index(fields=['laboratory', 'os_family'], name='idx_ws_lab_os'),
        ]

    def __str__(self):
        return f"{self.code} ({self.laboratory.code})"

    def _normalize_fields(self):
        self.code = normalize_whitespace(self.code)
        self.hostname = normalize_whitespace(self.hostname)
        self.seat_location = normalize_whitespace(self.seat_location)

    def _validate_nonblank_code(self):
        if not self.code:
            raise ValidationError({'code': "Workstation code cannot be blank."})

    def _validate_identity_lock(self):
        if self._state.adding:
            return
        existing = (
            Workstation.objects.filter(pk=self.pk)
            .values('laboratory_id', 'resource_id')
            .first()
        )
        if existing is None:
            return
        errors = {}
        if existing['laboratory_id'] != self.laboratory_id:
            errors['laboratory'] = (
                "Workstation laboratory cannot be changed after creation. "
                "Decommission this workstation and register a new one instead."
            )
        if existing['resource_id'] != self.resource_id:
            errors['resource'] = (
                "Workstation resource group cannot be changed after creation. "
                "Decommission this workstation and register a new one instead."
            )
        if errors:
            raise ValidationError(errors)

    def _validate_capacity(self, resource_obj):
        if self.status != self.OperationalStatus.DECOMMISSIONED:
            active_count = (
                Workstation.objects.filter(resource_id=resource_obj.pk)
                .exclude(status=self.OperationalStatus.DECOMMISSIONED)
                .exclude(pk=self.pk)
                .count()
            )
            if active_count >= resource_obj.quantity:
                raise ValidationError({
                    'resource': (
                        f"Active workstations for {resource_obj.asset_tag} cannot exceed "
                        f"resource quantity ({resource_obj.quantity})."
                    )
                })

    def _validate_workstation_rules(self, resource_obj):
        self._validate_nonblank_code()
        self._validate_identity_lock()
        _validate_desktop_resource_parity(resource_obj, self.laboratory_id, field_name='resource')
        self._validate_capacity(resource_obj)

    def clean(self):
        super().clean()
        self._normalize_fields()
        self._validate_nonblank_code()
        self._validate_identity_lock()
        if self.resource_id and self.laboratory_id:
            _validate_desktop_resource_parity(self.resource, self.laboratory_id, field_name='resource')
            self._validate_capacity(self.resource)

    def save(self, *args, **kwargs):
        self._normalize_fields()
        self._validate_nonblank_code()
        self._validate_identity_lock()

        if not self.laboratory_id:
            raise ValidationError({'laboratory': "Laboratory is required."})
        if not self.resource_id:
            raise ValidationError({'resource': "Linked desktop resource is required."})

        with transaction.atomic():
            locked_resource = (
                Resource.objects.select_for_update(of=('self',))
                .select_related('category')
                .get(pk=self.resource_id)
            )
            self._validate_workstation_rules(locked_resource)
            super().save(*args, **kwargs)


class SoftwareRequirement(models.Model):
    """Expected software compliance policy scoped to a laboratory and optional OS/resource subset."""

    class ApplicableOS(models.TextChoices):
        ANY = 'ANY', 'All Workstations in Scope'
        WINDOWS = 'WINDOWS', 'Windows Only'
        LINUX = 'LINUX', 'Linux Only'

    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
        help_text="Unique identifier (UUIDv4)",
    )
    laboratory = models.ForeignKey(
        'departments.Laboratory',
        on_delete=models.PROTECT,
        related_name='software_requirements',
        verbose_name="Laboratory",
    )
    applicable_resource = models.ForeignKey(
        'inventory.Resource',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='software_requirements',
        verbose_name="Applicable Desktop Group (Optional)",
    )
    applicable_os_family = models.CharField(
        max_length=20,
        choices=ApplicableOS.choices,
        default=ApplicableOS.ANY,
        verbose_name="Applicable OS Family",
    )
    software_name = models.CharField(
        max_length=150,
        verbose_name="Software Name",
    )
    expected_version = models.CharField(
        max_length=50,
        blank=True,
        default='',
        verbose_name="Expected Version",
    )
    is_mandatory = models.BooleanField(
        default=True,
        verbose_name="Mandatory Requirement",
    )
    is_active = models.BooleanField(
        default=True,
        verbose_name="Active Policy",
    )
    notes = models.TextField(
        blank=True,
        default='',
        verbose_name="Technical Notes",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'workstations_softwarerequirement'
        ordering = ['laboratory__code', '-is_mandatory', 'software_name']
        verbose_name = 'Software Requirement'
        verbose_name_plural = 'Software Requirements'
        constraints = [
            models.UniqueConstraint(
                Lower('software_name'),
                'laboratory',
                condition=Q(is_active=True),
                name='unique_active_sw_req_lab_ci',
            ),
            models.CheckConstraint(
                condition=~Q(software_name=''),
                name='chk_swreq_name_nonempty',
            ),
        ]
        indexes = [
            models.Index(fields=['laboratory', 'is_active'], name='idx_swreq_lab_active'),
        ]

    def __str__(self):
        req_level = "Mandatory" if self.is_mandatory else "Optional"
        ver = f" {self.expected_version}" if self.expected_version else ""
        return f"{self.software_name}{ver} ({self.laboratory.code} - {req_level})"

    def _normalize_fields(self):
        self.software_name = normalize_software_name(self.software_name)
        self.expected_version = normalize_whitespace(self.expected_version)

    def _validate_requirement_rules(self):
        if not self.software_name:
            raise ValidationError({'software_name': "Software name cannot be blank."})

        if self.applicable_resource_id and self.laboratory_id:
            _validate_desktop_resource_parity(
                self.applicable_resource,
                self.laboratory_id,
                field_name='applicable_resource',
            )

    def clean(self):
        super().clean()
        self._normalize_fields()
        self._validate_requirement_rules()

        if self.is_active and self.laboratory_id:
            duplicate_exists = (
                SoftwareRequirement.objects.filter(
                    laboratory_id=self.laboratory_id,
                    is_active=True,
                    software_name__iexact=self.software_name,
                )
                .exclude(pk=self.pk)
                .exists()
            )
            if duplicate_exists:
                raise ValidationError({
                    'software_name': (
                        f"An active software requirement for '{self.software_name}' "
                        f"already exists in this laboratory."
                    )
                })

    def save(self, *args, **kwargs):
        self._normalize_fields()
        self._validate_requirement_rules()
        super().save(*args, **kwargs)


class WorkstationVerification(models.Model):
    """
    Immutable historical inspection snapshot for a single workstation.

    Instance save() and delete() reject edits/deletions at the model layer;
    bulk QuerySet.update(), bulk_create(), and QuerySet.delete() bypass instance
    hooks and are restricted through Commit 2 service-layer boundaries.
    """

    class HistoricalResult(models.TextChoices):
        NOT_CONFIGURED = 'NOT_CONFIGURED', 'Requirements Not Configured'
        COMPLIANT = 'COMPLIANT', 'Compliant'
        NON_COMPLIANT = 'NON_COMPLIANT', 'Non-compliant'

    VALID_SNAPSHOT_OS_FAMILIES = [
        Workstation.OSFamily.WINDOWS,
        Workstation.OSFamily.LINUX,
        Workstation.OSFamily.DUAL_BOOT,
    ]

    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
        help_text="Unique identifier (UUIDv4)",
    )
    workstation = models.ForeignKey(
        Workstation,
        on_delete=models.PROTECT,
        related_name='verifications',
        verbose_name="Workstation",
    )
    verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='workstation_verifications',
        verbose_name="Verified By",
    )
    verified_at = models.DateTimeField(
        auto_now_add=True,
        verbose_name="Verified At",
    )
    os_family_snapshot = models.CharField(
        max_length=20,
        choices=Workstation.OSFamily.choices,
        verbose_name="Confirmed OS Snapshot",
    )
    overall_result = models.CharField(
        max_length=25,
        choices=HistoricalResult.choices,
        verbose_name="Historical Overall Result",
    )
    remarks = models.TextField(
        blank=True,
        default='',
        verbose_name="Inspection Remarks",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'workstations_workstationverification'
        ordering = ['-verified_at', '-created_at']
        verbose_name = 'Workstation Verification'
        verbose_name_plural = 'Workstation Verifications'
        constraints = [
            models.CheckConstraint(
                condition=Q(os_family_snapshot__in=['WINDOWS', 'LINUX', 'DUAL_BOOT']),
                name='chk_ws_verif_confirmed_os',
            ),
        ]
        indexes = [
            models.Index(fields=['workstation', '-verified_at'], name='idx_ws_verif_latest'),
        ]

    def __str__(self):
        return f"{self.workstation.code} - {self.get_overall_result_display()} ({self.verified_at:%Y-%m-%d %H:%M})"

    def clean(self):
        super().clean()
        if self.os_family_snapshot not in self.VALID_SNAPSHOT_OS_FAMILIES:
            raise ValidationError({
                'os_family_snapshot': "Verification snapshot requires a confirmed OS (WINDOWS, LINUX, or DUAL_BOOT)."
            })

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError(
                "Workstation verification records are immutable and cannot be modified."
            )
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(
            "Historical workstation verification records cannot be deleted."
        )


class SoftwareVerificationItem(models.Model):
    """
    Immutable per-requirement snapshot evaluated during a WorkstationVerification.

    Instance save() and delete() reject edits/deletions at the model layer;
    bulk QuerySet.update(), bulk_create(), and QuerySet.delete() bypass instance
    hooks and are restricted through Commit 2 service-layer boundaries.
    """

    class CheckResult(models.TextChoices):
        INSTALLED = 'INSTALLED', 'Installed'
        MISSING = 'MISSING', 'Missing'
        OUTDATED = 'OUTDATED', 'Outdated'
        NOT_CHECKED = 'NOT_CHECKED', 'Not Checked'

    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
        help_text="Unique identifier (UUIDv4)",
    )
    verification = models.ForeignKey(
        WorkstationVerification,
        on_delete=models.PROTECT,
        related_name='items',
        verbose_name="Verification Event",
    )
    requirement = models.ForeignKey(
        SoftwareRequirement,
        on_delete=models.PROTECT,
        related_name='verification_items',
        verbose_name="Software Requirement",
    )
    software_name_snapshot = models.CharField(
        max_length=150,
        verbose_name="Software Name Snapshot",
    )
    expected_version_snapshot = models.CharField(
        max_length=50,
        blank=True,
        default='',
        verbose_name="Expected Version Snapshot",
    )
    is_mandatory_snapshot = models.BooleanField(
        default=True,
        verbose_name="Mandatory Snapshot",
    )
    installed_version = models.CharField(
        max_length=50,
        blank=True,
        default='',
        verbose_name="Observed Installed Version",
    )
    result = models.CharField(
        max_length=20,
        choices=CheckResult.choices,
        verbose_name="Check Result",
    )
    remarks = models.CharField(
        max_length=255,
        blank=True,
        default='',
        verbose_name="Item Remarks",
    )

    class Meta:
        db_table = 'workstations_softwareverificationitem'
        ordering = ['-is_mandatory_snapshot', 'software_name_snapshot']
        verbose_name = 'Software Verification Item'
        verbose_name_plural = 'Software Verification Items'
        constraints = [
            models.UniqueConstraint(
                fields=['verification', 'requirement'],
                name='unique_verif_item_req',
            ),
            models.UniqueConstraint(
                Lower('software_name_snapshot'),
                'verification',
                name='unique_verif_item_sw_name_ci',
            ),
            models.CheckConstraint(
                condition=~Q(software_name_snapshot=''),
                name='chk_verif_item_name_nonempty',
            ),
        ]

    def __str__(self):
        return f"{self.software_name_snapshot} -> {self.get_result_display()}"

    def _normalize_fields(self):
        self.software_name_snapshot = normalize_software_name(self.software_name_snapshot)
        self.expected_version_snapshot = normalize_whitespace(self.expected_version_snapshot)
        self.installed_version = normalize_whitespace(self.installed_version)

    def _validate_item_rules(self):
        if not self.software_name_snapshot:
            raise ValidationError({'software_name_snapshot': "Software name snapshot cannot be blank."})

        if self.verification_id and self.requirement_id:
            if self.requirement.laboratory_id != self.verification.workstation.laboratory_id:
                raise ValidationError({
                    'requirement': "Verification requirement must belong to the workstation's laboratory."
                })

    def clean(self):
        super().clean()
        self._normalize_fields()
        self._validate_item_rules()

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError(
                "Software verification items are immutable and cannot be modified."
            )
        self._normalize_fields()
        self._validate_item_rules()
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(
            "Historical software verification items cannot be deleted."
        )
