import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import Q


class DepartmentFacilityRequest(models.Model):
    class Category(models.TextChoices):
        FURNITURE = 'FURNITURE', 'Furniture'
        WATER_FACILITIES = 'WATER_FACILITIES', 'Water Facilities'
        STATIONERY = 'STATIONERY', 'Stationery'
        ELECTRICAL_FACILITIES = 'ELECTRICAL_FACILITIES', 'Electrical Facilities'
        OTHER_ESSENTIALS = 'OTHER_ESSENTIALS', 'Other Department Essentials'

    class LocationType(models.TextChoices):
        STAFFROOM = 'STAFFROOM', 'Staffroom'
        DEPARTMENT_OFFICE = 'DEPARTMENT_OFFICE', 'Department Office'
        CLASSROOM = 'CLASSROOM', 'Classroom'
        OTHER = 'OTHER', 'Other Department Locations'

    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pending'
        APPROVED = 'APPROVED', 'Approved'
        IN_PROGRESS = 'IN_PROGRESS', 'In Progress'
        REJECTED = 'REJECTED', 'Rejected'
        FULFILLED = 'FULFILLED', 'Fulfilled'

    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
    )
    department = models.ForeignKey(
        'departments.Department',
        on_delete=models.PROTECT,
        related_name='facility_requests',
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='facility_requests',
    )
    category = models.CharField(
        max_length=30,
        choices=Category.choices,
        db_index=True,
    )
    item_name = models.CharField(max_length=150)
    quantity = models.PositiveIntegerField(
        default=1,
        validators=[MinValueValidator(1)],
    )
    location_type = models.CharField(
        max_length=30,
        choices=LocationType.choices,
        default=LocationType.STAFFROOM,
    )
    location_detail = models.CharField(
        max_length=150,
        blank=True,
        default='',
        help_text='Optional specific room or area within the department.',
    )
    reason = models.TextField()
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    admin_remarks = models.TextField(blank=True, default='')
    rejection_reason = models.TextField(blank=True, default='')
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='reviewed_facility_requests',
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    fulfilled_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'facilities_departmentfacilityrequest'
        ordering = ['-created_at']
        constraints = [
            models.CheckConstraint(
                condition=Q(quantity__gte=1),
                name='facility_req_quantity_gte_1',
            ),
        ]
        indexes = [
            models.Index(fields=['department', 'status'], name='idx_facreq_dept_status'),
            models.Index(fields=['requested_by', 'status'], name='idx_facreq_user_status'),
        ]

    def __str__(self):
        return f"{self.item_name} x{self.quantity} ({self.get_category_display()}) [{self.get_status_display()}]"

    @property
    def location_display(self) -> str:
        base = self.get_location_type_display()
        detail = (self.location_detail or '').strip()
        return f"{base} — {detail}" if detail else base

    def clean(self):
        super().clean()
        if self.quantity is None or self.quantity < 1:
            raise ValidationError({'quantity': 'Quantity must be at least 1.'})
        if not (self.item_name or '').strip():
            raise ValidationError({'item_name': 'Item name is required.'})
        if not (self.reason or '').strip():
            raise ValidationError({'reason': 'Reason or description is required.'})


class DepartmentFacilityRequestHistory(models.Model):
    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
    )
    request = models.ForeignKey(
        DepartmentFacilityRequest,
        on_delete=models.CASCADE,
        related_name='history_entries',
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='facility_request_history_actions',
    )
    from_status = models.CharField(max_length=20, blank=True, default='')
    to_status = models.CharField(max_length=20)
    note = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = 'facilities_departmentfacilityrequesthistory'
        ordering = ['created_at']

    def __str__(self):
        return f"{self.request_id}: {self.from_status or 'NEW'} -> {self.to_status}"
