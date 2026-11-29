"""Offline writer settings. No HTTP application, financial profile, or keys."""
from .settings import *  # noqa: F403
from .fixture_worker_config import read_fixture_worker_config
from .restricted_profiles import _CUSTOMER, _FORBIDDEN, _OPERATOR


JIREH_FIXTURE_WORKER_CONFIG = read_fixture_worker_config()
JIREH_FIXTURE_WORKER = True
for _name in (*_CUSTOMER, *_OPERATOR, *_FORBIDDEN):
    globals()[_name] = False
JIREH_OPERATOR_PREPARATION_ACCEPTANCE = False
JIREH_RESTRICTED_CONFIG = None
JIREH_FINANCIAL_FIXTURE_SCOPES = ()
JIREH_SYNTHETIC_QUESTIONNAIRE_KEY = None
ROOT_URLCONF = __name__
urlpatterns = ()
WSGI_APPLICATION = None
ASGI_APPLICATION = None
MIDDLEWARE = []
ALLOWED_HOSTS = []
TEMPLATES = []
DATABASE_ROUTERS = []
