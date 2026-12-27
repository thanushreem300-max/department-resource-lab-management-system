from decimal import Decimal, InvalidOperation
import uuid
from django.conf import settings
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from django.db import models
from django.utils import timezone


class MaintenanceTicket(models.Model):
    class ProblemCategory(models.TextChoices):
        DESKTOP = 'DESKTOP', 'Desktop / Computer'
        KEYBOARD_MOUSE = 'KEYBOARD_MOUSE', 'Keyboard / Mouse'
        PROJECTOR = 'PROJECTOR', 'Projector'
        AC = 'AC', 'AC'
        INTERNET_WIFI = 'INTERNET_WIFI', 'Internet / Wi-Fi'
        INSTALLED_SOFTWARE = 'INSTALLED_SOFTWARE', 'Installed Software'
        ELECTRICAL_POWER = 'ELECTRICAL_POWER', 'Electrical / Power'
        OTHER_FACILITIES = 'OTHER_FACILITIES', 'Other Laboratory Facilities'

    class Severity(models.TextChoices):
        LOW = 'LOW', 'Low - Minor cosmetic or calibration'
        MEDIUM = 'MEDIUM', 'Medium - Degraded functionality'
        HIGH = 'HIGH', 'High - Inoperable / Broken'
        CRITICAL = 'CRITICAL', 'Critical - Safety hazard / Short circuit'

    class MaintenanceStatus(models.TextChoices):
        OPEN = 'OPEN', 'Open'
        IN_PROGRESS = 'IN_PROGRESS', 'In Progress'
        UNDER_DIAGNOSIS = 'UNDER_DIAGNOSIS', 'Technician Diagnosing'
        UNDER_REPAIR = 'UNDER_REPAIR', 'Active Bench Repair'
        WAITING_PARTS = 'WAITING_PARTS', 'Awaiting Spare Parts / Vendor'
        RESOLVED = 'RESOLVED', 'Resolved'
        UNABLE_TO_RESOLVE = 'UNABLE_TO_RESOLVE', 'Unable to Resolve'
        SCRAPPED = 'SCRAPPED', 'Irreparable - Asset Scrapped'

    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
        help_text="Unique identifier (UUIDv4)"
    )
    ticket_number = models.CharField(
        max_length=32,
        unique=True,
        db_index=True,
        verbose_name="Complaint / Ticket ID"
    )
    laboratory = models.ForeignKey(
        'departments.Laboratory',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='maintenance_tickets',
        verbose_name="Laboratory"
    )
    category = models.CharField(
        max_length=30,
        choices=ProblemCategory.choices,
        default=ProblemCategory.OTHER_FACILITIES,
        db_index=True,
        verbose_name="Problem Category"
    )
    resource = models.ForeignKey(
        'inventory.Resource',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='maintenance_tickets',
        verbose_name="Affected Equipment"
    )
    reported_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='tickets_reported',
        verbose_name="Reported By"
    )
    title = models.CharField(
        max_length=200,
        verbose_name="Problem Title"
    )
    description = models.TextField(
        verbose_name="Problem Description"
    )
    severity = models.CharField(
        max_length=20,
        choices=Severity.choices,
        default=Severity.MEDIUM,
        db_index=True,
        verbose_name="Defect Severity Level"
    )
    status = models.CharField(
        max_length=25,
        choices=MaintenanceStatus.choices,
        default=MaintenanceStatus.OPEN,
        db_index=True,
        verbose_name="Complaint / Repair Status"
    )
    resolution_remarks = models.TextField(
        blank=True,
        default='',
        verbose_name="Resolution Remarks"
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='updated_maintenance_tickets',
        verbose_name="Last Updated By"
    )
    status_updated_at = models.DateTimeField(
        blank=True,
        null=True,
        verbose_name="Status Updated At"
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        verbose_name="Reported Date"
    )
    updated_at = models.DateTimeField(
        auto_now=True,
        verbose_name="Last Status Update"
    )
    resolved_at = models.DateTimeField(
        blank=True,
        null=True,
        verbose_name="Resolution Sign-off Timestamp"
    )

    class Meta:
        db_table = 'maintenance_maintenanceticket'
        ordering = ['-created_at']
        verbose_name = 'Maintenance Ticket'
        verbose_name_plural = 'Maintenance Tickets'
        constraints = [
            models.CheckConstraint(
                condition=models.Q(laboratory__isnull=False) | models.Q(resource__isnull=False),
                name='chk_mnt_lab_or_resource_req',
            ),
        ]
        indexes = [
            models.Index(fields=['resource', 'status'], name='idx_mnt_resource_status'),
            models.Index(fields=['laboratory', 'status'], name='idx_mnt_lab_status'),
        ]

    def __str__(self):
        target = self.resource.name if self.resource else (self.laboratory.name if self.laboratory else 'Lab Facility')
        return f"{self.ticket_number} - {target} ({self.get_status_display()})"

    def clean(self):
        super().clean()
        if not self.laboratory_id and not self.resource_id:
            raise ValidationError({
                'laboratory': 'Select either a laboratory or an affected equipment item.'
            })
        if self.resource and self.laboratory and self.resource.laboratory_id != self.laboratory_id:
            raise ValidationError({
                'resource': 'Selected equipment does not belong to the chosen laboratory.'
            })
        if self.resource and not self.laboratory:
            self.laboratory = self.resource.laboratory

    def save(self, *args, **kwargs):
        if not self.ticket_number:
            prefix = timezone.localdate().strftime('MNT-%Y%m')
            self.ticket_number = f"{prefix}-{uuid.uuid4().hex[:6].upper()}"
        if self.resource and not self.laboratory:
            self.laboratory = self.resource.laboratory
        super().save(*args, **kwargs)


