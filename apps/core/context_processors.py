from django.db.utils import OperationalError, ProgrammingError

from apps.departments.models import Department


def institutional_context(request):
    """Provide institutional and default department branding context without extra joins."""
    portal_department = None
    try:
        portal_department = Department.objects.filter(code__iexact='AIML').first()
        if portal_department is None:
            portal_department = Department.objects.order_by('code').first()
    except (OperationalError, ProgrammingError):
        portal_department = None

    return {
        'institution_name': 'Bangalore Institute of Technology',
        'institution_short': 'BIT',
        'portal_department': portal_department,
    }
