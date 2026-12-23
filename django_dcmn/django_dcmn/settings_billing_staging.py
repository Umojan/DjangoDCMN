"""Square invoices demo (billing DESIGN §9.6): FakeSquare and DemoCrm, no Zoho, no Square, no email.

Standalone like the hub's quote staging settings: it does not import settings.py, so nothing is read from .env.
First start: `manage.py migrate` and `manage.py createcachetable`.
"""

import os
import secrets
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
RAILWAY_HOST = os.environ.get('RAILWAY_PUBLIC_DOMAIN', '')
if os.environ.get('RAILWAY_ENVIRONMENT_NAME', os.environ.get('RAILWAY_ENVIRONMENT')) not in (None, 'sprint14-staging'):
    raise RuntimeError('Billing staging can run only in the sprint14-staging Railway environment.')

VOLUME = os.environ.get('RAILWAY_VOLUME_MOUNT_PATH')
if os.environ.get('RAILWAY_ENVIRONMENT') and not VOLUME:
    raise RuntimeError('Mount the billing staging volume before starting Django.')
DATA_DIR = Path(VOLUME) if VOLUME else BASE_DIR / 'var' / 'billing-staging'
DATA_DIR.mkdir(parents=True, exist_ok=True)

SECRET_KEY = os.environ.get('BILLING_STAGING_SECRET') or secrets.token_urlsafe(48)
PII_HASH_SALT = SECRET_KEY
DEBUG = False
ALLOWED_HOSTS = ['localhost', '127.0.0.1', 'testserver', *([RAILWAY_HOST] if RAILWAY_HOST else [])]
CSRF_TRUSTED_ORIGINS = [f'https://{RAILWAY_HOST}'] if RAILWAY_HOST else []
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = bool(RAILWAY_HOST)   # plain http on localhost
USE_TZ = True
TIME_ZONE = 'UTC'
LANGUAGE_CODE = 'en-us'
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
AUTHENTICATION_BACKENDS = ['billing.security.LoginLimitBackend', 'django.contrib.auth.backends.ModelBackend']
ROOT_URLCONF = 'django_dcmn.urls'
WSGI_APPLICATION = 'django_dcmn.wsgi.application'

DATABASES = {'default': {
    'ENGINE': 'django.db.backends.sqlite3',
    'NAME': DATA_DIR / 'billing.sqlite3',
    'OPTIONS': {'timeout': 15},
}}
CACHES = {'default': {
    'BACKEND': 'django.core.cache.backends.db.DatabaseCache',
    'LOCATION': 'billing_staging_cache',
}}
CACHES['login'] = CACHES['default']
INSTALLED_APPS = [
    'django.contrib.auth', 'django.contrib.contenttypes', 'django.contrib.sessions', 'django.contrib.messages',
    'django.contrib.admin', 'django.contrib.staticfiles', 'corsheaders', 'rest_framework',
    'orders', 'reviews', 'quotes', 'crm', 'billing', 'booking',
]
MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]
TEMPLATES = [{
    'BACKEND': 'django.template.backends.django.DjangoTemplates',
    'DIRS': [BASE_DIR / 'templates'],
    'APP_DIRS': True,
    'OPTIONS': {'context_processors': [
        'django.template.context_processors.request',
        'django.contrib.auth.context_processors.auth',
        'django.contrib.messages.context_processors.messages',
    ]},
}]
STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
MEDIA_URL = '/media/'
MEDIA_ROOT = DATA_DIR / 'media'
REST_FRAMEWORK = {
    'DEFAULT_PERMISSION_CLASSES': ['rest_framework.permissions.AllowAny'],
    'DEFAULT_THROTTLE_RATES': {
        'applications_burst': '5/min', 'applications_sustained': '20/hour', 'reviews_feedback': '10/hour',
        'quotes_burst': '5/min', 'quotes_sustained': '20/hour', 'crm_key': '120/min', 'crm_panel': '60/min',
        'crm_gmail': '30/min', 'billing_panel': '60/min', 'billing_link': '60/min',
    },
}

# Billing: everything on, against the fakes.
SQUARE_FAKE_ALLOWED = True
BILLING_DEMO_CRM = True
SQUARE_ENVIRONMENT = 'fake'
SQUARE_ACCESS_TOKEN = ''
SQUARE_LOCATION_IDS = ''
SQUARE_WEBHOOK_URL = ''
SQUARE_WEBHOOK_SIGNATURE_KEY = ''
INVOICES_ENABLED = 'on'
INVOICES_MODE = 'live'
INVOICES_TEST_ONLY = 'on'
INVOICES_TEST_EMAILS = 'zz.test@example.com'
INVOICES_SOURCES_ALLOWED = ''
INVOICES_ZOHO_WRITEBACK = 'on'
INVOICES_GMAIL_ENABLED = ''
INVOICES_EMIT_SIGNALS = ''
INVOICES_NOTIFY_EMAILS = ''
BOOKINGS_ENABLED = 'on'
BOOKINGS_TEST_ONLY = 'on'
BOOKINGS_STAFF_EMAILS = 'on'

# Everything else off, every outside credential blank.
QUOTE_V3_ENABLED = False
QUOTE_V3_TEST_ONLY = True
QUOTE_V3_ZOHO_SYNC = False
QUOTE_V3_CONFIRMATION_EMAIL = False
QUOTE_V3_TEST_EMAILS = False
QUOTE_V3_UPLOADS_ENABLED = False
QUOTE_V3_SHADOW_LEGACY = False
QUOTE_AUTO_INTAKE = 'none'
QUOTE_TURNSTILE_REQUIRED = False
QUOTE_TURNSTILE_SECRET_KEY = ''
TURNSTILE_SECRET_KEY = ''
CRM_ENGINE_MODE = 'off'
CRM_GMAIL_ENABLED = False
TRANSLATION_CAPTURE_ENABLED = False
ZOHO_CLIENT_ID = None
ZOHO_CLIENT_SECRET = None
ZOHO_REFRESH_TOKEN = None
ZOHO_WEBHOOK_TOKEN = ''
STRIPE_SECRET_KEY = ''
STRIPE_WEBHOOK_SECRET = ''
STRIPE_SUCCESS_URL = STRIPE_CANCEL_URL = FRONTEND_URL = 'https://example.invalid'
# Links copied in a local demo open on the local server.
BASE_URL = f'https://{RAILWAY_HOST}' if RAILWAY_HOST else os.environ.get('BILLING_STAGING_URL', 'http://localhost:8000')
EMAIL_BACKEND = 'django.core.mail.backends.dummy.EmailBackend'
DEFAULT_FROM_EMAIL = EMAIL_CLIENT_FROM = 'no-reply@example.invalid'
EMAIL_OFFICE_RECEIVER = []
APPLICATIONS_NOTIFY_EMAILS = []
OPS_ALERT_EMAILS = []
CELERY_TASK_ALWAYS_EAGER = True
CELERY_BROKER_URL = 'memory://'
CELERY_RESULT_BACKEND = 'cache+memory://'
CELERY_BEAT_SCHEDULE = {}
