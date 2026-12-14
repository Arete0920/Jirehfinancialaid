"""Four-section editable fictional questionnaire inside the customer workspace.

The server derives the fixture policy and the allowed contributors for each draft.
No live collection, attestation, submission, assessment or payment is enabled.
"""
import json
from datetime import date
from decimal import Decimal
from hmac import compare_digest
from pathlib import Path
from uuid import uuid4, uuid5

from django import forms
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import transaction
from django.forms import BaseFormSet, formset_factory
from django.http import HttpResponse
from django.shortcuts import redirect
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie
from django.views.decorators.http import require_http_methods

from jireh.financial_aid.fictional_school_questions import (
    fictional_question_label, school_questions_for_draft,
)
from jireh.financial_aid.household_declarations import (
    DEPENDENT_AGE_BANDS, EMPLOYMENT_CHOICES, OPTIONAL_MEMBER_FIELDS,
    household_declaration_rows, household_member_choices,
)
from jireh.financial_aid.questionnaire_candidate import V1_ENUM_CHOICES
from jireh.financial_aid.questionnaire_validation import QuestionnaireValidationError
from jireh.financial_aid.models import AidApplication
from jireh.financial_aid.services import _require_existing_application
from jireh.financial_aid.submission_contract import SubmissionContractError
from .customer_workspace import _page
from .models import HouseholdStudent
from .workspace_financial_profile import DetailedProfileForms, profile_enabled

_SECTIONS = (
    ("income", "Income"),
    ("assets", "Assets"),
    ("liabilities", "Liabilities"),
    ("expenses", "Expenses"),
)
_FLOW = frozenset(("income", "expenses"))
_MEMBER_FIELD = {
    "income": "contributor_id",
    "assets": "owner_member_id",
    "liabilities": "responsible_member_id",
}
_MEMBER_LABEL = {
    "income": "Fictional income contributor",
    "assets": "Fictional asset owner",
    "liabilities": "Fictional person responsible for liability",
}
_FICTIONAL_CONTRIBUTORS = (
    # Keep the original fixture ID so existing encrypted rows retain their attribution.
    ("fictional-contributor-v1", "Fictional contributor 1"),
    ("fictional-contributor-2-v1", "Fictional contributor 2"),
)
_CATALOG = Path(__file__).resolve().parents[3] / "docs" / "questionnaire_v1_field_catalog.json"
_MAX_ROWS = 32
# These are explicitly fictional rehearsal parameters, not approved live policy.
_REPORTING_YEAR = 2026
_MAX_CENTS = 100_000_000


def _categories(section):
    return tuple(value for value in V1_ENUM_CHOICES[f"{section}.items[].category"]
                 if value != "OTHER_APPROVED")


def fictional_questionnaire_policy(draft):
    """Share the exact server-derived fixture contributor and category policy."""
    from jireh.financial_aid.synthetic_questionnaire_storage import FictionalQuestionnairePolicy

    contributors = tuple((str(uuid5(draft.pk, fixture_id)), label)
                         for fixture_id, label in _FICTIONAL_CONTRIBUTORS)
    policy = FictionalQuestionnairePolicy(
        reporting_year=_REPORTING_YEAR, min_cents=0, max_cents=_MAX_CENTS,
        categories=tuple(_categories(section) for section, _ in _SECTIONS),
        member_ids=tuple(member_id for member_id, _ in contributors),
    )
    return policy, contributors


def _date_field(label, earliest=None, latest=None):
    validators, attrs = [], {"type": "date"}
    if earliest is not None:
        validators.append(MinValueValidator(earliest))
        attrs["min"] = earliest.isoformat()
    if latest is not None:
        validators.append(MaxValueValidator(latest))
        attrs["max"] = latest.isoformat()
    return forms.DateField(
        label=label, input_formats=["%Y-%m-%d"],
        validators=validators,
        widget=forms.DateInput(format="%Y-%m-%d", attrs=attrs),
    )


