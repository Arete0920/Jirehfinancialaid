"""Signed fixture adapters for persisted submitted assessments and decisions."""
from decimal import Decimal
import json
from re import fullmatch
from uuid import UUID, uuid4

from django import forms
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.http import Http404, HttpResponse
from django.shortcuts import redirect
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie
from django.views.decorators.http import require_POST, require_http_methods, require_safe

from jireh.financial_aid.annual_school_plan import (
    AnnualSchoolPlanError, FictionalAnnualSchoolPlan, FictionalGradeBand,
)
from jireh.financial_aid.buckets import AidBucket
from jireh.financial_aid.questionnaire_validation import QuestionnaireValidationError
from jireh.financial_aid.school_question_versions import normalize_question_catalog
from jireh.financial_aid.submission_contract import SubmissionContractError
from jireh.financial_aid.submitted_aid_policy import MAX_CENTS, canonical, validate_policy
from .customer_workspace import _page
from .workspace_amendments import _valid_post

_LABELS = {"need": "Need", "mission": "Mission", "marketing": "Marketing/enrollment",
           "merit": "Merit", "hardship": "Hardship"}
_HOUSEHOLD_COST_MESSAGE = "Assessment is unavailable until the school records a cost policy covering every selected child."
_ASSESSMENT_MESSAGES = {
    "submitted_aid_household_cost_policy_required": _HOUSEHOLD_COST_MESSAGE,
    "submitted_aid_regional_need_residential_policy_unavailable":
        "An approved geographic assessment policy is required for this evidence.",
    "submitted_aid_detailed_policy_assessment_held": "Detailed assessment is unavailable for this application.",
    "submitted_aid_detailed_policy_source_mismatch": "The current school policy does not match the saved detailed financial evidence.",
    "submitted_aid_geographic_residence_required": "A residential ZIP is required for this policy.",
    "submitted_aid_geographic_residence_review_required": "The current residential evidence requires school review.",
    "submitted_aid_geographic_policy_source_mismatch": "The geographic policy does not match this saved application revision.",
    "submitted_aid_geographic_hud_dataset_mismatch": "No matching housing reference is available for this case.",
    "submitted_aid_geographic_policy_out_of_period": "The geographic policy is outside its effective dates.",
    "submitted_aid_geographic_household_allowance_unavailable": "No approved allowance covers this household composition.",
    "submitted_aid_geographic_review_pending": "The school must review the evidence for this geographic assessment.",
    "submitted_aid_geographic_financial_evidence_required":
        "The geographic inputs are ready. The financial amounts still require authorized evidence.",
}


def _service():
    from jireh.financial_aid import submitted_aid

    return submitted_aid


def _scope(request, school_id, academic_year_id, application_id):
    return dict(user=request.user, school_id=school_id, academic_year_id=academic_year_id,
                application_id=application_id)


def _money(cents):
    return None if cents is None else f"${Decimal(cents) / 100:,.2f}"


def _policy(row):
    return None if row is None else {"id": str(row.pk), "revision": row.revision, "version": row.version}


def _assessment(view):
    if view is None:
        return None
    row = view["assessment"]
    students = []
    for source in view["students"]:
        student = {**source, "selection_id": str(source["selection_id"]),
                   "recommendation": _money(source["recommendation_cents"]),
                   "has_recommendation": source["recommendation_cents"] is not None}
        student["buckets"] = [{**bucket, "label": _LABELS[bucket["bucket"]],
                               "recommendation": _money(bucket["recommendation_cents"]),
                               "has_recommendation": bucket["recommendation_cents"] is not None}
                              for bucket in source["buckets"]]
        for field in ("tuition_cents", "sibling_discount_cents", "required_fee_cents", "cost_ceiling_cents"):
            student[field.removesuffix("_cents")] = _money(source[field])
        students.append(student)
    return {"id": str(row.pk), "source_version": view["source_version"],
            "current_source_version": view["current_source_version"], "current": view["current"],
            "withdrawn": view["withdrawn"], "stale": view["stale"], "ready": view["ready"],
            "policy": _policy(view["policy"]), "assessed_at": row.assessed_at.isoformat(),
            "valid_until": row.valid_until.isoformat(), "students": students,
            "totals": view["totals"], "recommendation": _money(view["totals"]["recommendation_cents"]),
            "evidence_states": view["evidence_states"]}


def _decision(row):
    if row is None:
        return None
    return {"id": str(row.pk), "assessment_id": str(row.assessment_id),
            "selection_id": str(row.selection_id), "bucket": row.bucket, "label": _LABELS[row.bucket],
            "revision": row.revision, "amount_cents": row.amount_cents, "amount": _money(row.amount_cents),
            "created_at": row.created_at.isoformat()}


