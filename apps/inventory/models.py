import uuid
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction


class ResourceCategory(models.Model):
    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
        help_text="Unique identifier (UUIDv4)"
    )
    name = models.CharField(
        max_length=100,
        unique=True,
        verbose_name="Category Name"
    )
    slug = models.SlugField(
        max_length=120,
        unique=True,
        db_index=True,
        verbose_name="URL Slug"
    )
    description = models.TextField(
        blank=True,
        null=True,
        verbose_name="Category Description"
    )
    is_consumable = models.BooleanField(
        default=False,
        db_index=True,
        help_text="True for batch-consumed supplies (resistors, solder), False for durable apparatus (oscilloscopes, kits)",
        verbose_name="Is Consumable Item"
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        verbose_name="Creation Timestamp"
    )

    class Meta:
        db_table = 'inventory_resourcecategory'
        ordering = ['name']
        verbose_name = 'Resource Category'
        verbose_name_plural = 'Resource Categories'

    def __str__(self):
        item_type = "Consumable" if self.is_consumable else "Durable Asset"
        return f"{self.name} [{item_type}]"


class Resource(models.Model):
    class ResourceStatus(models.TextChoices):
        AVAILABLE = 'AVAILABLE', 'Available'
        RESERVED = 'RESERVED', 'Reserved'
        ISSUED = 'ISSUED', 'Currently Issued'
        IN_MAINTENANCE = 'IN_MAINTENANCE', 'Under Inspection / Repair'
        DECOMMISSIONED = 'DECOMMISSIONED', 'Retired / Scrapped'

    class Condition(models.TextChoices):
        EXCELLENT = 'EXCELLENT', 'Excellent / Like-New'
        GOOD = 'GOOD', 'Good / Fully Functional'
        FAIR = 'FAIR', 'Fair / Minor Wear'
        DAMAGED = 'DAMAGED', 'Damaged / Needs Service'

    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
        help_text="Unique identifier (UUIDv4)"
    )
    asset_tag = models.CharField(
        max_length=50,
        unique=True,
        db_index=True,
        verbose_name="Institutional Asset Tag / Barcode"
    )
    name = models.CharField(
        max_length=200,
        db_index=True,
        verbose_name="Equipment Name"
    )
    category = models.ForeignKey(
        ResourceCategory,
        on_delete=models.PROTECT,
        related_name='resources',
        verbose_name="Category"
    )
    laboratory = models.ForeignKey(
        'departments.Laboratory',
        on_delete=models.PROTECT,
        related_name='resources',
        verbose_name="Home Laboratory"
    )
    brand_model = models.CharField(
        max_length=150,
        blank=True,
        null=True,
        verbose_name="Brand & Model Number"
    )
    brand = models.CharField(
        max_length=100,
        blank=True,
        default='',
        verbose_name="Brand"
    )
    model_number = models.CharField(
        max_length=150,
        blank=True,
        default='',
        verbose_name="Model"
    )
    quantity = models.PositiveIntegerField(
        default=1,
        verbose_name="Total Quantity"
    )
    available_quantity = models.PositiveIntegerField(
        default=1,
        verbose_name="Available Quantity"
    )
    serial_number = models.CharField(
        max_length=100,
        blank=True,
        null=True,
        db_index=True,
        verbose_name="Manufacturer Serial Number"
    )
    specifications = models.JSONField(
        default=dict,
        blank=True,
        verbose_name="Technical Specifications (JSON)"
    )
    status = models.CharField(
        max_length=25,
        choices=ResourceStatus.choices,
        default=ResourceStatus.AVAILABLE,
        db_index=True,
        verbose_name="Asset Status"
    )
    condition = models.CharField(
        max_length=20,
        choices=Condition.choices,
        default=Condition.GOOD,
        db_index=True,
        verbose_name="Physical Condition"
    )
    storage_location = models.CharField(
        max_length=150,
        verbose_name="Storage Location (Rack/Shelf/Bin)"
    )
    purchase_date = models.DateField(
        blank=True,
        null=True,
        verbose_name="Procurement Date"
    )
    warranty_expiry = models.DateField(
        blank=True,
        null=True,
        verbose_name="Warranty Expiration Date"
    )
    purchase_cost = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        blank=True,
        null=True,
        verbose_name="Procurement Cost"
    )
    image = models.ImageField(
        upload_to='resources/images/',
        blank=True,
        null=True,
        verbose_name="Equipment Photo"
    )
    user_manual = models.FileField(
        upload_to='resources/manuals/',
        blank=True,
        null=True,
        verbose_name="PDF Datasheet / Manual"
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        verbose_name="Created At"
    )
    updated_at = models.DateTimeField(
        auto_now=True,
        verbose_name="Last Updated At"
    )

    class Meta:
        db_table = 'inventory_resource'
        ordering = ['name', 'asset_tag']
        verbose_name = 'Durable Resource / Asset'
        verbose_name_plural = 'Durable Resources / Assets'
        constraints = [
            models.UniqueConstraint(fields=['asset_tag'], name='unique_resource_asset_tag'),
        ]
        indexes = [
            models.Index(fields=['laboratory', 'status'], name='idx_res_lab_status'),
            models.Index(fields=['category', 'status'], name='idx_res_cat_status'),
        ]

    def __str__(self):
        return f"{self.name} [{self.asset_tag}] - {self.get_status_display()}"

    def clean(self):
        super().clean()
        if self.category and self.category.is_consumable:
            raise ValidationError({
                'category': "Durable Resource cannot be assigned to a consumable category."
            })
        if self.quantity < 1:
            raise ValidationError({
                'quantity': "Total quantity must be at least 1."
            })
        if self.available_quantity > self.quantity:
            raise ValidationError({
                'available_quantity': "Available quantity cannot exceed total quantity."
            })

    def save(self, *args, **kwargs):
        if not self.brand_model and (self.brand or self.model_number):
            self.brand_model = f"{self.brand} {self.model_number}".strip()
        super().save(*args, **kwargs)

    @property
    def is_available(self):
        return (
            self.status == self.ResourceStatus.AVAILABLE
            and self.available_quantity > 0
            and self.laboratory.is_active
        )

    @property
    def specifications_display(self):
        if not self.specifications:
            return "—"
        if isinstance(self.specifications, dict):
            if 'summary' in self.specifications:
                return str(self.specifications['summary'])
            return ", ".join(f"{k}: {v}" for k, v in self.specifications.items())
        return str(self.specifications)


