"""Fixture-only correction and withdrawal requests for submitted applications."""
import json
from types import SimpleNamespace
from uuid import uuid4

from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.http import Http404, HttpResponse
from django.shortcuts import redirect
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie
from django.views.decorators.http import require_POST, require_http_methods, require_safe

from jireh.financial_aid.detailed_financial_profile import detailed_profile_readback
from jireh.financial_aid.fictional_school_questions import school_questions_for_draft
from jireh.financial_aid.household_declarations import (
    household_declaration_rows, household_member_choices,
)
from jireh.financial_aid.questionnaire_validation import QuestionnaireValidationError
from jireh.financial_aid.submission_contract import ACCURACY_VERSION, SubmissionContractError, USE_CONSENT_VERSION
from jireh.financial_aid.synthetic_application_review import _financial_sections, _money
from jireh.financial_aid.synthetic_final_submission import (
    read_fictional_final_submission, receipt_metadata, snapshot_evidence,
)
from .customer_workspace import _page
from .workspace_consent import ACCURACY_CLAUSE, USE_CLAUSE
from .workspace_financial_profile import DetailedProfileForms
from .workspace_questionnaire import (
    SchoolQuestionForm, _CATALOG, _MAX_ROWS, _MEMBER_FIELD,
    _financial_field_names, _formsets, _household_field_names, _household_formset,
    _rows, fictional_questionnaire_policy,
)


def _service():
    from jireh.financial_aid import synthetic_amendments

    return synthetic_amendments


def _scope(request, school_id, household_id, academic_year_id):
    return dict(user=request.user, school_id=school_id, household_id=household_id,
                academic_year_id=academic_year_id)


def _mutations_enabled():
    return getattr(settings, "JIREH_SYNTHETIC_AMENDMENT_ACCEPTANCE", False) is True


def _render(request, mode, *, status=200, **context):
    response = _page(request, mode, **context)
    response.status_code = status
    response["Referrer-Policy"] = "same-origin"
    return response


def _context(effective):
    original = effective["original_submission"]
    return dict(household=original.application.household, year=original.application.academic_year,
                submitted=True, submission_receipt=receipt_metadata(original),
                effective_version=effective["version"], submission_withdrawn=effective["withdrawn"])


def _failure(exc, *, reading=False):
    code = str(exc)
    if (isinstance(exc, (OSError, UnicodeError, json.JSONDecodeError))
            or code in ("amendment_snapshot_integrity_failed", "submission_snapshot_integrity_failed")
            or (reading and isinstance(exc, QuestionnaireValidationError))
            or code in ("questionnaire_integrity_failed", "questionnaire_key_invalid")):
        return HttpResponse("Submitted amendment evidence unavailable. Try again later.", status=503)
    if code == "amendment_version_invalid" and reading:
        raise Http404()
    status = 400 if isinstance(exc, QuestionnaireValidationError) or code in (
        "amendment_action_required", "amendment_reason_invalid", "amendment_decision_invalid",
    ) else 409
    return HttpResponse("The request could not be recorded. Reload the current application and review the required fields.",
                        status=status)


def _proposal_sections(answers, application):
    # These answers have already passed the scoped immutable-evidence reader.
    # A detailed profile is its own financial basis, not a set of legacy rows.
    if "financial_profile" in answers:
        return [{"name": group["title"], "detailed_records": group["records"]}
                for group in detailed_profile_readback(answers["financial_profile"])]
    _, contributors = fictional_questionnaire_policy(application)
    labels = dict(household_member_choices(answers, contributors))
    sections = _financial_sections(answers)
    for section in sections:
        member_field = _MEMBER_FIELD.get(section["name"].lower())
        if member_field:
            for rendered, saved in zip(section["rows"], answers.get(section["name"].lower(), [])):
                rendered["member"] = labels.get(saved[member_field], saved[member_field])
    return sections


class _ProposalForm(forms.Form):
    action_id = forms.UUIDField(widget=forms.HiddenInput())
    base_version = forms.IntegerField(min_value=1, widget=forms.HiddenInput())
    collection_id = forms.UUIDField(widget=forms.HiddenInput())