def aid_readback(projection):
    """Serialize only the service-authorized canonical projection, without reasons."""
    original = projection["original_submission"]
    students = []
    for source in projection["students"]:
        buckets = []
        for slot in source["buckets"]:
            buckets.append({**slot, "label": _LABELS[slot["bucket"]], "decision": _decision(slot["decision"]),
                            "recommendation": _money(slot["recommendation_cents"]),
                            "has_recommendation": slot["recommendation_cents"] is not None,
                            "amount": _money(slot["amount_cents"]), "has_decision": slot["decision"] is not None})
        students.append({**source, "selection_id": str(source["selection_id"]),
                         "student_id": str(source["student_id"]), "buckets": buckets})
    names = {row["selection_id"]: f'{row["first_name"]} {row["last_name"]}' for row in students}
    current_assessments = {str(view["assessment"].pk): view["current"] for view in projection["assessments"]}
    residence_source = projection["residence_review_source"]
    geographic = projection["geographic_policy_admission"]
    reason = projection["assessment_unavailable_reason"]
    message = _ASSESSMENT_MESSAGES.get(reason)
    reference_tax = projection.get("reference_tax_assessment")
    if geographic is not None:
        message = (f"Fictional annual housing and included utilities {_money(geographic['housing_annual_cents'])}. "
                   f"Total annual living allowance {_money(geographic['allowance_annual_cents'])}. "
                   + (f"Current reviewed {reference_tax['tax_year']} federal income-tax reference evidence is available."
                      if reference_tax else "The financial amounts still require authorized evidence."))
    if message is None and reason and reason.startswith("submitted_aid_geographic_"):
        message = "The geographic policy or its source data are unavailable for this case."
    history = [{**_decision(entry["decision"]), "kind": entry["kind"],
                "student_name": names[str(entry["decision"].selection_id)],
                "source_version": entry["source_version"], "policy_version": entry["policy_version"],
                "assessment_current": current_assessments[str(entry["decision"].assessment_id)],
                "current": entry["current"]} for entry in projection["history"]]
    return {"application_id": str(original.application_id), "submission_id": str(original.pk),
            "source_version": projection["source_version"], "withdrawn": projection["withdrawn"],
            "geographic_summary": projection["geographic_summary"],
            "geographic_policy_admission": geographic,
            "reference_tax_assessment": reference_tax,
            "residence_review": {**residence_source, "action_id": str(uuid4())} if residence_source else None,
            "current_policy": _policy(projection["current_policy"]), "can_assess": projection["can_assess"],
            "assessment_authorized": projection["assessment_authorized"],
            "assessment_unavailable_reason": reason,
            "assessment_unavailable_message": message,
            "assessment": _assessment(projection["assessment"]),
            "assessments": [_assessment(view) for view in projection["assessments"]],
            "students": students, "history": history,
            "approved_total_cents": projection["approved_total_cents"],
            "approved_total": _money(projection["approved_total_cents"]),
            "recommended_total_cents": projection["recommended_total_cents"],
            "recommended_total": _money(projection["recommended_total_cents"]),
            "visible": bool(projection["current_policy"] or projection["assessment"] or history
                            or projection["can_assess"] or projection["assessment_unavailable_reason"])}


def aid_summary(summary):
    return {**summary, "policy": _policy(summary["policy"]),
            "budget": _money(summary["budget_cents"]), "allocated": _money(summary["allocated_cents"]),
            "remaining": _money(summary["remaining_cents"]),
            "buckets": [{"bucket": bucket.value, "label": _LABELS[bucket.value],
                         "amount_cents": summary["by_bucket"][bucket.value],
                         "amount": _money(summary["by_bucket"][bucket.value])} for bucket in AidBucket],
            "visible": summary["policy"] is not None or summary["allocated_cents"] > 0}


def _failure(exc, *, reading=False):
    code = str(exc)
    if code == "submitted_aid_household_cost_policy_required":
        return HttpResponse(_HOUSEHOLD_COST_MESSAGE, status=409)
    unavailable = (reading or isinstance(exc, OSError) or "integrity" in code
                   or code in ("questionnaire_key_invalid", "questionnaire_integrity_failed"))
    return HttpResponse("Submitted aid evidence unavailable. Try again later." if unavailable else
                        "The fictional aid action could not be recorded. Reload the case and review the current evidence.",
                        status=503 if unavailable else 409)


def _render(request, mode, *, projection, **context):
    original = projection["original_submission"]
    response = _page(request, mode, school=original.application.school, year=original.application.academic_year,
                     application_id=original.application_id, submitted=True,
                     effective_version=projection["source_version"], submission_withdrawn=projection["withdrawn"],
                     **context)
    response["Referrer-Policy"] = "same-origin"
    return response


def _unique_policy_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate policy field.")
        result[key] = value
    return result


def _reject_policy_constant(value):
    raise ValueError("Invalid JSON constant.")


class _InitialPolicyForm(forms.Form):
    action_id = forms.UUIDField(widget=forms.HiddenInput())
    plan_id = forms.UUIDField(widget=forms.HiddenInput())
    version = forms.CharField(max_length=64, label="Policy version")
    policy_payload = forms.CharField(max_length=524288, strip=False, label="Reviewed policy JSON",
        widget=forms.Textarea(attrs={"rows": 12, "spellcheck": "false", "autocomplete": "off"}))
    confirmed = forms.BooleanField(label="Publish this reviewed fictional policy on the displayed annual plan.",
                                   widget=forms.CheckboxInput(attrs={"value": "yes"}))

    def clean_policy_payload(self):
        try:
            payload = json.loads(self.cleaned_data["policy_payload"], object_pairs_hook=_unique_policy_keys,
                                 parse_constant=_reject_policy_constant)
            validated = validate_policy(payload)
            if b"\\u0000" in canonical(validated):
                raise ValueError("Invalid policy character.")
            return validated
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
            raise forms.ValidationError("Provide a complete valid policy JSON object without duplicate fields.",
                                        code="policy_invalid") from None


