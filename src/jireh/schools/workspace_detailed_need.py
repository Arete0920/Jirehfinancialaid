"""Read-only projection of one explicitly seeded local detailed profile.

The fixture policy is an engineering example, not an approved school policy.
This adapter cannot be used in the restricted runtime or to record a decision,
reconcile payment, confirm review, or submit an application.
"""
from datetime import date

from django.conf import settings
from django.db import transaction

from jireh.financial_aid.annual_school_plan import AnnualSchoolPlanError, family_education_cost
from jireh.financial_aid.assessment_contract import CandidateAssessmentError
from jireh.financial_aid.detailed_financial_treatment import (
    DetailedFieldTreatment, DetailedFinancialTreatmentPolicy, calculate_detailed_need_candidate,
    detailed_treatment_digest, detailed_treatment_paths,
)
from jireh.financial_aid.fictional_planning_need import fictional_planning_context
from jireh.financial_aid.hud_area_lookup import resolve_fictional_hud_area
from jireh.financial_aid.hud_safmr import (
    FY2027_DATASET_VERSION, FY2027_DEMO_AS_OF, FY2027_DEMO_ROWS, FY2027_DEMO_SHA256, resolve_fy2027,
)
from jireh.financial_aid.models import AidApplication, AidApplicationStudent, SyntheticQuestionnaireDraft
from jireh.financial_aid.questionnaire_validation import QuestionnaireValidationError
from jireh.financial_aid.school_plan_revisions import read_fictional_school_plan
from jireh.financial_aid.synthetic_questionnaire_preview import require_synthetic_questionnaire_preview
from jireh.runtime.restricted_admission import restricted_profile_requested
from .demo_seed import DEMO_SCHOOL_A_CODE
from .grant_admin import _lock_authorized_school
from .models import AcademicYear, HouseholdAccess
from .saved_need_workspace import SavedNeedFixture
from .workspace_contributor_exception import contributor_review_pending


# Explicit selected fields for the fictional exercise. Unselected amounts are
# informational, never deducted from the existing regional living allowance.
_FIXTURE_RULES = {
    **{f"income.{field}": "INCOME" for field in (
        "wages", "business", "interest_dividends", "capital_gains", "rental",
        "trust", "retirement", "social_security", "disability", "unemployment",
        "child_support", "alimony", "gifts", "other",
    )},
    **{f"assets.{field}": "ASSET" for field in (
        "checking", "savings", "cds", "investments", "trusts", "business", "other",
    )},
    **{f"debts.{field}": "LIABILITY" for field in (
        "credit_cards", "personal_loans", "student_loans", "other",
    )},
    **{f"{group}.market_value": "ASSET" for group in ("housing", "properties", "vehicles")},
    **{f"{group}.{field}": "LIABILITY" for group in ("housing", "properties")
       for field in ("mortgage_balance", "equity_loan_balance")},
    "vehicles.loan_balance": "LIABILITY",
    "education.student_income": "INCOME",
}


def _fixture_treatment(school_id, year_id):
    return DetailedFinancialTreatmentPolicy(
        str(school_id), str(year_id), "local-detailed-treatment-example-v2",
        2026, date(2026, 6, 30), "CAP_AT_ASSET_VALUE", "ATTESTED_NOT_APPLICABLE",
        tuple(DetailedFieldTreatment(path, _FIXTURE_RULES.get(path, "INFORMATIONAL"))
              for path, _ in detailed_treatment_paths()),
    )


