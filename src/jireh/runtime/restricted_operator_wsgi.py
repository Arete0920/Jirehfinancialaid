"""Explicit, independently hosted restricted operator WSGI entry."""
import os

from django.core.wsgi import get_wsgi_application

os.environ["DJANGO_SETTINGS_MODULE"] = "jireh.runtime.restricted_operator_settings"
application = get_wsgi_application()