class _SchoolQuestionCatalogForm(forms.Form):
    action_id = forms.UUIDField(widget=forms.HiddenInput())
    expected_revision = forms.IntegerField(min_value=0, max_value=2147483646, widget=forms.HiddenInput())
    catalog_payload = forms.CharField(max_length=131072, strip=False, label="Reviewed school question catalog JSON",
        widget=forms.Textarea(attrs={"rows": 12, "spellcheck": "false", "autocomplete": "off"}))
    confirmed = forms.BooleanField(label="Publish these reviewed synthetic questions for this school year.",
                                   widget=forms.CheckboxInput(attrs={"value": "yes"}))

    def clean_catalog_payload(self):
        try:
            return normalize_question_catalog(json.loads(self.cleaned_data["catalog_payload"],
                object_pairs_hook=_unique_policy_keys, parse_constant=_reject_policy_constant))
        except (ValueError, TypeError, KeyError, RecursionError):
            raise forms.ValidationError("Provide a complete valid question catalog JSON object.",
                                        code="catalog_invalid") from None


class _QuestionEditorForm(forms.Form):
    action_id = forms.UUIDField(widget=forms.HiddenInput())
    expected_revision = forms.IntegerField(min_value=0, max_value=2147483646, widget=forms.HiddenInput())
    confirmed = forms.BooleanField(label="Publish these edited synthetic questions as the complete current catalog.",
                                   widget=forms.CheckboxInput(attrs={"value": "yes"}))


class _QuestionEditorRow(forms.Form):
    question_key = forms.RegexField(r"\A[a-z0-9][a-z0-9_-]{0,79}\Z", max_length=80,
                                    label="Stable question key", strip=False)
    label = forms.CharField(max_length=120, strip=False, label="Question text")
    answer_type = forms.ChoiceField(choices=(("", "Choose response type"), ("boolean", "Yes / no"),
                                             ("enum", "Listed choices")), label="Response type")
    enum_options = forms.CharField(required=False, strip=False, max_length=4096, label="Listed choices, one per line",
        widget=forms.Textarea(attrs={"rows": 4}),
        help_text="Leave empty for yes/no. Use reviewed fictional choices only.")


_QuestionEditorRows = forms.formset_factory(_QuestionEditorRow, extra=1, can_delete=True,
    can_delete_extra=False, max_num=32, absolute_max=32, validate_max=True)


def _question_editor_forms(row, revision, data=None):
    initial = [{**question, "enum_options": "\n".join(question["enum_options"] or [])}
               for question in row.catalog_payload["questions"]] if row else []
    return (_QuestionEditorForm(data=data, prefix="editor",
                initial={"action_id": uuid4(), "expected_revision": revision}),
            _QuestionEditorRows(data=data, initial=initial, prefix="question-row"))


def _question_editor_payload(request, form, rows):
    data = request.POST
    required = {form.add_prefix(name) for name in form.fields} | {
        field.html_name for field in rows.management_form}
    required |= {field.html_name for row in rows.forms for field in row if field.name != "DELETE"}
    optional = {row["DELETE"].html_name for row in rows.initial_forms if "DELETE" in row.fields}
    keys = set(data) - {"csrfmiddlewaretoken"}
    if (request.content_type != "application/x-www-form-urlencoded"
            or data.get("editor-confirmed") != "yes"
            or any(len(data.getlist(name)) != 1 for name in data)
            or not required <= keys <= required | optional
            or not form.is_valid() or not rows.is_valid()
            or rows.initial_form_count() != len(rows.initial)
            or rows.total_form_count() < len(rows.initial)):
        raise QuestionnaireValidationError("school_question_catalog_invalid")
    questions = []
    for index, values in enumerate(rows.cleaned_data):
        if not values or values.get("DELETE"):
            continue
        if index < len(rows.initial) and values["question_key"] != rows.initial[index]["question_key"]:
            raise QuestionnaireValidationError("school_question_key_changed")
        options = values["enum_options"].splitlines() if values["enum_options"] else None
        questions.append({name: values[name] for name in ("question_key", "label", "answer_type")}
                         | {"enum_options": options})
    return normalize_question_catalog({"questions": questions})


class _PolicyLimitForm(forms.Form):
    action_id = forms.UUIDField(widget=forms.HiddenInput())
    base_policy_id = forms.UUIDField(widget=forms.HiddenInput())
    base_policy_sha256 = forms.CharField(max_length=64, widget=forms.HiddenInput())
    expected_revision = forms.IntegerField(min_value=1, max_value=2147483646, widget=forms.HiddenInput())
    version = forms.CharField(max_length=64, label="New policy version")
    confirmed = forms.BooleanField(label="Publish these fictional limits as a new immutable policy revision.",
                                   widget=forms.CheckboxInput(attrs={"value": "yes"}))


_POLICY_LIMIT_LABELS = {
    "student_review_ceiling_cents": "Student review ceiling (USD)",
    "household_review_ceiling_cents": "Household review ceiling (USD)",
    "student_award_cap_cents": "Student award cap (USD)",
    "household_award_cap_cents": "Household award cap (USD)",
}


