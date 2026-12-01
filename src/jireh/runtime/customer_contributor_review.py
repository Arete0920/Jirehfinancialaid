"""Explicitly authorized school-only private evidence review adapter."""
from uuid import UUID

from django.http import JsonResponse
from django.middleware.csrf import get_token
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods

from jireh.financial_aid.contributor_evidence_review import read_private_contributor_review, record_private_contributor_review
from jireh.financial_aid.contributor_financial_evidence import ContributorEvidenceError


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
