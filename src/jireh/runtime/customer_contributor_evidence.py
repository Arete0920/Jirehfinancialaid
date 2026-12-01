"""Private JSON collection adapter for the disposable contributor acceptance profile."""
import json
from uuid import UUID

from django.core.exceptions import RequestDataTooBig
from django.db import transaction
from django.http import JsonResponse
from django.middleware.csrf import get_token
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods

from jireh.financial_aid.contributor_evidence_storage import (
    read_private_contributor_evidence, save_private_contributor_evidence,
)
from jireh.financial_aid.contributor_financial_evidence import ContributorEvidenceError
from jireh.financial_aid.submission_contract import (
    ACCURACY_SHA256, ACCURACY_VERSION, USE_CONSENT_SHA256, USE_CONSENT_VERSION, SubmissionContractError,
)
from jireh.schools.workspace_consent import ACCURACY_CLAUSE, USE_CLAUSE, _require_clause_integrity
from .customer_contributor_sessions import require_contributor_session

_MAX_REQUEST_BYTES = 65536
_FIELDS = frozenset({"action_id", "expected_revision", "profile", "use_affirmed", "use_version",
                     "accuracy_affirmed", "accuracy_version", "exclusively_attributable"})
_CONFLICTS = frozenset({"contributor_action_conflict", "contributor_revision_changed"})


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(_value):
    raise ValueError("non-finite JSON constant")


def _parse_evidence(request):
    if request.content_type != "application/json":
        raise ValueError("invalid content type")
    length = request.META.get("CONTENT_LENGTH")
    if length and not 0 <= int(length) <= _MAX_REQUEST_BYTES:
        raise ValueError("invalid request length")
    body = request.body
    if len(body) > _MAX_REQUEST_BYTES:
        raise ValueError("invalid request length")
    values = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    if type(values) is not dict or set(values) != _FIELDS or type(values["action_id"]) is not str:
        raise ValueError("invalid request fields")
    identifier = UUID(values["action_id"])
    if not identifier.int or str(identifier) != values["action_id"]:
        raise ValueError("invalid action identifier")
    values["action_id"] = identifier
    return values


@csrf_protect
@require_http_methods(["GET", "POST"])
@transaction.atomic
def contributor_evidence(request, grant_id):
    """Scope every read/write to the same authenticated contributor grant.

    No household evidence, other contributor details, or assessment totals are
    returned. The private record remains subject to the unresolved-evidence hold.
    """
    require_contributor_session(request, grant_id)
    try:
        _require_clause_integrity()
    except SubmissionContractError:
        return JsonResponse({"detail": "Service unavailable."}, status=503)
    scope = {"user": request.user, "grant_id": grant_id}
    if request.method == "GET":
        try:
            evidence = read_private_contributor_evidence(**scope)
        except ContributorEvidenceError:
            return JsonResponse({"detail": "Service unavailable."}, status=503)
        return JsonResponse({**evidence, "csrf_token": get_token(request), "fictional_only": True,
            "use_version": USE_CONSENT_VERSION, "use_sha256": USE_CONSENT_SHA256, "use_clause": USE_CLAUSE,
            "accuracy_version": ACCURACY_VERSION, "accuracy_sha256": ACCURACY_SHA256,
            "accuracy_clause": ACCURACY_CLAUSE})
    try:
        values = _parse_evidence(request)
    except (ValueError, TypeError, RecursionError, RequestDataTooBig):
        return JsonResponse({"detail": "Invalid private evidence request."}, status=400)
    try:
        evidence = save_private_contributor_evidence(**scope, **values)
    except ContributorEvidenceError as error:
        if str(error) in _CONFLICTS:
            return JsonResponse({"detail": "Private evidence changed. Reload before saving."}, status=409)
        return JsonResponse({"detail": "Invalid private evidence or affirmation."}, status=400)
    return JsonResponse(evidence)