def _policy_limits_form(data=None, *, row=None):
    initial = {}
    if row is not None:
        initial = {"action_id": uuid4(), "base_policy_id": row.pk, "base_policy_sha256": row.policy_sha256,
                   "expected_revision": row.revision}
        initial.update({name: Decimal(row.policy_payload["limits"][name]) / 100
                        for name in _POLICY_LIMIT_LABELS})
    form = _PolicyLimitForm(data=data, initial=initial)
    for name, label in _POLICY_LIMIT_LABELS.items():
        form.fields[name] = forms.DecimalField(label=label, min_value=Decimal(0),
            max_value=Decimal(MAX_CENTS) / 100, max_digits=19, decimal_places=2)
    form.order_fields(["version", *_POLICY_LIMIT_LABELS, "confirmed"])
    return form


def _policy_plan_readback(record, plan):
    if record is None:
        return None
    return {"revision": record.revision, "postal_code": plan.postal_code, "budget": _money(plan.annual_aid_budget_cents),
            "required_fee": _money(plan.required_fee_cents),
            "sibling_discount": f"{Decimal(plan.sibling_discount_bps) / 100:.2f}%",
            "grade_bands": [{"label": band.label, "capacity": band.capacity, "enrolled": band.enrolled,
                             "tuition": _money(band.tuition_cents)} for band in plan.grade_bands]}


class _AnnualPlanForm(forms.Form):
    action_id = forms.UUIDField(widget=forms.HiddenInput())
    expected_revision = forms.IntegerField(min_value=0, max_value=2147483646, widget=forms.HiddenInput())
    postal_code = forms.RegexField(r"\A[0-9]{5}\Z", label="School ZIP code", max_length=5)
    required_fee = forms.DecimalField(label="Required fee (USD)", min_value=0,
        max_value=Decimal(MAX_CENTS) / 100, max_digits=19, decimal_places=2)
    sibling_discount = forms.DecimalField(label="Sibling discount (%)", min_value=0, max_value=100, decimal_places=2)
    budget = forms.DecimalField(label="Annual aid budget (USD)", min_value=0,
        max_value=Decimal(MAX_CENTS) / 100, max_digits=19, decimal_places=2)
    confirmed = forms.BooleanField(label="Publish these fictional planning values as a new annual plan revision.",
                                   widget=forms.CheckboxInput(attrs={"value": "yes"}))


class _AnnualPlanGradeBand(forms.Form):
    code = forms.CharField(max_length=64, label="Grade band code")
    label = forms.CharField(max_length=120, label="Grade band name")
    capacity = forms.IntegerField(min_value=1, max_value=2147483647)
    enrolled = forms.IntegerField(min_value=0, max_value=2147483647)
    tuition = forms.DecimalField(label="Tuition (USD)", min_value=Decimal("0.01"),
        max_value=Decimal(MAX_CENTS) / 100, max_digits=19, decimal_places=2)


_PlanGradeBands = forms.formset_factory(_AnnualPlanGradeBand, extra=1, can_delete=True, can_delete_extra=False,
    min_num=1, max_num=32, absolute_max=32, validate_min=True, validate_max=True)


def _plan_forms(row, data=None):
    plan = row.as_plan() if row else None
    initial = {"action_id": uuid4(), "expected_revision": row.revision if row else 0}
    bands = []
    if plan:
        initial.update(postal_code=plan.postal_code, required_fee=Decimal(plan.required_fee_cents) / 100,
            sibling_discount=Decimal(plan.sibling_discount_bps) / 100, budget=Decimal(plan.annual_aid_budget_cents) / 100)
        bands = [{"code": band.code, "label": band.label, "capacity": band.capacity, "enrolled": band.enrolled,
                  "tuition": Decimal(band.tuition_cents) / 100} for band in plan.grade_bands]
    return _AnnualPlanForm(data, initial=initial), _PlanGradeBands(data, initial=bands, prefix="plan-band")


def _valid_plan_post(request, form, bands):
    data = request.POST
    single_fields = set(form.fields) | {field.html_name for field in bands.management_form}
    band_fields = {field.html_name for row in bands.forms for field in row if field.name != "DELETE"}
    delete_fields = {row["DELETE"].html_name for row in bands.initial_forms if "DELETE" in row.fields}
    keys = set(data) - {"csrfmiddlewaretoken"}
    return (request.content_type == "application/x-www-form-urlencoded"
            and data.get("confirmed") == "yes" and all(len(data.getlist(key)) == 1 for key in data)
            and single_fields | band_fields <= keys <= single_fields | band_fields | delete_fields
            and form.is_valid() and bands.is_valid())


