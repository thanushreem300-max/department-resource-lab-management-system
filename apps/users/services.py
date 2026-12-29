import csv
import io
import logging
import os
import secrets
from dataclasses import dataclass
from pathlib import Path

from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.db.models.functions import Lower

from apps.core.audit import log_audit_event
from apps.core.models import AuditLog
from apps.departments.models import Department
from apps.users.models import User
from apps.users.validators import (
    normalize_email,
    normalize_name,
    normalize_usn,
    validate_no_control_chars,
    validate_phone_number,
    validate_student_email,
    validate_student_username,
    validate_usn_format,
)

logger = logging.getLogger(__name__)


class AdminAccountProtectionError(ValidationError):
    """Raised when an operation would violate admin self-protection or last-admin invariants."""


def is_admin_role_or_superuser(user: User | None) -> bool:
    """Return True when the user holds ADMIN role or superuser privileges."""
    return bool(
        user is not None
        and (
            getattr(user, 'is_superuser', False)
            or getattr(user, 'role', None) == User.Role.ADMIN
        )
    )


def lock_active_admin_pks(extra_user_pks=()) -> list:
    """Lock target user rows and active ADMIN/superuser rows in deterministic PK order."""
    extra_pk_set = {pk for pk in extra_user_pks if pk is not None}
    active_admin_q = Q(is_active=True) & (Q(is_superuser=True) | Q(role=User.Role.ADMIN))
    query_filter = active_admin_q | Q(pk__in=extra_pk_set) if extra_pk_set else active_admin_q
    locked_rows = list(
        User.objects.select_for_update()
        .filter(query_filter)
        .order_by('pk')
        .values_list('pk', 'is_active', 'is_superuser', 'role')
    )
    return [
        pk
        for pk, is_active, is_superuser, role in locked_rows
        if is_active and (is_superuser or role == User.Role.ADMIN)
    ]


def lock_active_admin_pks_for_actor(*, actor, extra_user_pks=()) -> list:
    """Lock target/active-admin rows in PK order and raise PermissionDenied if actor is inactive/non-admin."""
    active_admin_pks = lock_active_admin_pks(extra_user_pks=extra_user_pks)
    actor_pk = getattr(actor, 'pk', None) if actor is not None else None
    if actor_pk is not None and actor_pk not in active_admin_pks:
        raise PermissionDenied(
            'Your administrator account is no longer active; changes were not saved.'
        )
    return active_admin_pks


def get_admin_update_errors(
    *,
    target_pk,
    actor,
    next_is_active: bool,
    next_role: str | None,
    next_is_superuser: bool,
) -> list[tuple[str | None, str]]:
    """Validate an admin/account status or role update under an active-admin row lock."""
    if target_pk is None:
        return []

    actor_pk = getattr(actor, 'pk', None) if actor is not None else None
    is_self = actor_pk is not None and target_pk == actor_pk
    will_be_admin = bool(next_is_superuser or next_role == User.Role.ADMIN)

    with transaction.atomic():
        active_admin_pks = lock_active_admin_pks(extra_user_pks=[target_pk])
        if not (next_is_active and will_be_admin):
            if is_self and not next_is_active:
                return [(
                    'is_active',
                    'You cannot deactivate your own active administrator account.',
                )]

            if target_pk in active_admin_pks and not any(pk != target_pk for pk in active_admin_pks):
                if not next_is_active:
                    msg = (
                        'You cannot deactivate your own account because no other active administrator exists.'
                        if is_self
                        else 'You cannot deactivate this account because no other active administrator exists.'
                    )
                    return [('is_active', msg)]
                msg = (
                    'You cannot demote your own account because no other active administrator exists.'
                    if is_self
                    else 'You cannot demote this account because no other active administrator exists.'
                )
                return [('role', msg)]

        if actor_pk is not None and actor_pk not in active_admin_pks:
            return [(
                None,
                'Your administrator account is no longer active; changes were not saved.',
            )]

    return []


