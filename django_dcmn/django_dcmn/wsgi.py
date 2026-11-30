"""
WSGI config for django_dcmn project.

It exposes the WSGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.2/howto/deployment/wsgi/
"""

import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'django_dcmn.settings')

django_application = get_wsgi_application()

from django_dcmn.wsgi_guard import GuardedWSGIRequest, guarded_call  # noqa: E402  (after the settings are configured)

django_application.request_class = GuardedWSGIRequest   # a request the caller made unreadable is told apart


def application(environ, start_response):
    """Django's WSGI app; an exception it raises before answering is a JSON 400/500 (django_dcmn.wsgi_guard)."""
    return guarded_call(django_application, environ, start_response)