class _CollectionForm(forms.Form):
    action_id = forms.UUIDField(widget=forms.HiddenInput())
    use_version = forms.CharField(widget=forms.HiddenInput())
    use_affirmed = forms.BooleanField(label="Affirm this collection clause for new fictional correction answers.",
                                     widget=forms.CheckboxInput(attrs={"value": "yes"}))


class _CollectionWithdrawalForm(forms.Form):
    receipt_id = forms.UUIDField(widget=forms.HiddenInput())
    confirmed = forms.BooleanField(label="Withdraw this collection consent for future correction actions.",
                                   widget=forms.CheckboxInput(attrs={"value": "yes"}))


class _RequestForm(forms.Form):
    action_id = forms.UUIDField(widget=forms.HiddenInput())
    state_digest = forms.CharField(widget=forms.HiddenInput())
    reason = forms.CharField(max_length=4096, widget=forms.Textarea(attrs={"rows": 4}),
                             label="Reason for this correction request (fictional only)")
    reviewed = forms.BooleanField(label="I reviewed this exact saved correction proposal.",
                                  widget=forms.CheckboxInput(attrs={"value": "yes"}))
    use_version = forms.CharField(widget=forms.HiddenInput())
    use_affirmed = forms.BooleanField(label="Reaffirm the use clause for this correction request.",
                                     widget=forms.CheckboxInput(attrs={"value": "yes"}))
    accuracy_version = forms.CharField(widget=forms.HiddenInput())
    accuracy_affirmed = forms.BooleanField(label="Attest to the accuracy of this saved correction proposal.",
                                          widget=forms.CheckboxInput(attrs={"value": "yes"}))


class _WithdrawalForm(forms.Form):
    action_id = forms.UUIDField(widget=forms.HiddenInput())
    base_version = forms.IntegerField(min_value=1, widget=forms.HiddenInput())
    reason = forms.CharField(max_length=4096, widget=forms.Textarea(attrs={"rows": 4}),
                             label="Reason for requesting withdrawal (fictional only)")
    confirmed = forms.BooleanField(label="Request withdrawal of the effective version shown, subject to school review.",
                                   widget=forms.CheckboxInput(attrs={"value": "yes"}))


class _DecisionForm(forms.Form):
    action_id = forms.UUIDField(widget=forms.HiddenInput())
    base_version = forms.IntegerField(min_value=1, widget=forms.HiddenInput())
    outcome = forms.ChoiceField(choices=(("APPROVED", "Approve"), ("REJECTED", "Reject")))
    reason = forms.CharField(max_length=4096, widget=forms.Textarea(attrs={"rows": 4}),
                             label="Reason for this review decision (fictional only)")
    confirmed = forms.BooleanField(label="I reviewed the exact request and confirm this decision.",
                                   widget=forms.CheckboxInput(attrs={"value": "yes"}))


def _valid_post(request, form):
    return (not request.GET and request.content_type == "application/x-www-form-urlencoded"
            and set(request.POST) - {"csrfmiddlewaretoken"} == set(form.fields)
            and all(len(request.POST.getlist(name)) == 1 for name in request.POST)
            and all(request.POST.get(name) == "yes" for name, field in form.fields.items()
                    if isinstance(field, forms.BooleanField) and field.required)
            and form.is_valid())


