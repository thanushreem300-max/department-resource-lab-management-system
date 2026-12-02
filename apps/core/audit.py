from apps.core.models import AuditLog


def get_client_ip(request):
    """Extract client IP address from request headers safely."""
    if request is None:
        return None
    x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
    if x_forwarded_for:
        return x_forwarded_for.split(',')[0].strip()
    return request.META.get('REMOTE_ADDR')


def log_audit_event(*, actor, action, target, request=None, changes=None):
    """Create an append-only AuditLog entry for security-relevant events."""
    return AuditLog.objects.create(
        actor=actor if (actor and getattr(actor, 'is_authenticated', False)) else None,
        action=action,
        target_model=target.__class__.__name__,
        target_object_id=str(target.pk),
        target_repr=str(target)[:255],
        ip_address=get_client_ip(request),
        changes=changes or {},
    )
