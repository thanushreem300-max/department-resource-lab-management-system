import uuid
from django.contrib.auth.models import AbstractUser, UserManager
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models

from apps.users.validators import (
    normalize_email,
    normalize_usn,
    validate_no_control_chars,
    validate_student_email,
    validate_student_username,
    validate_usn_format,
)


class DRLMSUserManager(UserManager):
    """Custom manager ensuring CLI-created superusers default to ADMIN without forced reset."""

    def create_superuser(self, username, email=None, password=None, **extra_fields):
        extra_fields.setdefault('role', User.Role.ADMIN)
        extra_fields.setdefault('must_change_password', False)
        return super().create_superuser(username, email=email, password=password, **extra_fields)


class User(AbstractUser):
    REQUIRED_FIELDS = ['email', 'university_id']

    objects = DRLMSUserManager()

    class Role(models.TextChoices):
        STUDENT = 'STUDENT', 'Student / Research Scholar'
        FACULTY = 'FACULTY', 'Faculty Member'
        LAB_INCHARGE = 'LAB_INCHARGE', 'Lab Technician / In-Charge'
        ADMIN = 'ADMIN', 'Department Administrator'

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
    must_change_password = models.BooleanField(
        default=True,
        verbose_name="Require Password Change on Login",
        help_text="If enabled, the user must update their password on first/next login."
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

    def clean(self):
        super().clean()
        errors = {}
        if self.university_id:
            try:
                self.university_id = validate_usn_format(self.university_id)
            except ValidationError as exc:
                errors['university_id'] = exc.messages
        if self.email:
            try:
                self.email = validate_student_email(self.email)
            except ValidationError as exc:
                errors['email'] = exc.messages
        if self.username:
            try:
                self.username = validate_student_username(self.username)
            except ValidationError as exc:
                errors['username'] = exc.messages

        for field_name in ('first_name', 'last_name', 'phone_number'):
            val = getattr(self, field_name, None)
            if val:
                try:
                    validate_no_control_chars(val, field_name)
                except ValidationError as exc:
                    errors[field_name] = exc.messages

        qs = User.objects.all()
        if not self._state.adding and self.pk is not None:
            qs = qs.exclude(pk=self.pk)

        if self.university_id and 'university_id' not in errors:
            if qs.filter(university_id__iexact=self.university_id).exists():
                errors['university_id'] = f'A user with College USN {self.university_id} already exists.'
        if self.email and 'email' not in errors:
            if qs.filter(email__iexact=self.email).exists():
                errors['email'] = f'A user with email {self.email} already exists.'
        if self.username and 'username' not in errors:
            if qs.filter(username__iexact=self.username).exists():
                errors['username'] = f'A user with username {self.username} already exists.'

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        update_fields = kwargs.get('update_fields')
        if update_fields is None or 'university_id' in update_fields:
            if self.university_id:
                self.university_id = normalize_usn(self.university_id)
        if update_fields is None or 'email' in update_fields:
            if self.email:
                self.email = normalize_email(self.email)
        if update_fields is None or 'username' in update_fields:
            if self.username:
                self.username = str(self.username).strip()

        # Auto-grant staff status and ADMIN role for superusers
        if self.is_superuser:
            self.is_staff = True
            self.role = self.Role.ADMIN
        # Auto-grant staff status for administrative and lab in-charge roles
        elif self.role in [self.Role.ADMIN, self.Role.LAB_INCHARGE]:
            self.is_staff = True
        else:
            self.is_staff = False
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