@ensure_csrf_cookie
@require_safe
@transaction.atomic
def workspace_amendments(request, school_id, household_id, academic_year_id):
    if request.GET:
        return HttpResponse("Query parameters are not accepted.", status=400)
    scope = _scope(request, school_id, household_id, academic_year_id)
    service = _service()
    try:
        effective = service.read_effective_family_submission(**scope)
        collection = service.read_amendment_collection_consent(**scope)
        proposals = service.list_correction_proposals(**scope)
    except (SubmissionContractError, QuestionnaireValidationError, OSError) as exc:
        return _failure(exc, reading=True)
    return _render(request, "amendments", **_context(effective), amendment_history=effective["history"],
                   correction_proposals=proposals, amendment_collection=collection,
                   amendment_actions_available=_mutations_enabled() and not effective["withdrawn"],
                   amendment_collection_withdrawal_available=_mutations_enabled() and collection is not None,
                   collection_withdrawal_form=_CollectionWithdrawalForm(
                       initial={"receipt_id": collection.pk if collection is not None else None}),
                   collection_form=_CollectionForm(initial={"action_id": uuid4(), "use_version": USE_CONSENT_VERSION}),
                   withdrawal_form=_WithdrawalForm(initial={"action_id": uuid4(), "base_version": effective["version"]}),
                   use_clause=USE_CLAUSE)


@csrf_protect
@require_POST
def workspace_amendment_collection(request, school_id, household_id, academic_year_id):
    form = _CollectionForm(request.POST)
    if not _valid_post(request, form):
        return HttpResponse("Explicit collection affirmation required.", status=400)
    try:
        _service().record_amendment_collection_consent(
            **_scope(request, school_id, household_id, academic_year_id), **form.cleaned_data,
        )
    except (SubmissionContractError, QuestionnaireValidationError, ValidationError, IntegrityError, OSError) as exc:
        return _failure(exc)
    return redirect("jireh_workspace_amendment_editor", school_id, household_id, academic_year_id)


@csrf_protect
@require_POST
@transaction.atomic
def workspace_amendment_collection_withdrawal(request, school_id, household_id, academic_year_id):
    form = _CollectionWithdrawalForm(request.POST)
    if not _valid_post(request, form):
        return HttpResponse("An exact collection consent and explicit withdrawal confirmation are required.", status=400)
    scope = _scope(request, school_id, household_id, academic_year_id)
    service = _service()
    try:
        collection = service.read_amendment_collection_consent(**scope)
        if collection is None or collection.pk != form.cleaned_data["receipt_id"]:
            return HttpResponse("Current correction collection consent unavailable. Reload its history.", status=409)
        service.withdraw_amendment_receipt(**scope, receipt_id=collection.pk)
    except (SubmissionContractError, QuestionnaireValidationError, ValidationError, IntegrityError, OSError) as exc:
        return _failure(exc)
    return redirect("jireh_workspace_amendments", school_id, household_id, academic_year_id)


