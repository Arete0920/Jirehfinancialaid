"""Signed director award-cycle forms on the existing customer workspace."""

from decimal import Decimal
from uuid import uuid4

from django import forms
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.http import Http404, HttpResponse
from django.shortcuts import redirect
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie
from django.views.decorators.http import require_http_methods

from jireh.financial_aid import director_award_session as cycles
from jireh.financial_aid.director_award_preview import DirectorAwardPreviewError
from jireh.financial_aid.models import SyntheticDirectorAwardSessionEvent as Event
from jireh.financial_aid.submitted_aid import SubmittedAidError, read_director_aid_decisions
from jireh.financial_aid.submitted_aid_policy import MAX_CENTS
from .customer_workspace import _page
from .models import AcademicYear
from .workspace_submitted_aid import _LABELS, _money, aid_readback


_STAGE_LABELS = {
    Event.CONFIGURED: "Configured", Event.BUCKETS_SAVED: "Categories saved",
    Event.AWARDS_STAGED: "Decisions staged", Event.PREVIEWED: "Preview saved",
    Event.COMMITTED: "Committed", Event.VERIFIED: "Verified",
}
_DRAFT = (Event.BUCKETS_SAVED, Event.AWARDS_STAGED, Event.PREVIEWED)
_ROUTE = "jireh_workspace_award_cycle"


class _Action(forms.Form):
    action_id = forms.UUIDField()
    revision = forms.IntegerField(min_value=0, max_value=2147483646)
    operation = forms.ChoiceField(choices=[(name, name) for name in (
        "configure", "buckets", "empty", "remove", "preview", "commit", "verify")])
    session_id = forms.UUIDField(required=False)
    buckets = forms.MultipleChoiceField(choices=list(_LABELS.items()), required=False)
    award_action_id = forms.UUIDField(required=False)
    digest = forms.RegexField(r"\A[0-9a-f]{64}\Z", required=False, max_length=64)
    confirm = forms.BooleanField(required=False)


class _StageAward(forms.Form):
    action_id = forms.UUIDField(widget=forms.HiddenInput)
    award_action_id = forms.UUIDField(widget=forms.HiddenInput)
    slot_revision = forms.IntegerField(min_value=0, max_value=2147483646, widget=forms.HiddenInput)
    cycle = forms.ChoiceField(label="Award cycle")
    amount = forms.DecimalField(label="Decision amount (USD)", min_value=Decimal("0.00"),
                               max_value=Decimal(MAX_CENTS) / 100, max_digits=19, decimal_places=2)
    reason = forms.CharField(label="Decision reason", max_length=4096, widget=forms.Textarea(attrs={"rows": 3}))


def _scope(request, school_id, academic_year_id):
    return dict(user=request.user, school_id=school_id, academic_year_id=academic_year_id)


def _render(request, mode, scope, **context):
    year = AcademicYear.objects.select_related("school").get(
        pk=scope["academic_year_id"], school_id=scope["school_id"])
    response = _page(request, mode, school=year.school, year=year, **context)
    response["Referrer-Policy"] = "same-origin"
    return response


def _valid(request, form, *, multiple=()):
    fields = set(form.fields) | {"csrfmiddlewaretoken"}
    return (set(request.POST) <= fields and not request.FILES
            and all(len(items) == 1 or name in multiple for name, items in request.POST.lists())
            and form.is_valid())


def _conflict():
    return HttpResponse("The award cycle could not be updated. Reopen it and review the current evidence.", status=409)


def _cycle_action(operation, values, scope):
    session_id = values["session_id"]
    command = dict(scope, session_id=session_id, action_id=values["action_id"],
                   expected_revision=values["revision"])
    if operation == "configure":
        cycles.configure_director_session(**command)
    elif operation == "buckets":
        cycles.save_director_session_buckets(**command, buckets=tuple(values["buckets"]))
    elif operation == "empty":
        cycles.stage_director_session_awards(**command, awards=())
    elif operation == "remove":
        cycles.remove_director_session_award(**command, award_action_id=values["award_action_id"])
    elif operation == "preview":
        cycles.preview_director_session(**command)
    elif operation == "commit":
        cycles.commit_director_session(**command, preview_digest=values["digest"], confirm=values["confirm"])
    else:
        cycles.verify_director_session(**command, commit_digest=values["digest"])


