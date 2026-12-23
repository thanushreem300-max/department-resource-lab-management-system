import datetime
import uuid
from django.conf import settings
from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import DateTimeRangeField, RangeOperators
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone
from psycopg2.extras import DateTimeTZRange


class Department(models.Model):
    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
        help_text="Unique identifier (UUIDv4)"
    )
    name = models.CharField(
        max_length=150,
        unique=True,
        verbose_name="Department Name"
    )
    code = models.CharField(
        max_length=20,
        unique=True,
        db_index=True,
        verbose_name="Department Code (e.g. CSE)"
    )
    description = models.TextField(
        blank=True,
        null=True,
        verbose_name="Department Description"
    )
    hod = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='headed_department',
        verbose_name="Head of Department"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'departments_department'
        ordering = ['name']
        verbose_name = 'Academic Department'
        verbose_name_plural = 'Academic Departments'

    def __str__(self):
        return f"{self.name} ({self.code})"

    def clean(self):
        super().clean()
        if self.code:
            self.code = self.code.upper().strip()


class Laboratory(models.Model):
    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
        help_text="Unique identifier (UUIDv4)"
    )
    department = models.ForeignKey(
        Department,
        on_delete=models.CASCADE,
        related_name='laboratories',
        verbose_name="Parent Department"
    )
    name = models.CharField(
        max_length=150,
        verbose_name="Laboratory Name"
    )
    code = models.CharField(
        max_length=30,
        unique=True,
        db_index=True,
        verbose_name="Lab Code (e.g. CSE-LAB-301)"
    )
    building = models.CharField(
        max_length=100,
        verbose_name="Building / Block"
    )
    room_number = models.CharField(
        max_length=50,
        verbose_name="Room Number"
    )
    in_charge = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='managed_laboratories',
        verbose_name="Lab In-Charge / Technician"
    )
    seating_capacity = models.PositiveIntegerField(
        default=30,
        verbose_name="Student Seating Capacity"
    )
    total_workstations = models.PositiveIntegerField(
        default=30,
        verbose_name="Physical Workstations"
    )
    rules_and_guidelines = models.TextField(
        blank=True,
        null=True,
        verbose_name="Lab Rules and Safety Guidelines"
    )
    is_active = models.BooleanField(
        default=True,
        verbose_name="Is Active / Operational"
    )

    class Meta:
        db_table = 'departments_laboratory'
        ordering = ['code']
        verbose_name = 'Laboratory'
        verbose_name_plural = 'Laboratories'
        constraints = [
            models.UniqueConstraint(
                fields=['department', 'name'],
                name='unique_dept_lab_name'
            ),
            models.UniqueConstraint(
                fields=['building', 'room_number'],
                name='unique_building_room'
            ),
        ]

    def __str__(self):
        return f"{self.name} ({self.code}) - {self.room_number}"

    def clean(self):
        super().clean()
        if self.total_workstations > self.seating_capacity:
            raise ValidationError({
                'total_workstations': "Total workstations cannot exceed overall lab seating capacity."
            })
        if self.in_charge and self.in_charge.role not in ['LAB_INCHARGE', 'ADMIN']:
            raise ValidationError({
                'in_charge': "Assigned Lab In-Charge must have the LAB_INCHARGE or ADMIN role."
            })