@ensure_csrf_cookie
@csrf_protect
@require_http_methods(["GET", "HEAD", "POST"])
@transaction.atomic
def workspace_amendment_editor(request, school_id, household_id, academic_year_id):
    if request.GET:
        return HttpResponse("Query parameters are not accepted.", status=400)
    scope = _scope(request, school_id, household_id, academic_year_id)
    service = _service()
    try:
        effective = service.read_effective_family_submission(**scope)
        collection = service.read_amendment_collection_consent(**scope)
    except (SubmissionContractError, QuestionnaireValidationError, OSError) as exc:
        return _failure(exc, reading=True)
    if not _mutations_enabled() or effective["withdrawn"]:
        return HttpResponse("New correction proposals are unavailable. Submitted history remains available.", status=409)
    if collection is None:
        return redirect("jireh_workspace_amendments", school_id, household_id, academic_year_id)
    original = effective["original_submission"]
    application = original.application
    saved = effective["answers"]
    try:
        from jireh.financial_aid.synthetic_questionnaire_storage import _policy_for_snapshot

        fixture_policy, contributors = fictional_questionnaire_policy(application)
        frozen = SimpleNamespace(revision=original.questionnaire_revision,
                                 ciphertext=original.questionnaire_ciphertext)
        policy = _policy_for_snapshot(frozen, application, settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY,
                                      fixture_policy)
        contributors = household_member_choices(saved, contributors)
        questions = school_questions_for_draft(application, saved.get("school_questions", []), correction_reanswer=True)
        catalog = json.loads(_CATALOG.read_text(encoding="utf-8"))
        if any(row.get(field) not in policy.member_ids for section, field in _MEMBER_FIELD.items()
               for row in saved.get(section, [])):
            return HttpResponse("Submitted amendment evidence unavailable.", status=503)
    except (QuestionnaireValidationError, OSError, UnicodeError, json.JSONDecodeError) as exc:
        return _failure(exc, reading=True)
    detailed_only = policy.detailed_treatment_sha256 is not None
    if detailed_only and not service.detailed_correction_enabled(application):
        return HttpResponse("Detailed corrections are unavailable. Submitted history remains available.", status=409)
    posted = request.POST if request.method == "POST" else None
    # Amend the effective financial evidence, not the original ciphertext.
    # Historical children, roster identities and documents stay fixed.
    profile_forms = DetailedProfileForms(saved, policy, posted) if detailed_only else None
    groups = [] if detailed_only else _formsets(saved, contributors, posted, policy=policy)
    household_formset = None if detailed_only else _household_formset(saved, policy.member_ids, application)
    form = _ProposalForm(posted, initial={"action_id": uuid4(), "base_version": effective["version"],
                                         "collection_id": collection.pk})
    school_form = SchoolQuestionForm(questions)
    if request.method == "POST":
        school_fields = {school_form.add_prefix(name) for name in school_form.fields}
        household_fields = _household_field_names(household_formset) if household_formset is not None else set()
        profile_fields = profile_forms.field_names() if profile_forms is not None else set()
        allowed = (set(form.fields) | {"csrfmiddlewaretoken"} | school_fields
                   | _financial_field_names(groups) | household_fields | profile_fields)
        if (request.content_type != "application/x-www-form-urlencoded" or set(request.POST) - allowed
                or any(len(request.POST.getlist(name)) != 1 for name in request.POST) or not form.is_valid()):
            return HttpResponse("Invalid correction proposal.", status=400)
        if form.cleaned_data["base_version"] != effective["version"]:
            return HttpResponse("The effective version changed. Reload before saving a new proposal.", status=409)
        submitted_school_fields = set(request.POST) & school_fields
        submitted_household_fields = set(request.POST) & household_fields
        if submitted_household_fields:
            household_formset = _household_formset(saved, policy.member_ids, application, request.POST)
        household_valid = not submitted_household_fields or household_formset.is_valid()
        if submitted_school_fields:
            school_form = SchoolQuestionForm(questions, request.POST)
        school_valid = not submitted_school_fields or (submitted_school_fields == school_fields and school_form.is_valid())
        valid = [group["formset"].is_valid() for group in groups]
        if household_valid and school_valid and all(valid) and all(
            group["formset"].initial_form_count() == group["count"]
            and group["formset"].total_form_count() >= group["count"] for group in groups
        ):
            try:
                answers = _rows(groups)
                if profile_forms is not None:
                    answers["financial_profile"] = profile_forms.clean()
                if submitted_household_fields and household_formset.declaration_rows is not None:
                    answers["household"] = {"members": household_formset.declaration_rows}
                answers["school_questions"] = school_form.rows() if submitted_school_fields else saved.get("school_questions", [])
                proposal = service.save_correction_proposal(
                    **scope, action_id=form.cleaned_data["action_id"],
                    expected_base_version=form.cleaned_data["base_version"], collection_id=form.cleaned_data["collection_id"],
                    answers=answers, catalog=catalog, policy=policy,
                )
            except (SubmissionContractError, QuestionnaireValidationError, ValidationError, IntegrityError, OSError) as exc:
                return _failure(exc)
            return redirect("jireh_workspace_amendment_proposal", school_id, household_id, academic_year_id, proposal.pk)
    return _render(request, "questionnaire", **_context(effective), amendment_editor=True,
                   correction_form=form, questionnaire_groups=groups, school_question_form=school_form,
                   household_formset=household_formset,
                   profile_policy_bound=detailed_only,
                   profile_groups=profile_forms.groups if profile_forms is not None else (),
                   correction_household_members=household_declaration_rows(saved) if detailed_only else (),
                   max_questionnaire_rows=_MAX_ROWS, reporting_year=policy.reporting_year,
                   questionnaire_error="Correct the highlighted fictional rows." if posted is not None else "",
                   status=400 if posted is not None else 200)