class FictionalAmountForm(forms.Form):
    category = forms.ChoiceField()
    value = forms.DecimalField(label="Amount (USD)")

    def __init__(self, *args, section, contributors, policy, **kwargs):
        super().__init__(*args, **kwargs)
        categories = dict(zip((name for name, _ in _SECTIONS), policy.categories))[section]
        self.fields["category"].choices = [
            ("", "Choose category"),
            *((value, value.replace("_", " ").title()) for value in categories),
        ]
        self.fields["value"] = forms.DecimalField(
            label="Total received (USD)" if section == "income" else (
                "Total spent (USD)" if section == "expenses" else "Balance (USD)"
            ), max_digits=max(3, len(str(policy.max_cents))), decimal_places=2,
            min_value=Decimal(policy.min_cents) / 100, max_value=Decimal(policy.max_cents) / 100,
        )
        earliest, latest = date(policy.reporting_year, 1, 1), date(policy.reporting_year, 12, 31)
        if section in _FLOW:
            self.fields["period_start"] = _date_field("From date", earliest, latest)
            self.fields["period_end"] = _date_field("Through date", earliest, latest)
        else:
            earliest = latest = None
            if policy.balance_date is not None:
                earliest = latest = date.fromisoformat(policy.balance_date)
                self.initial.setdefault("as_of_date", earliest)
            self.fields["as_of_date"] = _date_field("Balance as of", earliest, latest)
        if section in _MEMBER_FIELD:
            self.fields["member"] = forms.ChoiceField(
                label=_MEMBER_LABEL[section], choices=contributors,
                error_messages={"invalid_choice": "Choose a contributor listed for this draft."},
            )
            self.initial.setdefault("member", contributors[0][0])


class RevisionForm(forms.Form):
    revision = forms.IntegerField(
        min_value=0, max_value=2147483646, widget=forms.HiddenInput(),
    )
    policy_sha256 = forms.RegexField(regex=r"\A[0-9a-f]{64}\Z", max_length=64, strip=False,
                                    required=False, widget=forms.HiddenInput())


_BOOLEAN_INPUTS = {"yes": True, "no": False}


def _household_boolean(value):
    if value == "yes":
        return True
    if value == "no":
        return False
    raise ValueError("An explicit yes or no is required.")