@ensure_csrf_cookie
@csrf_protect
@require_http_methods(["GET", "HEAD", "POST"])
def workspace_school_plan(request, school_id, academic_year_id, revision=None):
    service = _service()
    scope = dict(user=request.user, school_id=school_id, academic_year_id=academic_year_id)
    if request.GET:
        return HttpResponse("Query parameters are not accepted.", status=400)
    if request.method == "POST" and revision is not None:
        return HttpResponse("Historical plan revisions are read-only.", status=405, headers={"Allow": "GET, HEAD"})
    try:
        configuration = service.read_school_plan_configuration(**scope, revision=revision)
        row = configuration["plan"]
        policy = configuration["policy"]
        form = bands = None
        if request.method == "POST":
            # An exact retry can still succeed after a newer revision or policy
            # is published. The service checks the original actor and values.
            form, bands = _plan_forms(None, request.POST)
            if not _valid_plan_post(request, form, bands):
                return HttpResponse("Invalid annual plan. Check the amounts and complete each grade band.", status=400)
            data = form.cleaned_data
            grade_bands = tuple(FictionalGradeBand(band["code"], band["label"], band["capacity"],
                band["enrolled"], int(band["tuition"] * 100)) for band in bands.cleaned_data
                if band and not band.get("DELETE"))
            plan = FictionalAnnualSchoolPlan(data["postal_code"], grade_bands, int(data["required_fee"] * 100),
                int(data["sibling_discount"] * 100), int(data["budget"] * 100))
            saved = service.publish_school_plan(**scope, action_id=data["action_id"],
                expected_revision=data["expected_revision"], plan=plan)
            return redirect("jireh_workspace_school_plan_history", school_id=school_id,
                            academic_year_id=academic_year_id, revision=saved.revision)
        if revision is None and policy is None:
            form, bands = _plan_forms(row)
        response = _page(request, "school-plan", school=configuration["school"], year=configuration["year"],
            school_plan=_policy_plan_readback(row, row.as_plan() if row else None),
            school_plan_form=form, school_plan_bands=bands, max_questionnaire_rows=32,
            school_plan_historical=revision is not None, school_plan_policy_bound=policy is not None,
            school_plan_previous=row.revision - 1 if row and row.revision > 1 else None,
            school_plan_next=row.revision + 1 if row and row.revision < configuration["latest_revision"] else None)
        response["Referrer-Policy"] = "same-origin"
        return response
    except AnnualSchoolPlanError:
        return HttpResponse("Invalid annual plan. Check grade band codes, enrollment and capacity.", status=400)
    except (service.SubmittedAidError, ValidationError, IntegrityError, OSError) as exc:
        if str(exc) == "submitted_aid_plan_bound_to_policy":
            return HttpResponse("The school policy already pins an annual plan for this year.", status=409)
        return _failure(exc, reading=request.method != "POST")


@ensure_csrf_cookie
@csrf_protect
@require_http_methods(["GET", "HEAD", "POST"])
def workspace_school_questions(request, school_id, academic_year_id, revision=None):
    service = _service()
    scope = dict(user=request.user, school_id=school_id, academic_year_id=academic_year_id)
    if request.GET:
        return HttpResponse("Query parameters are not accepted.", status=400)
    if request.method == "POST":
        if revision is not None:
            return HttpResponse("Historical question catalogs are read-only.", status=405,
                                headers={"Allow": "GET, HEAD"})
        try:
            if "catalog_payload" in request.POST:
                form = _SchoolQuestionCatalogForm(request.POST)
                if not _valid_post(request, form):
                    return HttpResponse("Invalid question catalog fields.", status=400)
                data = form.cleaned_data
                payload = data["catalog_payload"]
            else:
                metadata = _QuestionEditorForm(request.POST, prefix="editor")
                if not metadata.is_valid():
                    return HttpResponse("Invalid question editor fields.", status=400)
                expected = metadata.cleaned_data["expected_revision"]
                previous = service.read_school_question_configuration(**scope, revision=expected or None)
                row = previous["catalog"] if expected else None
                form, rows = _question_editor_forms(row, expected, request.POST)
                try:
                    payload = _question_editor_payload(request, form, rows)
                except QuestionnaireValidationError:
                    return HttpResponse("Invalid question editor rows. Retire a saved key explicitly; enter valid fictional choices.",
                                        status=400)
                data = form.cleaned_data
            saved = service.publish_school_questions(**scope, action_id=data["action_id"],
                expected_revision=data["expected_revision"], catalog_payload=payload)
        except (service.SubmittedAidError, ValidationError, IntegrityError, QuestionnaireValidationError, OSError) as exc:
            return _failure(exc)
        return redirect("jireh_workspace_school_questions_history", school_id=school_id,
                        academic_year_id=academic_year_id, revision=saved.revision)
    try:
        configuration = service.read_school_question_configuration(**scope, revision=revision)
    except (service.SubmittedAidError, ValidationError, QuestionnaireValidationError, OSError) as exc:
        return _failure(exc, reading=True)
    row = configuration["catalog"]
    form = None if revision is not None else _SchoolQuestionCatalogForm(initial={
        "action_id": uuid4(), "expected_revision": configuration["head_revision"],
        "catalog_payload": json.dumps(row.catalog_payload if row else {"questions": []},
                                      indent=2, ensure_ascii=False)})
    editor, rows = _question_editor_forms(row, configuration["head_revision"]) if form else (None, None)
    response = _page(request, "school-questions", school=configuration["school"], year=configuration["year"],
        school_question_catalog=row, school_question_catalog_form=form,
        school_question_editor_form=editor, school_question_editor_rows=rows, max_questionnaire_rows=32,
        school_question_catalog_historical=revision is not None,
        school_question_catalog_previous=row.revision - 1 if row and row.revision > 1 else None,
        school_question_catalog_next=row.revision + 1 if row and row.revision < configuration["head_revision"] else None)
    response["Referrer-Policy"] = "same-origin"
    return response


