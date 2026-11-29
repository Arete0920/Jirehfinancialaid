"""Disposable family review page using saved, independently scoped records."""
import hmac
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.http import Http404, HttpResponse
from django.shortcuts import redirect
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie
from django.views.decorators.http import require_POST, require_http_methods

from jireh.financial_aid.document_lifecycle import DocumentLifecycleError
from jireh.financial_aid.household_declarations import household_declaration_rows
from jireh.financial_aid.models import (
    AidApplication, SYNTHETIC_HANDOFF_NOTICE_VERSION, SyntheticAidSubmission, SyntheticPrepaymentHandoff,
)
from jireh.financial_aid.questionnaire_validation import QuestionnaireValidationError
from jireh.financial_aid.services import _require_existing_application
from jireh.financial_aid.submission_contract import SubmissionContractError
from jireh.financial_aid.synthetic_document_views import PrivateDocumentStorageError
from jireh.financial_aid.synthetic_submission import record_synthetic_demo_submission
from jireh.runtime.customer_financial_policy import financial_scope_allowed
from .customer_workspace import _page
from .fictional_need_decisions import fixture_matches
from .workspace_contributor_exception import contributor_review_pending


@ensure_csrf_cookie
@csrf_protect
@require_http_methods(["GET", "HEAD", "POST"])
@transaction.atomic
def workspace_review(request, school_id, household_id, academic_year_id):
    # Keep the optional crypto dependency out of the basic workspace imports.
    try:
        from jireh.financial_aid.synthetic_application_review import (
            FictionalReviewError, confirm_fictional_application_review,
            read_fictional_application_review,
        )
        from jireh.financial_aid.synthetic_submission_preflight import (
            _submission_preflight_from_review,
        )
    except ImportError:
        return HttpResponse("Fictional review unavailable.", status=503)
    scope = dict(user=request.user, school_id=school_id, household_id=household_id,
                 academic_year_id=academic_year_id,
                 key=getattr(settings, "JIREH_SYNTHETIC_QUESTIONNAIRE_KEY", None))
    if request.GET:
        return HttpResponse("Query parameters not accepted.", status=400)
    family_scope = {name: value for name, value in scope.items() if name != "key"}
    application = _require_existing_application(**family_scope)
    if application.status == AidApplication.STATUS_SUBMITTED:
        if request.method == "POST":
            return HttpResponse("Submitted applications are read-only.", status=409)
        from jireh.financial_aid.synthetic_application_review import _money
        from jireh.financial_aid.synthetic_amendments import read_effective_family_submission
        from jireh.financial_aid.synthetic_final_submission import receipt_metadata
        from .workspace_amendments import _proposal_sections

        try:
            evidence = read_effective_family_submission(**family_scope, key=scope["key"])
            snapshot = evidence["original_submission"]
        except (SubmissionContractError, QuestionnaireValidationError):
            return HttpResponse("Submitted record unavailable.", status=503)
        return _page(
            request, "review", household=application.household, year=application.academic_year,
            submitted=True, submission_receipt=receipt_metadata(snapshot),
            effective_version=evidence["version"], submission_withdrawn=evidence["withdrawn"],
            review={"revision": snapshot.questionnaire_revision, "children": evidence["children"],
                    "sections": _proposal_sections(evidence["answers"], application), "documents": evidence["documents"],
                    "household_members": household_declaration_rows(evidence["answers"]),
                    "school_questions": evidence["school_questions"], "fee": _money(snapshot.settlement.amount_cents)},
        )
    try:
        if request.method == "POST":
            if (request.content_type != "application/x-www-form-urlencoded"
                    or set(request.POST) - {"csrfmiddlewaretoken", "state_digest", "reviewed"}
                    or len(request.POST.getlist("state_digest")) != 1
                    or request.POST.getlist("reviewed") != ["yes"]):
                return HttpResponse("Explicit fictional review required.", status=400)
            confirm_fictional_application_review(
                **scope, expected_digest=request.POST["state_digest"], reviewed=True,
            )
            return redirect("jireh_workspace_review", school_id, household_id, academic_year_id)
        state = read_fictional_application_review(**scope)
        preflight = _submission_preflight_from_review(state)
    except FictionalReviewError as exc:
        if str(exc) == "review_state_changed":
            return HttpResponse("Saved draft changed. Reload and review again.", status=409)
        if str(exc) in ("review_incomplete", "review_confirmation_required"):
            return HttpResponse("Fictional review requirements not satisfied.", status=400)
        return HttpResponse("Fictional review unavailable.", status=503)
    except (QuestionnaireValidationError, DocumentLifecycleError, PrivateDocumentStorageError, OSError):
        return HttpResponse("Fictional review unavailable.", status=503)
    draft = state["draft"]
    rehearsal_receipt = None
    if fixture_matches(school_id, academic_year_id, household_id):
        rehearsal_receipt = {
            "recorded": SyntheticAidSubmission.objects.filter(application=draft).exists(),
            "available": bool(state["confirmation"]) and not state["reasons"]
                         and not contributor_review_pending(draft.pk),
        }
    handoff = None
    consent = None
    final_submission = None
    if financial_scope_allowed(school_id, household_id, academic_year_id):
        from .workspace_consent import consent_context
        from jireh.financial_aid.synthetic_final_submission import final_submission_context

        consent = consent_context(review=state, **{name: value for name, value in scope.items() if name != "key"})
        available = (
            state["confirmation"] is not None and preflight.contributor_review_status != "pending"
        )
        handoff = {
            "notice_version": SYNTHETIC_HANDOFF_NOTICE_VERSION,
            "available": available,
            "current": available and SyntheticPrepaymentHandoff.objects.filter(
                confirmation=state["confirmation"],
            ).exists(),
        }
        try:
            final_submission = final_submission_context(expected_digest=state["digest"], **family_scope)
        except SubmissionContractError:
            final_submission = {"ready": False, "unavailable": True}
        except (FictionalReviewError, QuestionnaireValidationError, DocumentLifecycleError,
                PrivateDocumentStorageError, OSError):
            return HttpResponse("Fictional review unavailable.", status=503)
    response = _page(request, "review", household=draft.household,
                     year=draft.academic_year, review=state,
                     submission_preflight=preflight, rehearsal_receipt=rehearsal_receipt, handoff=handoff,
                     consent=consent, final_submission=final_submission)
    response["Referrer-Policy"] = "same-origin"
    return response


