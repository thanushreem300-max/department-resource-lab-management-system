import re

from django.core.exceptions import ValidationError
from django.core.validators import validate_email

_STUDENT_USN_PATTERN = re.compile(r'^[A-Z0-9][A-Z0-9\-_]*$')
_PHONE_PATTERN = re.compile(r'^[0-9+\-\s()]{7,20}$')
_USERNAME_PATTERN = re.compile(r'^[\w.@+-]+\Z')


def validate_no_control_chars(value, field_label: str) -> str:
    """Reject NUL bytes and ASCII control characters in user identity/profile fields."""
    text = str(value or '')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise ValidationError(f'{field_label} contains disallowed control or NUL characters.')
    return text


def normalize_usn(value) -> str:
    """Normalize a College USN / University ID by trimming outer whitespace and uppercasing."""
    return str(value or '').strip().upper()


def normalize_email(value) -> str:
    """Normalize an institutional email address by trimming outer whitespace and lowercasing."""
    return str(value or '').strip().lower()


def normalize_name(value) -> str:
    """Trim and collapse internal whitespace for person names."""
    return ' '.join(str(value or '').split())


def validate_usn_format(raw_usn) -> str:
    """Normalize and validate USN format against canonical alphanumeric/dash/underscore rules."""
    raw_text = validate_no_control_chars(raw_usn, 'College USN')
    usn = normalize_usn(raw_text)
    if not usn:
        raise ValidationError('College USN (university_id) is required.')
    if len(usn) > 50:
        raise ValidationError('College USN cannot exceed 50 characters.')
    if not _STUDENT_USN_PATTERN.match(usn):
        raise ValidationError(
            'College USN must start with a letter or digit and contain only A-Z, 0-9, dashes, or underscores.'
        )
    return usn


def validate_student_email(raw_email) -> str:
    """Normalize and validate an institutional email address."""
    raw_text = validate_no_control_chars(raw_email, 'Email address')
    email = normalize_email(raw_text)
    if not email:
        raise ValidationError('Institutional email address is required.')
    if len(email) > 254:
        raise ValidationError('Email address cannot exceed 254 characters.')
    validate_email(email)
    return email


def validate_student_username(raw_username) -> str:
    """Validate normalized username against length and Django username character constraints."""
    raw_text = validate_no_control_chars(raw_username, 'Username')
    username = raw_text.strip()
    if not username:
        raise ValidationError('Username is required.')
    if len(username) > 150:
        raise ValidationError('Username cannot exceed 150 characters.')
    if not _USERNAME_PATTERN.match(username):
        raise ValidationError('Username contains invalid characters.')
    return username


def validate_phone_number(raw_phone) -> str | None:
    """Normalize and validate an optional phone number without control characters."""
    if raw_phone is None:
        return None
    raw_text = validate_no_control_chars(raw_phone, 'Phone number')
    cleaned = normalize_name(raw_text)
    if not cleaned:
        return None
    if len(cleaned) > 20 or not _PHONE_PATTERN.match(cleaned):
        raise ValidationError('phone_number format is invalid (7-20 chars: digits, +, -, (), spaces).')
    return cleaned
