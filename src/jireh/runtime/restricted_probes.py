"""Sanitized actual-dependency probes for the restricted fictional profiles."""
from django.conf import settings
from django.http import JsonResponse
from django.urls import path
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from .restricted_admission import restricted_readiness, unavailable_response
from .urls import liveness


@never_cache
@require_safe
def readiness(_request):
    if not restricted_readiness(settings.JIREH_RESTRICTED_CONFIG.surface).ready:
        return unavailable_response()
    return JsonResponse({"status": "ready"})


urlpatterns = [
    path("healthz/", liveness, name="jireh_health"),
    path("readyz/", readiness, name="jireh_restricted_readiness"),
]