def validate_admin_account_deletion(*, target_pks, actor) -> None:
    """Lock targets and active admins in PK order; protect self, AuditLog, and >=1 admin."""
    target_pk_set = {pk for pk in target_pks if pk is not None}
    if not target_pk_set:
        return

    actor_pk = getattr(actor, 'pk', None) if actor is not None else None
    if actor_pk is not None and actor_pk in target_pk_set:
        raise AdminAccountProtectionError('You cannot delete your own account.')

    with transaction.atomic():
        active_admin_pks = lock_active_admin_pks(extra_user_pks=target_pk_set)
        if any(pk in target_pk_set for pk in active_admin_pks):
            if not any(pk not in target_pk_set for pk in active_admin_pks):
                raise AdminAccountProtectionError(
                    'You cannot delete the last active administrator account.'
                )
        if actor_pk is not None and actor_pk not in active_admin_pks:
            raise AdminAccountProtectionError(
                'Your administrator account is no longer active; deletion aborted.'
            )
        if AuditLog.objects.filter(actor_id__in=target_pk_set).exists():
            raise AdminAccountProtectionError(
                'Users with immutable audit log entries cannot be deleted; deactivate the account instead.'
            )

_REQUIRED_CSV_COLUMNS = ('university_id', 'first_name', 'last_name', 'email')
_TEMP_PASSWORD_ALPHABET_UPPER = 'ABCDEFGHJKLMNPQRSTUVWXYZ'
_TEMP_PASSWORD_ALPHABET_LOWER = 'abcdefghijkmnopqrstuvwxyz'
_TEMP_PASSWORD_ALPHABET_DIGITS = '23456789'
_TEMP_PASSWORD_ALPHABET_SPECIAL = '#%*!_'
_TEMP_PASSWORD_ALPHABET_ALNUM = (
    _TEMP_PASSWORD_ALPHABET_UPPER
    + _TEMP_PASSWORD_ALPHABET_LOWER
    + _TEMP_PASSWORD_ALPHABET_DIGITS
)
_TEMP_PASSWORD_ALL = _TEMP_PASSWORD_ALPHABET_ALNUM + _TEMP_PASSWORD_ALPHABET_SPECIAL


@dataclass(frozen=True)
class PreparedStudentRecord:
    """Validated, normalized student payload ready for provisioning."""

    row_number: int
    university_id: str
    username: str
    email: str
    first_name: str
    last_name: str
    phone_number: str | None


@dataclass(frozen=True)
class StudentImportResult:
    """Summary returned by bulk student provisioning."""

    department: Department
    validated_count: int
    created_count: int
    dry_run: bool
    credentials_path: Path | None


def validate_identity_uniqueness(
    *,
    university_id: str,
    email: str,
    username: str,
    exclude_pk=None,
) -> dict[str, str]:
    """Check case-insensitive uniqueness of university_id, email, and username against DB."""
    errors = {}
    base_qs = User.objects.all()
    if exclude_pk is not None:
        base_qs = base_qs.exclude(pk=exclude_pk)

    if university_id and base_qs.filter(university_id__iexact=university_id).exists():
        errors['university_id'] = f'A user with College USN {university_id} already exists.'
    if email and base_qs.filter(email__iexact=email).exists():
        errors['email'] = f'A user with email {email} already exists.'
    if username and base_qs.filter(username__iexact=username).exists():
        errors['username'] = f'A user with username {username} already exists.'
    return errors


def generate_temporary_password(user: User, length: int = 16) -> str:
    """Generate a cryptographically random temporary password passing Django password validators."""
    if length < 12:
        length = 12
    for _ in range(10):
        first_char = secrets.choice(_TEMP_PASSWORD_ALPHABET_ALNUM)
        chars = [
            secrets.choice(_TEMP_PASSWORD_ALPHABET_UPPER),
            secrets.choice(_TEMP_PASSWORD_ALPHABET_LOWER),
            secrets.choice(_TEMP_PASSWORD_ALPHABET_DIGITS),
            secrets.choice(_TEMP_PASSWORD_ALPHABET_SPECIAL),
        ]
        chars.extend(secrets.choice(_TEMP_PASSWORD_ALL) for _ in range(length - 1 - len(chars)))
        secrets.SystemRandom().shuffle(chars)
        candidate = first_char + ''.join(chars)
        try:
            validate_password(candidate, user=user)
            return candidate
        except ValidationError:
            continue
    raise ValidationError('Unable to generate a temporary password compliant with password policy.')