@ensure_csrf_cookie
@csrf_protect
@require_http_methods(["GET", "HEAD", "POST"])
def workspace_school_policy(request, school_id, academic_year_id, revision=None):
    service = _service()
    scope = dict(user=request.user, school_id=school_id, academic_year_id=academic_year_id)
    if request.GET:
        return HttpResponse("Query parameters are not accepted.", status=400)
    if request.method == "POST":
        if revision is not None:
            return HttpResponse("Historical policy revisions are read-only.", status=405,
                                headers={"Allow": "GET, HEAD"})
        initial = "policy_payload" in request.POST
        form = _InitialPolicyForm(request.POST) if initial else _policy_limits_form(request.POST)
        if not _valid_post(request, form):
            return HttpResponse("Invalid policy revision fields.", status=400)
        data = form.cleaned_data
        try:
            if initial:
                service.record_synthetic_aid_policy(**scope, action_id=data["action_id"], plan_id=data["plan_id"],
                    expected_revision=0, version=data["version"], policy_payload=data["policy_payload"])
            else:
                service.publish_school_policy_limits(**scope, action_id=data["action_id"],
                    base_policy_id=data["base_policy_id"], base_policy_sha256=data["base_policy_sha256"],
                    expected_revision=data["expected_revision"], version=data["version"],
                    limits={name: int(data[name] * 100) for name in _POLICY_LIMIT_LABELS})
        except (service.SubmittedAidError, ValidationError, IntegrityError, QuestionnaireValidationError, OSError) as exc:
            return _failure(exc)
        return redirect("jireh_workspace_school_policy", school_id=school_id, academic_year_id=academic_year_id)
    try:
        configuration = service.read_school_policy_configuration(**scope, revision=revision)
    except (service.SubmittedAidError, ValidationError, QuestionnaireValidationError, OSError) as exc:
        return _failure(exc, reading=True)
    row = configuration["policy"]
    response = _page(request, "school-policy", school=configuration["school"], year=configuration["year"],
                     school_policy=_policy(row),
                     school_policy_limits=[{"label": label, "amount": _money(row.policy_payload["limits"][name])}
                                           for name, label in _POLICY_LIMIT_LABELS.items()] if row else [],
                     school_policy_form=_policy_limits_form(row=row) if row and revision is None else None,
                     initial_policy_form=_InitialPolicyForm(initial={"action_id": uuid4(),
                         "plan_id": configuration["plan"].pk})
                         if row is None and revision is None and configuration["plan"] else None,
                     school_policy_previous=row.revision - 1 if row and row.revision > 1 else None,
                     school_policy_next=row.revision + 1 if row and row.revision < configuration["head_revision"] else None,
                     school_policy_historical=revision is not None,
                     school_policy_plan=_policy_plan_readback(configuration["plan"], configuration["plan_data"]))
    response["Referrer-Policy"] = "same-origin"
    return response


def _fixture_choice(value):
    if type(value) is not str or fullmatch(r"[0-9a-f-]{36}:[1-9][0-9]*:[0-9a-f]{64}", value) is None:
        raise ValueError("Invalid fixture choice.")
    identifier, revision, digest = value.split(":")
    fixture_id = UUID(identifier)
    if not fixture_id.int or str(fixture_id) != identifier:
        raise ValueError("Invalid fixture choice.")
    return fixture_id, int(revision), digest


class _ResidenceReviewForm(forms.Form):
    action_id = forms.UUIDField()
    source_version = forms.IntegerField(min_value=1)
    source_digest = forms.RegexField(r"[0-9a-f]{64}", min_length=64, max_length=64)
    document_id = forms.UUIDField()
    confirmed = forms.BooleanField()


@csrf_protect
@require_POST
def workspace_review_submitted_residence(request, school_id, academic_year_id, application_id):
    form = _ResidenceReviewForm(request.POST)
    if not _valid_post(request, form):
        return HttpResponse("Confirm the residence document for this exact submitted version.", status=400)
    service = _service()
    try:
        service.record_submitted_residence_review(
            **_scope(request, school_id, academic_year_id, application_id), **form.cleaned_data)
    except (service.SubmittedAidError, SubmissionContractError, QuestionnaireValidationError,
            ValidationError, IntegrityError, OSError) as exc:
        return _failure(exc)
    return redirect("jireh_workspace_case", school_id, academic_year_id, application_id)


@never_cache
@require_safe
def workspace_submitted_residence_document(request, school_id, academic_year_id, application_id,
                                           source_version, document_id):
    if request.GET:
        return HttpResponse("Query parameters are not accepted.", status=400)
    service = _service()
    try:
        data = service.read_submitted_residence_document(
            **_scope(request, school_id, academic_year_id, application_id),
            source_version=source_version, document_id=document_id,
        )
    except (service.SubmittedAidError, SubmissionContractError, QuestionnaireValidationError) as exc:
        if str(exc) in {"submitted_aid_residence_source_changed", "submitted_aid_residence_review_held",
                        "submitted_aid_residence_document_required"}:
            raise Http404() from None
        return _failure(exc, reading=True)
    response = HttpResponse(data, content_type="application/pdf")
    response["Content-Disposition"] = 'attachment; filename="fictional-residence.pdf"'
    response["X-Content-Type-Options"] = "nosniff"
    return response