class InstalledSoftware(models.Model):
    """Installed laboratory software tracked separately from physical inventory."""

    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
        help_text="Unique identifier (UUIDv4)"
    )
    laboratory = models.ForeignKey(
        'departments.Laboratory',
        on_delete=models.CASCADE,
        related_name='installed_software',
        verbose_name="Laboratory"
    )
    name = models.CharField(
        max_length=150,
        verbose_name="Software Name"
    )
    version = models.CharField(
        max_length=50,
        blank=True,
        default='',
        verbose_name="Version"
    )
    license_type = models.CharField(
        max_length=100,
        blank=True,
        default='',
        verbose_name="License Type"
    )
    notes = models.TextField(
        blank=True,
        default='',
        verbose_name="Notes"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'inventory_installedsoftware'
        ordering = ['laboratory__code', 'name']
        verbose_name = 'Installed Software'
        verbose_name_plural = 'Installed Software'
        constraints = [
            models.UniqueConstraint(fields=['laboratory', 'name'], name='unique_lab_software_name'),
        ]

    def __str__(self):
        ver = f" {self.version}" if self.version else ""
        return f"{self.name}{ver} ({self.laboratory.code})"


class ConsumableItem(models.Model):
    class UnitOfMeasure(models.TextChoices):
        PIECE = 'PIECE', 'Piece / Unit'
        BOX = 'BOX', 'Box / Pack'
        METRE = 'METRE', 'Metre'
        ROLL = 'ROLL', 'Roll'
        LITRE = 'LITRE', 'Litre'

    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
        help_text="Unique identifier (UUIDv4)"
    )
    item_code = models.CharField(
        max_length=50,
        unique=True,
        db_index=True,
        verbose_name="Stock Keeping Code"
    )
    name = models.CharField(
        max_length=200,
        db_index=True,
        verbose_name="Consumable Name"
    )
    category = models.ForeignKey(
        ResourceCategory,
        on_delete=models.PROTECT,
        related_name='consumable_items',
        verbose_name="Category"
    )
    laboratory = models.ForeignKey(
        'departments.Laboratory',
        on_delete=models.PROTECT,
        related_name='consumables',
        verbose_name="Storage Laboratory"
    )
    unit_of_measure = models.CharField(
        max_length=20,
        choices=UnitOfMeasure.choices,
        default=UnitOfMeasure.PIECE,
        verbose_name="Unit of Measure"
    )
    quantity_on_hand = models.PositiveIntegerField(
        default=0,
        verbose_name="Quantity In Stock"
    )
    minimum_threshold = models.PositiveIntegerField(
        default=10,
        verbose_name="Reorder / Low-Stock Threshold"
    )
    unit_cost = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        blank=True,
        null=True,
        verbose_name="Unit Price"
    )
    storage_location = models.CharField(
        max_length=150,
        verbose_name="Storage Bin / Drawer"
    )
    updated_at = models.DateTimeField(
        auto_now=True,
        verbose_name="Last Adjusted"
    )

    class Meta:
        db_table = 'inventory_consumableitem'
        ordering = ['name']
        verbose_name = 'Consumable Stock Item'
        verbose_name_plural = 'Consumable Stock Items'
        constraints = [
            models.UniqueConstraint(fields=['item_code'], name='unique_consumable_item_code'),
        ]
        indexes = [
            models.Index(fields=['laboratory', 'quantity_on_hand'], name='idx_con_lab_qty'),
        ]

    def __str__(self):
        return f"{self.name} [{self.item_code}] - {self.quantity_on_hand} {self.get_unit_of_measure_display()}"

    def clean(self):
        super().clean()
        if self.category and not self.category.is_consumable:
            raise ValidationError({
                'category': "Consumable items must belong to a category flagged as is_consumable=True."
            })

    @property
    def is_low_stock(self):
        return self.quantity_on_hand <= self.minimum_threshold


