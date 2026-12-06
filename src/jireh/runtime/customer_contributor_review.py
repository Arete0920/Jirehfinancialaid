"""Explicitly authorized school-only private evidence review adapter."""
from decimal import Decimal
from uuid import UUID, uuid4

from django.http import JsonResponse
from django.shortcuts import redirect
from django.middleware.csrf import get_token
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods

from jireh.financial_aid.contributor_evidence_review import read_private_contributor_review, record_private_contributor_review
from jireh.financial_aid.contributor_financial_evidence import ContributorEvidenceError
from jireh.financial_aid.detailed_financial_profile import GROUPS


@csrf_protect
@require_http_methods(["GET", "POST"])
def contributor_review(request, school_id, academic_year_id, application_id, evidence_id):
    scope = dict(user=request.user, school_id=school_id, academic_year_id=academic_year_id,
                 application_id=application_id, evidence_id=evidence_id)
    if request.GET:
        return JsonResponse({"detail": "Invalid review request."}, status=400)
    if request.method == "GET":
        try:
            return JsonResponse({**read_private_contributor_review(**scope), "csrf_token": get_token(request)})
        except ContributorEvidenceError:
            return JsonResponse({"detail": "Private evidence unavailable."}, status=503)
    fields = request.POST
    if (request.content_type != "application/x-www-form-urlencoded"
            or set(fields) - {"csrfmiddlewaretoken"} != {"action_id", "expected_digest", "outcome", "confirmed"}
            or any(len(fields.getlist(name)) != 1 for name in fields)):
        return JsonResponse({"detail": "Invalid review request."}, status=400)
    try:
        action = UUID(fields["action_id"])
        if str(action) != fields["action_id"]:
            raise ValueError()
    except ValueError:
        return JsonResponse({"detail": "Invalid review request."}, status=400)
    try:
        result = record_private_contributor_review(**scope, action_id=action, expected_digest=fields["expected_digest"],
                                                    outcome=fields["outcome"], confirmed=fields["confirmed"] == "yes")
    except ContributorEvidenceError as error:
        status = 409 if str(error) in ("contributor_review_changed", "contributor_review_conflict") else 400
        return JsonResponse({"detail": "Private evidence review could not be recorded."}, status=status)
    return JsonResponse(result)


@csrf_protect
@require_http_methods(["GET", "POST"])
def contributor_review_page(request, school_id, academic_year_id, application_id, evidence_id):
    """Human-readable, signed school review; retain the existing JSON contract."""
    from .customer_portal import _page

    args = (school_id, academic_year_id, application_id, evidence_id)
    if request.method == "POST":
        result = contributor_review(request, *args)
        if result.status_code != 200:
            return result
        return redirect("jireh_customer_contributor_review_page", *args)
    if request.GET:
        return JsonResponse({"detail": "Invalid review request."}, status=400)
    try:
        evidence = read_private_contributor_review(user=request.user, school_id=school_id,
            academic_year_id=academic_year_id, application_id=application_id, evidence_id=evidence_id)
    except ContributorEvidenceError:
        return JsonResponse({"detail": "Private evidence unavailable."}, status=503)
    groups = []
    for group, title in (("income", "Income"), ("assets", "Assets"), ("debts", "Debts")):
        values = evidence["profile"].get(group, {})
        fields = []
        for name, value in values.items():
            kind, label, *_ = GROUPS[group][1][name]
            display = f"${Decimal(value) / 100:,.2f}" if kind in ("money", "balance") else str(value)
            fields.append((label, display))
        if fields:
            groups.append((title, fields))
    response = _page(request, "private-contributor-review", private_review=evidence,
        private_groups=groups, action_id=uuid4(), school_id=school_id, academic_year_id=academic_year_id,
        application_id=application_id, evidence_id=evidence_id)
    response["Referrer-Policy"] = "same-origin"
    return response
