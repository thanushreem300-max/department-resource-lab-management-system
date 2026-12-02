import uuid
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models


class BorrowingRequest(models.Model):
    class PurposeType(models.TextChoices):
        COURSEWORK = 'COURSEWORK', 'Lab Coursework / Practical'
        FINAL_YEAR_PROJECT = 'FINAL_YEAR_PROJECT', 'Final Year Capstone Project'
        RESEARCH = 'RESEARCH', 'Faculty / Scholar Research'
        HACKATHON = 'HACKATHON', 'Department Hackathon / Competition'
        WORKSHOP = 'WORKSHOP', 'Workshop / Seminar'

    class RequestStatus(models.TextChoices):
        DRAFT = 'DRAFT', 'Draft Saved'
        SUBMITTED = 'SUBMITTED', 'Submitted - Awaiting Faculty Endorsement'
        FACULTY_ENDORSED = 'FACULTY_ENDORSED', 'Endorsed by Faculty - Awaiting Lab Dispatch'
        FACULTY_REJECTED = 'FACULTY_REJECTED', 'Rejected by Faculty Guide'
        DISPATCHED = 'DISPATCHED', 'Equipment Dispatched & In-Use'
        DISPATCH_REJECTED = 'DISPATCH_REJECTED', 'Rejected by Lab In-Charge'
        RETURNED = 'RETURNED', 'Returned & Completed'
        OVERDUE = 'OVERDUE', 'Return Past Due'
        CANCELLED = 'CANCELLED', 'Cancelled by Requester'

    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
        help_text="Unique identifier (UUIDv4)"
    )
    tracking_code = models.CharField(
        max_length=32,
        unique=True,
        db_index=True,
        verbose_name="Requisition Tracking Number"
    )
    requester = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='borrowing_requests',
        verbose_name="Borrower"
    )
    purpose_type = models.CharField(
        max_length=30,
        choices=PurposeType.choices,
        default=PurposeType.COURSEWORK,
        verbose_name="Borrowing Purpose"
    )
    project_title = models.CharField(
        max_length=255,
        verbose_name="Project / Coursework Title"
    )
    project_guide = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='guided_requests',
        verbose_name="Faculty Mentor / Guide"
    )
    requested_start = models.DateTimeField(
        db_index=True,
        verbose_name="Requested Start Date & Time"
    )
    requested_end = models.DateTimeField(
        db_index=True,
        verbose_name="Expected Return Date & Time"
    )
    status = models.CharField(
        max_length=30,
        choices=RequestStatus.choices,
        default=RequestStatus.DRAFT,
        db_index=True,
        verbose_name="Requisition Status"
    )
    cancellation_reason = models.TextField(
        blank=True,
        null=True,
        verbose_name="Cancellation Reason"
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        verbose_name="Created At"
    )
    updated_at = models.DateTimeField(
        auto_now=True,
        verbose_name="Last Modified At"
    )

    class Meta:
        db_table = 'requests_borrowingrequest'
        ordering = ['-created_at']
        verbose_name = 'Borrowing Request'
        verbose_name_plural = 'Borrowing Requests'
        constraints = [
            models.UniqueConstraint(fields=['tracking_code'], name='unique_request_tracking_code'),
        ]
        indexes = [
            models.Index(fields=['requester', 'status'], name='idx_req_requester_status'),
        ]

    def __str__(self):
        return f"{self.tracking_code} - {self.requester.username} ({self.get_status_display()})"

    def clean(self):
        super().clean()
        if self.requested_start and self.requested_end and self.requested_end <= self.requested_start:
            raise ValidationError({
                'requested_end': "Requested end datetime must be strictly after requested start datetime."
            })
        if self.requester and hasattr(self.requester, 'role') and self.requester.role == 'STUDENT':
            if not self.project_guide:
                raise ValidationError({
                    'project_guide': "Student borrow requests require a designated Faculty Guide."
                })
            elif self.project_guide.role != 'FACULTY':
                raise ValidationError({
                    'project_guide': "Assigned Project Guide must hold the FACULTY role."
                })


class BorrowingRequestItem(models.Model):
    class RequestItemStatus(models.TextChoices):
        PENDING = 'PENDING', 'Pending Approval'
        APPROVED = 'APPROVED', 'Approved by Staff'
        DISPATCHED = 'DISPATCHED', 'Physically Handed Over'
        RETURNED = 'RETURNED', 'Returned in Acceptable Condition'
        DAMAGED = 'DAMAGED', 'Returned Damaged / Needs Repair'
        REJECTED = 'REJECTED', 'Declined / Unavailable'

    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
        help_text="Unique identifier (UUIDv4)"
    )
    request = models.ForeignKey(
        BorrowingRequest,
        on_delete=models.CASCADE,
        related_name='items',
        verbose_name="Parent Request Header"
    )
    resource = models.ForeignKey(
        'inventory.Resource',
        on_delete=models.PROTECT,
        related_name='request_items',
        verbose_name="Equipment Asset"
    )
    quantity = models.PositiveIntegerField(
        default=1,
        verbose_name="Requested Quantity"
    )
    item_status = models.CharField(
        max_length=25,
        choices=RequestItemStatus.choices,
        default=RequestItemStatus.PENDING,
        db_index=True,
        verbose_name="Line Item Status"
    )
    condition_at_dispatch = models.CharField(
        max_length=20,
        blank=True,
        null=True,
        verbose_name="Inspected Condition on Dispatch"
    )
    condition_at_return = models.CharField(
        max_length=20,
        blank=True,
        null=True,
        verbose_name="Inspected Condition on Return"
    )
    remarks = models.TextField(
        blank=True,
        null=True,
        verbose_name="Verification Notes / Serial Tag Checks"
    )

    class Meta:
        db_table = 'requests_borrowingrequestitem'
        ordering = ['request', 'resource__name']
        verbose_name = 'Borrowing Request Item'
        verbose_name_plural = 'Borrowing Request Items'
        constraints = [
            models.UniqueConstraint(fields=['request', 'resource'], name='unique_request_resource_item'),
        ]
        indexes = [
            models.Index(fields=['request', 'item_status'], name='idx_req_item_status'),
        ]

    def __str__(self):
        return f"{self.resource.name} ({self.resource.asset_tag}) in {self.request.tracking_code}"

    def clean(self):
        super().clean()
        if self.quantity != 1:
            raise ValidationError({
                'quantity': "Serialized durable resources must be requested with an exact quantity of 1."
            })
        if self.resource:
            if self.resource.status in ['IN_MAINTENANCE', 'DECOMMISSIONED']:
                raise ValidationError({
                    'resource': f"Equipment {self.resource.name} is currently {self.resource.get_status_display()} and cannot be requested."
                })


