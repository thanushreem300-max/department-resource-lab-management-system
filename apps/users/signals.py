from django.contrib.auth.signals import user_logged_in
from django.dispatch import receiver

from apps.core.audit import log_audit_event
from apps.core.models import AuditLog


@receiver(user_logged_in)
def record_user_login(sender, request, user, **kwargs):
    """Record an immutable AuditLog entry whenever a user logs in."""
    log_audit_event(
        actor=user,
        action=AuditLog.AuditAction.LOGIN,
        target=user,
        request=request,
        changes={'role': user.role, 'university_id': user.university_id},
    )
