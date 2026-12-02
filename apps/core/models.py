import uuid
from django.core.exceptions import PermissionDenied
from django.db import models


class AuditLog(models.Model):
    class AuditAction(models.TextChoices):
        CREATE = 'CREATE', 'Created Record'
        UPDATE = 'UPDATE', 'Updated Record'
        DELETE = 'DELETE', 'Deleted Record'
        ENDORSE = 'ENDORSE', 'Faculty Endorsement'
        DISPATCH = 'DISPATCH', 'Equipment Dispatched'
        RETURN = 'RETURN', 'Equipment Returned'
        DEFECT_LOGGED = 'DEFECT_LOGGED', 'Maintenance Defect Reported'
        LOGIN = 'LOGIN', 'User Logged In'

    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
        help_text="Unique identifier (UUIDv4)"
    )
    timestamp = models.DateTimeField(
        auto_now_add=True,
        db_index=True,
        verbose_name="Transaction Timestamp"
    )
    actor = models.ForeignKey(
        'users.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='audit_entries',
        verbose_name="Performing User"
    )
    action = models.CharField(
        max_length=50,
        choices=AuditAction.choices,
        db_index=True,
        verbose_name="Action Performed"
    )
    target_model = models.CharField(
        max_length=100,
        db_index=True,
        verbose_name="Target Model Name"
    )
    target_object_id = models.CharField(
        max_length=100,
        db_index=True,
        verbose_name="Target Object UUID / ID"
    )
    target_repr = models.CharField(
        max_length=255,
        verbose_name="String Representation"
    )
    ip_address = models.GenericIPAddressField(
        null=True,
        blank=True,
        verbose_name="Originating Client IP"
    )
    changes = models.JSONField(
        default=dict,
        blank=True,
        verbose_name="Before / After Changes Delta"
    )

    class Meta:
        db_table = 'core_auditlog'
        ordering = ['-timestamp']
        verbose_name = 'Audit Log Entry'
        verbose_name_plural = 'Audit Log Entries'
        indexes = [
            models.Index(fields=['target_model', 'target_object_id'], name='idx_audit_target'),
            models.Index(fields=['actor', 'timestamp'], name='idx_audit_actor_time'),
        ]

    def __str__(self):
        actor_name = self.actor.username if self.actor else "System"
        return f"[{self.timestamp:%Y-%m-%d %H:%M:%S}] {actor_name} -> {self.action} on {self.target_model}:{self.target_object_id}"

    def save(self, *args, **kwargs):
        # Strict application-level immutability enforcement: prevent updates on existing entries
        if not self._state.adding:
            raise PermissionDenied("AuditLog entries are immutable and cannot be updated.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        # Strict application-level immutability enforcement: prevent deletions
        raise PermissionDenied("AuditLog entries cannot be deleted.")
