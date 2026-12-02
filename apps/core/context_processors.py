from django.db.utils import OperationalError, ProgrammingError

from apps.departments.models import Department


def institutional_context(request):
    """Provide BIT and AIML department/laboratory context when present in the database."""
    aiml_department = None
    aiml_labs = []
    try:
        aiml_department = (
            Department.objects.filter(code__iexact='AIML')
            .select_related('hod')
            .first()
        )
        if aiml_department is None:
            aiml_department = Department.objects.select_related('hod').order_by('code').first()
        if aiml_department is not None:
            aiml_labs = list(
                aiml_department.laboratories.filter(is_active=True)
                .select_related('in_charge')
                .order_by('code')
            )
    except (OperationalError, ProgrammingError):
        aiml_department = None
        aiml_labs = []

    return {
        'institution_name': 'Bangalore Institute of Technology',
        'institution_short': 'BIT',
        'portal_department': aiml_department,
        'portal_department_labs': aiml_labs,
    }
