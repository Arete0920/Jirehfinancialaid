"""Fixture-bound financial acceptance, reusing the existing workspace handlers."""
from functools import wraps

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404, HttpResponse
from django.urls import path

from jireh.schools.customer_workspace import workspace_need_decision
from jireh.schools.workspace_contributor_exception import (
    workspace_contributor_decision, workspace_contributor_exception,
)
from jireh.schools.workspace_documents import (
    workspace_documents, workspace_document_sample, workspace_document_upload,
    workspace_document_read, workspace_document_remove,
)
from jireh.schools.workspace_questionnaire import workspace_questionnaire
from jireh.schools.workspace_review import workspace_final_submission, workspace_prepayment_handoff, workspace_review
from jireh.schools.workspace_consent import workspace_consent
from jireh.schools.workspace_amendments import (
    workspace_amendments, workspace_amendment_collection, workspace_amendment_editor,
    workspace_amendment_proposal, workspace_amendment_withdrawal, workspace_submission_version,
    workspace_amendment_requests, workspace_amendment_request, workspace_amendment_collection_withdrawal,
)
from jireh.schools.workspace_submitted_aid import (
    workspace_record_submitted_assessment, workspace_review_submitted_residence,
    workspace_submitted_assessment, workspace_submitted_residence_document, workspace_student_aid_decision,
    workspace_school_plan, workspace_school_policy, workspace_school_questions,
)
from jireh.schools.workspace_information_requests import workspace_information_requests
from jireh.schools.workspace_director_awards import workspace_award_cycles, workspace_stage_award
from jireh.schools.workspace_tax_review import workspace_tax_document, workspace_tax_review
from .customer_contributor_evidence import contributor_evidence
from .customer_contributor_review import contributor_review, contributor_review_page, contributor_reconciliation_page
from .customer_contributor_sessions import contributor_login, contributor_logout, contributor_status
from .customer_financial_policy import financial_profile_available, financial_scope_allowed
from .customer_portal import _director_allowed, _family_allowed, portal_only
from .customer_portal_urls import urlpatterns as portal_patterns


def fixture_family_only(view):
    @portal_only
    @wraps(view)
    def guarded(request, school_id, household_id, academic_year_id, *args, **kwargs):
        if not _family_allowed(request):
            raise PermissionDenied()
        if not financial_scope_allowed(school_id, household_id, academic_year_id):
            raise Http404()
        return view(request, school_id, household_id, academic_year_id, *args, **kwargs)
    return guarded


@portal_only
@transaction.atomic
def signed_need_decision(request, school_id, academic_year_id, application_id):
    if not financial_profile_available():
        raise Http404()
    if not _director_allowed(request, school_id):
        raise PermissionDenied()
    result = workspace_need_decision(request, school_id, academic_year_id, application_id, signed=True)
    if not _director_allowed(request, school_id):
        raise PermissionDenied()
    return result


@portal_only
@transaction.atomic
def signed_contributor_decision(request, school_id, academic_year_id, application_id):
    if not financial_profile_available():
        raise Http404()
    if not _director_allowed(request, school_id):
        raise PermissionDenied()
    result = workspace_contributor_decision(request, school_id, academic_year_id, application_id, signed=True)
    if not _director_allowed(request, school_id):
        raise PermissionDenied()
    return result


def _signed_amendment_transaction(view):
    @transaction.atomic
    @wraps(view)
    def guarded(request, school_id, academic_year_id, **kwargs):
        if not financial_profile_available():
            raise Http404()
        if not _director_allowed(request, school_id):
            raise PermissionDenied()
        response = view(request, school_id, academic_year_id, **kwargs)
        if not _director_allowed(request, school_id):
            raise PermissionDenied()
        return response
    return guarded


def signed_amendment_view(view):
    return portal_only(_signed_amendment_transaction(view))


def signed_submitted_assessment(view):
    # Retain both signed-session checks in the retried outer transaction.
    # An inner savepoint cannot release locks held by this route wrapper.
    from jireh.financial_aid.submitted_aid import SubmittedAidError, _retry_aborted_assessment

    retried = _retry_aborted_assessment(_signed_amendment_transaction(view))

    @portal_only
    @wraps(view)
    def guarded(*args, **kwargs):
        try:
            return retried(*args, **kwargs)
        except SubmittedAidError:
            return HttpResponse("The assessment changed concurrently. Reload the case and retry the same action.", status=409)
    return guarded


@portal_only
@transaction.atomic
def signed_school_policy(request, school_id, academic_year_id, revision=None, *, plan=False, questions=False):
    from jireh.financial_aid.submitted_aid import aid_authorized
    from jireh.financial_aid.submitted_aid_policy import PERMISSIONS

    if (not financial_profile_available()
            or getattr(settings, "JIREH_SYNTHETIC_SUBMITTED_AID_ACCEPTANCE", False) is not True):
        raise Http404()
    if not _director_allowed(request, school_id) or not aid_authorized(request.user, school_id, PERMISSIONS["configure"]):
        raise PermissionDenied()
    view = workspace_school_questions if questions else (workspace_school_plan if plan else workspace_school_policy)
    response = view(request, school_id, academic_year_id, revision=revision)
    if not _director_allowed(request, school_id) or not aid_authorized(request.user, school_id, PERMISSIONS["configure"]):
        raise PermissionDenied()
    return response