def validate_credentials_output_path(output_path: str | Path) -> Path:
    """Ensure credential export path is non-existing, not a symlink, and strictly outside repo/webroot."""
    if output_path is None or not str(output_path).strip():
        raise ValidationError('Credentials output path cannot be empty.')

    raw_path = Path(output_path).expanduser()
    if raw_path.is_symlink():
        raise ValidationError(f'Credentials output path cannot be a symlink: {raw_path}')

    candidate = raw_path.resolve()
    if candidate.exists() or candidate.is_symlink():
        raise ValidationError(f'Credentials output file already exists: {candidate}')

    forbidden_roots = []
    for attr in ('BASE_DIR', 'MEDIA_ROOT', 'STATIC_ROOT'):
        root_val = getattr(settings, attr, None)
        if root_val:
            forbidden_roots.append(Path(root_val).resolve())

    for root in forbidden_roots:
        if candidate == root or candidate.is_relative_to(root):
            raise ValidationError(
                f'Credentials file must be stored outside repository/webroot directories ({root}).'
            )

    return candidate


def _write_credentials_file(path: Path, rows: list[tuple[str, str, str]]) -> None:
    """Atomically write generated credentials to a 0600 file without exposing passwords elsewhere."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as handle:
            writer = csv.writer(handle)
            writer.writerow(['university_id', 'username', 'temporary_password'])
            writer.writerows(rows)
    except Exception:
        if path.exists():
            path.unlink(missing_ok=True)
        raise


def _parse_single_csv_row(row_num: int, raw_row: dict) -> PreparedStudentRecord:
    row_errors = []
    if None in raw_row:
        row_errors.append('unexpected extra columns without headers')

    # Check raw cell values for NUL or control characters before any normalization.
    for key, val in raw_row.items():
        if key is None:
            continue
        values_to_check = val if isinstance(val, list) else [val]
        for item in values_to_check:
            if item is not None:
                try:
                    validate_no_control_chars(item, str(key))
                except ValidationError as exc:
                    row_errors.extend(exc.messages)

    missing_values = [
        col for col in ('university_id', 'first_name', 'email')
        if raw_row.get(col) is None or not str(raw_row.get(col)).strip()
    ]
    if missing_values:
        row_errors.append(f'missing required value(s): {", ".join(missing_values)}')

    usn = ''
    username = ''
    email = ''
    if 'university_id' not in missing_values:
        try:
            usn = validate_usn_format(raw_row.get('university_id'))
            username = validate_student_username(usn)
        except ValidationError as exc:
            row_errors.extend(exc.messages)

    if 'email' not in missing_values:
        try:
            email = validate_student_email(raw_row.get('email'))
        except ValidationError as exc:
            row_errors.extend(exc.messages)

    first_name = normalize_name(raw_row.get('first_name'))
    if first_name and len(first_name) > 150:
        row_errors.append('first_name cannot exceed 150 characters.')

    if raw_row.get('last_name') is None:
        row_errors.append('missing last_name column value.')
        last_name = ''
    else:
        last_name = normalize_name(raw_row.get('last_name'))
        if len(last_name) > 150:
            row_errors.append('last_name cannot exceed 150 characters.')

    phone_number = None
    try:
        phone_number = validate_phone_number(raw_row.get('phone_number'))
    except ValidationError as exc:
        row_errors.extend(exc.messages)

    if row_errors:
        raise ValidationError(f'Row {row_num}: {"; ".join(dict.fromkeys(row_errors))}')

    return PreparedStudentRecord(
        row_number=row_num,
        university_id=usn,
        username=username,
        email=email,
        first_name=first_name,
        last_name=last_name,
        phone_number=phone_number,
    )


def load_and_validate_student_csv(csv_path: str | Path) -> list[PreparedStudentRecord]:
    """Read, normalize, and validate an entire student CSV before any database write."""
    if csv_path is None or not str(csv_path).strip():
        raise ValidationError('Student CSV file path cannot be empty.')

    path = Path(csv_path).expanduser()
    if not path.exists():
        raise ValidationError(f'Student CSV file does not exist: {path}')
    if path.is_dir():
        raise ValidationError(f'Student CSV path must be a file, not a directory: {path}')

    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise ValidationError(f'Unable to read student CSV file {path}: {exc}') from exc

    if b'\x00' in raw_bytes:
        raise ValidationError('Malformed CSV file: contains disallowed NUL (0x00) bytes.')

    try:
        decoded_text = raw_bytes.decode('utf-8-sig')
    except UnicodeDecodeError as exc:
        raise ValidationError(f'CSV file must be valid UTF-8: {exc}') from exc

    try:
        reader = csv.DictReader(io.StringIO(decoded_text, newline=''), strict=True)
        if not reader.fieldnames:
            raise ValidationError('CSV file is empty or missing headers.')

        normalized_headers = []
        for header in reader.fieldnames:
            clean_header = header.strip() if header is not None else ''
            if clean_header:
                validate_no_control_chars(clean_header, 'CSV header')
            normalized_headers.append(clean_header)

        if '' in normalized_headers or len(set(normalized_headers)) != len(normalized_headers):
            raise ValidationError('CSV headers contain blank or duplicate column names.')
        reader.fieldnames = normalized_headers

        missing_headers = [col for col in _REQUIRED_CSV_COLUMNS if col not in normalized_headers]
        if missing_headers:
            raise ValidationError(
                f'CSV is missing required header column(s): {", ".join(missing_headers)}.'
            )

        raw_rows = list(enumerate(reader, start=2))
    except csv.Error as exc:
        raise ValidationError(f'Malformed CSV syntax: {exc}') from exc

    if not raw_rows:
        raise ValidationError('CSV file contains no student data rows.')

    prepared: list[PreparedStudentRecord] = []
    errors: list[str] = []
    seen_usns: dict[str, int] = {}
    seen_emails: dict[str, int] = {}
    seen_usernames: dict[str, int] = {}

    for row_num, raw_row in raw_rows:
        try:
            record = _parse_single_csv_row(row_num, raw_row)
        except ValidationError as exc:
            errors.extend(exc.messages)
            continue

        usn_key = record.university_id.lower()
        email_key = record.email.lower()
        username_key = record.username.lower()

        row_dup_errors = []
        if usn_key in seen_usns:
            row_dup_errors.append(
                f'Row {row_num}: duplicate College USN {record.university_id} '
                f'(already seen on row {seen_usns[usn_key]}).'
            )
        else:
            seen_usns[usn_key] = row_num

        if email_key in seen_emails:
            row_dup_errors.append(
                f'Row {row_num}: duplicate email {record.email} '
                f'(already seen on row {seen_emails[email_key]}).'
            )
        else:
            seen_emails[email_key] = row_num

        if username_key in seen_usernames:
            row_dup_errors.append(
                f'Row {row_num}: duplicate username {record.username} '
                f'(already seen on row {seen_usernames[username_key]}).'
            )
        else:
            seen_usernames[username_key] = row_num

        if row_dup_errors:
            errors.extend(row_dup_errors)
            continue

        prepared.append(record)

    if prepared:
        existing_usns = set(
            User.objects.annotate(norm=Lower('university_id'))
            .filter(norm__in=list(seen_usns.keys()))
            .values_list('norm', flat=True)
        )
        existing_emails = set(
            User.objects.annotate(norm=Lower('email'))
            .filter(norm__in=list(seen_emails.keys()))
            .values_list('norm', flat=True)
        )
        existing_usernames = set(
            User.objects.annotate(norm=Lower('username'))
            .filter(norm__in=list(seen_usernames.keys()))
            .values_list('norm', flat=True)
        )

        for record in prepared:
            if record.university_id.lower() in existing_usns:
                errors.append(
                    f'Row {record.row_number}: College USN {record.university_id} already exists in database.'
                )
            if record.email.lower() in existing_emails:
                errors.append(
                    f'Row {record.row_number}: email {record.email} already exists in database.'
                )
            if record.username.lower() in existing_usernames:
                errors.append(
                    f'Row {record.row_number}: username {record.username} already exists in database.'
                )

    if errors:
        raise ValidationError(errors)

    return prepared


def provision_students_from_csv(
    *,
    csv_path: str | Path,
    department_code: str,
    credentials_out: str | Path | None = None,
    dry_run: bool = False,
    actor: User | None = None,
) -> StudentImportResult:
    """Validate an entire student CSV and atomically provision accounts with random passwords."""
    dept_key = str(department_code or '').strip()
    if not dept_key:
        raise ValidationError('Department code is required.')
    department = Department.objects.filter(code__iexact=dept_key).first()
    if department is None:
        raise ValidationError(f"Department '{dept_key}' does not exist.")

    records = load_and_validate_student_csv(csv_path)

    validated_cred_path: Path | None = None
    if credentials_out is not None:
        validated_cred_path = validate_credentials_output_path(credentials_out)
    elif not dry_run:
        default_dir = Path.home() / 'drlms_credentials'
        token = secrets.token_hex(4)
        validated_cred_path = validate_credentials_output_path(
            default_dir / f'student_credentials_{department.code.lower()}_{token}.csv'
        )

    if dry_run:
        return StudentImportResult(
            department=department,
            validated_count=len(records),
            created_count=0,
            dry_run=True,
            credentials_path=validated_cred_path,
        )

    credential_rows: list[tuple[str, str, str]] = []
    wrote_credentials = False
    try:
        with transaction.atomic():
            for record in records:
                conflicts = validate_identity_uniqueness(
                    university_id=record.university_id,
                    email=record.email,
                    username=record.username,
                )
                if conflicts:
                    raise ValidationError(
                        f'Row {record.row_number}: {"; ".join(conflicts.values())}'
                    )

                candidate_user = User(
                    username=record.username,
                    email=record.email,
                    university_id=record.university_id,
                    first_name=record.first_name,
                    last_name=record.last_name,
                    phone_number=record.phone_number,
                    role=User.Role.STUDENT,
                    department=department,
                    must_change_password=True,
                    is_active=True,
                )
                temp_password = generate_temporary_password(candidate_user)

                created_user = User.objects.create_user(
                    username=record.username,
                    email=record.email,
                    university_id=record.university_id,
                    password=temp_password,
                    first_name=record.first_name,
                    last_name=record.last_name,
                    phone_number=record.phone_number,
                    role=User.Role.STUDENT,
                    department=department,
                    must_change_password=True,
                    is_active=True,
                )
                credential_rows.append(
                    (created_user.university_id, created_user.username, temp_password)
                )

            log_audit_event(
                actor=actor,
                action=AuditLog.AuditAction.CREATE,
                target=department,
                changes={
                    'event': 'bulk_student_import',
                    'department_code': department.code,
                    'role': User.Role.STUDENT,
                    'created_count': len(credential_rows),
                },
            )
            _write_credentials_file(validated_cred_path, credential_rows)
            wrote_credentials = True
    except Exception as exc:
        if wrote_credentials and validated_cred_path is not None and validated_cred_path.exists():
            validated_cred_path.unlink(missing_ok=True)
        if isinstance(exc, IntegrityError):
            raise ValidationError(
                'Bulk student provisioning aborted due to a database uniqueness conflict.'
            ) from exc
        raise

    logger.info(
        'Provisioned %d student accounts for department %s.',
        len(credential_rows),
        department.code,
    )
    return StudentImportResult(
        department=department,
        validated_count=len(records),
        created_count=len(credential_rows),
        dry_run=False,
        credentials_path=validated_cred_path,
    )
