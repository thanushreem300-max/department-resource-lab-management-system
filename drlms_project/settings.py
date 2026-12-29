"""
Django settings for drlms_project (Department Resource & Lab Management System).
Target Database: PostgreSQL 16+ | Frontend: Django Templates + Bootstrap 5.3
"""

import logging.handlers  # noqa: F401
import os
import sys
import warnings
from pathlib import Path
from urllib.parse import urlsplit
from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

# Build paths inside the project: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

_GLOBAL_VALUE_OPTIONS = {'-v', '--verbosity', '--settings', '--pythonpath'}
_VALID_BOOL_TRUE = {'true', '1', 't', 'yes', 'on'}
_VALID_BOOL_FALSE = {'false', '0', 'f', 'no', 'off'}


def _is_django_cli_entrypoint(argv=None) -> bool:
    """Return True only when invoked via manage.py or python -m django."""
    args = sys.argv if argv is None else list(argv)
    if not args or not args[0]:
        return False
    entrypoint = Path(str(args[0]))
    return entrypoint.name == 'manage.py' or (
        entrypoint.name == '__main__.py' and entrypoint.parent.name == 'django'
    )


def is_running_django_tests(argv=None) -> bool:
    """Return True only when a Django CLI entrypoint invokes the 'test' subcommand."""
    args = sys.argv if argv is None else list(argv)
    if len(args) < 2 or not _is_django_cli_entrypoint(args):
        return False

    skip_next = False
    for token in args[1:]:
        if skip_next:
            skip_next = False
            continue
        if token == '--':
            continue
        if token in _GLOBAL_VALUE_OPTIONS:
            skip_next = True
            continue
        if token.startswith('-'):
            continue
        return token == 'test'

    return False


def load_project_env(base_dir: Path = BASE_DIR, env=None, argv=None) -> Path | None:
    """Load local .env only for non-production CLI runs unless ENV_FILE or DRLMS_LOAD_DOTENV opts in."""
    source = os.environ if env is None else env
    explicit_file = (source.get('ENV_FILE') or '').strip()
    if explicit_file:
        candidate = Path(explicit_file).expanduser()
        if not candidate.is_absolute():
            candidate = base_dir / candidate
        if not candidate.is_file():
            raise ImproperlyConfigured(f'ENV_FILE does not exist: {candidate}')
        load_dotenv(candidate, override=False)
        return candidate

    app_env = (source.get('DJANGO_ENV') or source.get('DRLMS_ENV') or '').strip().lower()
    if app_env in ('prod', 'production'):
        return None

    # Ignore any stray BASE_DIR / '.env' outside Django CLI invocations unless explicitly enabled.
    force_dotenv = (source.get('DRLMS_LOAD_DOTENV') or '').strip().lower() in _VALID_BOOL_TRUE
    if not _is_django_cli_entrypoint(argv) and not force_dotenv:
        return None

    default_env = base_dir / '.env'
    if default_env.is_file():
        load_dotenv(default_env, override=False)
        return default_env
    return None


# Load environment variables cleanly (shell environment always takes precedence)
load_project_env(BASE_DIR)

_DEV_DEFAULT_SECRET_KEY = 'dev-insecure-secret-key-local-only-do-not-use-in-prod'
_DISALLOWED_PROD_SECRET_FRAGMENTS = (
    'insecure-development-secret-key',
    'dev-insecure-secret-key',
    'change-me',
    'replace-with',
    'django-insecure-',
    'secret-key-in-production',
)
_MIN_PROD_SECRET_KEY_LENGTH = 50
_MIN_PROD_SECRET_UNIQUE_CHARS = 5


def _env_bool(name: str, default: bool = False, env=None) -> bool:
    source = os.environ if env is None else env
    raw = source.get(name)
    if raw is None or not str(raw).strip():
        return default
    normalized = str(raw).strip().lower()
    if normalized in _VALID_BOOL_TRUE:
        return True
    if normalized in _VALID_BOOL_FALSE:
        return False
    raise ImproperlyConfigured(f"{name} must be a boolean value, got '{raw}'.")


def _env_int(name: str, default: int = 0, env=None) -> int:
    source = os.environ if env is None else env
    raw = source.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return int(str(raw).strip())
    except ValueError as exc:
        raise ImproperlyConfigured(f'{name} must be an integer value.') from exc


def _env_list(name: str, env=None) -> list[str]:
    source = os.environ if env is None else env
    raw = source.get(name, '')
    return [item.strip() for item in str(raw).split(',') if item.strip()]