class RepairHistory(models.Model):
    MAX_COST_VALUE = Decimal('99999999.99')

    class RepairType(models.TextChoices):
        INTERNAL = 'INTERNAL', 'Internal Department Technician'
        VENDOR = 'VENDOR', 'Third-Party Service Vendor'
        OEM_WARRANTY = 'OEM_WARRANTY', 'Manufacturer Warranty Claim'

    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
        help_text="Unique identifier (UUIDv4)"
    )
    ticket = models.ForeignKey(
        MaintenanceTicket,
        on_delete=models.PROTECT,
        related_name='repair_history',
        verbose_name="Parent Maintenance Ticket"
    )
    action_taken = models.CharField(
        max_length=255,
        verbose_name="Corrective Action Taken"
    )
    parts_replaced = models.TextField(
        blank=True,
        null=True,
        verbose_name="Components & Part Numbers Replaced"
    )
    repair_type = models.CharField(
        max_length=30,
        choices=RepairType.choices,
        default=RepairType.INTERNAL,
        verbose_name="Repair Source"
    )
    technician_name = models.CharField(
        max_length=150,
        verbose_name="Technician / Service Agency Name"
    )
    labor_cost = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0.00,
        verbose_name="Labor Cost"
    )
    parts_cost = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0.00,
        verbose_name="Parts & Materials Cost"
    )
    total_cost = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0.00,
        verbose_name="Computed Total Cost"
    )
    invoice_number = models.CharField(
        max_length=100,
        blank=True,
        null=True,
        verbose_name="Work Order / Vendor Invoice Number"
    )
    completion_date = models.DateField(
        verbose_name="Service Completion Date"
    )
    post_repair_condition = models.CharField(
        max_length=20,
        choices=[
            ('EXCELLENT', 'Excellent / Like-New'),
            ('GOOD', 'Good / Fully Functional'),
            ('FAIR', 'Fair / Minor Wear'),
        ],
        default='GOOD',
        verbose_name="Condition Post-Testing"
    )
    verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='repairs_verified',
        verbose_name="Verified & Tested By (In-Charge)"
    )

    class Meta:
        db_table = 'maintenance_repairhistory'
        ordering = ['-completion_date']
        verbose_name = 'Repair History Log'
        verbose_name_plural = 'Repair History Logs'
        constraints = [
            models.CheckConstraint(
                condition=models.Q(labor_cost__gte=0),
                name='chk_repair_labor_cost_nonneg',
            ),
            models.CheckConstraint(
                condition=models.Q(parts_cost__gte=0),
                name='chk_repair_parts_cost_nonneg',
            ),
            models.CheckConstraint(
                condition=models.Q(total_cost__gte=0),
                name='chk_repair_total_cost_nonneg',
            ),
            models.CheckConstraint(
                condition=models.Q(total_cost=models.F('labor_cost') + models.F('parts_cost')),
                name='chk_repair_total_matches_sum',
            ),
        ]

    def __str__(self):
        return f"Repair on {self.ticket.ticket_number} by {self.technician_name} ({self.completion_date})"

    def _parse_nonneg_decimal(self, value, label: str, field_name: str, errors: dict):
        if value is None:
            errors[field_name] = f"{label} is required."
            return None
        try:
            parsed = value if isinstance(value, Decimal) else Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError):
            errors[field_name] = f"{label} must be a valid decimal number."
            return None
        if not parsed.is_finite():
            errors[field_name] = f"{label} must be a finite decimal number."
            return None
        if parsed < 0:
            errors[field_name] = f"{label} cannot be negative."
            return None
        if parsed > self.MAX_COST_VALUE:
            errors[field_name] = f"{label} cannot exceed {self.MAX_COST_VALUE}."
            return None
        return parsed

    def _validate_and_compute(self):
        errors = {}
        labor = self._parse_nonneg_decimal(self.labor_cost, "Labor cost", 'labor_cost', errors)
        parts = self._parse_nonneg_decimal(self.parts_cost, "Parts cost", 'parts_cost', errors)
        total = None
        if labor is not None and parts is not None:
            total = labor + parts
            if total > self.MAX_COST_VALUE:
                errors[NON_FIELD_ERRORS] = (
                    f"Total cost (labor + parts) cannot exceed {self.MAX_COST_VALUE}."
                )

        if self.verified_by_id:
            verifier = self.verified_by
            is_allowed_role = (
                getattr(verifier, 'is_superuser', False)
                or getattr(verifier, 'role', None) in ('LAB_INCHARGE', 'ADMIN')
            )
            if not getattr(verifier, 'is_active', False) or not is_allowed_role:
                errors['verified_by'] = (
                    "Verifying user must be an active LAB_INCHARGE, ADMIN, or superuser."
                )

        if errors:
            raise ValidationError(errors)

        self.labor_cost = labor
        self.parts_cost = parts
        self.total_cost = total

    def clean(self):
        super().clean()
        self._validate_and_compute()

    def save(self, *args, **kwargs):
        self._validate_and_compute()
        update_fields = kwargs.get('update_fields')
        if update_fields is not None:
            fields = set(update_fields)
            if ('labor_cost' in fields or 'parts_cost' in fields) and 'total_cost' not in fields:
                fields.add('total_cost')
                kwargs['update_fields'] = list(fields)
        super().save(*args, **kwargs)
