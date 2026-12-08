"""Settings shared by the two explicit, separately hosted restricted surfaces."""
from .restricted_config import URLCONFS


_CUSTOMER = (
    "JIREH_CUSTOMER_CORE_ACCEPTANCE", "JIREH_CUSTOMER_PORTAL_ACCEPTANCE",
    "JIREH_CUSTOMER_FINANCIAL_ACCEPTANCE", "JIREH_CUSTOMER_FAMILY_SESSION_ACCEPTANCE",
    "JIREH_CUSTOMER_ONBOARDING_ACCEPTANCE", "JIREH_CUSTOMER_DIRECTOR_SESSION_ACCEPTANCE",
    "JIREH_DIRECTOR_WEBAUTHN_ACCEPTANCE", "JIREH_SYNTHETIC_QUESTIONNAIRE_STORAGE",
    "JIREH_SYNTHETIC_DOCUMENTS_ONLY", "JIREH_SYNTHETIC_APPLICATION_REVIEW",
    "JIREH_SYNTHETIC_FINAL_SUBMISSION_ACCEPTANCE", "JIREH_SYNTHETIC_SETTLEMENT_ACCEPTANCE",
    "JIREH_SYNTHETIC_AMENDMENT_ACCEPTANCE", "JIREH_SYNTHETIC_SUBMITTED_AID_ACCEPTANCE",
    "JIREH_SYNTHETIC_DETAILED_POLICY_ACCEPTANCE", "JIREH_SYNTHETIC_GEOGRAPHIC_POLICY_ACCEPTANCE",
    "JIREH_SYNTHETIC_DETAILED_SUBMISSION_ACCEPTANCE",
)
_OPERATOR = (
    "JIREH_OPERATOR_PORTAL_ACCEPTANCE", "JIREH_OPERATOR_WEBAUTHN_CHALLENGES_ENABLED",
    "JIREH_SYNTHETIC_SETUP_INTENT_ONLY", "JIREH_SYNTHETIC_PREPARATION_JOB_ONLY",
    "JIREH_SYNTHETIC_PROVISIONING_ONLY", "JIREH_SCHOOL_SETUP_ACTION_MFA_ENABLED",
    "JIREH_OPERATOR_ACTION_MFA_ENABLED",
)
_FORBIDDEN = (
    "JIREH_CUSTOMER_EXTERNAL_IDENTITY_ACCEPTANCE", "JIREH_CUSTOMER_WORKSPACE_ACCEPTANCE",
    "JIREH_SYNTHETIC_SUBMISSION_ONLY", "JIREH_FIRST_DIRECTOR_BOOTSTRAP_ENABLED",
    "JIREH_OPERATOR_CREDENTIAL_RECOVERY_ENABLED", "JIREH_EMAIL_DELIVERY_ENABLED",
)


def profile_settings(config):
    """Configure existing adapters; actual-role admission remains mandatory."""
    values = {name: False for name in (*_CUSTOMER, *_OPERATOR, *_FORBIDDEN)}
    values.update({
        "JIREH_RESTRICTED_CONFIG": config,
        "JIREH_DURABLE_SYNTHETIC_SCOPE": config.durable_scope,
        "ROOT_URLCONF": URLCONFS[config.surface],
        "WSGI_APPLICATION": "jireh.runtime.restricted_wsgi.application" if config.surface == "customer"
                            else "jireh.runtime.restricted_operator_wsgi.application",
        "ASGI_APPLICATION": None,
        "MIDDLEWARE": [
            "django.middleware.security.SecurityMiddleware",
            "jireh.runtime.telemetry.RuntimeRequestCorrelationMiddleware",
            "jireh.runtime.restricted_admission.RestrictedAdmissionMiddleware",
            "django.contrib.sessions.middleware.SessionMiddleware",
            "django.middleware.common.CommonMiddleware",
            "django.middleware.csrf.CsrfViewMiddleware",
            "django.contrib.auth.middleware.AuthenticationMiddleware",
        ],
        "TEMPLATES": [{"BACKEND": "django.template.backends.django.DjangoTemplates", "APP_DIRS": True}],
        "SESSION_ENGINE": "jireh.runtime.restricted_" + config.surface + "_sessions",
        "SESSION_COOKIE_NAME": "__Host-jireh_" + config.surface,
        "SESSION_COOKIE_DOMAIN": None,
        "SESSION_COOKIE_PATH": "/",
        "SESSION_COOKIE_AGE": 900,
        "SESSION_SAVE_EVERY_REQUEST": False,
        "CSRF_COOKIE_NAME": "__Host-jireh_csrf_" + config.surface,
        "CSRF_COOKIE_DOMAIN": None,
        "CSRF_COOKIE_PATH": "/",
        "CSRF_TRUSTED_ORIGINS": [],
        "USE_X_FORWARDED_HOST": False,
        "SECURE_PROXY_SSL_HEADER": None,
        "DATABASE_ROUTERS": [],
        "AUTHENTICATION_BACKENDS": ["django.contrib.auth.backends.ModelBackend"],
        "JIREH_OPERATOR_PREPARATION_ACCEPTANCE": False,
        "JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE": False,
        "JIREH_SYNTHETIC_TAX_WAGE_PACK": None,
        "JIREH_SYNTHETIC_CONTRIBUTOR_ACCEPTANCE": False,
        "JIREH_SYNTHETIC_CONTRIBUTOR_COLLECTION_ACCEPTANCE": False,
        "JIREH_SYNTHETIC_GEOGRAPHIC_AWARD_ACCEPTANCE": False,
        "JIREH_SYNTHETIC_DETAILED_CORRECTION_ACCEPTANCE": False,
        "JIREH_SYNTHETIC_CONTRIBUTOR_GRANTS": (),
    })
    enabled = _CUSTOMER if config.surface == "customer" else _OPERATOR
    values.update({name: True for name in enabled})
    if config.surface == "customer":
        values.update({
            "JIREH_FINANCIAL_FIXTURE_SCOPES": config.fixture_scopes,
            "JIREH_SYNTHETIC_QUESTIONNAIRE_KEY": config.questionnaire_key,
            "JIREH_DIRECTOR_WEBAUTHN_RP_ID": config.rp_id,
        })
        from django.apps import apps

        if apps.models_ready:
            from .restricted_fixtures import fixture_settings

            values.update(fixture_settings(config))
    else:
        values.update({
            "JIREH_BOOTSTRAP_OPERATOR_IDS": config.operator_ids,
            "JIREH_OPERATOR_PORTAL_RP_ID": config.rp_id,
            "JIREH_OPERATOR_PREPARATION_ACCEPTANCE": config.preparation is not None,
            "JIREH_OPERATOR_PREPARATION_FIXTURE": config.preparation,
        })
    return values