def resolve_path_setting(name: str, default: Path, env=None, *, base_dir: Path = BASE_DIR) -> Path:
    """Resolve optional filesystem path setting while preserving BASE_DIR defaults."""
    source = os.environ if env is None else env
    raw = (source.get(name) or '').strip()
    if not raw:
        return default
    candidate = Path(raw).expanduser()
    return candidate if candidate.is_absolute() else (base_dir / candidate)


def resolve_debug(env=None) -> bool:
    """Default DEBUG to False when unset so production fails closed."""
    return _env_bool('DEBUG', default=False, env=env)


def resolve_secret_key(env=None, *, debug: bool, running_tests: bool = False) -> str:
    """Require a high-entropy, non-placeholder SECRET_KEY (>= 50 chars, >= 5 unique) in production."""
    source = os.environ if env is None else env
    raw_key = (source.get('SECRET_KEY') or '').strip()

    if not debug and not running_tests:
        lowered = raw_key.lower()
        if (
            not raw_key
            or len(raw_key) < _MIN_PROD_SECRET_KEY_LENGTH
            or len(set(raw_key)) < _MIN_PROD_SECRET_UNIQUE_CHARS
            or any(fragment in lowered for fragment in _DISALLOWED_PROD_SECRET_FRAGMENTS)
        ):
            raise ImproperlyConfigured(
                'SECRET_KEY must be set to a strong, non-default secret '
                '(>= 50 chars and >= 5 unique characters) when DEBUG=False.'
            )
        return raw_key

    return raw_key or _DEV_DEFAULT_SECRET_KEY


def _is_unsafe_allowed_host(host: str) -> bool:
    return (
        '*' in host
        or host == '.'
        or host.startswith('..')
        or any(ch.isspace() for ch in host)
    )


def resolve_allowed_hosts(env=None, *, debug: bool, running_tests: bool = False) -> list[str]:
    """Require explicit non-wildcard ALLOWED_HOSTS in production and reject unsafe wildcards in tests."""
    hosts = _env_list('ALLOWED_HOSTS', env=env)
    if any(_is_unsafe_allowed_host(host) for host in hosts):
        raise ImproperlyConfigured(
            'ALLOWED_HOSTS cannot contain wildcards ("*", "*.*", ".") or malformed host patterns.'
        )

    if running_tests:
        for test_host in ('testserver', 'localhost', '127.0.0.1'):
            if test_host not in hosts:
                hosts.append(test_host)
        return hosts

    if not debug:
        if not hosts:
            raise ImproperlyConfigured(
                'ALLOWED_HOSTS must list explicit hostnames or IPs when DEBUG=False.'
            )
        return hosts

    return hosts or ['localhost', '127.0.0.1', 'testserver']


def resolve_csrf_trusted_origins(env=None) -> list[str]:
    """Parse and validate comma-separated CSRF_TRUSTED_ORIGINS entries."""
    origins = _env_list('CSRF_TRUSTED_ORIGINS', env=env)
    for origin in origins:
        parsed = urlsplit(origin)
        if (
            parsed.scheme not in ('http', 'https')
            or not parsed.netloc
            or parsed.path
            or parsed.query
            or parsed.fragment
        ):
            raise ImproperlyConfigured(
                f"CSRF_TRUSTED_ORIGINS entry '{origin}' must be a bare http:// or https:// origin."
            )
    return origins


