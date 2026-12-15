"""Disposable HTML adapter for the existing customer workflow, not live routing."""
import json
import secrets
from decimal import Decimal
from functools import wraps
from uuid import UUID

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError
from django.http import Http404, HttpResponse, HttpResponseNotFound, HttpResponseForbidden
from django.shortcuts import get_object_or_404, render
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie
from django.views.decorators.http import require_POST, require_safe

from jireh.financial_aid.family_views import family_annual_draft
from jireh.financial_aid.models import AidApplication
from jireh.financial_aid.questionnaire_validation import QuestionnaireValidationError
from jireh.financial_aid.services import child_selection_commands
from jireh.financial_aid.submission_contract import SubmissionContractError
from jireh.financial_aid.views import staff_application_detail, staff_application_index, staff_draft_workload
from jireh.schools.access import require_aid_director_access, require_household_access
from jireh.schools.fictional_need_decisions import read_signed_family_decision
from jireh.schools.models import AcademicYear, FictionalContributorDecision, HouseholdAccess, SchoolStaffAccess
from jireh.schools.session_views import end_session
from jireh.schools.views import household_students
from jireh.schools.workspace_contributor_exception import can_read_contributor_review
from .customer_contributor_sessions import CONTRIBUTOR_SESSION_KEY
from .customer_director_sessions import (
    DIRECTOR_SESSION_KEY, _director_credentials, _pending, director_session_authorized,
    disposable_identity_context,
)
from .customer_family_sessions import FAMILY_SESSION_KEY, family_session_eligible
from .customer_onboarding import ONBOARDING_SESSION_KEY, first_household_eligible
from .customer_urls import customer_core_available
from .customer_financial_policy import (
    durable_scope_mode, durable_route_scope_allowed, durable_family_home_rows, durable_director_home_rows,
    financial_profile_available, financial_school_allowed, financial_scope_allowed,
)

_SCOPE_LIMIT = 100
_NIL = UUID(int=0)
_SECOND = UUID(int=1)


def portal_only(view, *, contributor_endpoint=False):
    """No demo settings, unmarked identity, real runtime or insecure transport."""
    @never_cache
    @wraps(view)
    def guarded(request, *args, **kwargs):
        from .restricted_admission import restricted_profile_available, restricted_profile_requested

        context = (restricted_profile_available("customer") if restricted_profile_requested()
                   else disposable_identity_context())
        if (not context or not customer_core_available(request)
                or getattr(settings, "JIREH_CUSTOMER_PORTAL_ACCEPTANCE", False) is not True):
            response = HttpResponseNotFound()
        else:
            try:
                if durable_scope_mode() and "school_id" in kwargs:
                    if "household_id" in kwargs:
                        if not _family_allowed(request):
                            raise PermissionDenied()
                        require_household_access(request.user, school_id=kwargs["school_id"],
                                                 household_id=kwargs["household_id"])
                    elif not _director_allowed(request, kwargs["school_id"]):
                        raise PermissionDenied()
                if durable_scope_mode() and contributor_endpoint:
                    # Only the explicit opaque contributor routes bypass the
                    # family/director scope shape; handlers revalidate grants.
                    if set(kwargs) != {"grant_id"} or type(kwargs["grant_id"]) is not UUID or not kwargs["grant_id"].int:
                        raise Http404()
                elif not durable_route_scope_allowed(**kwargs):
                    raise Http404()
                response = view(request, *args, **kwargs)
            except PermissionDenied:
                response = HttpResponseForbidden()
            except Http404:
                response = HttpResponseNotFound()
            except DatabaseError:
                response = HttpResponse("Service unavailable.", status=503)
        response["X-Content-Type-Options"] = "nosniff"
        response["X-Frame-Options"] = "DENY"
        response.setdefault("Referrer-Policy", "no-referrer")
        response["X-Robots-Tag"] = "noindex, nofollow"
        return response
    return guarded