@require_POST
@csrf_protect
def workspace_final_submission(request, school_id, household_id, academic_year_id):
    """Explicit fixture-only submission; settlement is never entered by a browser."""
    from jireh.financial_aid.synthetic_application_review import FictionalReviewError
    from jireh.financial_aid.synthetic_final_submission import submit_fictional_application

    fields = request.POST
    if (request.GET or request.content_type != "application/x-www-form-urlencoded"
            or set(fields) - {"csrfmiddlewaretoken"} != {"action_id", "state_digest", "confirmed"}
            or any(len(fields.getlist(name)) != 1 for name in fields)
            or fields.get("confirmed") != "yes"):
        return HttpResponse("Explicit fictional submission required.", status=400)
    try:
        action_id = UUID(fields["action_id"])
        if not action_id.int or str(action_id) != fields["action_id"]:
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        return HttpResponse("Invalid submission action.", status=400)
    try:
        submit_fictional_application(
            user=request.user, school_id=school_id, household_id=household_id,
            academic_year_id=academic_year_id, action_id=action_id,
            expected_digest=fields["state_digest"], confirmed=True,
        )
    except FictionalReviewError as exc:
        if str(exc) in ("review_state_changed", "review_incomplete", "review_confirmation_required"):
            return HttpResponse("Submission requirements changed. Reload the application review before trying again.", status=409)
        return HttpResponse("Fictional submission unavailable. Try again later.", status=503)
    except (QuestionnaireValidationError, DocumentLifecycleError, PrivateDocumentStorageError, OSError):
        return HttpResponse("Fictional submission unavailable. Try again later.", status=503)
    except (SubmissionContractError, ValidationError, IntegrityError):
        return HttpResponse("Submission requirements changed. Reload the application review before trying again.", status=409)
    return redirect("jireh_workspace_review", school_id, household_id, academic_year_id)


@require_POST
@csrf_protect
@transaction.atomic
def workspace_rehearsal_receipt(request, school_id, household_id, academic_year_id):
    """Explicit fictional milestone only, never final paid submission or consent."""
    if not fixture_matches(school_id, academic_year_id, household_id):
        raise Http404("Fictional receipt unavailable.")
    if (request.GET or request.content_type != "application/x-www-form-urlencoded"
            or set(request.POST) - {"csrfmiddlewaretoken", "state_digest", "attested"}
            or request.POST.getlist("attested") != ["yes"]
            or len(request.POST.getlist("state_digest")) != 1):
        return HttpResponse("Explicit fictional receipt confirmation required.", status=400)
    try:
        from jireh.financial_aid.synthetic_application_review import (
            FictionalReviewError, read_fictional_application_review,
        )
    except ImportError:
        return HttpResponse("Fictional receipt unavailable.", status=503)
    try:
        state = read_fictional_application_review(
            user=request.user, school_id=school_id, household_id=household_id,
            academic_year_id=academic_year_id,
            key=getattr(settings, "JIREH_SYNTHETIC_QUESTIONNAIRE_KEY", None),
        )
        if (state["reasons"] or not state["confirmation"]
                or not hmac.compare_digest(state["digest"], request.POST["state_digest"])):
            return HttpResponse("Current fictional review required.", status=409)
        record_synthetic_demo_submission(
            user=request.user, school_id=school_id, household_id=household_id,
            academic_year_id=academic_year_id, accuracy_attested=True,
        )
    except (FictionalReviewError, ValidationError, QuestionnaireValidationError,
            DocumentLifecycleError, PrivateDocumentStorageError, OSError, TypeError):
        return HttpResponse("Fictional receipt unavailable.", status=409)
    return redirect("jireh_workspace_review", school_id, household_id, academic_year_id)


@require_POST
@csrf_protect
def workspace_prepayment_handoff(request, school_id, household_id, academic_year_id):
    """Hand off the currently confirmed fictional draft for director readback."""
    from jireh.financial_aid.synthetic_application_review import FictionalReviewError
    from jireh.financial_aid.synthetic_prepayment_handoff import record_prepayment_handoff

    if (request.GET or request.content_type != "application/x-www-form-urlencoded"
            or set(request.POST) - {"csrfmiddlewaretoken", "state_digest", "handed_off", "notice_version"}
            or request.POST.getlist("handed_off") != ["yes"]
            or request.POST.getlist("notice_version") != [SYNTHETIC_HANDOFF_NOTICE_VERSION]
            or len(request.POST.getlist("state_digest")) != 1):
        return HttpResponse("Explicit fictional handoff required.", status=400)
    try:
        record_prepayment_handoff(
            user=request.user, school_id=school_id, household_id=household_id,
            academic_year_id=academic_year_id, expected_digest=request.POST["state_digest"],
            notice_version=request.POST["notice_version"],
        )
    except (FictionalReviewError, QuestionnaireValidationError, DocumentLifecycleError,
            PrivateDocumentStorageError, OSError):
        return HttpResponse("Current fictional review required for handoff.", status=409)
    return redirect("jireh_workspace_review", school_id, household_id, academic_year_id)
