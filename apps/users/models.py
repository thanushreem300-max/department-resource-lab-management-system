import uuid
from django.contrib.auth.models import AbstractUser
from django.core.validators import RegexValidator
from django.db import models


class User(AbstractUser):
    REQUIRED_FIELDS = ['email', 'university_id']

    class Role(models.TextChoices):
        STUDENT = 'STUDENT', 'Student / Research Scholar'
        FACULTY = 'FACULTY', 'Faculty Member'
        LAB_INCHARGE = 'LAB_INCHARGE', 'Lab Technician / In-Charge'
        ADMIN = 'ADMIN', 'Department Administrator / HOD'

    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
        help_text="Unique identifier (UUIDv4)"
    )
    email = models.EmailField(
        unique=True,
        db_index=True,
        verbose_name="Institutional Email Address"
    )
    role = models.CharField(
        max_length=20,
        choices=Role.choices,
        default=Role.STUDENT,
        db_index=True,
        verbose_name="User Role"
    )
    university_id = models.CharField(
        max_length=50,
        unique=True,
        db_index=True,
        validators=[
            RegexValidator(
                regex=r'^[A-Za-z0-9\-_]+$',
                message="University ID must contain only alphanumeric characters, dashes, or underscores."
            )
        ],
        verbose_name="Roll Number / Employee ID"
    )
    phone_number = models.CharField(
        max_length=20,
        blank=True,
        null=True,
        verbose_name="Contact Phone Number"
    )
    department = models.ForeignKey(
        'departments.Department',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='members',
        verbose_name="Academic Department"
    )

    class Meta:
        db_table = 'users_user'
        ordering = ['username']
        constraints = [
            models.UniqueConstraint(fields=['email'], name='unique_user_email'),
            models.UniqueConstraint(fields=['university_id'], name='unique_user_university_id'),
        ]
        indexes = [
            models.Index(fields=['role', 'is_active'], name='idx_user_role_active'),
        ]

    def __str__(self):
        full_name = self.get_full_name()
        display = full_name if full_name else self.username
        return f"{display} ({self.get_role_display()})"

    def save(self, *args, **kwargs):
        # Auto-grant staff status and ADMIN role for superusers
        if self.is_superuser:
            self.is_staff = True
            self.role = self.Role.ADMIN
        # Auto-grant staff status for administrative and lab in-charge roles
        elif self.role in [self.Role.ADMIN, self.Role.LAB_INCHARGE]:
            self.is_staff = True
        super().save(*args, **kwargs)

    @property
    def is_student(self):
        return self.role == self.Role.STUDENT

    @property
    def is_faculty(self):
        return self.role == self.Role.FACULTY

    @property
    def is_lab_incharge(self):
        return self.role == self.Role.LAB_INCHARGE

    @property
    def is_admin_or_hod(self):
        return self.role == self.Role.ADMIN