def _page(request, mode, **context):
    nonce = secrets.token_urlsafe(24)
    template = "jireh/customer_portal_auth.html" if mode == "auth" else "jireh/customer_workspace.html"
    response = render(request, template, {
        "mode": mode, "csp_nonce": nonce, "authenticated": request.user.is_authenticated,
        "nil_school": _NIL, "nil_household": _SECOND, **context,
    })
    response["Content-Security-Policy"] = (
        f"default-src 'none'; style-src 'nonce-{nonce}'; script-src 'nonce-{nonce}'; "
        "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    )
    return response


def _family_allowed(request):
    return (
        request.user.is_authenticated and request.session.get(FAMILY_SESSION_KEY) is True
        and DIRECTOR_SESSION_KEY not in request.session and ONBOARDING_SESSION_KEY not in request.session
        and CONTRIBUTOR_SESSION_KEY not in request.session
        and getattr(settings, "JIREH_CUSTOMER_FAMILY_SESSION_ACCEPTANCE", False) is True
        and family_session_eligible(request.user)
    )


def _director_allowed(request, school_id):
    return (
        request.user.is_authenticated and FAMILY_SESSION_KEY not in request.session
        and ONBOARDING_SESSION_KEY not in request.session and CONTRIBUTOR_SESSION_KEY not in request.session
        and director_session_authorized(request, school_id)
    )


def _auth(request, **context):
    return _page(request, "auth", **context)


@ensure_csrf_cookie
@require_safe
def portal_home(request):
    if _family_allowed(request):
        if durable_scope_mode():
            rows = durable_family_home_rows(request.user.pk, _SCOPE_LIMIT + 1)
            return _page(request, "home", families=rows[:_SCOPE_LIMIT], scopes_truncated=len(rows) > _SCOPE_LIMIT)
        rows = list(HouseholdAccess.objects.filter(
            user_id=request.user.pk, is_active=True, household__is_active=True,
            household__school__is_active=True, household__school__academic_years__isnull=False,
        ).order_by("household__school__name", "household__name", "household_id",
                   "-household__school__academic_years__start_date", "household__school__academic_years__pk").values(
            "household_id", "household__name", "household__school_id", "household__school__name",
            "household__school__academic_years__pk", "household__school__academic_years__name",
        )[:_SCOPE_LIMIT + 1])
        return _page(request, "home", families=rows[:_SCOPE_LIMIT], scopes_truncated=len(rows) > _SCOPE_LIMIT)
    marker = request.session.get(DIRECTOR_SESSION_KEY)
    if isinstance(marker, dict) and request.user.is_authenticated:
        try:
            school_id = UUID(marker.get("school", ""))
        except (TypeError, ValueError, AttributeError):
            return _auth(request)
        if _director_allowed(request, school_id):
            if durable_scope_mode():
                rows = durable_director_home_rows(school_id, _SCOPE_LIMIT + 1)
                return _page(request, "home", directors=rows[:_SCOPE_LIMIT], scopes_truncated=len(rows) > _SCOPE_LIMIT)
            rows = list(SchoolStaffAccess.objects.filter(
                user_id=request.user.pk, school_id=school_id, is_active=True, school__is_active=True,
                role=SchoolStaffAccess.ROLE_AID_DIRECTOR, school__academic_years__isnull=False,
            ).order_by("-school__academic_years__start_date", "school__academic_years__pk").values(
                "school_id", "school__name", "school__academic_years__pk", "school__academic_years__name",
            )[:_SCOPE_LIMIT + 1])
            return _page(request, "home", directors=rows[:_SCOPE_LIMIT], scopes_truncated=len(rows) > _SCOPE_LIMIT)
        if FAMILY_SESSION_KEY not in request.session and ONBOARDING_SESSION_KEY not in request.session:
            from .customer_director_sessions import director_session_available
            if director_session_available(request):
                try:
                    _pending(request, school_id)
                except PermissionDenied:
                    return _auth(request)
                refs = list(_director_credentials(request.user, school_id).order_by("pk").values_list(
                    "credential_id_digest", flat=True,
                )[:21])
                if 0 < len(refs) <= 20:
                    return _auth(request, pending_school=school_id, credential_refs=refs)
    if (request.user.is_authenticated and request.session.get(ONBOARDING_SESSION_KEY) is True
            and FAMILY_SESSION_KEY not in request.session and DIRECTOR_SESSION_KEY not in request.session
            and getattr(settings, "JIREH_CUSTOMER_FAMILY_SESSION_ACCEPTANCE", False) is True
            and getattr(settings, "JIREH_CUSTOMER_ONBOARDING_ACCEPTANCE", False) is True
            and first_household_eligible(request.user)):
        return _auth(request, redeem=True)
    return _auth(request)


@csrf_protect
@require_POST
def portal_logout(request):
    if not request.user.is_authenticated:
        raise PermissionDenied()
    return end_session(request)


@ensure_csrf_cookie
@require_safe
def portal_family(request, school_id, household_id, academic_year_id):
    if not _family_allowed(request):
        raise PermissionDenied()
    household = require_household_access(request.user, school_id=school_id, household_id=household_id)
    year = get_object_or_404(AcademicYear.objects.for_school(school_id), pk=academic_year_id)
    scope = dict(school_id=school_id, household_id=household_id, academic_year_id=academic_year_id)
    draft_response = family_annual_draft(request, **scope)
    if draft_response.status_code not in (200, 404):
        return draft_response
    draft = json.loads(draft_response.content) if draft_response.status_code == 200 else None
    commands, roster_locked = {}, False
    submitted = draft is not None and draft["status"] == AidApplication.STATUS_SUBMITTED
    submission_receipt = None
    effective = None
    submitted_aid = None
    if submitted:
        from jireh.financial_aid.synthetic_amendments import read_effective_family_submission
        from jireh.financial_aid.synthetic_final_submission import receipt_metadata
        from jireh.financial_aid.submitted_aid import SubmittedAidError, read_family_aid_decisions
        from jireh.schools.workspace_submitted_aid import aid_readback

        try:
            effective = read_effective_family_submission(user=request.user, **scope)
            submission_receipt = receipt_metadata(effective["original_submission"])
            submitted_aid = aid_readback(read_family_aid_decisions(user=request.user, **scope))
        except (SubmittedAidError, SubmissionContractError, QuestionnaireValidationError, OSError):
            return HttpResponse("Submitted record unavailable.", status=503)
        children = [{"id": child["student_id"], "first_name": child["first_name"],
                     "last_name": child["last_name"], "selected": True} for child in effective["children"]]
        roster_locked = True
    else:
        students = household_students(request, school_id, household_id)
        if students.status_code != 200:
            return students
        if draft is not None:
            roster_draft, commands, roster_locked = child_selection_commands(user=request.user, **scope)
            if str(roster_draft.pk) != draft["id"]:
                raise Http404()
        children = [{**student, "selected": False, **commands.get(student["id"], {})}
                    for student in json.loads(students.content)["students"]]
    from jireh.financial_aid.information_request_storage import information_requests_available

    selected_count = sum(child["selected"] for child in children)
    financial = financial_scope_allowed(school_id, household_id, academic_year_id)
    family_decision = read_signed_family_decision(
        user=request.user, school_id=school_id, household_id=household_id, year_id=academic_year_id,
    ) if financial and draft is not None else None
    if family_decision is not None:
        family_decision["dollars"] = f'{Decimal(family_decision["amount_cents"]) / 100:,.2f}'
    consent = None
    final_submission_enabled = False
    if financial and draft is not None and not submitted:
        from jireh.schools.workspace_consent import consent_context
        from jireh.financial_aid.synthetic_final_submission import fixture_final_submission_allowed

        consent = consent_context(user=request.user, **scope)
        final_submission_enabled = fixture_final_submission_allowed(school_id, household_id, academic_year_id)
    response = _page(request, "family", household=household, year=year, draft=draft, family_decision=family_decision,
                     children=children, selected_count=selected_count, roster_locked=roster_locked, questionnaire_enabled=financial,
                     documents_enabled=financial, review_enabled=financial, consent=consent,
                     submitted=submitted, submission_receipt=submission_receipt,
                     correspondence_available=submitted and information_requests_available(),
                     submitted_aid=submitted_aid,
                     effective_version=effective["version"] if effective is not None else None,
                     submission_withdrawn=effective["withdrawn"] if effective is not None else False,
                     final_submission_enabled=final_submission_enabled)
    if consent is not None:
        # Native HTTPS consent forms need a same-origin Origin or Referer for CSRF.
        # Never send the household URL as a referrer to another origin.
        response["Referrer-Policy"] = "same-origin"
    return response


@ensure_csrf_cookie
@require_safe
def portal_director(request, school_id, academic_year_id):
    if not _director_allowed(request, school_id):
        raise PermissionDenied()
    school = require_aid_director_access(request.user, school_id=school_id)
    year = get_object_or_404(AcademicYear.objects.for_school(school_id), pk=academic_year_id)
    inventory = staff_application_index(request, school_id, academic_year_id)
    if inventory.status_code != 200:
        return inventory
    workload = staff_draft_workload(request, school_id, academic_year_id)
    if workload.status_code != 200:
        return workload
    inventory = json.loads(inventory.content)
    from jireh.financial_aid.information_request_storage import information_requests_available, list_information_request_receipts
    from jireh.financial_aid.information_request_contract import Action, InformationRequestError, Role
    from jireh.financial_aid.synthetic_amendments import amendment_review_authorized

    if information_requests_available() and amendment_review_authorized(request.user, school_id):
        for case in inventory["applications"]:
            if case["status"] != AidApplication.STATUS_SUBMITTED:
                continue
            try:
                entries = list_information_request_receipts(user=request.user, role=Role.DIRECTOR, school_id=school_id,
                    academic_year_id=academic_year_id, application_id=UUID(case["id"]))
            except (Http404, PermissionDenied):
                continue
            except InformationRequestError:
                return HttpResponse("Correspondence status unavailable.", status=503)
            stages = {entry.stage for entry in entries if entry.current_source}
            if Action.RESPOND in stages:
                case["correspondence_status"] = "Response ready for school review"
            elif Action.PUBLISH in stages:
                case["correspondence_status"] = "Waiting for family response"
            elif Action.RESUME in stages:
                case["correspondence_status"] = "Correspondence reviewed"
    submitted_aid_summary = None
    school_policy_configurable = False
    if financial_school_allowed(school_id, academic_year_id):
        from jireh.financial_aid.submitted_aid import SubmittedAidError, aid_authorized, read_school_aid_totals
        from jireh.financial_aid.submitted_aid_policy import PERMISSIONS
        from jireh.schools.workspace_submitted_aid import aid_summary

        school_policy_configurable = (
            getattr(settings, "JIREH_SYNTHETIC_SUBMITTED_AID_ACCEPTANCE", False) is True
            and aid_authorized(request.user, school_id, PERMISSIONS["configure"]))

        try:
            submitted_aid_summary = aid_summary(read_school_aid_totals(
                user=request.user, school_id=school_id, academic_year_id=academic_year_id,
            ))
        except Http404:
            # A partially admitted school cannot expose a misleading budget.
            if not durable_scope_mode():
                raise
        except (SubmittedAidError, SubmissionContractError, QuestionnaireValidationError, OSError):
            return HttpResponse("Submitted aid summary unavailable.", status=503)
    return _page(request, "director", school=school, year=year,
                 inventory=inventory, workload=json.loads(workload.content),
                 submitted_aid_summary=submitted_aid_summary, school_policy_configurable=school_policy_configurable)


@ensure_csrf_cookie
@require_safe
def portal_case(request, school_id, academic_year_id, application_id):
    if not _director_allowed(request, school_id):
        raise PermissionDenied()
    school = require_aid_director_access(request.user, school_id=school_id)
    year = get_object_or_404(AcademicYear.objects.for_school(school_id), pk=academic_year_id)
    result = staff_application_detail(request, school_id, academic_year_id, application_id)
    if result.status_code != 200:
        return result
    case = json.loads(result.content)
    evidence = case.get("financial_evidence")
    need_amounts = {}
    if evidence and evidence["need"]["status"] == "available":
        need = evidence["need"]
        need_amounts = {
            label: f"${Decimal(need[field]) / 100:,.2f}"
            for field, label in (
                ("net_tuition_cents", "Net tuition after sibling discount"),
                ("allowance_cents", "Fictional regional living allowance"),
                ("contribution_cents", "Calculated household contribution"),
                ("unmet_tuition_cents", "Calculated unmet tuition"),
            )
        }
    decision = evidence.get("fictional_decision") if evidence else None
    if decision is not None and decision["amount_cents"] is not None:
        decision["dollars"] = f'${Decimal(decision["amount_cents"]) / 100:,.2f}'
    budget = decision["budget"] if decision is not None else None
    if budget is not None:
        budget["allocated_dollars"] = f'${Decimal(budget["allocated_cents"]) / 100:,.2f}'
        budget["remaining_dollars"] = f'${Decimal(budget["remaining_cents"]) / 100:,.2f}'
    contributor_pending = False
    contributor_decision = None
    if evidence and can_read_contributor_review(request.user):
        contributor_pending = evidence["contributor_review_pending"]
        if not contributor_pending:
            contributor_decision = FictionalContributorDecision.objects.filter(
                marker__application_id=application_id,
            ).first()
    private_contributor_reviews = None
    if case["status"] == AidApplication.STATUS_DRAFT and financial_profile_available():
        from jireh.financial_aid.contributor_evidence_review import list_private_contributor_reviews

        try:
            private_contributor_reviews = list_private_contributor_reviews(user=request.user,
                school_id=school_id, academic_year_id=academic_year_id, application_id=application_id)
        except Http404:
            pass
        if not _director_allowed(request, school_id):
            raise PermissionDenied()
    from jireh.financial_aid.information_request_storage import information_requests_available

    amendment_review_allowed = False
    submitted_aid = evidence.get("submitted_aid") if evidence else None
    submitted_assessment_form = None
    tax_review_available = False
    if case["status"] == AidApplication.STATUS_SUBMITTED:
        from jireh.financial_aid.synthetic_amendments import amendment_review_authorized

        amendment_review_allowed = amendment_review_authorized(request.user, school_id=school.pk)
        if submitted_aid is not None:
            from jireh.financial_aid.submitted_aid import SubmittedAidError
            from jireh.financial_aid.synthetic_tax_wage_documents import tax_review_configured_for
            from jireh.schools.workspace_submitted_aid import assessment_form

            tax_review_available = submitted_aid["assessment_authorized"] and tax_review_configured_for(
                school.pk, year.pk, application_id)
            try:
                submitted_assessment_form = assessment_form(request, school.pk, year.pk, application_id, submitted_aid)
            except (SubmittedAidError, SubmissionContractError, QuestionnaireValidationError, OSError):
                return HttpResponse("Submitted aid evidence unavailable.", status=503)
    response = _page(request, "case", school=school, year=year, case=case, need_amounts=need_amounts,
                     signed_decision=decision, contributor_review_pending=contributor_pending,
                     contributor_decision=contributor_decision,
                     private_contributor_reviews=private_contributor_reviews,
                     submitted=case["status"] == AidApplication.STATUS_SUBMITTED,
                     effective_version=case.get("effective_version"), submission_withdrawn=case.get("withdrawn", False),
                     amendment_review_allowed=amendment_review_allowed,
                     correspondence_available=amendment_review_allowed and information_requests_available(),
                     submitted_aid=submitted_aid, submitted_assessment_form=submitted_assessment_form,
                     tax_review_available=tax_review_available,
                     submission_receipt=case.get("submission_receipt"))
    if (decision is not None or contributor_pending or submitted_assessment_form is not None
            or (submitted_aid and submitted_aid["residence_review"])):
        # The same-origin form POST needs an Origin or Referer for Django CSRF.
        response["Referrer-Policy"] = "same-origin"
    return response