@transaction.atomic
def read_detailed_need_candidate(*, user, school, year, application_id, questionnaire_revision):
    if (getattr(settings, "JIREH_DETAILED_PROFILE_REHEARSAL", False) is not True
            or restricted_profile_requested()
            or settings.ROOT_URLCONF not in ("jireh.schools.demo_urls", "jireh.schools.customer_workspace_urls")):
        return None
    fixture = getattr(settings, "JIREH_SAVED_NEED_FIXTURE", None)
    if (type(fixture) is not SavedNeedFixture or school.code != DEMO_SCHOOL_A_CODE
            or (fixture.school_id, fixture.academic_year_id) != (school.pk, year.pk)):
        return None
    require_synthetic_questionnaire_preview()
    # Use the same lock order as the saved need calculation. Never reuse a
    # historical revision or another household's saved source data.
    school = _lock_authorized_school(actor=user, school_id=school.pk)
    year = AcademicYear.objects.for_school(school.pk).select_for_update().filter(pk=year.pk).first()
    if year is None:
        return None
    draft = AidApplication.objects.for_school(school.pk).select_for_update().filter(
        pk=application_id, academic_year_id=year.pk, household_id=fixture.household_id,
        household__school_id=school.pk, household__is_active=True, status=AidApplication.STATUS_DRAFT,
    ).first()
    if draft is None or questionnaire_revision is None:
        return None
    snapshot = SyntheticQuestionnaireDraft.objects.filter(application=draft).first()
    if snapshot is None or snapshot.revision != questionnaire_revision:
        return None
    event = snapshot.events.filter(revision=snapshot.revision).first()
    if event is None or not HouseholdAccess.objects.filter(
            household_id=draft.household_id, user_id=event.actor_user_id,
            user__is_active=True, is_active=True).exists():
        return None
    from jireh.financial_aid.synthetic_questionnaire_storage import _decrypt, _guard

    key = getattr(settings, "JIREH_SYNTHETIC_QUESTIONNAIRE_KEY", None)
    _guard(key)
    answers = _decrypt(snapshot, draft, key)
    if "financial_profile" not in answers:
        return None
    if contributor_review_pending(draft.pk):
        return {"status": "held"}
    profile = answers["financial_profile"]
    zip5 = profile.get("housing", {}).get("residential_zip5")
    if zip5 is not None:
        try:
            rent = resolve_fy2027(zip5, FY2027_DEMO_ROWS, FY2027_DEMO_SHA256, FY2027_DEMO_AS_OF)
        except CandidateAssessmentError:
            return {"status": "geography_unavailable", "zip5": zip5}
        return {
            "status": "housing_reference", "zip5": zip5, "questionnaire_revision": snapshot.revision,
            "hud_area": rent.hud_area, "hud_area_name": rent.hud_area_name,
            "dataset_version": FY2027_DATASET_VERSION, "dataset_sha256": FY2027_DEMO_SHA256,
            "monthly_cents": rent.monthly_cents,
        }
    assignments = dict(fixture.grades)
    selected = list(AidApplicationStudent.objects.for_school(school.pk).active().filter(
        application=draft, household_student__household_id=draft.household_id,
        household_student__student__school_id=school.pk,
    ).values_list("household_student__student_id", flat=True))
    if len(selected) != len(assignments) or set(selected) != set(assignments):
        return {"status": "incomplete"}
    plan = read_fictional_school_plan(user=user, school_id=school.pk, academic_year_id=year.pk)
    if plan is None:
        return {"status": "incomplete"}
    try:
        scenario = fictional_planning_context()
        policy = _fixture_treatment(school.pk, year.pk)
        region = resolve_fictional_hud_area(
            geography=scenario["geography"], crosswalk=scenario["crosswalk"],
            expected_hud_fiscal_year=scenario["regional_policy"].dataset_year,
            expected_crosswalk_sha256=scenario["crosswalk_sha256"],
        )
        cost = family_education_cost(plan.as_plan(), tuple(assignments[child] for child in selected))
        result = calculate_detailed_need_candidate(
            profile=profile, treatment=policy, expected_treatment_sha256=detailed_treatment_digest(policy),
            school_id=str(school.pk), academic_year_id=str(year.pk),
            sources_distinct=profile.get("circumstances", {}).get("sources_distinct") == "YES",
            region_code=region, adults=scenario["adults"], children=scenario["children"],
            address_verified=True, tuition_cents=cost.net_tuition_cents,
            allowance_table=scenario["allowance_table"], regional_policy=scenario["regional_policy"],
        )
    except (CandidateAssessmentError, QuestionnaireValidationError, AnnualSchoolPlanError):
        return {"status": "incomplete"}
    # Only aggregates are returned. Existing saved_need remains unavailable;
    # no authorization, decision basis or payment token is created here.
    return {
        "status": "candidate", "questionnaire_revision": snapshot.revision, "plan_revision": plan.revision,
        "policy_version": result.totals.policy_version, "policy_sha256": result.totals.policy_sha256,
        "income_cents": result.totals.income_cents, "assets_cents": result.totals.assets_cents,
        "liabilities_cents": result.totals.deductible_liabilities_cents,
        "allowance_cents": result.regional_need.allowance_cents,
        "contribution_cents": result.regional_need.expected_contribution_cents,
        "unmet_cents": result.regional_need.unmet_tuition_cents,
    }