class LabReservation(models.Model):
    class ReservationStatus(models.TextChoices):
        PENDING = 'PENDING', 'Pending Review'
        APPROVED = 'APPROVED', 'Approved / Confirmed'
        REJECTED = 'REJECTED', 'Rejected'
        CANCELLED = 'CANCELLED', 'Cancelled by User'

    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
        help_text="Unique identifier (UUIDv4)"
    )
    laboratory = models.ForeignKey(
        Laboratory,
        on_delete=models.CASCADE,
        related_name='reservations',
        verbose_name="Target Laboratory"
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='lab_reservations',
        verbose_name="Requester"
    )
    title = models.CharField(
        max_length=200,
        verbose_name="Event / Practical Title"
    )
    purpose = models.TextField(
        verbose_name="Reservation Purpose & Justification"
    )
    reservation_date = models.DateField(
        db_index=True,
        verbose_name="Reservation Date"
    )
    start_time = models.TimeField(
        verbose_name="Start Time"
    )
    end_time = models.TimeField(
        verbose_name="End Time"
    )
    timespan = DateTimeRangeField(
        help_text="Combined timestamp range for PostgreSQL btree_gist overlap exclusion",
        verbose_name="Time Slot Range"
    )
    expected_attendees = models.PositiveIntegerField(
        default=1,
        verbose_name="Expected Attendees"
    )
    status = models.CharField(
        max_length=20,
        choices=ReservationStatus.choices,
        default=ReservationStatus.PENDING,
        db_index=True,
        verbose_name="Reservation Status"
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='approved_lab_reservations',
        verbose_name="Approver (In-Charge / Admin)"
    )
    decision_notes = models.TextField(
        blank=True,
        null=True,
        verbose_name="Decision Remarks"
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        verbose_name="Submission Timestamp"
    )

    class Meta:
        db_table = 'departments_labreservation'
        ordering = ['-reservation_date', 'start_time']
        verbose_name = 'Lab Reservation'
        verbose_name_plural = 'Lab Reservations'
        constraints = [
            ExclusionConstraint(
                name='exclude_overlapping_lab_reservations',
                expressions=[
                    ('laboratory', RangeOperators.EQUAL),
                    ('timespan', RangeOperators.OVERLAPS),
                ],
                condition=models.Q(status__in=['APPROVED', 'PENDING']),
            )
        ]

    def __str__(self):
        return f"{self.title} - {self.laboratory.code} ({self.reservation_date} {self.start_time}-{self.end_time})"

    def update_timespan(self):
        """Constructs a timezone-aware DateTimeTZRange from date and time boundaries."""
        if self.reservation_date and self.start_time and self.end_time:
            start_dt = datetime.datetime.combine(self.reservation_date, self.start_time)
            end_dt = datetime.datetime.combine(self.reservation_date, self.end_time)
            if timezone.is_naive(start_dt):
                start_dt = timezone.make_aware(start_dt)
            if timezone.is_naive(end_dt):
                end_dt = timezone.make_aware(end_dt)
            self.timespan = DateTimeTZRange(start_dt, end_dt, '[)')

    def _validate_reservation_rules(
        self,
        *,
        is_new: bool,
        schedule_changed: bool,
        lab_changed: bool,
        attendees_changed: bool,
    ):
        """Validate temporal, capacity, and laboratory-active rules without blocking past status transitions."""
        errors = {}
        today = timezone.localdate()
        now_time = timezone.localtime().time()

        if self.start_time and self.end_time and self.end_time <= self.start_time:
            errors['end_time'] = "End time must be strictly after start time."

        if is_new or schedule_changed:
            if self.reservation_date and self.reservation_date < today:
                errors['reservation_date'] = "Reservation date cannot be in the past."
            elif (
                self.reservation_date == today
                and self.start_time
                and self.start_time <= now_time
            ):
                errors['start_time'] = "Same-day reservation start time must be in the future."

        if is_new or attendees_changed or lab_changed:
            if self.expected_attendees is None or self.expected_attendees < 1:
                errors['expected_attendees'] = "Expected attendees must be at least 1."
            elif self.laboratory_id and self.expected_attendees > self.laboratory.seating_capacity:
                errors['expected_attendees'] = (
                    f"Expected attendees ({self.expected_attendees}) cannot exceed "
                    f"lab capacity ({self.laboratory.seating_capacity})."
                )

        if (is_new or lab_changed) and self.laboratory_id and not self.laboratory.is_active:
            errors['laboratory'] = "Cannot create a reservation for an inactive laboratory."

        if errors:
            raise ValidationError(errors)

    def _detect_changes_for_validation(self):
        """Determine whether schedule, laboratory, or attendee count changed on an existing reservation."""
        if self._state.adding or not self.pk:
            return True, True, True, True
        existing = (
            LabReservation.objects.filter(pk=self.pk)
            .values('reservation_date', 'start_time', 'end_time', 'laboratory_id', 'expected_attendees')
            .first()
        )
        if existing is None:
            return True, True, True, True
        schedule_changed = (
            existing['reservation_date'] != self.reservation_date
            or existing['start_time'] != self.start_time
            or existing['end_time'] != self.end_time
        )
        lab_changed = existing['laboratory_id'] != self.laboratory_id
        attendees_changed = existing['expected_attendees'] != self.expected_attendees
        return False, schedule_changed, lab_changed, attendees_changed

    def clean(self):
        super().clean()
        is_new, schedule_changed, lab_changed, attendees_changed = self._detect_changes_for_validation()
        self._validate_reservation_rules(
            is_new=is_new,
            schedule_changed=schedule_changed,
            lab_changed=lab_changed,
            attendees_changed=attendees_changed,
        )
        self.update_timespan()

    def save(self, *args, **kwargs):
        is_new, schedule_changed, lab_changed, attendees_changed = self._detect_changes_for_validation()
        self._validate_reservation_rules(
            is_new=is_new,
            schedule_changed=schedule_changed,
            lab_changed=lab_changed,
            attendees_changed=attendees_changed,
        )

        # Recalculate timespan range before writing to database
        self.update_timespan()
        if not self.timespan:
            raise ValidationError("Cannot save LabReservation: timespan could not be determined.")

        super().save(*args, **kwargs)
