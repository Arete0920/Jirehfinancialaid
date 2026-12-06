"""Read-only, fixture-scoped director assessment evidence for the existing case API.

The authenticated profile never creates a submission receipt, offer, or decision.
Only the existing pinned fictional planning methodology is eligible for a need
estimate; missing or incomplete evidence is not a zero-dollar recommendation.
"""
import json
from datetime import date
from pathlib import Path

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import Http404

from jireh.financial_aid.assessment_contract import CandidateAssessmentError
from jireh.financial_aid.annual_school_plan import AnnualSchoolPlanError
from jireh.financial_aid.fictional_assessment_metadata import read_fictional_assessment_metadata
from jireh.financial_aid.fictional_planning_need import fictional_planning_context
from jireh.financial_aid.models import AidApplication
from jireh.financial_aid.questionnaire_validation import QuestionnaireValidationError
from jireh.financial_aid.saved_fictional_need import (
    SavedFictionalNeedContext, SavedFictionalNeedError, calculate_saved_fictional_need,
)
from jireh.financial_aid.school_plan_revisions import read_fictional_school_plan
from jireh.financial_aid.submission_contract import SubmissionContractError
from jireh.financial_aid.synthetic_prepayment_handoff import current_prepayment_handoff
from jireh.schools.demo_seed import DEMO_SCHOOL_A_CODE
from jireh.schools.fictional_need_decisions import _journal, decision_authorized, decision_budget_for_plan
from jireh.schools.grant_admin import _lock_authorized_school
from jireh.schools.workspace_contributor_exception import contributor_review_pending
from .customer_director_sessions import director_session_authorized
from .customer_financial_policy import financial_profile_available, financial_scope_allowed


def _need(user, draft, scope, metadata, *, submitted=None):
    # Import lazily: the existing workspace imports its assessment helpers.
    from jireh.schools.saved_need_workspace import SavedNeedFixture
    from jireh.schools.workspace_questionnaire import fictional_questionnaire_policy

    if submitted is not None and submitted["withdrawn"]:
        return {"status": "withdrawn", "effective_version": submitted["version"]}
    fixture = getattr(settings, "JIREH_SAVED_NEED_FIXTURE", None)
    if (type(fixture) is not SavedNeedFixture
            or (fixture.school_id, fixture.household_id, fixture.academic_year_id) != scope
            or draft.school.code != DEMO_SCHOOL_A_CODE
            or metadata.questionnaire_revision is None):
        return {"status": "unavailable"}
    from .customer_contributor_sessions import independent_contributor_review_required

    if submitted is None and (contributor_review_pending(draft.pk) or independent_contributor_review_required(draft, user=user)):
        return {"status": "held"}
    try:
        plan = submitted["plan"] if submitted is not None else read_fictional_school_plan(
            user=user, school_id=draft.school_id, academic_year_id=draft.academic_year_id,
            fixture_scope=scope,
        )
        if plan is None:
            return {"status": "unavailable"}
        policy, _ = fictional_questionnaire_policy(draft)
        catalog = json.loads((Path(__file__).resolve().parents[3] / "docs" /
                              "questionnaire_v1_field_catalog.json").read_text(encoding="utf-8"))
        result = calculate_saved_fictional_need(
            user=user, catalog=catalog, key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY,
            context=SavedFictionalNeedContext(
                school_id=draft.school_id, academic_year_id=draft.academic_year_id,
                application_id=draft.pk, questionnaire_revision=metadata.questionnaire_revision,
                plan_revision=plan.revision, grade_assignments=fixture.grades,
                questionnaire_policy=policy, balance_date=date(2026, 6, 30),
                scenario_committed_aid_cents=0, scenario_proposed_aid_cents=0,
                **fictional_planning_context(),
            ), fixture_scope=scope,
        )
    except (SavedFictionalNeedError, QuestionnaireValidationError, CandidateAssessmentError, SubmissionContractError,
            AnnualSchoolPlanError, ValidationError, OSError, UnicodeError, json.JSONDecodeError):
        return {"status": "unavailable"}
    return {
        "status": "available", "questionnaire_revision": result.questionnaire_revision,
        **({"effective_version": submitted["version"]} if submitted is not None else {}),
        "plan_revision": result.plan_revision,
        "calculation_version": result.regional_need.calculation_version,
        "dataset_sha256": result.regional_need.dataset_sha256,
        "net_tuition_cents": result.cost.net_tuition_cents,
        "allowance_cents": result.regional_need.allowance_cents,
        "contribution_cents": result.regional_need.expected_contribution_cents,
        "unmet_tuition_cents": result.regional_need.unmet_tuition_cents,
        "requires_school_authorization": True, "financial_verification_established": False,
    }