class ConsumableDisbursement(models.Model):
    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
        help_text="Unique identifier (UUIDv4)"
    )
    consumable = models.ForeignKey(
        ConsumableItem,
        on_delete=models.CASCADE,
        related_name='disbursements',
        verbose_name="Stock Item"
    )
    disbursed_to = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='consumables_received',
        verbose_name="Recipient (Student/Faculty)"
    )
    disbursed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='consumables_disbursed',
        verbose_name="Staff / Lab In-Charge"
    )
    quantity = models.PositiveIntegerField(
        verbose_name="Disbursed Quantity"
    )
    purpose = models.CharField(
        max_length=255,
        verbose_name="Academic Justification / Project"
    )
    disbursed_at = models.DateTimeField(
        auto_now_add=True,
        db_index=True,
        verbose_name="Disbursement Timestamp"
    )

    class Meta:
        db_table = 'inventory_consumabledisbursement'
        ordering = ['-disbursed_at']
        verbose_name = 'Consumable Disbursement'
        verbose_name_plural = 'Consumable Disbursements'
        indexes = [
            models.Index(fields=['consumable', 'disbursed_at'], name='idx_disb_item_date'),
        ]

    def __str__(self):
        return f"{self.quantity}x {self.consumable.name} to {self.disbursed_to.username} ({self.disbursed_at:%Y-%m-%d})"

    def clean(self):
        super().clean()
        if self.quantity <= 0:
            raise ValidationError({'quantity': "Disbursed quantity must be greater than zero."})
        if self.consumable and self.quantity > self.consumable.quantity_on_hand:
            raise ValidationError({
                'quantity': f"Requested quantity ({self.quantity}) exceeds available stock ({self.consumable.quantity_on_hand})."
            })

    def save(self, *args, **kwargs):
        # Transaction-safe stock deduction using row-level locking
        with transaction.atomic():
            consumable = ConsumableItem.objects.select_for_update().get(id=self.consumable.id)
            if self._state.adding:
                if self.quantity > consumable.quantity_on_hand:
                    raise ValidationError(f"Insufficient stock for {consumable.name}.")
                consumable.quantity_on_hand -= self.quantity
                consumable.save(update_fields=['quantity_on_hand', 'updated_at'])
            super().save(*args, **kwargs)
