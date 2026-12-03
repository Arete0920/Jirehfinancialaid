"""Local synthetic-only page and authenticated demo routing metadata."""

import secrets

from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .demo_seed import (
    DEMO_PASSWORD,
    DEMO_PARENT,
    DEMO_DIRECTOR_A,
    DEMO_DIRECTOR_B,
    DEMO_OPERATOR,
    DEMO_SCHOOL_A_CODE,
    DEMO_SCHOOL_B_CODE,
)
from .models import AcademicYear, Household, School


@never_cache
@require_GET
def demo_page(request):
    nonce = secrets.token_urlsafe(16)
    response = render(
        request,
        "jireh/demo_page.html",
        {"demo_password": DEMO_PASSWORD, "csp_nonce": nonce},
    )
    response["Content-Security-Policy"] = (
        f"default-src 'none'; style-src 'nonce-{nonce}'; "
        f"script-src 'nonce-{nonce}'; connect-src 'self'; img-src 'self' data:; "
        "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["X-Frame-Options"] = "DENY"
    return response

@never_cache
@require_GET
def demo_config(request):
    if not request.user.is_authenticated:
        return JsonResponse({"detail": "Forbidden."}, status=403)
    if request.user.username not in (DEMO_PARENT, DEMO_DIRECTOR_A, DEMO_DIRECTOR_B, DEMO_OPERATOR):
        return JsonResponse({"detail": "Forbidden."}, status=403)

    a = School.objects.get(code=DEMO_SCHOOL_A_CODE)
    b = School.objects.get(code=DEMO_SCHOOL_B_CODE)
    ya = AcademicYear.objects.get(school=a, name="2026-27")
    yb = AcademicYear.objects.get(school=b, name="2026-27")
    ha = Household.objects.get(school=a, name="Bennett Family")
    hb = Household.objects.get(school=b, name="Unrelated Family")
    return JsonResponse(
        {
            "persona": request.user.username,
            "school_a": {
                "id": str(a.pk),
                "year_id": str(ya.pk),
                "household_id": str(ha.pk),
                "name": a.name,
            },
            "school_b": {
                "id": str(b.pk),
                "year_id": str(yb.pk),
                "household_id": str(hb.pk),
                "name": b.name,
            },
        }
    )