class _AssessmentForm(forms.Form):
    action_id = forms.UUIDField(widget=forms.HiddenInput())
    expected_source_version = forms.IntegerField(min_value=1, widget=forms.HiddenInput())
    policy_id = forms.TypedChoiceField(label="Saved school policy", coerce=UUID)
    fixture_id = forms.CharField(label="Registered fictional evidence", widget=forms.Select())
    confirmed = forms.BooleanField(label="Record an assessment using this saved policy and registered evidence.",
                                   widget=forms.CheckboxInput(attrs={"value": "yes"}))

    def __init__(self, policies, fixtures, *args, reference_tax=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.reference_tax = reference_tax
        if reference_tax is not None:
            self.fields["reference_tax_receipt"] = forms.UUIDField(widget=forms.HiddenInput(),
                initial=reference_tax["receipt_id"])
            self.fields["reference_tax_review_digest"] = forms.RegexField(r"[0-9a-f]{64}",
                min_length=64, max_length=64, widget=forms.HiddenInput(), initial=reference_tax["review_digest"])
            self.fields["confirmed"].label = (
                f"I reviewed the current fictional evidence and authorize an assessment using the "
                f"reported {reference_tax['tax_year']} federal income-tax reference amount, not current-year tax liability.")
        self.fields["policy_id"].choices = [("", "Choose saved policy"),
            *((str(row.pk), f"{row.version} · revision {row.revision}") for row in policies)]
        self.fields["fixture_id"].widget.choices = [("", "Choose registered evidence"),
            *((f'{row["fixture_id"]}:{row["fixture_revision"]}:{row["fixture_digest"]}',
               f'{row["fixture_id"]} · evidence revision {row["fixture_revision"]}')
              for row in fixtures)]

    def clean_fixture_id(self):
        value = self.cleaned_data["fixture_id"]
        try:
            choice = _fixture_choice(value)
        except (TypeError, ValueError):
            raise forms.ValidationError("Choose registered evidence from the case.") from None
        if self.reference_tax is not None and not any(
                (str(choice[0]), choice[1], choice[2]) ==
                (row["fixture_id"], row["fixture_revision"], row["fixture_digest"])
                for row in self.reference_tax["fixtures"]):
            raise forms.ValidationError("Choose current reviewed evidence from the case.")
        return choice

    def clean(self):
        values = super().clean()
        if self.reference_tax is not None and (
                str(values.get("reference_tax_receipt")) != self.reference_tax["receipt_id"]
                or values.get("reference_tax_review_digest") != self.reference_tax["review_digest"]):
            raise forms.ValidationError("Review the current tax evidence again.")
        return values


def assessment_form(request, school_id, academic_year_id, application_id, readback, data=None):
    if not readback["can_assess"]:
        return None
    service = _service()
    scope = _scope(request, school_id, academic_year_id, application_id)
    policies = service.read_synthetic_aid_policies(user=request.user, school_id=school_id,
                                                 academic_year_id=academic_year_id)
    # New actions validate this displayed binding atomically in the service.
    # Exact accepted retries use their captured evidence even if the registry changes.
    reference_tax = readback.get("reference_tax_assessment")
    fixtures = (reference_tax["fixtures"] if reference_tax is not None
                else service.read_submitted_aid_fixture_choices(**scope) if data is None else [])
    current_policy = readback["current_policy"]
    policies = [row for row in policies if current_policy is not None and str(row.pk) == current_policy["id"]]
    fixtures = [row for row in fixtures if row["source_version"] == readback["source_version"]
                and current_policy is not None and str(row["policy_id"]) == current_policy["id"]]
    if not policies or (not fixtures and data is None):
        return None
    return _AssessmentForm(policies, fixtures, data=data, reference_tax=reference_tax,
                           initial={"action_id": uuid4(), "expected_source_version": readback["source_version"]})


class _DecisionForm(forms.Form):
    action_id = forms.UUIDField(widget=forms.HiddenInput())
    assessment_id = forms.UUIDField(widget=forms.HiddenInput())
    selection_id = forms.UUIDField(widget=forms.HiddenInput())
    bucket = forms.ChoiceField(choices=tuple(_LABELS.items()), widget=forms.HiddenInput())
    expected_revision = forms.IntegerField(min_value=0, widget=forms.HiddenInput())
    amount = forms.DecimalField(label="Fictional school decision amount (USD)", min_value=Decimal("0"),
                                max_digits=19, decimal_places=2, max_value=Decimal(MAX_CENTS) / 100)
    reason = forms.CharField(max_length=4096, label="Reason for this decision or adjustment (fictional only)",
                             widget=forms.Textarea(attrs={"rows": 4}))
    confirmed = forms.BooleanField(label="I reviewed this assessment and explicitly authorize the amount entered.",
                                   widget=forms.CheckboxInput(attrs={"value": "yes"}))


@csrf_protect
@require_POST
@transaction.atomic
def workspace_record_submitted_assessment(request, school_id, academic_year_id, application_id):
    service = _service()
    if getattr(settings, "JIREH_SYNTHETIC_SUBMITTED_AID_ACCEPTANCE", False) is not True:
        raise Http404()
    if not service.aid_authorized(request.user, school_id, "assess_synthetic_submitted_aid"):
        raise PermissionDenied()
    scope = _scope(request, school_id, academic_year_id, application_id)
    try:
        projection = service.read_director_aid_decisions(**scope)
        if not projection["can_assess"]:
            if projection["assessment_authorized"] and projection["assessment_unavailable_reason"]:
                return HttpResponse(_ASSESSMENT_MESSAGES.get(projection["assessment_unavailable_reason"],
                    "Assessment is unavailable for this application."), status=409)
            raise PermissionDenied()
        form = assessment_form(request, school_id, academic_year_id, application_id, aid_readback(projection), request.POST)
    except (service.SubmittedAidError, SubmissionContractError, QuestionnaireValidationError, OSError) as exc:
        return _failure(exc, reading=True)
    if form is None:
        return HttpResponse("Current assessment authority, saved policy and registered evidence are required.", status=409)
    if not _valid_post(request, form):
        return HttpResponse("An exact source version, saved policy, registered evidence and explicit confirmation are required.", status=400)
    values = dict(form.cleaned_data)
    values.pop("confirmed")
    values["fixture_id"], values["expected_fixture_revision"], values["expected_fixture_digest"] = values["fixture_id"]
    try:
        if form.reference_tax is not None:
            receipt_id = values.pop("reference_tax_receipt")
            review_digest = values.pop("reference_tax_review_digest")
            basis = service.prepare_submitted_geographic_tax_basis(**scope,
                source_version=values["expected_source_version"], policy_id=values["policy_id"], receipt_id=receipt_id)
            if basis.reference_tax_review.review_digest != review_digest:
                return HttpResponse("Review the current tax evidence again.", status=409)
            values["monetary_basis"] = basis
        assessment = service.record_submitted_assessment(**scope, **values)
    except (service.SubmittedAidError, SubmissionContractError, QuestionnaireValidationError,
            ValidationError, IntegrityError, OSError) as exc:
        return _failure(exc)
    return redirect("jireh_workspace_submitted_assessment", school_id, academic_year_id, application_id, assessment.pk)


@require_safe
def workspace_submitted_assessment(request, school_id, academic_year_id, application_id, assessment_id):
    if request.GET:
        return HttpResponse("Query parameters are not accepted.", status=400)
    service = _service()
    scope = _scope(request, school_id, academic_year_id, application_id)
    try:
        projection = service.read_director_aid_decisions(**scope)
        view = service.read_submitted_assessment(**scope, assessment_id=assessment_id)
    except (service.SubmittedAidError, SubmissionContractError, QuestionnaireValidationError, OSError) as exc:
        return _failure(exc, reading=True)
    readback, detail = aid_readback(projection), _assessment(view)
    names = {row["selection_id"]: row for row in readback["students"]}
    for student in detail["students"]:
        source = names[student["selection_id"]]
        student.update(first_name=source["first_name"], last_name=source["last_name"])
    return _render(request, "submitted_assessment", projection=projection, assessment_view=detail)


@ensure_csrf_cookie
@csrf_protect
@require_http_methods(["GET", "HEAD", "POST"])
@transaction.atomic
def workspace_student_aid_decision(request, school_id, academic_year_id, application_id, assessment_id, selection_id, bucket):
    if request.GET:
        return HttpResponse("Query parameters are not accepted.", status=400)
    service = _service()
    scope = _scope(request, school_id, academic_year_id, application_id)
    try:
        projection = service.read_director_aid_decisions(**scope)
        view = service.read_submitted_assessment(**scope, assessment_id=assessment_id)
    except (service.SubmittedAidError, SubmissionContractError, QuestionnaireValidationError, OSError) as exc:
        return _failure(exc, reading=True)
    readback = aid_readback(projection)
    student = next((row for row in readback["students"] if row["selection_id"] == str(selection_id)), None)
    if student is None or bucket not in _LABELS:
        raise Http404()
    slot = next(row for row in student["buckets"] if row["bucket"] == bucket)
    current = (readback["assessment"] is not None and readback["assessment"]["id"] == str(assessment_id)
               and slot["can_decide"])
    release = (slot["can_release"] and slot["decision"] is not None
               and slot["decision"]["assessment_id"] == str(assessment_id))
    form = _DecisionForm(request.POST if request.method == "POST" else None, initial={
        "action_id": uuid4(), "assessment_id": assessment_id, "selection_id": selection_id, "bucket": bucket,
        "expected_revision": slot["revision"], "amount": Decimal(0) if release and not current else None,
    })
    if request.method == "POST":
        if (not _valid_post(request, form) or form.cleaned_data["assessment_id"] != assessment_id
                or form.cleaned_data["selection_id"] != selection_id or form.cleaned_data["bucket"] != bucket):
            return HttpResponse("An exact assessment, student, bucket, revision, amount, reason and explicit confirmation are required.", status=400)
        values = dict(form.cleaned_data)
        values.pop("confirmed")
        values["amount_cents"] = int(values.pop("amount") * 100)
        try:
            service.record_student_bucket_decision(**scope, **values)
        except (service.SubmittedAidError, SubmissionContractError, QuestionnaireValidationError,
                ValidationError, IntegrityError, OSError) as exc:
            return _failure(exc)
        return redirect("jireh_workspace_case", school_id, academic_year_id, application_id)
    return _render(request, "submitted_aid_decision", projection=projection,
                   assessment_view=_assessment(view), aid_student=student, aid_slot=slot,
                   decision_form=form, aid_action_available=current or release, aid_zero_release=release and not current)