def resolve_security_settings(env=None, *, debug: bool, running_tests: bool = False) -> dict:
    """Compute environment-driven HTTPS, HSTS, proxy, and secure-cookie settings."""
    prod_https_default = (not debug) and (not running_tests)
    raw_hsts_seconds = _env_int(
        'SECURE_HSTS_SECONDS',
        default=(31536000 if prod_https_default else 0),
        env=env,
    )
    if raw_hsts_seconds < 0:
        raise ImproperlyConfigured('SECURE_HSTS_SECONDS must be a non-negative integer.')
    hsts_seconds = 0 if running_tests else raw_hsts_seconds
    use_forwarded_proto = _env_bool('USE_X_FORWARDED_PROTO', default=False, env=env)

    return {
        'SECURE_SSL_REDIRECT': False if running_tests else _env_bool(
            'SECURE_SSL_REDIRECT',
            default=prod_https_default,
            env=env,
        ),
        'SESSION_COOKIE_SECURE': False if running_tests else _env_bool(
            'SESSION_COOKIE_SECURE',
            default=prod_https_default,
            env=env,
        ),
        'CSRF_COOKIE_SECURE': False if running_tests else _env_bool(
            'CSRF_COOKIE_SECURE',
            default=prod_https_default,
            env=env,
        ),
        'SECURE_HSTS_SECONDS': hsts_seconds,
        'SECURE_HSTS_INCLUDE_SUBDOMAINS': False if running_tests else _env_bool(
            'SECURE_HSTS_INCLUDE_SUBDOMAINS',
            default=False,
            env=env,
        ),
        'SECURE_HSTS_PRELOAD': False if running_tests else _env_bool(
            'SECURE_HSTS_PRELOAD',
            default=False,
            env=env,
        ),
        'SECURE_PROXY_SSL_HEADER': (
            ('HTTP_X_FORWARDED_PROTO', 'https') if use_forwarded_proto else None
        ),
        'USE_X_FORWARDED_HOST': _env_bool('USE_X_FORWARDED_HOST', default=False, env=env),
        'SESSION_COOKIE_HTTPONLY': True,
        'SESSION_COOKIE_SAMESITE': 'Lax',
        'CSRF_COOKIE_SAMESITE': 'Lax',
        'SECURE_CONTENT_TYPE_NOSNIFF': True,
        'SECURE_REFERRER_POLICY': 'same-origin',
        'X_FRAME_OPTIONS': 'DENY',
    }


RUNNING_TESTS = is_running_django_tests()

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = resolve_debug()

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = resolve_secret_key(debug=DEBUG, running_tests=RUNNING_TESTS)

ALLOWED_HOSTS = resolve_allowed_hosts(debug=DEBUG, running_tests=RUNNING_TESTS)

CSRF_TRUSTED_ORIGINS = resolve_csrf_trusted_origins()

_SECURITY_CFG = resolve_security_settings(debug=DEBUG, running_tests=RUNNING_TESTS)
SECURE_SSL_REDIRECT = _SECURITY_CFG['SECURE_SSL_REDIRECT']
SESSION_COOKIE_SECURE = _SECURITY_CFG['SESSION_COOKIE_SECURE']
CSRF_COOKIE_SECURE = _SECURITY_CFG['CSRF_COOKIE_SECURE']
SECURE_HSTS_SECONDS = _SECURITY_CFG['SECURE_HSTS_SECONDS']
SECURE_HSTS_INCLUDE_SUBDOMAINS = _SECURITY_CFG['SECURE_HSTS_INCLUDE_SUBDOMAINS']
SECURE_HSTS_PRELOAD = _SECURITY_CFG['SECURE_HSTS_PRELOAD']
SECURE_PROXY_SSL_HEADER = _SECURITY_CFG['SECURE_PROXY_SSL_HEADER']
USE_X_FORWARDED_HOST = _SECURITY_CFG['USE_X_FORWARDED_HOST']
SESSION_COOKIE_HTTPONLY = _SECURITY_CFG['SESSION_COOKIE_HTTPONLY']
SESSION_COOKIE_SAMESITE = _SECURITY_CFG['SESSION_COOKIE_SAMESITE']
CSRF_COOKIE_SAMESITE = _SECURITY_CFG['CSRF_COOKIE_SAMESITE']
SECURE_CONTENT_TYPE_NOSNIFF = _SECURITY_CFG['SECURE_CONTENT_TYPE_NOSNIFF']
SECURE_REFERRER_POLICY = _SECURITY_CFG['SECURE_REFERRER_POLICY']
X_FRAME_OPTIONS = _SECURITY_CFG['X_FRAME_OPTIONS']

# Application definition
INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.postgres',  # PostgreSQL specific features (ExclusionConstraint, BtreeGiST)

    # Third-Party UI & Form Styling
    'crispy_forms',
    'crispy_bootstrap5',

    # Core Domain Applications
    'apps.core.apps.CoreConfig',
    'apps.users.apps.UsersConfig',
    'apps.departments.apps.DepartmentsConfig',
    'apps.inventory.apps.InventoryConfig',
    'apps.requests.apps.RequestsConfig',
    'apps.maintenance.apps.MaintenanceConfig',
    'apps.workstations.apps.WorkstationsConfig',
    'apps.facilities.apps.FacilitiesConfig',
]

# Custom User Model (Must be set before initial migrations)
AUTH_USER_MODEL = 'users.User'

AUTHENTICATION_BACKENDS = [
    'apps.users.backends.UniversityIDBackend',
    'django.contrib.auth.backends.ModelBackend',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'apps.users.middleware.ForcePasswordChangeMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'drlms_project.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'django.template.context_processors.media',
                'apps.core.context_processors.institutional_context',
            ],
        },
    },
]