@transaction.atomic
def read_authenticated_case_assessment(request, school_id, academic_year_id, application_id):
    """No additional route or alternate workflow; extend the existing case readback."""
    if not financial_profile_available():
        return None
    if not director_session_authorized(request, school_id):
        raise PermissionDenied()
    school = _lock_authorized_school(actor=request.user, school_id=school_id)
    draft = AidApplication.objects.for_school(school.pk).filter(
        pk=application_id, academic_year_id=academic_year_id, household__is_active=True,
        status__in=(AidApplication.STATUS_DRAFT, AidApplication.STATUS_SUBMITTED),
    ).first()
    if draft is None:
        raise Http404()
    scope = (school.pk, draft.household_id, academic_year_id)
    if not financial_scope_allowed(*scope):
        return None
    submitted = None
    if draft.status == AidApplication.STATUS_SUBMITTED:
        from jireh.financial_aid.synthetic_amendments import read_effective_director_submission

        submitted = read_effective_director_submission(
            user=request.user, school_id=school.pk, academic_year_id=academic_year_id,
            application_id=draft.pk,
        )
    metadata = read_fictional_assessment_metadata(
        user=request.user, school_id=school.pk, academic_year_id=academic_year_id,
        application_id=draft.pk, fixture_scope=scope,
    )
    handoff = (submitted["original_submission"].settlement.attempt.handoff if submitted is not None
               else current_prepayment_handoff(draft, metadata.questionnaire_revision))
    need = _need(request.user, draft, scope, metadata, submitted=submitted)
    fictional_decision = None
    if handoff and (submitted is not None or need["status"] == "available") and decision_authorized(request.user):
        latest = _journal(draft).first()
        plan = submitted["plan"] if submitted is not None else read_fictional_school_plan(
            user=request.user, school_id=school.pk, academic_year_id=academic_year_id,
            revision=need["plan_revision"], fixture_scope=scope,
        )
        fictional_decision = {
            "handoff_id": str(handoff.pk),
            "revision": latest.revision if latest else 0,
            "amount_cents": latest.amount_cents if latest and latest.handoff_id == handoff.pk else None,
            "budget": decision_budget_for_plan(plan) if plan is not None and submitted is None else None,
            "can_record": submitted is None,
            **({"source_version": 1} if submitted is not None else {}),
        }
        if submitted is not None and (latest is None or latest.handoff_id != handoff.pk
                                     or latest.questionnaire_revision != submitted["original_submission"].questionnaire_revision):
            fictional_decision = None
    submitted_aid = None
    if submitted is not None:
        from jireh.financial_aid.submitted_aid import SubmittedAidError, read_director_aid_decisions
        from jireh.schools.workspace_submitted_aid import aid_readback

        try:
            submitted_aid = aid_readback(read_director_aid_decisions(
                user=request.user, school_id=school.pk, academic_year_id=academic_year_id, application_id=draft.pk,
            ))
        except (SubmittedAidError, OSError):
            raise SubmissionContractError("submitted_aid_evidence_unavailable") from None
    result = {
        "fictional_only": True,
        "questionnaire_revision": metadata.questionnaire_revision,
        "has_selected_student": metadata.has_selected_student,
        "has_active_document_metadata": metadata.has_active_document_metadata,
        "has_pending_document_removal": metadata.has_pending_document_removal,
        "has_historical_confirmation": metadata.has_historical_confirmation,
        "has_confirmation_at_saved_revision": metadata.has_confirmation_at_saved_revision,
        "contributor_review_pending": submitted is None and contributor_review_pending(draft.pk),
        "need": need,
        "prepayment_handoff_current": submitted is None and handoff is not None,
        "submitted_snapshot": submitted is not None,
        **({"effective_version": submitted["version"], "withdrawn": submitted["withdrawn"]}
           if submitted is not None else {}),
        "fictional_decision": fictional_decision,
        "combined_recommendation": ("available" if submitted_aid is not None
            and submitted_aid["assessment"] is not None and submitted_aid["assessment"]["current"]
            and submitted_aid["assessment"]["ready"] else "unavailable"),
        "award_decision_available": False,
    }
    if submitted_aid is not None:
        result["submitted_aid"] = submitted_aid
    if not director_session_authorized(request, school_id):
        raise PermissionDenied()
    return result
