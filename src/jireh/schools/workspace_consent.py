"""Authenticated fixture-only consent and unpaid readiness controls."""
from hashlib import sha256
from uuid import UUID, uuid4

from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import redirect
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_POST

from jireh.financial_aid.models import SYNTHETIC_REVIEW_VERSION, SyntheticPendingPayment, SyntheticPrepaymentHandoff
from jireh.financial_aid.submission_contract import (
    ACCURACY_SHA256, ACCURACY_VERSION, USE_CONSENT_SHA256, USE_CONSENT_VERSION, SubmissionContractError,
)
from jireh.financial_aid.synthetic_application_review import FictionalReviewError
from jireh.financial_aid.synthetic_consent import (
    _current_collection, _locked_scope, current_review_receipt,
    record_collection_consent, record_review_consent, withdraw_consent,
)
from jireh.financial_aid.synthetic_pending_payment import prepare_pending_payment, withdraw_pending_payment
from jireh.financial_aid.document_lifecycle import DocumentLifecycleError
from jireh.financial_aid.questionnaire_validation import QuestionnaireValidationError
from jireh.financial_aid.synthetic_document_views import PrivateDocumentStorageError

# Exact proposed clauses, explicitly displayed as a fictional rehearsal. They
# are not a published privacy notice or permission to process real information.
USE_CLAUSE = (
    "I confirm that I am authorized to provide the information and documents for this household’s application. "
    "I authorize the school named on this application and Jireh, acting on the school’s behalf, to use the "
    "information and documents to review this financial aid application for the academic year shown and "
    "administer any resulting aid, as described in the linked privacy notice. I understand that the $55 "
    "application fee covers all children in this household’s application to this school for this academic year. "
    "Award decisions follow the school’s financial aid review."
)
ACCURACY_CLAUSE = "I have reviewed this application and attest that the information is accurate to the best of my knowledge."


def _require_clause_integrity():
    if (sha256(USE_CLAUSE.encode()).hexdigest() != USE_CONSENT_SHA256
            or sha256(ACCURACY_CLAUSE.encode()).hexdigest() != ACCURACY_SHA256):
        raise SubmissionContractError("consent_clause_integrity_invalid")


@transaction.atomic
def consent_context(*, review=None, **scope):
    """Read metadata only. Review callers retain the same school/draft lock."""
    _require_clause_integrity()
    draft, grant = _locked_scope(**scope)
    collection = _current_collection(draft, grant)
    context = {
        "collection": collection, "action_id": uuid4(), "use_version": USE_CONSENT_VERSION,
        "accuracy_version": ACCURACY_VERSION, "use_clause": USE_CLAUSE, "accuracy_clause": ACCURACY_CLAUSE,
    }
    if review is None or collection is None:
        return context
    confirmation = review["confirmation"]
    receipt = current_review_receipt(draft, confirmation)
    context["review_receipt"] = receipt
    if receipt is not None:
        handoff = SyntheticPrepaymentHandoff.objects.filter(confirmation=confirmation).first()
        if handoff is not None:
            attempt = SyntheticPendingPayment.objects.filter(handoff=handoff).first()
            context.update(handoff_id=handoff.pk, pending_attempt_id=attempt.pk if attempt else None, pending_current=bool(
                attempt and attempt.invalidated_at is None and attempt.consent_receipt_id == receipt.pk
            ), pending_unavailable=bool(attempt and (attempt.invalidated_at is not None
                                                    or attempt.consent_receipt_id != receipt.pk)))
    return context


def _uuid(value):
    parsed = UUID(value)
    if parsed.int == 0 or str(parsed) != value:
        raise ValueError("invalid_identifier")
    return parsed


_ACTION_FIELDS = {
    "collection": {"action_id", "use_version", "use_affirmed"},
    "review": {"action_id", "collection_id", "state_digest", "use_version", "use_affirmed",
               "accuracy_version", "accuracy_affirmed"},
    "withdraw_collection": {"receipt_id", "confirmed"},
    "withdraw_review": {"receipt_id", "confirmed"},
    "prepare": {"handoff_id", "confirmed"},
    "withdraw_attempt": {"attempt_id", "confirmed"},
}


@csrf_protect
@require_POST
def workspace_consent(request, school_id, household_id, academic_year_id):
    fields = request.POST
    action = fields.get("action")
    if (request.GET or request.content_type != "application/x-www-form-urlencoded"
            or action not in _ACTION_FIELDS
            or set(fields) - {"csrfmiddlewaretoken"} != _ACTION_FIELDS[action] | {"action"}
            or any(len(fields.getlist(name)) != 1 for name in fields)):
        return HttpResponse("Explicit fictional consent action required.", status=400)
    scope = dict(user=request.user, school_id=school_id, household_id=household_id,
                 academic_year_id=academic_year_id)
    try:
        _require_clause_integrity()
        if action == "collection":
            record_collection_consent(**scope, action_id=_uuid(fields["action_id"]),
                                      use_version=fields["use_version"], use_affirmed=fields["use_affirmed"] == "yes")
        elif action == "review":
            record_review_consent(**scope, action_id=_uuid(fields["action_id"]),
                                  collection_id=_uuid(fields["collection_id"]), expected_digest=fields["state_digest"],
                                  use_version=fields["use_version"], use_affirmed=fields["use_affirmed"] == "yes",
                                  accuracy_version=fields["accuracy_version"], accuracy_affirmed=fields["accuracy_affirmed"] == "yes")
        elif fields["confirmed"] != "yes":
            return HttpResponse("Explicit confirmation required.", status=400)
        elif action == "prepare":
            prepare_pending_payment(**scope, handoff_id=_uuid(fields["handoff_id"]),
                                    disclosure_version=SYNTHETIC_REVIEW_VERSION)
        elif action == "withdraw_attempt":
            withdraw_pending_payment(**scope, attempt_id=_uuid(fields["attempt_id"]))
        else:
            withdraw_consent(**scope, receipt_id=_uuid(fields["receipt_id"]))
    except (SubmissionContractError, FictionalReviewError, QuestionnaireValidationError,
            DocumentLifecycleError, PrivateDocumentStorageError, OSError):
        return HttpResponse("Fictional consent or payment readiness changed. Return to the application and review the current information.", status=409)
    except ValueError:
        return HttpResponse("Invalid fictional consent action.", status=400)
    route = "jireh_workspace_family" if action in ("collection", "withdraw_collection") else "jireh_workspace_review"
    return redirect(route, school_id, household_id, academic_year_id)