# Crispy Forms Bootstrap 5 Configuration
CRISPY_ALLOWED_TEMPLATE_PACKS = 'bootstrap5'
CRISPY_TEMPLATE_PACK = 'bootstrap5'

WSGI_APPLICATION = 'drlms_project.wsgi.application'
ASGI_APPLICATION = 'drlms_project.asgi.application'

# Database Configuration (PostgreSQL 16+ as primary; optional SQLite fallback for local test harness)
USE_SQLITE_FALLBACK = _env_bool('USE_SQLITE_FALLBACK', default=False)

if USE_SQLITE_FALLBACK:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'db.sqlite3',
        }
    }
else:
    DATABASES = {
        'default': {
            'ENGINE': os.getenv('DB_ENGINE', 'django.db.backends.postgresql'),
            'NAME': os.getenv('DB_NAME', 'drlms_db'),
            'USER': os.getenv('DB_USER', 'drlms_user'),
            'PASSWORD': os.getenv('DB_PASSWORD', ''),
            'HOST': os.getenv('DB_HOST', 'localhost'),
            'PORT': os.getenv('DB_PORT', '5432'),
            'CONN_MAX_AGE': 600,
        }
    }

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
        'OPTIONS': {'min_length': 8},
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]

# Internationalization
LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'Asia/Kolkata'
USE_I18N = True
USE_TZ = True

# Static files (CSS, JavaScript, Images)
STATIC_URL = '/static/'
STATICFILES_DIRS = [BASE_DIR / 'static']
STATIC_ROOT = resolve_path_setting('STATIC_ROOT', BASE_DIR / 'staticfiles')

# Media files (Equipment photos, documentation, manual uploads)
MEDIA_URL = '/media/'
MEDIA_ROOT = resolve_path_setting('MEDIA_ROOT', BASE_DIR / 'media')

# Authentication Redirections
LOGIN_URL = 'users:login'
LOGIN_REDIRECT_URL = 'dashboard'
LOGOUT_REDIRECT_URL = 'users:login'

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

_VALID_LOG_LEVELS = {'DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'}


def resolve_logging_config(env=None, *, base_dir: Path = BASE_DIR) -> dict:
    """Build structured logging config for console and optional LOG_FILE output without failing on missing dirs."""
    source = os.environ if env is None else env
    raw_level = source.get('DJANGO_LOG_LEVEL')
    if raw_level is None or not str(raw_level).strip():
        log_level = 'INFO'
    else:
        log_level = str(raw_level).strip().upper()
        if log_level not in _VALID_LOG_LEVELS:
            raise ImproperlyConfigured(
                f"DJANGO_LOG_LEVEL must be one of {sorted(_VALID_LOG_LEVELS)}, got '{raw_level}'."
            )
    log_file = (source.get('LOG_FILE') or '').strip()

    handlers = {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'standard',
        },
    }
    active_handlers = ['console']
    if log_file:
        log_path = Path(log_file).expanduser()
        if not log_path.is_absolute():
            log_path = base_dir / log_path
        try:
            if log_path.exists() and log_path.is_dir():
                raise IsADirectoryError(f'{log_path} is a directory')
            log_path.parent.mkdir(parents=True, exist_ok=True)
            check_target = log_path if log_path.exists() else log_path.parent
            if not os.access(check_target, os.W_OK):
                raise PermissionError(f'{check_target} is not writable')
        except OSError as exc:
            warnings.warn(
                f'Falling back to console logging because LOG_FILE ({log_path}) is unusable: {exc}',
                RuntimeWarning,
                stacklevel=2,
            )
        else:
            handlers['file'] = {
                'class': 'logging.handlers.WatchedFileHandler',
                'filename': str(log_path),
                'formatter': 'standard',
            }
            active_handlers.append('file')

    return {
        'version': 1,
        'disable_existing_loggers': False,
        'formatters': {
            'standard': {
                'format': '[%(asctime)s] %(levelname)s %(name)s: %(message)s',
            },
        },
        'handlers': handlers,
        'loggers': {
            'django.request': {
                'handlers': active_handlers,
                'level': 'ERROR',
                'propagate': False,
            },
            'django.security': {
                'handlers': active_handlers,
                'level': 'WARNING',
                'propagate': False,
            },
            'apps': {
                'handlers': active_handlers,
                'level': log_level,
                'propagate': False,
            },
        },
    }


LOGGING = resolve_logging_config()