@ensure_csrf_cookie
@csrf_protect
@require_http_methods(["GET", "HEAD", "POST"])
@transaction.atomic
def workspace_amendment_proposal(request, school_id, household_id, academic_year_id, proposal_id):
    if request.GET:
        return HttpResponse("Query parameters are not accepted.", status=400)
    scope = _scope(request, school_id, household_id, academic_year_id)
    service = _service()
    try:
        evidence = service.read_correction_proposal(**scope, proposal_id=proposal_id)
        effective = service.read_effective_family_submission(**scope)
        collection = service.read_amendment_collection_consent(**scope)
    except (SubmissionContractError, QuestionnaireValidationError, OSError) as exc:
        return _failure(exc, reading=True)
    form = _RequestForm(request.POST if request.method == "POST" else None, initial={
        "action_id": uuid4(), "state_digest": evidence["digest"], "use_version": USE_CONSENT_VERSION,
        "accuracy_version": ACCURACY_VERSION,
    })
    if request.method == "POST":
        if not _valid_post(request, form):
            return HttpResponse("The saved proposal, reason and all fresh affirmations are required.", status=400)
        values = dict(form.cleaned_data)
        values["expected_digest"] = values.pop("state_digest")
        try:
            service.request_correction(**scope, proposal_id=proposal_id, **values)
        except (SubmissionContractError, QuestionnaireValidationError, ValidationError, IntegrityError, OSError) as exc:
            return _failure(exc)
        return redirect("jireh_workspace_amendments", school_id, household_id, academic_year_id)
    sent = next((entry for entry in effective["history"] if entry["request"] is not None
                 and entry["request"].proposal_id == proposal_id), None)
    can_request = (_mutations_enabled() and not effective["withdrawn"] and sent is None
                   and evidence["base_version"] == effective["version"]
                   and collection is not None and collection.pk == evidence["proposal"].collection_id)
    return _render(request, "amendment_proposal", **_context(effective), proposal=evidence["proposal"],
                   proposal_base_version=evidence["base_version"],
                   proposal_sections=_proposal_sections(evidence["answers"], effective["original_submission"].application),
                   proposal_household_members=household_declaration_rows(evidence["answers"]),
                   proposal_school_questions=evidence["school_questions"], proposal_sent=sent,
                   proposal_children=evidence["children"], proposal_documents=evidence["documents"],
                   request_form=form, amendment_actions_available=can_request,
                   use_clause=USE_CLAUSE, accuracy_clause=ACCURACY_CLAUSE)


@csrf_protect
@require_POST
def workspace_amendment_withdrawal(request, school_id, household_id, academic_year_id):
    form = _WithdrawalForm(request.POST)
    if not _valid_post(request, form):
        return HttpResponse("An exact version, reason and explicit withdrawal request are required.", status=400)
    values = dict(form.cleaned_data)
    values["expected_base_version"] = values.pop("base_version")
    try:
        _service().request_withdrawal(**_scope(request, school_id, household_id, academic_year_id), **values)
    except (SubmissionContractError, QuestionnaireValidationError, ValidationError, IntegrityError, OSError) as exc:
        return _failure(exc)
    return redirect("jireh_workspace_amendments", school_id, household_id, academic_year_id)