class FacultyEndorsement(models.Model):
    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
        help_text="Unique identifier (UUIDv4)"
    )
    request = models.OneToOneField(
        BorrowingRequest,
        on_delete=models.CASCADE,
        related_name='endorsement',
        verbose_name="Requisition"
    )
    endorsed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='endorsements_made',
        verbose_name="Faculty Reviewer"
    )
    decision = models.CharField(
        max_length=20,
        choices=[('ENDORSED', 'Endorsed'), ('REJECTED', 'Rejected')],
        verbose_name="Endorsement Decision"
    )
    comments = models.TextField(
        blank=True,
        null=True,
        verbose_name="Faculty Remarks"
    )
    decision_date = models.DateTimeField(
        auto_now_add=True,
        verbose_name="Decision Timestamp"
    )

    class Meta:
        db_table = 'requests_facultyendorsement'
        ordering = ['-decision_date']
        verbose_name = 'Faculty Endorsement'
        verbose_name_plural = 'Faculty Endorsements'

    def __str__(self):
        return f"{self.decision} for {self.request.tracking_code} by {self.endorsed_by.username}"

    def clean(self):
        super().clean()
        if self.endorsed_by and self.endorsed_by.role not in ['FACULTY', 'ADMIN']:
            raise ValidationError({
                'endorsed_by': "Endorsing user must hold the FACULTY or ADMIN role."
            })


class DispatchRecord(models.Model):
    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
        help_text="Unique identifier (UUIDv4)"
    )
    request = models.OneToOneField(
        BorrowingRequest,
        on_delete=models.CASCADE,
        related_name='dispatch_record',
        verbose_name="Requisition"
    )
    dispatched_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='dispatches_performed',
        verbose_name="Staff / In-Charge"
    )
    dispatched_at = models.DateTimeField(
        auto_now_add=True,
        verbose_name="Dispatch Timestamp"
    )
    handover_notes = models.TextField(
        blank=True,
        null=True,
        verbose_name="Accessories Handed Over & Inspection Notes"
    )
    borrower_acknowledged = models.BooleanField(
        default=True,
        verbose_name="Borrower Physical Handover Acknowledged"
    )

    class Meta:
        db_table = 'requests_dispatchrecord'
        ordering = ['-dispatched_at']
        verbose_name = 'Dispatch Record'
        verbose_name_plural = 'Dispatch Records'

    def __str__(self):
        return f"Dispatched {self.request.tracking_code} at {self.dispatched_at:%Y-%m-%d %H:%M}"

    def clean(self):
        super().clean()
        if self.dispatched_by and self.dispatched_by.role not in ['LAB_INCHARGE', 'ADMIN']:
            raise ValidationError({
                'dispatched_by': "Dispatching user must hold the LAB_INCHARGE or ADMIN role."
            })


class ReturnRecord(models.Model):
    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
        help_text="Unique identifier (UUIDv4)"
    )
    request = models.OneToOneField(
        BorrowingRequest,
        on_delete=models.CASCADE,
        related_name='return_record',
        verbose_name="Requisition"
    )
    received_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='returns_processed',
        verbose_name="Staff / In-Charge"
    )
    returned_at = models.DateTimeField(
        auto_now_add=True,
        verbose_name="Return Timestamp"
    )
    damages_noted = models.TextField(
        blank=True,
        null=True,
        verbose_name="Damages / Missing Accessories Noted"
    )
    is_late = models.BooleanField(
        default=False,
        verbose_name="Is Overdue / Late Return"
    )
    overdue_days = models.PositiveIntegerField(
        default=0,
        verbose_name="Days Overdue"
    )
    penalty_amount = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        default=0.00,
        verbose_name="Late Fee / Damage Assessment"
    )
    auto_maintenance_ticket_created = models.BooleanField(
        default=False,
        verbose_name="Maintenance Ticket Queued"
    )

    class Meta:
        db_table = 'requests_returnrecord'
        ordering = ['-returned_at']
        verbose_name = 'Return Record'
        verbose_name_plural = 'Return Records'

    def __str__(self):
        return f"Returned {self.request.tracking_code} at {self.returned_at:%Y-%m-%d %H:%M}"

    def clean(self):
        super().clean()
        if self.received_by and self.received_by.role not in ['LAB_INCHARGE', 'ADMIN']:
            raise ValidationError({
                'received_by': "Receiving staff must hold the LAB_INCHARGE or ADMIN role."
            })