class HouseholdMemberForm(forms.Form):
    member_id = forms.CharField(max_length=36, strip=False, widget=forms.HiddenInput())

    def __init__(self, *args, member_id, student_links, detailed_only=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.member_id = member_id
        self.fields["member_id"].required = bool(member_id)
        for name, label in (("role", "Household role"), ("relationship", "Relationship")):
            self.fields[name] = forms.ChoiceField(
                label=label, required=False,
                choices=(("", "Choose an answer"), *((value, value.replace("_", " ").title())
                         for value in V1_ENUM_CHOICES[f"household.members[].{name}"])),
            )
        for name, label in (("resides_in_household", "Resides in this household"),
                            ("financial_contributor", "Financial contributor")):
            self.fields[name] = forms.TypedChoiceField(
                label=label, required=False,
                choices=(("", "Choose Yes or No"), ("yes", "Yes"), ("no", "No")),
                coerce=_household_boolean, empty_value=None,
            )
        self.fields["student_link_id"] = forms.ChoiceField(
            label="Linked student", required=False,
            choices=(("", "No linked student"), *student_links),
        )
        if detailed_only:
            self.fields["employment"] = forms.ChoiceField(
                label="Employment (adults)", required=False, choices=(
                    ("", "Not provided"), *((value, value.replace("_", " ").title()) for value in EMPLOYMENT_CHOICES),
                ),
            )
            self.fields["dependent_age_band"] = forms.ChoiceField(
                label="Age group (dependents)", required=False, choices=(
                    ("", "Not provided"), *zip(DEPENDENT_AGE_BANDS, ("Under 6", "6–11", "12–17", "18 or older")),
                ),
            )

    def clean_member_id(self):
        value = self.cleaned_data["member_id"]
        if value != self.member_id:
            raise forms.ValidationError("The household member identity changed. Reload this page.")
        return value


class _HouseholdMemberFormSet(BaseFormSet):
    def __init__(self, *args, member_ids, saved_student_links, has_saved_declarations, **kwargs):
        self.member_ids = tuple(member_ids)
        self.saved_student_links = saved_student_links
        self.has_saved_declarations = has_saved_declarations
        self.declaration_rows = None
        super().__init__(*args, **kwargs)

    def get_form_kwargs(self, index):
        kwargs = super().get_form_kwargs(index)
        kwargs["member_id"] = self.member_ids[index] if index is not None and index < len(self.member_ids) else ""
        saved_link = self.saved_student_links.get(kwargs["member_id"])
        if saved_link:
            # Preserve only this member's authenticated historical link. A
            # current name or another member's history grants no new choice.
            choices = dict(kwargs["student_links"])
            choices[saved_link] = f"Saved student link: {saved_link}"
            kwargs["student_links"] = tuple(choices.items())
        return kwargs

    def clean(self):
        super().clean()
        if self.initial_form_count() != len(self.member_ids) or self.total_form_count() != len(self.member_ids):
            raise forms.ValidationError("The household member list changed. Reload this page.")
        if any(self.errors):
            return
        for form in self.forms:
            for name in form.fields:
                if len(self.data.getlist(form.add_prefix(name))) != 1:
                    form.add_error(name, "Submit each household declaration field once.")
        if any(self.errors):
            return
        declarations_present = self.has_saved_declarations or any(
            value is not None and value != ""
            for form in self.forms for name, value in form.cleaned_data.items() if name != "member_id"
        )
        if not declarations_present:
            return
        for form in self.forms:
            for name in ("role", "relationship", "resides_in_household", "financial_contributor"):
                if form.cleaned_data[name] is None or form.cleaned_data[name] == "":
                    form.add_error(name, "Choose an explicit answer for every household member.")
        if any(self.errors):
            return
        self.declaration_rows = [
            {**form.cleaned_data, "student_link_id": form.cleaned_data["student_link_id"] or None}
            for form in self.forms
        ]


class _DetailedHouseholdMemberFormSet(_HouseholdMemberFormSet):
    """Editable declaration roster; never creates household access grants."""

    def add_fields(self, form, index):
        super().add_fields(form, index)
        form.fields["DELETE"].label = "Remove this person"

    def clean(self):
        BaseFormSet.clean(self)
        if (self.initial_form_count() != len(self.member_ids)
                or self.total_form_count() < len(self.member_ids)):
            raise forms.ValidationError("The household member list changed. Reload this page.")
        active = []
        removed = False
        for index, form in enumerate(self.forms):
            expected = self.member_ids[index] if index < len(self.member_ids) else ""
            # Django normally ignores invalid deleted forms. Check their
            # server-issued identities too, before accepting any deletion.
            if self.data.getlist(form.add_prefix("member_id")) != [expected]:
                raise forms.ValidationError("The household member identity changed. Reload this page.")
            if form.cleaned_data.get("DELETE"):
                removed = True
                continue
            if form.errors:
                continue
            if index >= len(self.member_ids) and not form.has_changed():
                continue
            for name in form.fields:
                if name == "DELETE":
                    continue
                if name in OPTIONAL_MEMBER_FIELDS and not form.initial.get(name) and form.add_prefix(name) not in self.data:
                    continue
                if len(self.data.getlist(form.add_prefix(name))) != 1:
                    form.add_error(name, "Submit each household declaration field once.")
            active.append(form)
        if any(form.errors for form in active) or any(self.errors):
            return
        declared = self.has_saved_declarations or removed or any(
            value is not None and value != ""
            for form in active for name, value in form.cleaned_data.items()
            if name not in ("member_id", "DELETE")
        )
        if not declared:
            return
        if not active:
            raise forms.ValidationError("Include at least one household member.")
        for form in active:
            for name in ("role", "relationship", "resides_in_household", "financial_contributor"):
                if form.cleaned_data.get(name) is None or form.cleaned_data.get(name) == "":
                    form.add_error(name, "Choose an explicit answer or remove the unused person.")
        if any(form.errors for form in active):
            return
        self.declaration_rows = [
            {**{name: value for name, value in form.cleaned_data.items()
                if name != "DELETE" and (name not in OPTIONAL_MEMBER_FIELDS or value)},
             "member_id": form.member_id or str(uuid4()),
             "student_link_id": form.cleaned_data["student_link_id"] or None}
            for form in active
        ]


def _household_formset(saved, member_ids, draft, data=None, *, detailed_only=False):
    members = saved.get("household", {}).get("members", [])
    saved_members = {row["member_id"]: row for row in members}
    initial = []
    for member_id in member_ids:
        row = dict(saved_members.get(member_id, {}))
        row["member_id"] = member_id
        for name in ("resides_in_household", "financial_contributor"):
            value = row.get(name)
            row[name] = "yes" if value is True else "no" if value is False else ""
        row["student_link_id"] = row.get("student_link_id") or ""
        initial.append(row)
    links = HouseholdStudent.objects.for_school(draft.school_id).filter(
        household_id=draft.household_id,
    ).select_related("student").order_by("pk")
    student_links = tuple((str(link.pk), str(link.student)) for link in links)
    if detailed_only:
        formset_class = formset_factory(
            HouseholdMemberForm, formset=_DetailedHouseholdMemberFormSet, extra=0, can_delete=True,
            min_num=1, max_num=_MAX_ROWS, validate_min=True, validate_max=True, absolute_max=_MAX_ROWS,
        )
    else:
        formset_class = formset_factory(
            HouseholdMemberForm, formset=_HouseholdMemberFormSet, extra=0,
            min_num=len(member_ids), max_num=len(member_ids),
            validate_min=True, validate_max=True, absolute_max=len(member_ids),
        )
    return formset_class(
        data=data, prefix="household", initial=initial, member_ids=member_ids,
        saved_student_links={member_id: row.get("student_link_id") for member_id, row in saved_members.items()},
        has_saved_declarations=bool(members),
        form_kwargs={"student_links": student_links, "detailed_only": detailed_only},
    )


def _household_field_names(formset):
    return {field.html_name for form in (formset.management_form, *formset.forms) for field in form}


class SchoolQuestionForm(forms.Form):
    def __init__(self, question_set, data=None):
        super().__init__(data=data, prefix="school")
        saved = {answer.definition.definition_id: answer for answer in question_set.saved}
        current = {definition.question_key: definition for definition in question_set.current}
        controllers = {definition.required_when.question_key for definition in question_set.current
                       if definition.required_when is not None}
        for definition in question_set.definitions:
            field = f"question-{definition.question_key}"
            previous = saved.get(definition.definition_id)
            reanswer = previous is not None and previous.definition.version != definition.version
            value = previous.value if previous is not None and not reanswer else None
            options = {"required": False, "label": fictional_question_label(definition),
                       "error_messages": {"invalid_choice": "Choose a listed fictional answer."}}
            active = current.get(definition.question_key)
            if active is not None and active.required_when is not None:
                condition = active.required_when
                value_label = ("Yes" if condition.equals else "No") if type(condition.equals) is bool else condition.equals
                options["help_text"] = f"Required before review when {fictional_question_label(current[condition.question_key])} is answered {value_label}."
            elif definition.question_key in controllers:
                options["help_text"] = "Answer before review to determine which additional school questions are required."
            if reanswer:
                options["help_text"] = ("A current answer is needed for the revised question. Your original submitted answer remains in history. "
                                        + options.get("help_text", ""))
            if definition.answer_type == "boolean":
                self.fields[field] = forms.TypedChoiceField(
                    choices=(("", "Unanswered"), ("yes", "Yes"), ("no", "No")),
                    coerce=_BOOLEAN_INPUTS.__getitem__, empty_value=None, **options,
                )
                self.initial[field] = "yes" if value is True else "no" if value is False else ""
            else:
                self.fields[field] = forms.ChoiceField(
                    choices=(("", "Unanswered"), *((item, item) for item in definition.enum_options)),
                    **options,
                )
                self.initial[field] = value or ""
            self.fields[f"{field}-version"] = forms.CharField(
                max_length=160, strip=False, widget=forms.HiddenInput(),
            )
            self.initial[f"{field}-version"] = definition.version
        self.definitions = question_set.definitions

    def rows(self):
        rows = []
        for definition in self.definitions:
            field = f"question-{definition.question_key}"
            if self.cleaned_data[f"{field}-version"] != definition.version:
                raise QuestionnaireValidationError("school_question_binding_invalid")
            answer = self.cleaned_data[field]
            if answer is not None and answer != "":
                rows.append({"definition_id": str(definition.definition_id),
                             "definition_version": definition.version, "answer": answer})
        return rows


_AmountFormSet = formset_factory(
    FictionalAmountForm, extra=1, can_delete=True, max_num=_MAX_ROWS,
    validate_max=True, absolute_max=_MAX_ROWS,
)


def _initial(section, rows):
    result = []
    for row in rows:
        dates = ("period_start", "period_end") if section in _FLOW else ("as_of_date",)
        initial = {
            "category": row["category"],
            "value": Decimal(row["amount" if section in _FLOW else "balance"]) / 100,
            **{name: row[name] for name in dates},
        }
        if section in _MEMBER_FIELD:
            initial["member"] = row[_MEMBER_FIELD[section]]
        result.append(initial)
    return result


def _formsets(saved, contributors, data=None, *, policy):
    return [
        {
            "section": section,
            "title": title,
            "count": len(saved.get(section, [])),
            "formset": _AmountFormSet(
                data=data, prefix=section, initial=_initial(section, saved.get(section, [])),
                form_kwargs={"section": section, "contributors": contributors, "policy": policy},
            ),
        }
        for section, title in _SECTIONS
    ]


def _financial_field_names(groups):
    names = set()
    for group in groups:
        formset = group["formset"]
        for form in (formset.management_form, *formset.forms):
            names.update(field.html_name for field in form)
    return names


def _rows(groups):
    answers = {}
    for group in groups:
        section = group["section"]
        rows = []
        for form in group["formset"].forms:
            values = form.cleaned_data
            if not values or values.get("DELETE"):
                continue
            row = {"category": values["category"]}
            if section in _FLOW:
                row.update(
                    amount=int(values["value"] * 100),
                    period_start=values["period_start"].isoformat(),
                    period_end=values["period_end"].isoformat(),
                )
            else:
                row.update(
                    balance=int(values["value"] * 100),
                    as_of_date=values["as_of_date"].isoformat(),
                )
            if section in _MEMBER_FIELD:
                row[_MEMBER_FIELD[section]] = values["member"]
            rows.append(row)
        if rows:
            answers[section] = rows
    return answers


def _render(request, draft, groups, revision_form, revision, *, school_form, household_formset, policy, profile_forms=None, error="", status=200):
    response = _page(
        request, "questionnaire", household=draft.household, year=draft.academic_year,
        questionnaire_groups=groups, revision_form=revision_form, saved_revision=revision,
        school_question_form=school_form, household_formset=household_formset,
        questionnaire_error=error, max_questionnaire_rows=_MAX_ROWS,
        reporting_year=policy.reporting_year,
        profile_policy_bound=policy.detailed_treatment_sha256 is not None,
        profile_groups=profile_forms.groups if profile_forms is not None else (),
        detailed_profile_saved=bool(profile_forms is not None and profile_forms.saved),
        profile_default_mode=("legacy" if profile_forms is not None and not profile_forms.saved
                              and any(group["count"] for group in groups) else "detailed"),
    )
    response.status_code = status
    # Native same-origin form POSTs need an Origin/Referer accepted by CSRF.
    # Never send the questionnaire URL as a referrer to another origin.
    response["Referrer-Policy"] = "same-origin"
    return response


def _unavailable():
    return HttpResponse("Fictional questionnaire unavailable.", status=503)


@ensure_csrf_cookie
@csrf_protect
@require_http_methods(["GET", "POST", "HEAD"])
@transaction.atomic
def workspace_questionnaire(request, school_id, household_id, academic_year_id):
    if getattr(settings, "JIREH_SYNTHETIC_QUESTIONNAIRE_STORAGE", False) is not True:
        raise PermissionDenied("Fictional questionnaire disabled.")
    scope = dict(
        user=request.user, school_id=school_id, household_id=household_id,
        academic_year_id=academic_year_id,
    )
    if request.GET:
        return HttpResponse("Query parameters are not accepted.", status=400)
    draft = _require_existing_application(**scope)
    if draft.status == AidApplication.STATUS_SUBMITTED:
        if request.method == "POST":
            return HttpResponse("Submitted applications are read-only.", status=409)
        from jireh.financial_aid.synthetic_amendments import read_effective_family_submission
        from jireh.financial_aid.synthetic_final_submission import receipt_metadata
        from .workspace_amendments import _proposal_sections

        try:
            evidence = read_effective_family_submission(**scope)
            snapshot = evidence["original_submission"]
        except (SubmissionContractError, QuestionnaireValidationError):
            return _unavailable()
        return _page(
            request, "questionnaire", household=draft.household, year=draft.academic_year,
            submitted=True, submission_receipt=receipt_metadata(snapshot),
            effective_version=evidence["version"], submission_withdrawn=evidence["withdrawn"],
            saved_revision=snapshot.questionnaire_revision,
            submitted_sections=_proposal_sections(evidence["answers"], draft),
            submitted_household_members=household_declaration_rows(evidence["answers"]),
            submitted_school_questions=evidence["school_questions"],
        )
    # This optional dependency must not break the existing basic local demo.
    try:
        from jireh.financial_aid.synthetic_questionnaire_storage import (
            _locked_draft, _policy_fingerprint, _policy_for_draft,
            read_fictional_questionnaire,
            save_fictional_questionnaire,
        )
    except ImportError:
        return _unavailable()
    key = getattr(settings, "JIREH_SYNTHETIC_QUESTIONNAIRE_KEY", None)
    try:
        # Publication and grant revocation use this same school-first lock.
        # Hold it through first-save assignment so the displayed policy cannot
        # be replaced between the server's comparison and persistence.
        draft = _locked_draft(**scope)
        revision, saved = read_fictional_questionnaire(**scope, key=key)
        fixture_policy, contributors = fictional_questionnaire_policy(draft)
        policy = _policy_for_draft(draft, key, fixture_policy)
        contributors = household_member_choices(saved, contributors)
        fingerprint = _policy_fingerprint(policy)
        questions = school_questions_for_draft(draft, saved.get("school_questions", []))
        catalog = json.loads(_CATALOG.read_text(encoding="utf-8"))
        # Never silently substitute a different contributor on correction.
        if any(row.get(field) not in policy.member_ids
               for section, field in _MEMBER_FIELD.items()
               for row in saved.get(section, [])):
            return _unavailable()
    except (QuestionnaireValidationError, OSError, UnicodeError, json.JSONDecodeError):
        return _unavailable()
    detailed_only = policy.detailed_treatment_sha256 is not None
    profile_forms = DetailedProfileForms(saved, policy) if profile_enabled(policy, draft=draft) else None
    if detailed_only and profile_forms is None:
        return _unavailable()
    if request.method != "POST":
        groups = [] if detailed_only else _formsets(saved, contributors, policy=policy)
        return _render(request, draft, groups,
                       RevisionForm(initial={"revision": revision, "policy_sha256": fingerprint}), revision,
                       school_form=SchoolQuestionForm(questions),
                       household_formset=_household_formset(saved, policy.member_ids, draft,
                                                            detailed_only=detailed_only), policy=policy,
                       profile_forms=profile_forms)
    if request.content_type != "application/x-www-form-urlencoded":
        return HttpResponse("Invalid fictional form.", status=400)
    revision_form = RevisionForm(request.POST)
    if len(request.POST.getlist("revision")) != 1 or not revision_form.is_valid():
        return HttpResponse("Invalid revision.", status=400)
    if revision_form.cleaned_data["revision"] != revision:
        return HttpResponse("Saved draft changed. Return to the questionnaire and reload.", status=409)
    posted_policy = revision_form.cleaned_data["policy_sha256"]
    if len(request.POST.getlist("policy_sha256")) > 1:
        return HttpResponse("Invalid fictional form.", status=400)
    if ((policy.revision_id is not None or posted_policy)
            and not compare_digest(posted_policy, fingerprint)):
        return HttpResponse("School policy changed. Reload the questionnaire before saving.", status=409)
    groups = [] if detailed_only else _formsets(saved, contributors, request.POST, policy=policy)
    household_posted = any(name.startswith("household-") for name in request.POST)
    household_formset = _household_formset(
        saved, policy.member_ids, draft, request.POST if detailed_only and household_posted else None,
        detailed_only=detailed_only,
    )
    household_fields = _household_field_names(household_formset)
    school_form = SchoolQuestionForm(questions)
    expected_school_fields = {school_form.add_prefix(name) for name in school_form.fields}
    posted_fields = set(request.POST)
    profile_posted = any(name.startswith("profile_") for name in posted_fields)
    if detailed_only and not profile_posted:
        return HttpResponse("Detailed financial answers are required.", status=400)
    if profile_posted and profile_forms is not None:
        profile_forms = DetailedProfileForms(saved, policy, request.POST)
    profile_fields = profile_forms.field_names() if profile_forms is not None else set()
    allowed_fields = (set(revision_form.fields) | {"csrfmiddlewaretoken"} | expected_school_fields
                      | _financial_field_names(groups) | household_fields | profile_fields)
    resume_step = request.POST.get("resume_step")
    if profile_forms is not None:
        allowed_fields.add("resume_step")
    if posted_fields - allowed_fields or any(len(request.POST.getlist(name)) != 1 for name in posted_fields):
        return HttpResponse("Invalid fictional form.", status=400)
    if resume_step is not None:
        # Navigation only: never trust a client URL or persist the location
        # as financial evidence. The GET query-parameter contract is unchanged.
        valid_steps = {"household", *(group["prefix"] for group in profile_forms.groups)}
        if expected_school_fields:
            valid_steps.add("school")
        if not profile_posted or resume_step not in valid_steps:
            return HttpResponse("Invalid questionnaire section.", status=400)
    school_fields = posted_fields & expected_school_fields
    posted_household_fields = posted_fields & household_fields
    if posted_household_fields and not detailed_only:
        household_formset = _household_formset(saved, policy.member_ids, draft, request.POST)
    household_valid = not posted_household_fields or household_formset.is_valid()
    if school_fields:
        school_form = SchoolQuestionForm(questions, request.POST)
    school_valid = not school_fields or (school_fields == expected_school_fields and school_form.is_valid())
    valid = [group["formset"].is_valid() for group in groups]
    # Management fields are client-controlled. A truncated formset must never
    # silently remove existing financial rows; explicit DELETE is required.
    if not household_valid or not school_valid or not all(valid) or any(
        group["formset"].initial_form_count() != group["count"]
        or group["formset"].total_form_count() < group["count"]
        for group in groups
    ):
        return _render(request, draft, groups, revision_form, revision,
                       school_form=school_form, household_formset=household_formset, policy=policy,
                       profile_forms=profile_forms, error="Correct the highlighted fictional rows.", status=400)
    try:
        answers = _rows(groups)
        if profile_posted and profile_forms is not None:
            profile = profile_forms.clean()
            if profile is not None:
                answers["financial_profile"] = profile
        if posted_household_fields and household_formset.declaration_rows is not None:
            answers["household"] = {"members": household_formset.declaration_rows}
        if school_fields:
            answers["school_questions"] = school_form.rows()
        save_fictional_questionnaire(
            **scope, key=key, expected_revision=revision,
            catalog=catalog, policy=policy, answers=answers,
            allow_detailed_roster_change=detailed_only and "household" in answers,
        )
    except QuestionnaireValidationError as exc:
        code = str(exc)
        if code == "questionnaire_revision_conflict":
            return HttpResponse("Saved draft changed. Return to the questionnaire and reload.", status=409)
        if code == "consent_collection_required":
            return HttpResponse("Record fictional collection consent on the annual application before saving answers.", status=409)
        error = "Fictional rows do not satisfy the reviewed test policy."
        if code == "detailed_profile_invalid":
            error = "Check detailed entries: choose housing or vehicle status, use the correct fields, and supply dates for balances."
        if code == "school_question_binding_invalid":
            error = "School question versions do not match. Reload the questionnaire and try again."
        return _render(request, draft, groups, revision_form, revision,
                       school_form=school_form, household_formset=household_formset,
                       policy=policy, profile_forms=profile_forms, error=error, status=400)
    # Never render uncommitted form input as success. GET reloads encrypted DB state.
    response = redirect("jireh_workspace_questionnaire", school_id, household_id, academic_year_id)
    if resume_step is not None:
        response["Location"] += "#questionnaire-resume-" + resume_step
    return response
