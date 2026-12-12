import os
from pathlib import Path

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

# Quick-start development settings - unsuitable for production
SECRET_KEY = os.getenv('DJANGO_SECRET_KEY', 'django-insecure-smart-attendance-system-key-2026')

DEBUG = os.getenv('DEBUG', 'False').lower() in ('true', '1', 't')

allowed_hosts_raw = os.getenv('ALLOWED_HOSTS')
if allowed_hosts_raw:
    ALLOWED_HOSTS = [h.strip() for h in allowed_hosts_raw.split(',') if h.strip()]
else:
    ALLOWED_HOSTS = ['*']

# Application definition
INSTALLED_APPS = [
    'daphne',
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',

    # Third party apps
    'rest_framework',
    'rest_framework.authtoken',
    'corsheaders',
    'channels',

    # Local apps
    'core.apps.CoreConfig',
]

MIDDLEWARE = [
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

try:
    import whitenoise
    MIDDLEWARE.insert(2, 'whitenoise.middleware.WhiteNoiseMiddleware')
except ImportError:
    pass

ROOT_URLCONF = 'smart_attendance.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'smart_attendance.wsgi.application'
ASGI_APPLICATION = 'smart_attendance.asgi.application'

CHANNEL_LAYERS = {
    'default': {
        'BACKEND': 'channels.layers.InMemoryChannelLayer',
    },
}

import dj_database_url
from dotenv import load_dotenv
from urllib.parse import urlparse, urlunparse

# Load environment variables from .env
load_dotenv(BASE_DIR / '.env')

# Database configuration: PostgreSQL or SQLite
DATABASE_URL = os.getenv('DATABASE_URL')
USE_SQLITE = os.getenv('USE_SQLITE', 'True').lower() in ('true', '1', 't')

if DATABASE_URL and not USE_SQLITE:
    parsed_db = urlparse(DATABASE_URL)
    if (
        parsed_db.hostname
        and 'pooler.supabase.com' in parsed_db.hostname
        and parsed_db.port == 5432
        and os.getenv('DB_KEEP_SESSION_POOLER', 'False').lower() not in ('true', '1', 't')
    ):
        new_netloc = parsed_db.netloc.rsplit(':5432', 1)[0] + ':6543'
        DATABASE_URL = urlunparse(parsed_db._replace(netloc=new_netloc))
        os.environ['DATABASE_URL'] = DATABASE_URL
    is_tx_pooler = (':6543' in DATABASE_URL) or (
        os.getenv('DB_TRANSACTION_POOLER', 'False').lower() in ('true', '1', 't')
    )
    # Behind Supabase PgBouncer/pooler with Daphne multi-threaded ASGI workers,
    # holding persistent DB connections (conn_max_age=600) quickly hits max pool_size=15.
    default_conn_max_age = '0' if ('pooler.supabase.com' in DATABASE_URL or is_tx_pooler) else '60'
    conn_max_age = int(os.getenv('DB_CONN_MAX_AGE', default_conn_max_age))
    DATABASES = {
        'default': dj_database_url.parse(
            DATABASE_URL,
            conn_max_age=conn_max_age,
            conn_health_checks=conn_max_age > 0,
            disable_server_side_cursors=is_tx_pooler,
            ssl_require=os.getenv('DB_SSL_REQUIRE', 'True').lower() in ('true', '1', 't'),
        )
    }
    DATABASES['default'].setdefault('OPTIONS', {})['connect_timeout'] = 10
else:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'db.sqlite3',
        }
    }



AUTH_USER_MODEL = 'core.CustomUser'

# Password validation - relaxed for development so you can set any custom password of your choice
AUTH_PASSWORD_VALIDATORS = []

LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'UTC'
USE_I18N = True
USE_TZ = True

STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'

MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'

# Private Supabase Storage (used automatically in production or when USE_SUPABASE_STORAGE=True)
SUPABASE_URL = os.getenv('SUPABASE_URL', '').rstrip('/')
SUPABASE_SERVICE_ROLE_KEY = os.getenv('SUPABASE_SERVICE_ROLE_KEY', '')
SUPABASE_STORAGE_BUCKET = os.getenv('SUPABASE_STORAGE_BUCKET', 'student-profiles')
SUPABASE_SIGNED_URL_TTL = int(os.getenv('SUPABASE_SIGNED_URL_TTL', '3600'))
USE_SUPABASE_STORAGE = os.getenv(
    'USE_SUPABASE_STORAGE',
    'False' if USE_SQLITE else 'True',
).lower() in ('true', '1', 't')

import sys
_default_storage_backend = (
    'core.supabase_storage.SupabasePrivateStorage'
    if (USE_SUPABASE_STORAGE and SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY and 'test' not in sys.argv)
    else 'django.core.files.storage.FileSystemStorage'
)
_static_storage_backend = (
    'whitenoise.storage.CompressedManifestStaticFilesStorage'
    if 'whitenoise.middleware.WhiteNoiseMiddleware' in MIDDLEWARE
    else 'django.contrib.staticfiles.storage.StaticFilesStorage'
)
STORAGES = {
    'default': {
        'BACKEND': _default_storage_backend,
    },
    'staticfiles': {
        'BACKEND': _static_storage_backend,
    },
}

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# REST Framework settings
REST_FRAMEWORK = {
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.IsAuthenticated',
    ],
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'rest_framework.authentication.TokenAuthentication',
        'rest_framework.authentication.SessionAuthentication',
    ],
    'DEFAULT_THROTTLE_CLASSES': [
        'rest_framework.throttling.AnonRateThrottle',
    ],
    'DEFAULT_THROTTLE_RATES': {
        'anon': '60/minute',
        'login': '5/minute',
        'biometric_kiosk': '45/minute',
    },
}

# CORS settings
CORS_ALLOW_ALL_ORIGINS = True

# CSRF Trusted Origins for public tunnels, Render cloud host, and mobile access
CSRF_TRUSTED_ORIGINS = [
    'https://*.onrender.com',
    'https://*.ngrok-free.dev',
    'https://*.ngrok-free.app',
    'https://*.trycloudflare.com',
    'http://localhost:8000',
    'http://127.0.0.1:8000',
]

RENDER_EXTERNAL_HOSTNAME = os.environ.get('RENDER_EXTERNAL_HOSTNAME')
if RENDER_EXTERNAL_HOSTNAME:
    ALLOWED_HOSTS.append(RENDER_EXTERNAL_HOSTNAME)
    CSRF_TRUSTED_ORIGINS.append(f'https://{RENDER_EXTERNAL_HOSTNAME}')


