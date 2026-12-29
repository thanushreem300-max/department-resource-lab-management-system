from decimal import Decimal, InvalidOperation
import uuid
from django.apps import apps
from django.conf import settings
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from django.db import models, router, transaction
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
    workstation = models.ForeignKey(
        'workstations.Workstation',
        on_delete=models.PROTECT,
        db_index=False,
        null=True,
        blank=True,
        related_name='maintenance_tickets',
        verbose_name="Affected Workstation"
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
            models.Index(fields=['workstation', 'status'], name='idx_mnt_ws_status'),
        ]

    def __str__(self):
        target = self.resource.name if self.resource else (self.laboratory.name if self.laboratory else 'Lab Facility')
        return f"{self.ticket_number} - {target} ({self.get_status_display()})"

    def clean(self):
        super().clean()
        errors = {}
        if self.workstation_id:
            ws = self.workstation
            ws_changed = self._state.adding
            if not ws_changed and self.pk:
                prev_ws_id = (
                    MaintenanceTicket.objects.filter(pk=self.pk)
                    .values_list('workstation_id', flat=True)
                    .first()
                )
                ws_changed = prev_ws_id != self.workstation_id
            if ws_changed and ws.status == 'DECOMMISSIONED':
                errors['workstation'] = (
                    'Cannot link a maintenance ticket to a decommissioned workstation.'
                )
            if self.laboratory_id and ws.laboratory_id != self.laboratory_id:
                errors['workstation'] = (
                    'Selected workstation does not belong to the chosen laboratory.'
                )
            if self.resource_id and ws.resource_id != self.resource_id:
                errors['resource'] = (
                    'Selected equipment does not match the selected workstation.'
                )
            if not errors:
                if not self.laboratory_id:
                    self.laboratory = ws.laboratory
                if not self.resource_id:
                    self.resource = ws.resource
        else:
            if not self.laboratory_id and not self.resource_id:
                errors['laboratory'] = 'Select either a laboratory or an affected equipment item.'
            elif self.resource and self.laboratory and self.resource.laboratory_id != self.laboratory_id:
                errors['resource'] = 'Selected equipment does not belong to the chosen laboratory.'
            elif self.resource and not self.laboratory:
                self.laboratory = self.resource.laboratory

        if errors:
            raise ValidationError(errors)

    @staticmethod
    def _resolve_save_params(args, kwargs):
        """Extract force_insert, force_update, using, and update_fields matching Model.save()."""
        force_insert = kwargs.get('force_insert', False)
        force_update = kwargs.get('force_update', False)
        using = kwargs.get('using')
        update_fields = kwargs.get('update_fields')
        if args:
            if len(args) >= 1 and 'force_insert' not in kwargs:
                force_insert = args[0]
            if len(args) >= 2 and 'force_update' not in kwargs:
                force_update = args[1]
            if len(args) >= 3 and 'using' not in kwargs:
                using = args[2]
            if len(args) >= 4 and 'update_fields' not in kwargs:
                update_fields = args[3]
        return force_insert, force_update, using, update_fields

    def _validate_and_derive_linkage(
        self,
        *,
        db_alias,
        ws_id,
        lab_id,
        res_id,
        derive_lab: bool,
        derive_res: bool,
        ws_updated: bool,
        lab_updated: bool,
        res_updated: bool,
    ):
        """Validate (and when allowed, derive missing) workstation/laboratory/resource linkage."""
        Workstation = apps.get_model('workstations', 'Workstation')
        Resource = apps.get_model('inventory', 'Resource')
        errors = {}

        if ws_id is not None:
            ws = (
                Workstation.objects.using(db_alias)
                .select_related('laboratory', 'resource')
                .filter(pk=ws_id)
                .first()
            )
            if ws is None:
                raise ValidationError({'workstation': 'Selected workstation could not be found.'})
            if derive_lab and not lab_id:
                self.laboratory = ws.laboratory
                lab_id = ws.laboratory_id
            if derive_res and not res_id:
                self.resource = ws.resource
                res_id = ws.resource_id
            if lab_id != ws.laboratory_id:
                if lab_updated and not ws_updated:
                    errors['laboratory'] = "Selected laboratory does not match the ticket's workstation."
                else:
                    errors['workstation'] = 'Selected workstation does not belong to the chosen laboratory.'
            if res_id != ws.resource_id:
                errors['resource'] = 'Selected equipment does not match the selected workstation.'
        elif res_id is not None:
            res = (
                Resource.objects.using(db_alias)
                .select_related('laboratory')
                .filter(pk=res_id)
                .first()
            )
            if res is None:
                raise ValidationError({'resource': 'Selected equipment could not be found.'})
            if derive_lab and not lab_id:
                self.laboratory = res.laboratory
                lab_id = res.laboratory_id
            if lab_id is not None and res.laboratory_id != lab_id:
                if lab_updated and not res_updated:
                    errors['laboratory'] = "Selected laboratory does not match the ticket's equipment."
                else:
                    errors['resource'] = 'Selected equipment does not belong to the chosen laboratory.'
        elif not lab_id:
            errors['laboratory'] = 'Select either a laboratory or an affected equipment item.'

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        force_insert, force_update, using, raw_update_fields = self._resolve_save_params(args, kwargs)
        db_alias = using or router.db_for_write(self.__class__, instance=self)

        if raw_update_fields is not None:
            update_fields_list = list(raw_update_fields)
            if 'update_fields' in kwargs or not args:
                kwargs['update_fields'] = update_fields_list
            else:
                args_list = list(args)
                args_list[3] = update_fields_list
                args = tuple(args_list)

            if not update_fields_list:
                return super().save(*args, **kwargs)
            if force_insert and (force_update or update_fields_list):
                raise ValueError("Cannot force both insert and updating in model saving.")

            valid_field_names = {
                name
                for f in self._meta.concrete_fields
                if not f.primary_key and not f.generated
                for name in (f.name, f.attname)
            }
            non_model_fields = set(update_fields_list).difference(valid_field_names)
            if non_model_fields:
                raise ValueError(
                    "The following fields do not exist in this model, are m2m "
                    "fields, or are non-concrete fields: %s"
                    % ", ".join(non_model_fields)
                )
            effective_update_fields = set(update_fields_list)
        else:
            deferred_non_generated_fields = {
                f.attname
                for f in self._meta.concrete_fields
                if f.attname not in self.__dict__ and f.generated is False
            }
            if (
                not force_insert
                and not self._state.adding
                and deferred_non_generated_fields
                and db_alias == self._state.db
            ):
                non_pk_fields = {
                    f.attname
                    for f in self._meta.concrete_fields
                    if not f.primary_key and not hasattr(f, 'through')
                }
                loaded_fields = non_pk_fields.difference(deferred_non_generated_fields)
                effective_update_fields = loaded_fields if loaded_fields else None
            else:
                effective_update_fields = None

        if (
            self._state.adding
            or 'ticket_number' in self.__dict__
            or (
                effective_update_fields is not None
                and 'ticket_number' in effective_update_fields
            )
        ):
            if not self.ticket_number:
                prefix = timezone.localdate().strftime('MNT-%Y%m')
                self.ticket_number = f"{prefix}-{uuid.uuid4().hex[:6].upper()}"

        if effective_update_fields is None:
            self._validate_and_derive_linkage(
                db_alias=db_alias,
                ws_id=self.workstation_id,
                lab_id=self.laboratory_id,
                res_id=self.resource_id,
                derive_lab=True,
                derive_res=True,
                ws_updated=True,
                lab_updated=True,
                res_updated=True,
            )
            return super().save(*args, **kwargs)

        updating_ws = bool(effective_update_fields & {'workstation', 'workstation_id'})
        updating_lab = bool(effective_update_fields & {'laboratory', 'laboratory_id'})
        updating_res = bool(effective_update_fields & {'resource', 'resource_id'})
        if not (updating_ws or updating_lab or updating_res):
            return super().save(*args, **kwargs)

        with transaction.atomic(using=db_alias):
            if not self._state.adding and self.pk is not None:
                existing = (
                    MaintenanceTicket.objects.using(db_alias)
                    .select_for_update(of=('self',))
                    .filter(pk=self.pk)
                    .values('workstation_id', 'laboratory_id', 'resource_id')
                    .first()
                )
                if existing is None:
                    return super().save(*args, **kwargs)
                effective_ws_id = self.workstation_id if updating_ws else existing['workstation_id']
                effective_lab_id = self.laboratory_id if updating_lab else existing['laboratory_id']
                effective_res_id = self.resource_id if updating_res else existing['resource_id']
            else:
                effective_ws_id = self.workstation_id
                effective_lab_id = self.laboratory_id
                effective_res_id = self.resource_id

            self._validate_and_derive_linkage(
                db_alias=db_alias,
                ws_id=effective_ws_id,
                lab_id=effective_lab_id,
                res_id=effective_res_id,
                derive_lab=(updating_ws and updating_lab) or (updating_res and updating_lab and effective_ws_id is None),
                derive_res=updating_ws and updating_res,
                ws_updated=updating_ws,
                lab_updated=updating_lab,
                res_updated=updating_res,
            )
            return super().save(*args, **kwargs)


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

        if self.ticket_id:
            if 'ticket' in getattr(self._state, 'fields_cache', {}):
                ticket_status = self.ticket.status
            else:
                ticket_status = (
                    MaintenanceTicket.objects.filter(pk=self.ticket_id)
                    .values_list('status', flat=True)
                    .first()
                )
            if ticket_status == MaintenanceTicket.MaintenanceStatus.SCRAPPED:
                errors['ticket'] = (
                    "Cannot record repair history for a scrapped maintenance ticket."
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
