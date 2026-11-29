"""Explicit restricted customer WSGI entry; never use a caller's test settings."""
import os

from django.core.wsgi import get_wsgi_application

os.environ["DJANGO_SETTINGS_MODULE"] = "jireh.runtime.restricted_settings"
application = get_wsgi_application()