_FAMILY = "customer/family/<uuid:school_id>/<uuid:household_id>/<uuid:academic_year_id>/"
_DIRECTOR_CASE = "customer/director/<uuid:school_id>/<uuid:academic_year_id>/cases/<uuid:application_id>/"
_SUBMITTED_AID = _DIRECTOR_CASE + "aid/"


@fixture_family_only
@transaction.atomic
def signed_family_information_requests(request, school_id, household_id, academic_year_id, **kwargs):
    response = workspace_information_requests(request, school_id, academic_year_id, household_id=household_id, **kwargs)
    if not _family_allowed(request):
        raise PermissionDenied()
    return response


_DIRECTOR_CORRESPONDENCE = signed_amendment_view(workspace_information_requests)
_DIRECTOR_REQUESTS = _DIRECTOR_CASE + "requests/"
_FAMILY_REQUESTS = _FAMILY + "cases/<uuid:application_id>/requests/"
urlpatterns = [*portal_patterns,
    path(_DIRECTOR_REQUESTS, _DIRECTOR_CORRESPONDENCE, name="jireh_director_information_requests"),
    path(_DIRECTOR_REQUESTS + "<uuid:request_id>/", _DIRECTOR_CORRESPONDENCE,
         name="jireh_director_information_request"),
    path(_DIRECTOR_REQUESTS + "<uuid:request_id>/document/", _DIRECTOR_CORRESPONDENCE,
         {"document": True}, name="jireh_director_information_request_document"),
    path(_FAMILY_REQUESTS, signed_family_information_requests, name="jireh_family_information_requests"),
    path(_FAMILY_REQUESTS + "<uuid:request_id>/", signed_family_information_requests,
         name="jireh_family_information_request"),
    path(_FAMILY_REQUESTS + "<uuid:request_id>/document/", signed_family_information_requests,
         {"document": True}, name="jireh_family_information_request_document"),
    path("customer/director/<uuid:school_id>/<uuid:academic_year_id>/award-cycles/",
         signed_submitted_assessment(workspace_award_cycles), name="jireh_workspace_award_cycles"),
    path("customer/director/<uuid:school_id>/<uuid:academic_year_id>/award-cycles/<uuid:session_id>/",
         signed_submitted_assessment(workspace_award_cycles), name="jireh_workspace_award_cycle"),
    path(_SUBMITTED_AID + "assessments/<uuid:assessment_id>/students/<uuid:selection_id>/<slug:bucket>/stage/",
         signed_submitted_assessment(workspace_stage_award), name="jireh_workspace_stage_award"),
    path("customer/director/<uuid:school_id>/<uuid:academic_year_id>/policy/",
         signed_school_policy, name="jireh_workspace_school_policy"),
    path("customer/director/<uuid:school_id>/<uuid:academic_year_id>/policy/<int:revision>/",
         signed_school_policy, name="jireh_workspace_school_policy_history"),
    path("customer/director/<uuid:school_id>/<uuid:academic_year_id>/school-questions/",
         signed_school_policy, {"questions": True}, name="jireh_workspace_school_questions"),
    path("customer/director/<uuid:school_id>/<uuid:academic_year_id>/school-questions/<int:revision>/",
         signed_school_policy, {"questions": True}, name="jireh_workspace_school_questions_history"),
    path("customer/director/<uuid:school_id>/<uuid:academic_year_id>/annual-plan/",
         signed_school_policy, {"plan": True}, name="jireh_workspace_school_plan"),
    path("customer/director/<uuid:school_id>/<uuid:academic_year_id>/annual-plan/<int:revision>/",
         signed_school_policy, {"plan": True}, name="jireh_workspace_school_plan_history"),
    path("customer/contributor/<uuid:grant_id>/login/", portal_only(contributor_login, contributor_endpoint=True),
         name="jireh_customer_contributor_login"),
    path("customer/contributor/<uuid:grant_id>/logout/", portal_only(contributor_logout, contributor_endpoint=True),
         name="jireh_customer_contributor_logout"),
    path("customer/contributor/<uuid:grant_id>/status/", portal_only(contributor_status, contributor_endpoint=True),
         name="jireh_customer_contributor_status"),
    path("customer/contributor/<uuid:grant_id>/evidence/", portal_only(contributor_evidence, contributor_endpoint=True),
         name="jireh_customer_contributor_evidence"),
    path("customer/director/<uuid:school_id>/<uuid:academic_year_id>/cases/<uuid:application_id>/private-evidence/<uuid:evidence_id>/",
         signed_amendment_view(contributor_review), name="jireh_customer_contributor_review"),
    path("customer/director/<uuid:school_id>/<uuid:academic_year_id>/cases/<uuid:application_id>/private-evidence/<uuid:evidence_id>/review/",
         signed_amendment_view(contributor_review_page), name="jireh_customer_contributor_review_page"),
    path("customer/director/<uuid:school_id>/<uuid:academic_year_id>/cases/<uuid:application_id>/private-reconciliation/",
         signed_amendment_view(contributor_reconciliation_page), name="jireh_customer_contributor_reconciliation_page"),
    path(_SUBMITTED_AID + "tax-review/", signed_submitted_assessment(workspace_tax_review),
         name="jireh_workspace_tax_review"),
    path(_SUBMITTED_AID + "tax-review/documents/<uuid:document_id>/", signed_amendment_view(workspace_tax_document),
         name="jireh_workspace_tax_document"),
    path(_SUBMITTED_AID + "assess/", signed_submitted_assessment(workspace_record_submitted_assessment),
         name="jireh_workspace_record_submitted_assessment"),
    path(_SUBMITTED_AID + "residence-review/", signed_submitted_assessment(workspace_review_submitted_residence),
         name="jireh_workspace_review_submitted_residence"),
    path(_SUBMITTED_AID + "residence-review/<int:source_version>/document/<uuid:document_id>/",
         signed_amendment_view(workspace_submitted_residence_document), name="jireh_workspace_submitted_residence_document"),
    path(_SUBMITTED_AID + "assessments/<uuid:assessment_id>/", signed_amendment_view(workspace_submitted_assessment),
         name="jireh_workspace_submitted_assessment"),
    path(_SUBMITTED_AID + "assessments/<uuid:assessment_id>/students/<uuid:selection_id>/<slug:bucket>/decision/",
         signed_amendment_view(workspace_student_aid_decision), name="jireh_workspace_student_aid_decision"),
    path("customer/director/<uuid:school_id>/<uuid:academic_year_id>/cases/<uuid:application_id>/decision/",
         signed_need_decision, name="jireh_signed_need_decision"),
    path("customer/director/<uuid:school_id>/<uuid:academic_year_id>/cases/<uuid:application_id>/contributor-decision/",
         signed_contributor_decision, name="jireh_workspace_contributor_decision"),
    path("customer/director/<uuid:school_id>/<uuid:academic_year_id>/cases/<uuid:application_id>/amendments/",
         signed_amendment_view(workspace_amendment_requests), name="jireh_workspace_amendment_requests"),
    path("customer/director/<uuid:school_id>/<uuid:academic_year_id>/cases/<uuid:application_id>/amendments/<uuid:request_id>/",
         signed_amendment_view(workspace_amendment_request), name="jireh_workspace_amendment_request"),
    path(_FAMILY + "questionnaire/", fixture_family_only(workspace_questionnaire),
         name="jireh_workspace_questionnaire"),
    path(_FAMILY + "documents/", fixture_family_only(workspace_documents), name="jireh_workspace_documents"),
    path(_FAMILY + "documents/sample/<slug:variant>/", fixture_family_only(workspace_document_sample),
         name="jireh_workspace_document_sample"),
    path(_FAMILY + "documents/upload/", fixture_family_only(workspace_document_upload),
         name="jireh_workspace_document_upload"),
    path(_FAMILY + "documents/<uuid:document_id>/read/", fixture_family_only(workspace_document_read),
         name="jireh_workspace_document_read"),
    path(_FAMILY + "documents/<uuid:document_id>/remove/", fixture_family_only(workspace_document_remove),
         name="jireh_workspace_document_remove"),
    path(_FAMILY + "review/", fixture_family_only(workspace_review), name="jireh_workspace_review"),
    path(_FAMILY + "review/original/", fixture_family_only(workspace_submission_version), name="jireh_workspace_original_submission"),
    path(_FAMILY + "review/versions/<int:version>/", fixture_family_only(workspace_submission_version),
         name="jireh_workspace_submission_version"),
    path(_FAMILY + "amendments/", fixture_family_only(workspace_amendments), name="jireh_workspace_amendments"),
    path(_FAMILY + "amendments/collection/", fixture_family_only(workspace_amendment_collection),
         name="jireh_workspace_amendment_collection"),
    path(_FAMILY + "amendments/collection/withdraw/", fixture_family_only(workspace_amendment_collection_withdrawal),
         name="jireh_workspace_amendment_collection_withdrawal"),
    path(_FAMILY + "amendments/correction/", fixture_family_only(workspace_amendment_editor),
         name="jireh_workspace_amendment_editor"),
    path(_FAMILY + "amendments/proposals/<uuid:proposal_id>/", fixture_family_only(workspace_amendment_proposal),
         name="jireh_workspace_amendment_proposal"),
    path(_FAMILY + "amendments/withdrawal/", fixture_family_only(workspace_amendment_withdrawal),
         name="jireh_workspace_amendment_withdrawal"),
    path(_FAMILY + "review/final-submission/", fixture_family_only(workspace_final_submission),
         name="jireh_workspace_final_submission"),
    path(_FAMILY + "consent/", fixture_family_only(workspace_consent), name="jireh_workspace_consent"),
    path(_FAMILY + "review/prepayment-handoff/", fixture_family_only(workspace_prepayment_handoff),
         name="jireh_workspace_prepayment_handoff"),
    path(_FAMILY + "review/contributor-exception/", fixture_family_only(workspace_contributor_exception),
         name="jireh_workspace_contributor_exception"),
]