@ensure_csrf_cookie
@csrf_protect
@require_http_methods(["GET", "HEAD", "POST"])
def workspace_award_cycles(request, school_id, academic_year_id, session_id=None):
    if request.GET:
        return HttpResponse("Query parameters are not accepted.", status=400)
    scope = _scope(request, school_id, academic_year_id)
    if request.method == "POST":
        form = _Action(request.POST)
        if not _valid(request, form, multiple=("buckets",)):
            return HttpResponse("Review the award cycle form and try again.", status=400)
        values = form.cleaned_data
        operation = values["operation"]
        if operation == "commit" and request.POST.get("confirm") != "yes":
            return HttpResponse("Confirm the exact fictional preview before committing.", status=400)
        if (operation == "configure" and (session_id is not None or values["session_id"] is None)
                or operation != "configure" and (session_id is None or values["session_id"] != session_id)):
            raise Http404()
        try:
            _cycle_action(operation, values, scope)
        except (SubmittedAidError, DirectorAwardPreviewError, ValidationError, IntegrityError):
            return _conflict()
        return redirect(_ROUTE, school_id, academic_year_id, values["session_id"])

    if session_id is None:
        recent = cycles.list_director_sessions(**scope)
        return _render(request, "award-cycles", scope, session_id=uuid4(), action_id=uuid4(),
                     cycles=[row | {"label": _STAGE_LABELS[row["stage"]]} for row in recent])
    receipt, buckets, awards = cycles.read_director_session_details(**scope, session_id=session_id)
    editable = receipt.stage == Event.CONFIGURED or receipt.stage in _DRAFT
    return _render(request, "award-cycle", scope, session_id=session_id,
        action_id=uuid4(), cycle=receipt, stage_label=_STAGE_LABELS[receipt.stage],
        stages=[dict(code=code, label=label) for code, label in _STAGE_LABELS.items()],
        editable=editable, can_stage=receipt.stage in _DRAFT,
        bucket_choices=[dict(code=code, label=label, selected=code in buckets) for code, label in _LABELS.items()],
        awards=[row | {"label": _LABELS[row["bucket"]], "amount": _money(row["amount_cents"])} for row in awards],
        projected=_money(receipt.projected_allocated_cents), budget=_money(receipt.budget_cents))


@ensure_csrf_cookie
@csrf_protect
@require_http_methods(["GET", "HEAD", "POST"])
def workspace_stage_award(request, school_id, academic_year_id, application_id, assessment_id, selection_id, bucket):
    if request.GET:
        return HttpResponse("Query parameters are not accepted.", status=400)
    scope = _scope(request, school_id, academic_year_id)
    if request.method == "POST":
        choice = request.POST.get("cycle", "")
        try:
            identity, revision = choice.split(":")
            identity = forms.UUIDField().clean(identity)
            revision = forms.IntegerField(min_value=1, max_value=2147483646).clean(revision)
        except (ValueError, ValidationError):
            return HttpResponse("Select a saved award cycle.", status=400)
        # Allow the rendered revision to reach the service's exact-retry check.
        form = _StageAward(request.POST)
        form.fields["cycle"].choices = [(choice, choice)]
        if not _valid(request, form):
            return HttpResponse("An exact decision amount and reason are required.", status=400)
        values = form.cleaned_data
        award = cycles.DirectorAwardInput(values["award_action_id"], application_id, assessment_id,
            selection_id, bucket, values["slot_revision"], int(values["amount"] * 100), values["reason"])
        try:
            cycles.add_director_session_award(**scope, session_id=identity, expected_revision=revision,
                                              action_id=values["action_id"], award=award)
        except (SubmittedAidError, DirectorAwardPreviewError, ValidationError, IntegrityError):
            return _conflict()
        return redirect(_ROUTE, school_id, academic_year_id, identity)
    case = dict(scope, application_id=application_id)
    readback = aid_readback(read_director_aid_decisions(**case))
    student = next((row for row in readback["students"] if row["selection_id"] == str(selection_id)), None)
    if student is None or bucket not in _LABELS:
        raise Http404()
    slot = next(row for row in student["buckets"] if row["bucket"] == bucket)
    current = readback["assessment"] and readback["assessment"]["id"] == str(assessment_id) and slot["can_decide"]
    release = (slot["can_release"] and slot["decision"]["assessment_id"] == str(assessment_id))
    recent = cycles.list_director_sessions(**scope)
    choices = []
    for row in recent:
        if row["stage"] in _DRAFT:
            _, selected, _ = cycles.read_director_session_details(**scope, session_id=forms.UUIDField().clean(row["session_id"]))
            if bucket in selected:
                choices.append((f'{row["session_id"]}:{row["revision"]}', f'Award cycle {row["session_id"]}'))
    form = _StageAward(
        initial=dict(action_id=uuid4(), award_action_id=uuid4(), slot_revision=slot["revision"]))
    form.fields["cycle"].choices = choices
    return _render(request, "stage-award", scope, application_id=application_id,
        student=student, slot=slot, form=form, available=bool(choices and (current or release)))
