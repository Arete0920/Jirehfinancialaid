"""Offline inactive provisioning only; no HTTP application or enrollment."""
from .settings import *  # noqa: F403
from .provisioner_config import read_provisioner_config
from .restricted_profiles import _CUSTOMER, _OPERATOR, _FORBIDDEN


JIREH_PROVISIONER_CONFIG = read_provisioner_config()
JIREH_OFFLINE_PROVISIONER = True
for _name in (*_CUSTOMER, *_OPERATOR, *_FORBIDDEN):
    globals()[_name] = False
JIREH_OPERATOR_WEBAUTHN_CHALLENGES_ENABLED = True
JIREH_OPERATOR_ACTION_MFA_ENABLED = True
JIREH_SCHOOL_SETUP_ACTION_MFA_ENABLED = True
JIREH_BOOTSTRAP_OPERATOR_IDS = tuple(actor.user_id for actor in JIREH_PROVISIONER_CONFIG.actors)
JIREH_OPERATOR_PREPARATION_ACCEPTANCE = False
JIREH_RESTRICTED_CONFIG = None
JIREH_FIXTURE_WORKER = False
JIREH_FIXTURE_WORKER_CONFIG = None
JIREH_FINANCIAL_FIXTURE_SCOPES = ()
JIREH_SYNTHETIC_QUESTIONNAIRE_KEY = None
ROOT_URLCONF = __name__
urlpatterns = ()
WSGI_APPLICATION = None
ASGI_APPLICATION = None
MIDDLEWARE = []
DATABASE_ROUTERS = []
ALLOWED_HOSTS = []
TEMPLATES = []
