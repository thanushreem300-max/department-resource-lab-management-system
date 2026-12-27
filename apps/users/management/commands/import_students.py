from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from apps.users.services import provision_students_from_csv


class Command(BaseCommand):
    help = (
        'Validate and atomically provision STUDENT accounts from an external UTF-8 CSV file. '
        'Required CSV columns: university_id, first_name, last_name (empty allowed), email; '
        'optional: phone_number. Extra columns (including username, role, or is_staff) are ignored '
        'and overridden: username is always derived from the normalized uppercase university_id, and '
        'role is always STUDENT (is_staff=False, must_change_password=True). Temporary passwords are '
        'saved (0600) outside the repository/webroot and never printed.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--file',
            required=True,
            help=(
                'Path to external UTF-8 CSV file with headers: '
                'university_id, first_name, last_name, email[, phone_number].'
            ),
        )
        parser.add_argument(
            '--department',
            required=True,
            help='Department code to assign imported students (e.g., AIML).',
        )
        parser.add_argument(
            '--credentials-out',
            default=None,
            help=(
                'Restricted non-existing, non-symlink output CSV path strictly outside repository, '
                'MEDIA_ROOT, and STATIC_ROOT (default: ~/drlms_credentials/student_credentials_<dept>_<token>.csv).'
            ),
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help=(
                'Validate CSV syntax, headers, fields, department, credentials path, and DB duplicates '
                'without creating accounts, AuditLog entries, or credential files.'
            ),
        )

    def handle(self, *args, **options):
        try:
            result = provision_students_from_csv(
                csv_path=options['file'],
                department_code=options['department'],
                credentials_out=options['credentials_out'],
                dry_run=options['dry_run'],
            )
        except ValidationError as exc:
            error_lines = exc.messages if hasattr(exc, 'messages') else [str(exc)]
            raise CommandError('Student import aborted:\n- ' + '\n- '.join(error_lines)) from exc
        except OSError as exc:
            raise CommandError(f'Student import failed on file I/O: {exc}') from exc

        if result.dry_run:
            self.stdout.write(
                self.style.SUCCESS(
                    f'Dry run passed: validated {result.validated_count} student record(s) '
                    f'for department {result.department.code}. No accounts created or files written.'
                )
            )
            return

        self.stdout.write(
            self.style.SUCCESS(
                f'Successfully provisioned {result.created_count} STUDENT account(s) '
                f'in department {result.department.code} (must_change_password=True). '
                f'Credentials saved (0600) to: {result.credentials_path}'
            )
        )