@require_safe
def workspace_submission_version(request, school_id, household_id, academic_year_id, version=1):
    if request.GET:
        return HttpResponse("Query parameters are not accepted.", status=400)
    scope = _scope(request, school_id, household_id, academic_year_id)
    try:
        if version == 1:
            original = read_fictional_final_submission(**scope)
            evidence = snapshot_evidence(original, settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
            effective = {"original_submission": original, "version": 1, "withdrawn": False}
        else:
            evidence = _service().read_effective_family_submission(**scope, version=version)
            effective = evidence
            original = evidence["original_submission"]
    except (SubmissionContractError, QuestionnaireValidationError, OSError) as exc:
        return _failure(exc, reading=True)
    return _render(request, "review", **_context(effective), historical_version=True,
                   original_version=version == 1,
                   review={"revision": original.questionnaire_revision, "children": evidence["children"],
                           "sections": _proposal_sections(evidence["answers"], original.application),
                           "household_members": household_declaration_rows(evidence["answers"]),
                           "documents": evidence["documents"],
                           "school_questions": evidence["school_questions"], "fee": _money(original.settlement.amount_cents)})


@require_safe
def workspace_amendment_requests(request, school_id, academic_year_id, application_id):
    if request.GET:
        return HttpResponse("Query parameters are not accepted.", status=400)
    service = _service()
    try:
        rows = service.list_amendment_requests(reviewer=request.user, school_id=school_id,
                                               academic_year_id=academic_year_id, application_id=application_id)
        effective = service.read_effective_director_submission(user=request.user, school_id=school_id,
                                                                academic_year_id=academic_year_id, application_id=application_id)
    except (SubmissionContractError, QuestionnaireValidationError, OSError) as exc:
        return _failure(exc, reading=True)
    original = effective["original_submission"]
    return _render(request, "amendment_requests", school=original.application.school,
                   year=original.application.academic_year, application_id=application_id,
                   amendment_requests=rows, effective_version=effective["version"],
                   submission_withdrawn=effective["withdrawn"], submitted=True)


@ensure_csrf_cookie
@csrf_protect
@require_http_methods(["GET", "HEAD", "POST"])
@transaction.atomic
def workspace_amendment_request(request, school_id, academic_year_id, application_id, request_id):
    if request.GET:
        return HttpResponse("Query parameters are not accepted.", status=400)
    scope = dict(reviewer=request.user, school_id=school_id, academic_year_id=academic_year_id,
                 application_id=application_id, request_id=request_id)
    service = _service()
    try:
        detail = service.read_amendment_request(**scope)
    except (SubmissionContractError, QuestionnaireValidationError, OSError) as exc:
        return _failure(exc, reading=True)
    form = _DecisionForm(request.POST if request.method == "POST" else None,
                         initial={"action_id": uuid4(), "base_version": detail["base_version"]})
    if request.method == "POST":
        if not _valid_post(request, form):
            return HttpResponse("An exact request version, review outcome, reason and confirmation are required.", status=400)
        values = dict(form.cleaned_data)
        values.pop("confirmed")
        values["expected_base_version"] = values.pop("base_version")
        try:
            service.review_amendment_request(**scope, **values)
        except (SubmissionContractError, QuestionnaireValidationError, ValidationError, IntegrityError, OSError) as exc:
            return _failure(exc)
        return redirect("jireh_workspace_amendment_request", school_id, academic_year_id, application_id, request_id)
    can_review = (_mutations_enabled() and detail["decision"] is None
                  and detail["request"].actor_user_id != request.user.pk)
    receipt = detail["request"]
    consent_withdrawn = receipt.collection_id is not None and receipt.collection.withdrawn_at is not None
    if (detail["withdrawn"] or detail["base_version"] != detail["current_version"]
            or receipt.withdrawn_at is not None or consent_withdrawn):
        form.fields["outcome"].choices = (("REJECTED", "Reject"),)
    original = detail["original_submission"]
    return _render(request, "amendment_request", school=original.application.school,
                   year=original.application.academic_year, application_id=application_id,
                   amendment_detail=detail, request_sections=_proposal_sections(detail["evidence"]["answers"], original.application),
                   request_household_members=household_declaration_rows(detail["evidence"]["answers"]),
                   amendment_consent_withdrawn=consent_withdrawn,
                   request_school_questions=detail["evidence"]["school_questions"], decision_form=form,
                   amendment_actions_available=can_review, submitted=True,
                   effective_version=detail["current_version"], submission_withdrawn=detail["withdrawn"])
