"""Signed director review for exact fictional tax forms."""
from uuid import uuid5

from django import forms
from django.http import Http404, HttpResponse
from django.shortcuts import redirect
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie
from django.views.decorators.http import require_http_methods, require_safe

from jireh.financial_aid.questionnaire_validation import QuestionnaireValidationError
from jireh.financial_aid.submission_contract import SubmissionContractError
from jireh.financial_aid.submitted_aid import SubmittedAidError
from jireh.financial_aid.synthetic_tax_income import FILING_EXCEPTION_LABELS, FILING_LABELS, TaxIncomeComparison
from jireh.financial_aid.synthetic_tax_wage_documents import (
    read_submitted_tax_document, tax_review_configured_for,
)
from jireh.financial_aid.synthetic_tax_wage_receipts import (
    read_submitted_tax_review_panel, record_submitted_tax_wage_review,
)
from jireh.financial_aid.tax_wage_reconciliation import TaxWageReconciliationError
from .customer_workspace import _page
from .workspace_amendments import _valid_post
from .workspace_submitted_aid import _money, _scope


_FORM_LABELS = {
    "FORM_W2_BOX_1": "Form W-2",
    "FORM_1040_LINE_1A": "Form 1040",
    "FORM_1040_SUPERSEDED": "Original Form 1040 (superseded)",
    "FORM_1040X": "Form 1040-X (amendment comparison)",
    "SCHEDULE_1": "Schedule 1",
    "SCHEDULE_C": "Schedule C",
    "SCHEDULE_E": "Schedule E",
}
_HOLD_MESSAGES = {
    "tax_wage_inventory_unresolved": "The submission is missing the complete fictional tax document set.",
    "tax_amendment_review_required": "The declared amended return remains unresolved. Current tax evidence is held.",
    "tax_wage_source_changed": "The submission changed or was withdrawn. The prior tax review is no longer current.",
    "tax_wage_policy_required": "A current school policy matching the submitted plan is required.",
    "tax_wage_member_review_required": "The filing members or contributor evidence require review.",
    "tax_wage_document_integrity_failed": "The submitted tax documents could not be authenticated against the saved fixture.",
    "tax_wage_review_changed": "The tax evidence changed. Reload the case before confirming.",
    "tax_wage_review_conflict": "A different action already recorded this review. Reload the case.",
}


class _TaxReviewForm(forms.Form):
    expected_review_digest = forms.RegexField(r"^[0-9a-f]{64}\Z", min_length=64, max_length=64)
    confirmed = forms.BooleanField()


_CASE_READ_ERRORS = (SubmittedAidError, SubmissionContractError, QuestionnaireValidationError, OSError)


def _document_groups(case):
    if not case:
        return ()
    units = case.units
    if not units and not case.exceptions:
        units = (("JOINT" if len(case.scope.filing_member_ids) == 2 else "SINGLE",
                  case.scope.filing_member_ids),)
    groups = []
    for status, members in units:
        documents = []
        w2_count = 0
        amended = any(form.source.field == "FORM_1040_SUPERSEDED"
                      and form.source.member_ids == members for form in case.forms)
        for form in case.forms:
            if form.source.field in FILING_EXCEPTION_LABELS or not set(form.source.member_ids) <= set(members):
                continue
            label = _FORM_LABELS[form.source.field]
            if amended and form.source.field == "FORM_1040_LINE_1A":
                label = "Current Form 1040 (corrected)"
            if form.source.field == "FORM_W2_BOX_1":
                w2_count += 1
                label = f"{label} ({w2_count})"
            documents.append((form.source.document_id, label))
        groups.append((FILING_LABELS[status], documents))
    for item in case.exceptions:
        documents = [(form.source.document_id, FILING_EXCEPTION_LABELS[item.kind])
                     for form in case.forms if form.source.field == item.kind
                     and form.source.member_ids == (item.member_id,)]
        groups.append(("Filing evidence exception", documents))
    return groups


def _comparison_groups(receipt):
    if receipt is None:
        return ()
    result = receipt.comparison
    if isinstance(result, TaxIncomeComparison):
        return tuple((FILING_LABELS[unit.filing_status], _money(unit.w2_box1_total_cents), [
            (line.label, _money(line.evidence_cents), _money(line.reported_cents), line.matches)
            for line in unit.lines]) for unit in result.filing_units)
    return (("Wage reconciliation", _money(result.w2_box1_total_cents), [
        ("W-2 box 1 total vs. Form 1040 line 1a", _money(result.comparable_w2_cents),
         _money(result.return_line1a_cents), result.status == "MATCH"),
    ]),)


@ensure_csrf_cookie
@csrf_protect
@require_http_methods(["GET", "HEAD", "POST"])
def workspace_tax_review(request, school_id, academic_year_id, application_id):
    if not tax_review_configured_for(school_id, academic_year_id, application_id):
        raise Http404()
    if request.GET:
        return HttpResponse("Query parameters are not accepted.", status=400)
    scope = _scope(request, school_id, academic_year_id, application_id) | {"source_version": None}
    case = receipt = None
    message = None
    status = 200
    try:
        if request.method == "POST":
            form = _TaxReviewForm(request.POST)
            if not _valid_post(request, form):
                return HttpResponse("Confirm the tax documents for this submitted version.", status=400)
            digest = form.cleaned_data["expected_review_digest"]
            # Each displayed confirmation has a stable action ID across reloads and retries.
            record_submitted_tax_wage_review(**scope, action_id=uuid5(application_id, "tax-review:" + digest),
                                             **form.cleaned_data)
            return redirect("jireh_workspace_tax_review", school_id, academic_year_id, application_id)
        case, receipt = read_submitted_tax_review_panel(**scope)
        if case.exceptions:
            message = ("Filing evidence is incomplete. No income amount or filing obligation is inferred; "
                       "financial evidence remains on hold pending separately authorized resolution.")
    except TaxWageReconciliationError as exc:
        message = _HOLD_MESSAGES.get(str(exc), "Fictional tax review evidence is unavailable.")
        status = 409 if request.method == "POST" else 200
    except _CASE_READ_ERRORS:
        message = "The submitted case or school policy could not be read."
        status = 409 if request.method == "POST" else 503

    response = _page(request, "tax-review", school_id=school_id, academic_year_id=academic_year_id,
                     application_id=application_id, tax_case=case, tax_receipt=receipt,
                     tax_documents=_document_groups(case), tax_groups=_comparison_groups(receipt), tax_hold=message)
    response.status_code = status
    response["Referrer-Policy"] = "same-origin"
    return response


@require_safe
def workspace_tax_document(request, school_id, academic_year_id, application_id, document_id):
    if not tax_review_configured_for(school_id, academic_year_id, application_id):
        raise Http404()
    if request.GET:
        return HttpResponse("Query parameters are not accepted.", status=400)
    try:
        data = read_submitted_tax_document(
            **_scope(request, school_id, academic_year_id, application_id),
            source_version=None, document_id=document_id)
    except (TaxWageReconciliationError, *_CASE_READ_ERRORS):
        raise Http404() from None
    response = HttpResponse(data, content_type="application/pdf")
    response["Content-Disposition"] = 'attachment; filename="fictional-tax-document.pdf"'
    response["X-Content-Type-Options"] = "nosniff"
    return response
