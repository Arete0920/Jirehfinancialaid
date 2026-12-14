"""Submitted-version assessment and student/bucket decision acceptance."""
from contextlib import contextmanager
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import date, timedelta
from hashlib import sha256
import json
from uuid import UUID, uuid4
from unittest import skipUnless
from threading import Barrier, local
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, OperationalError, connection, transaction
from django.http import Http404
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from . import test_final_submission as submission_fixture
from .annual_school_plan import FictionalAnnualSchoolPlan, FictionalGradeBand
from .buckets import AidBucket
from .hud_area_lookup import FictionalHudAddressGeography, FictionalHudAreaCrosswalk, FictionalHudAreaRow
from .models import (
    AidApplicationStudent, FictionalSchoolPlanRevision, SyntheticAidPolicyRevision, SyntheticStudentAidDecision,
    SyntheticStudentAidDecisionAudit, SyntheticSubmittedAssessment, SyntheticPaymentEvent,
)
from jireh.schools.test_restricted_redemption import RestrictedPostgresLoginMixin
from jireh.schools.models import HouseholdAccess, HouseholdStudent, SchoolStaffAccess, Student
from .services import select_student_for_draft
from .regional_need import FictionalLivingAllowance, FictionalLivingAllowanceTable
from .submitted_aid import (
    record_synthetic_aid_policy, record_submitted_assessment, record_student_bucket_decision,
    read_submitted_assessment, read_family_aid_decisions, read_director_aid_decisions, read_school_aid_totals,
    read_submitted_aid_fixture_choices, _questionnaire_policy_for_revision,
)
from .submitted_aid_policy import (
    SubmittedAidBucketEvidence, SubmittedAidError, SubmittedAidFixture, SubmittedAidStudent, fixture_digest,
    household_cost_supported, project_questionnaire_policy, validate_policy, validate_detailed_policy_attachment,
    canonical, policy_digest, detailed_candidate_source_digest, evaluate_detailed_submitted_candidate,
    evaluate_fixture, DETAILED_POLICY_SCHEMA, published_detailed_treatment,
)
from .synthetic_amendments import (
    record_amendment_collection_consent, request_correction, request_withdrawal, review_amendment_request,
    save_correction_proposal,
)
from .submission_contract import ACCURACY_VERSION, USE_CONSENT_VERSION
from .questionnaire_validation import QuestionnaireValidationError
from .synthetic_questionnaire_storage import _encode, _policy_fingerprint


_SETTINGS = submission_fixture._FINAL_SETTINGS | {
    "JIREH_SYNTHETIC_AMENDMENT_ACCEPTANCE": True,
    "JIREH_SYNTHETIC_SUBMITTED_AID_ACCEPTANCE": True,
}


def digest(value):
    return sha256(json.dumps(value, separators=(",", ":")).encode("ascii")).hexdigest()


class SubmittedAidFixtureMixin(submission_fixture.FinalSubmissionFixture):
    two_students = False

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        if cls.two_students:
            select_student_for_draft(**cls.scope, student_id=cls.fixture["student_a2"].pk)

    def setUp(self):
        super().setUp()
        plan = self.assessment_plan()
        self.plan = FictionalSchoolPlanRevision.objects.create(school_id=self.scope["school_id"],
            academic_year_id=self.scope["academic_year_id"], created_by=self.fixture["director_a"],
            revision=1, plan_payload=asdict(plan) | {"grade_bands": [asdict(band) for band in plan.grade_bands]})
        self.event()
        self.original = self.submit()
        self.selections = list(AidApplicationStudent.objects.filter(application=self.draft).order_by("pk"))
        self.selection = self.selections[0]
        for codename, model in (
            ("configure_synthetic_aid_policy", "syntheticaidpolicyrevision"),
            ("assess_synthetic_submitted_aid", "syntheticsubmittedassessment"),
            ("decide_synthetic_student_aid", "syntheticstudentaiddecision"),
        ):
            self.fixture["director_a"].user_permissions.add(Permission.objects.get(
                content_type__app_label="financial_aid", content_type__model=model, codename=codename))
        self.director_scope = dict(user=self.fixture["director_a"], school_id=self.scope["school_id"],
            academic_year_id=self.scope["academic_year_id"], application_id=self.draft.pk)
        area, geo, year = "FIXTURE_AREA", "4200399999", 2026
        self.crosswalk = FictionalHudAreaCrosswalk(year, (FictionalHudAreaRow(geo, area),))
        child_count = len(self.selections)
        self.table = FictionalLivingAllowanceTable("submitted-fixture-v1", year,
            (FictionalLivingAllowance(area, 2, child_count, 5000000),))
        self.payload = {
            "schema": "synthetic-submitted-aid-policy-v1", "currency": "USD",
            "calculation_version": "synthetic-arithmetic-v1",
            "financial": {"reporting_year": 2026, "balance_date": "2026-06-30", "min_cents": 0,
                "max_cents": 100000000, "categories": {"income": ["EMPLOYMENT"], "assets": ["CASH"],
                    "liabilities": ["MORTGAGE"], "expenses": ["HOUSING"]}},
            "need": {"dataset_version": self.table.dataset_version, "dataset_year": year,
                "dataset_sha256": digest([self.table.dataset_version, year, [[area, 2, child_count, 5000000]]]),
                "crosswalk_sha256": digest([year, [[geo, area]]]), "income_contribution_bps": 5000,
                "asset_contribution_bps": 0, "rounding": "HALF_UP"},
            "bucket_rules": {bucket.value: {"criterion_version": f"fixture-{bucket.value}-v1",
                "basis_source": "DERIVED_REGIONAL_NEED_ALLOCATION" if bucket == AidBucket.NEED else "VERIFIED_FIXTURE_AMOUNT",
                "numerator": 1, "denominator": 1, "rounding": "HALF_UP", "maximum_basis_cents": 2000000,
                "maximum_recommendation_cents": 100000, "maximum_award_cents": 100000,
                "maximum_evidence_age_seconds": 3600} for bucket in AidBucket},
            "limits": {"student_review_ceiling_cents": 500000, "household_review_ceiling_cents": 500000,
                "student_award_cap_cents": 1000000, "household_award_cap_cents": 1000000},
            "stacking": {"cost_basis": "NET_TUITION", "mode": "SUM_WITHIN_COST", "allow_above_recommendation": True},
            "unresolved_evidence": "WITHHOLD_ALL", "budget_source": "PINNED_PLAN_ANNUAL_AID_BUDGET",
            "context_max_age_seconds": 3600, "assessment_max_age_seconds": 1800,
            "adjustments": {"allow_zero_release_from_historical_assessment": True},
            "permissions": {"configure": "configure_synthetic_aid_policy", "assess": "assess_synthetic_submitted_aid",
                "decide": "decide_synthetic_student_aid"},
        }
        self.policy_record = record_synthetic_aid_policy(user=self.fixture["director_a"],
            school_id=self.scope["school_id"], academic_year_id=self.scope["academic_year_id"],
            plan_id=self.plan.pk, action_id=uuid4(), expected_revision=0, version="fixture-policy-v1", policy_payload=self.payload)
        now = timezone.now() - timedelta(seconds=1)
        bases = {"need": None, "mission": 10000, "marketing": 0, "merit": 15000, "hardship": 20000}
        buckets = tuple(SubmittedAidBucketEvidence(bucket=bucket.value, criterion_version=f"fixture-{bucket.value}-v1",
            state="ready", source_id=uuid4(), source_revision=1, source_sha256=sha256(bucket.value.encode()).hexdigest(),
            bound_submission_version=1, observed_at=now, verified_at=now,
            verified_by_user_id=self.fixture["director_a"].pk, document_ids=(), basis_cents=bases[bucket.value])
            for bucket in AidBucket)
        self.aid_fixture = SubmittedAidFixture(fixture_id=uuid4(), fixture_revision=1,
            school_id=self.scope["school_id"], academic_year_id=self.scope["academic_year_id"],
            household_id=self.scope["household_id"], application_id=self.draft.pk, submission_id=self.original.pk,
            source_version=1, policy_id=self.policy_record.pk, plan_id=self.plan.pk,
            context_source_id=uuid4(), context_source_revision=1, context_observed_at=now, context_verified_at=now,
            context_verified_by_user_id=self.fixture["director_a"].pk,
            authorized_member_ids=tuple(self.policy.member_ids), adults=2, children=child_count,
            geography=FictionalHudAddressGeography("42003", True, geo), crosswalk=self.crosswalk,
            allowance_table=self.table, students=tuple(SubmittedAidStudent(selection.pk, "elementary",
                100000 if self.two_students and index == 0 else 0,
                900000 if self.two_students and index == 0 else 1000000, buckets)
                for index, selection in enumerate(self.selections)))
        self.enterContext(self.settings(JIREH_SYNTHETIC_SUBMITTED_AID_FIXTURES={self.aid_fixture.fixture_id: self.aid_fixture}))

    def staged_detailed_payload(self):
        from .detailed_financial_treatment import (
            DetailedFieldTreatment, DetailedFinancialTreatmentPolicy, detailed_treatment_digest,
            detailed_treatment_paths, detailed_treatment_payload,
        )

        treatment = DetailedFinancialTreatmentPolicy(
            str(self.scope["school_id"]), str(self.scope["academic_year_id"]),
            "fictional-staged-treatment-v1", 2026, date(2026, 6, 30),
            "CAP_AT_ASSET_VALUE", "EXPLICIT_VALUES_ONLY",
            tuple(DetailedFieldTreatment(path, "INCOME" if path == "income.wages" else "INFORMATIONAL")
                  for path, _ in detailed_treatment_paths()),
        )
        return deepcopy(self.payload) | {
            "schema": DETAILED_POLICY_SCHEMA, "calculation_version": "synthetic-arithmetic-v3",
            "household_costs": {"discount_mode": "VERIFIED_PER_STUDENT_AMOUNTS"},
            "detailed_treatment": detailed_treatment_payload(treatment),
            "detailed_treatment_sha256": detailed_treatment_digest(treatment),
        }

    def _geographic_policy_payload(self, *, children=2, reference_tax=False):
        from .detailed_financial_treatment import (
            detailed_treatment_digest, detailed_treatment_from_payload, detailed_treatment_payload,
        )
        from .geographic_need import (
            ExpenseCategory, GeographicAllowance, GeographicAllowanceBreakdown, GeographicNeedPolicy,
            allowance_breakdown_digest, geographic_policy_digest, geographic_policy_payload,
        )
        from .hud_safmr import (
            FY2027_DATASET_VERSION, FY2027_DEMO_SHA256, FY2027_NORMALIZED_SCHEMA, FY2027_WORKBOOK_SHA256,
        )
        from .regional_need import FictionalGraduatedNeedPolicy, IncomeContributionBracket

        housing = GeographicAllowance(FY2027_DATASET_VERSION, FY2027_DEMO_SHA256, 1824000,
            (ExpenseCategory.BASIC_UTILITIES, ExpenseCategory.SHELTER))
        food = GeographicAllowance("fictional-food-v1", "a" * 64, 1200000, (ExpenseCategory.FOOD_AT_HOME,))
        breakdown = GeographicAllowanceBreakdown("METRO38300M38300", 2, children, (housing, food))
        total = ["METRO38300M38300", 2, children, 3024000]
        from .submitted_geographic_policy import REFERENCE_TAX_TERMS_VERSION

        terms = GeographicNeedPolicy(
            str(self.scope["school_id"]), str(self.scope["academic_year_id"]),
            REFERENCE_TAX_TERMS_VERSION if reference_tax else "fictional-geographic-policy-benchmark",
            date(2026, 10, 1), date(2027, 7, 1),
            FictionalGraduatedNeedPolicy("fictional-aggregate-v1", 2027,
                digest(["fictional-aggregate-v1", 2027, [total]]), 0, "HALF_UP",
                "fictional-marginal-v1", (IncomeContributionBracket(0, None, 1000),)),
            0, allowance_breakdown_digest((breakdown,)), (ExpenseCategory.FEDERAL_INCOME_TAX,), (),
        )
        staged = self.staged_detailed_payload()
        treatment = detailed_treatment_from_payload(staged["detailed_treatment"],
            expected_sha256=staged["detailed_treatment_sha256"], school_id=str(self.scope["school_id"]),
            academic_year_id=str(self.scope["academic_year_id"]))
        # Test-only policy exercises nonzero balances without admitting
        # retirement assets or changing the distributed demonstration.
        selected = {"assets.checking": "ASSET", "assets.savings": "ASSET", "debts.credit_cards": "LIABILITY"}
        treatment = replace(treatment, fields=tuple(replace(field, disposition=selected.get(
            field.path, field.disposition)) for field in treatment.fields))
        return staged | {
            "detailed_treatment": detailed_treatment_payload(treatment),
            "detailed_treatment_sha256": detailed_treatment_digest(treatment),
            "schema": "synthetic-submitted-aid-policy-v4",
            "calculation_version": "fictional-geographic-need-v1",
            "geographic": {
                "terms": geographic_policy_payload(terms), "terms_sha256": geographic_policy_digest(terms),
                "housing": {"bedrooms": 2, "dataset_version": FY2027_DATASET_VERSION,
                    "dataset_schema": FY2027_NORMALIZED_SCHEMA,
                    "workbook_sha256": FY2027_WORKBOOK_SHA256, "extract_sha256": FY2027_DEMO_SHA256},
                "aggregate_rows": [total], "components": [json.loads(json.dumps(asdict(breakdown)))],
            },
        }

    def assessment_plan(self):
        return FictionalAnnualSchoolPlan("15145", (FictionalGradeBand("elementary", "K–5", 20, 10, 1000000),),
            required_fee_cents=50000, sibling_discount_bps=1000, annual_aid_budget_cents=100000)

    def use_fixture(self, fixture):
        self.aid_fixture = fixture
        self.enterContext(self.settings(JIREH_SYNTHETIC_SUBMITTED_AID_FIXTURES={fixture.fixture_id: fixture}))

    def next_policy(self, payload):
        self.policy_record = record_synthetic_aid_policy(user=self.fixture["director_a"], school_id=self.scope["school_id"],
            academic_year_id=self.scope["academic_year_id"], plan_id=self.plan.pk, action_id=uuid4(),
            expected_revision=self.policy_record.revision, version=f"fixture-policy-v{self.policy_record.revision + 1}",
            policy_payload=payload)
        self.use_fixture(replace(self.aid_fixture, policy_id=self.policy_record.pk))
        return self.policy_record

    def amend(self, *, withdrawal=False):
        director = self.fixture["director_a"]
        director.user_permissions.add(Permission.objects.get(content_type__app_label="financial_aid",
            content_type__model="syntheticamendmentdecision", codename="review_synthetic_submission_amendment"))
        if withdrawal:
            request = request_withdrawal(**self.scope, action_id=uuid4(), expected_base_version=1,
                confirmed=True, reason="Fictional family withdrawal")
        else:
            collection = record_amendment_collection_consent(**self.scope, action_id=uuid4(),
                use_affirmed=True, use_version=USE_CONSENT_VERSION)
            answers = deepcopy(self.answers)
            answers["income"][0]["amount"] += 10000
            proposal = save_correction_proposal(**self.scope, action_id=uuid4(), expected_base_version=1,
                collection_id=collection.pk, answers=answers, catalog=self.catalog, policy=self.policy)
            request = request_correction(**self.scope, action_id=uuid4(), proposal_id=proposal.pk,
                expected_digest=proposal.review_digest, reviewed=True, use_affirmed=True, use_version=USE_CONSENT_VERSION,
                accuracy_affirmed=True, accuracy_version=ACCURACY_VERSION, reason="Fictional corrected income")
        return review_amendment_request(reviewer=director, school_id=self.scope["school_id"],
            academic_year_id=self.scope["academic_year_id"], application_id=self.draft.pk, action_id=uuid4(),
            request_id=request.pk, expected_base_version=1, outcome="APPROVED", reason="Independent fictional review")

    def assess(self, **changes):
        return record_submitted_assessment(**(self.director_scope | dict(action_id=uuid4(), expected_source_version=1,
            policy_id=self.policy_record.pk, fixture_id=self.aid_fixture.fixture_id,
            expected_fixture_revision=self.aid_fixture.fixture_revision,
            expected_fixture_digest=fixture_digest(self.aid_fixture)) | changes))

    def decide_aid(self, assessment, **changes):
        return record_student_bucket_decision(**(self.director_scope | dict(action_id=uuid4(), assessment_id=assessment.pk,
            selection_id=self.selection.pk, bucket="need", expected_revision=0, amount_cents=40000,
            reason="Explicit fictional student decision") | changes))


@override_settings(**_SETTINGS)
class SubmittedAidTests(SubmittedAidFixtureMixin, TestCase):
    def test_restricted_geographic_award_admission_requires_explicit_profile_and_current_source(self):
        from types import SimpleNamespace
        from .submitted_aid import _geographic_award_runtime_allowed, _require_geographic_award_runtime
        from .submitted_aid_policy import GEOGRAPHIC_POLICY_SCHEMA

        # Only the separately admitted reference-tax policy is eligible; live
        # source and receipt authority are independently verified by the journal.
        payload = {"schema": GEOGRAPHIC_POLICY_SCHEMA, "geographic": {"terms": {
            "version": "fictional-geographic-reference-tax-2025-line22-v1"}}}
        assessment = SimpleNamespace(source_version=1, policy=SimpleNamespace(policy_payload=payload))
        with patch("jireh.runtime.restricted_admission.restricted_profile_requested", return_value=True), \
                patch("jireh.financial_aid.submitted_aid._restricted_client", return_value=object()):
            with self.settings(JIREH_SYNTHETIC_GEOGRAPHIC_AWARD_ACCEPTANCE=False):
                self.assertFalse(_geographic_award_runtime_allowed())
            with self.settings(JIREH_SYNTHETIC_GEOGRAPHIC_AWARD_ACCEPTANCE=True):
                self.assertTrue(_geographic_award_runtime_allowed())
                _require_geographic_award_runtime(assessment)
                _require_geographic_award_runtime(SimpleNamespace(source_version=2, policy=assessment.policy))
                for invalid in (0, -1, True, "2", None):
                    with self.assertRaises(Http404):
                        _require_geographic_award_runtime(SimpleNamespace(source_version=invalid, policy=assessment.policy))
                with self.assertRaises(Http404):
                    _require_geographic_award_runtime(SimpleNamespace(source_version=1,
                        policy=SimpleNamespace(policy_payload={"schema": GEOGRAPHIC_POLICY_SCHEMA})))

    def test_all_five_buckets_use_submitted_evidence_and_independent_approved_amounts(self):
        assessment = self.assess()
        result = read_submitted_assessment(**self.director_scope, assessment_id=assessment.pk)
        self.assertTrue(result["current"])
        student = result["students"][0]
        self.assertEqual([row["bucket"] for row in student["buckets"]], [bucket.value for bucket in AidBucket])
        self.assertEqual([row["recommendation_cents"] for row in student["buckets"]], [100000, 10000, 0, 15000, 20000])
        self.assertNotIn(b"4567890", bytes(assessment.evidence_ciphertext))
        amounts = dict(need=40000, mission=10000, marketing=0, merit=15000, hardship=20000)
        for bucket, amount in amounts.items():
            self.decide_aid(assessment, bucket=bucket, amount_cents=amount)
        family = read_family_aid_decisions(**self.scope)
        director = read_director_aid_decisions(**self.director_scope)
        school = read_school_aid_totals(user=self.fixture["director_a"], school_id=self.scope["school_id"],
                                       academic_year_id=self.scope["academic_year_id"])
        self.assertEqual(family["approved_total_cents"], 85000)
        self.assertEqual(director["approved_total_cents"], family["approved_total_cents"])
        self.assertEqual(school["allocated_cents"], family["approved_total_cents"])
        self.assertEqual(school["remaining_cents"], 15000)
        self.assertEqual(SyntheticStudentAidDecision.objects.count(), 5)
        self.assertEqual(SyntheticStudentAidDecisionAudit.objects.count(), 5)

    def test_missing_unverified_ineligible_and_expired_evidence_are_not_valid_zero(self):
        initial = self.aid_fixture
        for status in ("missing", "unverified", "ineligible", "stale"):
            with self.subTest(status=status):
                bucket = initial.students[0].buckets[1]
                if status == "missing":
                    bucket = replace(bucket, state=status, source_id=None, source_revision=None, source_sha256=None,
                        bound_submission_version=None, observed_at=None, verified_at=None, verified_by_user_id=None, basis_cents=None)
                elif status == "unverified":
                    bucket = replace(bucket, state=status, verified_at=None, verified_by_user_id=None, basis_cents=None)
                elif status == "ineligible":
                    bucket = replace(bucket, state=status, basis_cents=None)
                else:
                    old = timezone.now() - timedelta(hours=2)
                    bucket = replace(bucket, observed_at=old, verified_at=old)
                student = replace(initial.students[0], buckets=(initial.students[0].buckets[0], bucket, *initial.students[0].buckets[2:]))
                self.use_fixture(replace(initial, students=(student,)))
                assessment = self.assess()
                result = read_submitted_assessment(**self.director_scope, assessment_id=assessment.pk)
                self.assertFalse(result["ready"])
                self.assertEqual(result["students"][0]["buckets"][1]["state"], status)
                self.assertTrue(all(row["recommendation_cents"] is None for row in result["students"][0]["buckets"]))
                with self.assertRaisesRegex(SubmittedAidError, "^submitted_aid_assessment_not_current$"):
                    self.decide_aid(assessment)
        self.assertFalse(SyntheticStudentAidDecision.objects.exists())

    def test_all_zero_school_decisions_are_explicit_and_audited(self):
        assessment = self.assess()
        for bucket in AidBucket:
            self.decide_aid(assessment, bucket=bucket.value, amount_cents=0)
        family = read_family_aid_decisions(**self.scope)
        self.assertEqual(family["approved_total_cents"], 0)
        self.assertTrue(all(row["decision"] is not None and row["amount_cents"] == 0 for row in family["students"][0]["buckets"]))
        self.assertEqual(SyntheticStudentAidDecisionAudit.objects.count(), 5)

    def test_newer_unresolved_assessment_retires_older_ready_recommendations(self):
        ready = self.assess()
        prior = self.decide_aid(ready)
        student = self.aid_fixture.students[0]
        missing = replace(student.buckets[1], state="missing", source_id=None, source_revision=None, source_sha256=None,
            bound_submission_version=None, observed_at=None, verified_at=None, verified_by_user_id=None, basis_cents=None)
        self.use_fixture(replace(self.aid_fixture,
            students=(replace(student, buckets=(student.buckets[0], missing, *student.buckets[2:])),)))
        newer = self.assess()
        self.assertFalse(newer.result_payload["ready"])
        self.assertGreater(ready.valid_until, timezone.now())
        with self.assertRaisesRegex(SubmittedAidError, "assessment_not_current$"):
            self.decide_aid(ready, bucket="merit", amount_cents=1000)
        with self.assertRaisesRegex(SubmittedAidError, "assessment_not_current$"):
            self.decide_aid(ready, action_id=prior.action_id)
        old = read_submitted_assessment(**self.director_scope, assessment_id=ready.pk)
        self.assertFalse(old["current"])
        self.assertEqual(old["students"][0]["buckets"][0]["recommendation_cents"], 100000)
        release = self.decide_aid(ready, expected_revision=1, amount_cents=0, reason="Explicit release after withheld assessment")
        self.assertEqual(release.supersedes_id, prior.pk)
        self.assertTrue(release.audit.metadata["release"])

    def test_model_save_denies_orphan_and_pending_raw_action_blocks_further_writes(self):
        assessment = self.assess()
        with transaction.atomic():
            prospective = self.decide_aid(assessment)
            decision_values = {field.attname: getattr(prospective, field.attname) for field in prospective._meta.concrete_fields}
            audit = prospective.audit
            audit_values = {field.attname: getattr(audit, field.attname) for field in audit._meta.concrete_fields}
            transaction.set_rollback(True)
        candidate = SyntheticStudentAidDecision(**decision_values)
        candidate.full_clean()
        with self.assertRaises(ValidationError):
            candidate.save()
        self.assertFalse(SyntheticStudentAidDecision.objects.exists())
        # Deliberately bypass model.save to exercise the pending database
        # writer boundary; supported model/service writes pair the audit.
        SyntheticStudentAidDecision.objects.bulk_create([candidate])
        with self.assertRaisesRegex(SubmittedAidError, "audit_required$"):
            self.decide_aid(assessment, bucket="mission", amount_cents=30000)
        with self.assertRaisesRegex(SubmittedAidError, "audit_required$"):
            self.next_policy(self.payload)
        with self.assertRaisesRegex(SubmittedAidError, "audit_required$"):
            self.assess()
        SyntheticStudentAidDecisionAudit(**audit_values).save()
        second = self.decide_aid(assessment, bucket="mission", amount_cents=30000)
        self.assertEqual(SyntheticStudentAidDecisionAudit.objects.get(pk=audit.pk).metadata["school_allocated_cents"], 40000)
        self.assertEqual(second.audit.metadata["school_allocated_cents"], 70000)
        self.assertEqual(read_family_aid_decisions(**self.scope)["approved_total_cents"], 70000)

    def test_policy_requires_every_explicit_field_and_exact_types(self):
        changes = [
            lambda p: p.pop("context_max_age_seconds"),
            lambda p: p.update(unknown=True),
            lambda p: p["bucket_rules"].pop("hardship"),
            lambda p: p["bucket_rules"]["need"].update(numerator=True),
            lambda p: p["bucket_rules"]["need"].update(denominator=0),
            lambda p: p["stacking"].update(mode="AUTOMATIC"),
            lambda p: p["permissions"].update(decide="add_syntheticstudentaiddecision"),
        ]
        for change in changes:
            payload = deepcopy(self.payload)
            change(payload)
            with self.subTest(change=changes.index(change)), self.assertRaises(SubmittedAidError):
                self.next_policy(payload)
        self.assertEqual(SyntheticAidPolicyRevision.objects.count(), 1)

    def test_detailed_candidate_reuses_all_five_buckets_without_award_authority(self):
        from .detailed_financial_profile import PROFILE_VERSION
        from .detailed_financial_treatment import (
            DetailedFieldTreatment, DetailedFinancialTreatmentPolicy, detailed_treatment_digest,
            detailed_treatment_paths, detailed_treatment_payload,
        )
        from .synthetic_final_submission import snapshot_evidence

        # Construct detailed fictional evidence for an isolated evaluator.
        # The persisted original remains a legacy submission; do not mutate it
        # or mistake this candidate for an accepted submitted assessment.
        evidence = snapshot_evidence(self.original, settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
        evidence["answers"] = {"financial_profile": {
            "version": PROFILE_VERSION, "reporting_year": 2026,
            "circumstances": {"income_changed": "NO", "sources_distinct": "YES"},
            "income": {"wages": 4567890},
            "expenses": {"electricity": 120000},
        }}
        treatment = DetailedFinancialTreatmentPolicy(
            str(self.scope["school_id"]), str(self.scope["academic_year_id"]),
            "fictional-bucket-candidate-v1", 2026, date(2026, 6, 30),
            "CAP_AT_ASSET_VALUE", "EXPLICIT_VALUES_ONLY",
            tuple(DetailedFieldTreatment(path, "INCOME" if path == "income.wages" else "INFORMATIONAL")
                  for path, _ in detailed_treatment_paths()),
        )
        attachment = {"schema": "fictional-detailed-treatment-attachment-v1",
                      "parent_policy_id": str(self.policy_record.pk),
                      "parent_policy_sha256": policy_digest(self.payload),
                      "treatment": detailed_treatment_payload(treatment),
                      "treatment_sha256": detailed_treatment_digest(treatment)}
        attachment_digest = sha256(canonical(attachment)).hexdigest()
        source = detailed_candidate_source_digest(
            fixture=self.aid_fixture, evidence=evidence, attachment_sha256=attachment_digest)
        students = tuple(replace(student, buckets=tuple(
            replace(row, source_sha256=source) if row.bucket == "need" else row
            for row in student.buckets)) for student in self.aid_fixture.students)
        fixture = replace(self.aid_fixture, students=students)
        arguments = dict(payload=self.payload, attachment=attachment,
                         expected_policy_sha256=attachment["parent_policy_sha256"],
                         expected_attachment_sha256=attachment_digest,
                         fixture=fixture, expected_fixture_sha256=fixture_digest(fixture),
                         expected_source_sha256=source, evidence=evidence,
                         plan=self.plan.as_plan(), at=timezone.now(), catalog=self.catalog)
        candidate = evaluate_detailed_submitted_candidate(**arguments)
        self.assertTrue(candidate.requires_school_authorization)
        self.assertEqual(candidate.result["schema"], "fictional-detailed-submitted-candidate-v1")
        self.assertTrue(candidate.result["ready"])
        self.assertEqual([row["recommendation_cents"] for row in candidate.result["students"][0]["buckets"]],
                         [100000, 10000, 0, 15000, 20000])
        self.assertEqual(candidate.derived["financial_totals"],
                         {"income": 4567890, "assets": 0, "liabilities": 0, "expenses": 0})
        # Even a fully rebound source cannot use the old area-level need policy
        # once a family has supplied an explicit residential ZIP.
        residence_evidence = deepcopy(evidence)
        residence_evidence["answers"]["financial_profile"]["housing"] = {"residential_zip5": "15146"}
        residence_digest = detailed_candidate_source_digest(
            fixture=fixture, evidence=residence_evidence, attachment_sha256=attachment_digest)
        residence_fixture = replace(fixture, students=tuple(replace(student, buckets=tuple(
            replace(row, source_sha256=residence_digest) if row.bucket == "need" else row
            for row in student.buckets)) for student in fixture.students))
        with self.assertRaisesRegex(SubmittedAidError, "^submitted_aid_regional_need_residential_policy_unavailable$"):
            evaluate_detailed_submitted_candidate(**(arguments | {
                "fixture": residence_fixture, "expected_fixture_sha256": fixture_digest(residence_fixture),
                "expected_source_sha256": residence_digest, "evidence": residence_evidence,
            }))
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())
        self.assertFalse(SyntheticStudentAidDecision.objects.exists())
        self.assertNotIn("financial_profile", snapshot_evidence(
            self.original, settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)["answers"])
        # Legacy submitted evaluator refuses the expanded profile.
        with self.assertRaises(SubmittedAidError):
            evaluate_fixture(**{name: arguments[name] for name in ("payload", "fixture", "evidence",
                                                                  "plan", "at", "catalog")})
        for invalid in ({"expected_attachment_sha256": "0" * 64}, {"expected_source_sha256": "0" * 64},
                        {"expected_fixture_sha256": "0" * 64}):
            with self.assertRaises(SubmittedAidError):
                evaluate_detailed_submitted_candidate(**(arguments | invalid))
        changed = deepcopy(evidence)
        changed["answers"]["financial_profile"]["income"]["wages"] += 100
        with self.assertRaises(SubmittedAidError):
            evaluate_detailed_submitted_candidate(**(arguments | {"evidence": changed}))
        # Even a refreshed source digest cannot reuse the old verified need assertion.
        refreshed = detailed_candidate_source_digest(
            fixture=fixture, evidence=changed, attachment_sha256=attachment_digest)
        with self.assertRaises(SubmittedAidError):
            evaluate_detailed_submitted_candidate(**(arguments | {
                "evidence": changed, "expected_source_sha256": refreshed}))
        # Withholding a need verification must withhold every award recommendation.
        withheld = replace(fixture, students=tuple(replace(student, buckets=tuple(
            replace(row, state="unverified", verified_at=None, verified_by_user_id=None)
            if row.bucket == "need" else row for row in student.buckets)) for student in fixture.students))
        unavailable = evaluate_detailed_submitted_candidate(**(arguments | {
            "fixture": withheld, "expected_fixture_sha256": fixture_digest(withheld)}))
        self.assertFalse(unavailable.result["ready"])
        self.assertTrue(all(row["recommendation_cents"] is None
                            for row in unavailable.result["students"][0]["buckets"]))

    def test_detailed_attachment_binds_parent_school_year_and_valuation(self):
        from .detailed_financial_treatment import (
            DetailedFieldTreatment, DetailedFinancialTreatmentPolicy, detailed_treatment_digest,
            detailed_treatment_paths, detailed_treatment_payload,
        )

        treatment = DetailedFinancialTreatmentPolicy(
            str(self.scope["school_id"]), str(self.scope["academic_year_id"]),
            "fictional-attachment-v1", 2026, date(2026, 6, 30),
            "CAP_AT_ASSET_VALUE", "EXPLICIT_VALUES_ONLY",
            tuple(DetailedFieldTreatment(path, "INCOME" if path == "income.wages" else "INFORMATIONAL")
                  for path, _ in detailed_treatment_paths()),
        )
        payload = {"schema": "fictional-detailed-treatment-attachment-v1",
                   "parent_policy_id": str(self.policy_record.pk),
                   "parent_policy_sha256": policy_digest(self.payload),
                   "treatment": detailed_treatment_payload(treatment),
                   "treatment_sha256": detailed_treatment_digest(treatment)}
        binding = dict(parent_policy_payload=self.payload, parent_policy_id=self.policy_record.pk,
                       expected_parent_sha256=payload["parent_policy_sha256"],
                       expected_attachment_sha256=sha256(canonical(payload)).hexdigest(),
                       school_id=self.scope["school_id"], academic_year_id=self.scope["academic_year_id"])
        self.assertEqual(validate_detailed_policy_attachment(payload, **binding), treatment)
        for changed in (
            {**binding, "parent_policy_id": uuid4()},
            {**binding, "school_id": uuid4()},
            {**binding, "academic_year_id": uuid4()},
            {**binding, "expected_attachment_sha256": "0" * 64},
            {**binding, "expected_parent_sha256": "0" * 64},
        ):
            with self.assertRaises(SubmittedAidError):
                validate_detailed_policy_attachment(payload, **changed)
        # Even a correctly hashed attachment cannot override the parent's
        # valuation date. Publishing/activation remains deliberately absent.
        changed_treatment = replace(treatment, balance_date=date(2026, 7, 1))
        changed = {**payload, "treatment": detailed_treatment_payload(changed_treatment),
                   "treatment_sha256": detailed_treatment_digest(changed_treatment)}
        with self.assertRaises(SubmittedAidError):
            validate_detailed_policy_attachment(changed, **(binding | {
                "expected_attachment_sha256": sha256(canonical(changed)).hexdigest()}))

    def test_questionnaire_policy_projection_preserves_explicit_financial_rules(self):
        payload = deepcopy(self.payload)
        payload["financial"].update(reporting_year=2025, balance_date="2025-12-31",
                                    min_cents=10, max_cents=900000)
        members = self.aid_fixture.authorized_member_ids
        policy, balance_date = project_questionnaire_policy(payload, member_ids=members)
        self.assertEqual(policy.reporting_year, 2025)
        self.assertEqual(balance_date.isoformat(), "2025-12-31")
        self.assertEqual((policy.min_cents, policy.max_cents), (10, 900000))
        self.assertEqual(policy.categories, (("EMPLOYMENT",), ("CASH",), ("MORTGAGE",), ("HOUSING",)))
        self.assertEqual(policy.member_ids, members)
        payload["financial"]["categories"]["income"].clear()
        self.assertEqual(policy.categories[0], ("EMPLOYMENT",))

    def test_questionnaire_policy_projection_rejects_invalid_policy_and_members(self):
        members = self.aid_fixture.authorized_member_ids
        for invalid in ((), list(members), (str(uuid4()),) * 2, ("invalid",)):
            with self.subTest(invalid=invalid), self.assertRaises(SubmittedAidError):
                project_questionnaire_policy(self.payload, member_ids=invalid)
        payload = deepcopy(self.payload)
        payload["financial"]["balance_date"] = "2025-12-31"
        with self.assertRaises(SubmittedAidError):
            project_questionnaire_policy(payload, member_ids=members)

    def test_staged_publication_is_explicit_and_holds_existing_assessment_path(self):
        payload = self.staged_detailed_payload()
        prior_assessment = self.assess()
        original = self.policy_record
        arguments = dict(user=self.fixture["director_a"], school_id=self.scope["school_id"],
                         academic_year_id=self.scope["academic_year_id"], plan_id=self.plan.pk,
                         action_id=uuid4(), expected_revision=original.revision,
                         version="fixture-staged-detail-v3", policy_payload=payload)
        with self.assertRaisesRegex(SubmittedAidError, "detailed_policy_publication_held"):
            record_synthetic_aid_policy(**arguments)
        with override_settings(JIREH_SYNTHETIC_DETAILED_POLICY_ACCEPTANCE=True):
            with self.assertRaises(PermissionDenied):
                record_synthetic_aid_policy(**(arguments | {"user": self.scope["user"]}))
            cross = deepcopy(payload)
            cross["detailed_treatment"]["school_id"] = str(self.fixture["school_b"].pk)
            cross["detailed_treatment_sha256"] = sha256(canonical(cross["detailed_treatment"])).hexdigest()
            with self.assertRaises(SubmittedAidError):
                record_synthetic_aid_policy(**(arguments | {"policy_payload": cross}))
            record = record_synthetic_aid_policy(**arguments)
            self.assertEqual(record_synthetic_aid_policy(**arguments).pk, record.pk)
            record.refresh_from_db()
            self.assertEqual(record.policy_sha256, policy_digest(payload))
            self.assertEqual(published_detailed_treatment(record.policy_payload,
                school_id=record.school_id, academic_year_id=record.academic_year_id).reporting_year, 2026)
            self.assertEqual(SyntheticAidPolicyRevision.objects.count(), 2)
            with self.assertRaises(ValidationError):
                record.save()
            policy, _ = _questionnaire_policy_for_revision(
                policy_id=record.pk, school_id=record.school_id, year_id=record.academic_year_id,
                expected_digest=record.policy_sha256, member_ids=self.policy.member_ids)
            self.assertEqual(policy.detailed_treatment_sha256, payload["detailed_treatment_sha256"])
            self.assertEqual(policy.revision_id, str(record.pk))
            historical = read_submitted_assessment(**self.director_scope, assessment_id=prior_assessment.pk)
            self.assertFalse(historical["current"])
            self.assertTrue(historical["ready"])
            self.use_fixture(replace(self.aid_fixture, policy_id=record.pk))
            self.policy_record = record
            with self.assertRaisesRegex(SubmittedAidError, "detailed_policy_assessment_held"):
                self.assess()
            projection = read_director_aid_decisions(**self.director_scope)
            self.assertFalse(projection["can_assess"])
            self.assertEqual(projection["assessment_unavailable_reason"],
                             "submitted_aid_detailed_policy_assessment_held")
            self.assertEqual(SyntheticSubmittedAssessment.objects.count(), 1)
            self.assertFalse(SyntheticStudentAidDecision.objects.exists())

    @override_settings(JIREH_SYNTHETIC_DETAILED_POLICY_ACCEPTANCE=True)
    def test_staged_detailed_answers_are_encrypted_and_pinned_on_first_save(self):
        self._check_policy_bound_save_resume(self.staged_detailed_payload())

    @override_settings(JIREH_SYNTHETIC_DETAILED_POLICY_ACCEPTANCE=True, JIREH_SYNTHETIC_GEOGRAPHIC_POLICY_ACCEPTANCE=True)
    def test_restricted_geographic_questionnaire_retains_original_policy_on_resume(self):
        from .test_restricted_service_adapters import RestrictedGateway

        with RestrictedGateway(self) as gateway:
            self._check_policy_bound_save_resume(self._geographic_policy_payload())
        self.assertEqual([name for name, _ in gateway.calls if name != "lock_authority"],
                         ["policy_publish", "policy_publish"])

    def _check_policy_bound_save_resume(self, payload):
        from jireh.schools.models import Household
        from .detailed_financial_profile import PROFILE_VERSION
        from .services import get_or_create_annual_draft
        from .synthetic_application_review import read_fictional_application_review
        from .synthetic_consent import record_collection_consent
        from .synthetic_questionnaire_storage import (
            _decode_snapshot, _policy_for_draft, read_fictional_questionnaire, save_fictional_questionnaire,
        )
        from .models import SyntheticQuestionnaireDraft

        record = self.next_policy(payload)
        user = get_user_model().objects.create_user(username="fictional-detailed-stage-parent")
        household = Household.objects.create(school_id=self.scope["school_id"], name="Fictional staged household")
        HouseholdAccess.objects.create(household=household, user=user)
        scope = {**self.scope, "user": user, "household_id": household.pk}
        identifiers = tuple(scope[name] for name in ("school_id", "household_id", "academic_year_id"))
        key = settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY
        profile = {"financial_profile": {"version": PROFILE_VERSION, "reporting_year": 2026,
                   "income": {"wages": 1234567}}}
        with override_settings(JIREH_FINANCIAL_FIXTURE_SCOPES=(*settings.JIREH_FINANCIAL_FIXTURE_SCOPES, identifiers)):
            draft = get_or_create_annual_draft(**scope)
            record_collection_consent(**scope, action_id=uuid4(), use_affirmed=True, use_version=USE_CONSENT_VERSION)
            policy = _policy_for_draft(draft, key, self.policy)
            from jireh.schools.workspace_financial_profile import profile_enabled
            self.assertTrue(profile_enabled(policy, draft=draft))
            with override_settings(JIREH_FINANCIAL_FIXTURE_SCOPES=()):
                self.assertFalse(profile_enabled(policy, draft=draft))
            self.assertEqual(policy.revision_id, str(record.pk))
            args = dict(**scope, key=key, expected_revision=0, catalog=self.catalog, policy=policy, answers=profile)
            with self.assertRaises(QuestionnaireValidationError):
                save_fictional_questionnaire(**(args | {"policy": self.policy}))
            with self.assertRaises(QuestionnaireValidationError):
                save_fictional_questionnaire(**(args | {"answers": profile | {"income": self.answers["income"]}}))
            self.assertEqual(save_fictional_questionnaire(**args), 1)
            with self.assertRaisesRegex(QuestionnaireValidationError, "questionnaire_revision_conflict"):
                save_fictional_questionnaire(**args)
            saved = SyntheticQuestionnaireDraft.objects.get(application=draft)
            self.assertNotIn(b"1234567", bytes(saved.ciphertext))
            decoded, binding = _decode_snapshot(saved, draft, key)
            self.assertEqual(decoded, profile)
            self.assertEqual(binding.revision_id, str(record.pk))
            self.assertEqual(binding.revision_sha256, record.policy_sha256)
            self.assertEqual(binding.fingerprint, _policy_fingerprint(policy))
            review = read_fictional_application_review(**scope, key=key)
            self.assertIsNone(review["confirmation"])
            self.assertTrue(any("detailed financial profile" in reason.lower() for reason in review["reasons"]))
            self.next_policy(deepcopy(self.payload))
            self.assertEqual(_policy_for_draft(draft, key, self.policy), policy)
            with self.assertRaises(QuestionnaireValidationError):
                save_fictional_questionnaire(**(args | {"expected_revision": 1, "policy": self.policy}))
            self.assertEqual(save_fictional_questionnaire(**(args | {"expected_revision": 1})), 2)
            revision, answers = read_fictional_questionnaire(**scope, key=key)
            self.assertEqual((revision, answers), (2, profile))

    @override_settings(JIREH_SYNTHETIC_DETAILED_POLICY_ACCEPTANCE=True,
                       JIREH_CUSTOMER_CORE_ACCEPTANCE=True, JIREH_CUSTOMER_FAMILY_SESSION_ACCEPTANCE=True,
                       JIREH_OPERATOR_CREDENTIAL_RECOVERY_ENABLED=False,
                       SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True,
                       CSRF_COOKIE_SECURE=True, CSRF_COOKIE_HTTPONLY=True, SECURE_SSL_REDIRECT=True,
                       SESSION_ENGINE="django.contrib.sessions.backends.db", DEBUG=False,
                       TEMPLATES=[{"BACKEND": "django.template.backends.django.DjangoTemplates", "APP_DIRS": True}])
    def test_published_detailed_policy_uses_authenticated_questionnaire_without_legacy_rows(self):
        from urllib.parse import urlencode

        from django.test import Client
        from django.urls import reverse

        from jireh.schools.models import Household
        from .models import SyntheticQuestionnaireDraft
        from .services import get_or_create_annual_draft
        from .synthetic_consent import record_collection_consent
        from .synthetic_questionnaire_storage import _decode_snapshot, read_fictional_questionnaire

        record = self.next_policy(self.staged_detailed_payload())
        password = "Fictional-Detailed-Portal-Password-01234!"
        user = get_user_model().objects.create_user(username="fictional-detailed-portal-parent", password=password)
        household = Household.objects.create(school_id=record.school_id, name="Fictional detailed portal")
        HouseholdAccess.objects.create(household=household, user=user)
        scope = {**self.scope, "user": user, "household_id": household.pk}
        identifiers = tuple(scope[name] for name in ("school_id", "household_id", "academic_year_id"))
        key = settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY
        with self.settings(JIREH_FINANCIAL_FIXTURE_SCOPES=(*settings.JIREH_FINANCIAL_FIXTURE_SCOPES, identifiers)):
            draft = get_or_create_annual_draft(**scope)
            client = Client(enforce_csrf_checks=True)
            url = reverse("jireh_workspace_questionnaire", args=identifiers)
            login = reverse("jireh_customer_family_login")
            csrf_url = reverse("jireh_customer_csrf")
            origin = {"secure": True, "HTTP_ORIGIN": "https://testserver"}

            def csrf():
                return client.get(csrf_url, secure=True).json()["csrf_token"]

            def post(payload, *, token=True):
                headers = {"HTTP_X_CSRFTOKEN": csrf()} if token else {}
                return client.post(url, urlencode(payload), content_type="application/x-www-form-urlencoded",
                                   **origin, **headers)

            self.assertEqual(client.get(url, secure=True).status_code, 403)
            login_token = client.get(login, secure=True).json()["csrf_token"]
            self.assertEqual(client.post(login, json.dumps({"username": user.username, "password": password}),
                content_type="application/json", HTTP_X_CSRFTOKEN=login_token, **origin).status_code, 200)
            with self.settings(JIREH_SYNTHETIC_DETAILED_POLICY_ACCEPTANCE=False):
                self.assertEqual(client.get(url, secure=True).status_code, 503)
            page = client.get(url, secure=True)
            self.assertContains(page, 'data-detailed-only="yes"')
            self.assertNotContains(page, 'name="income-TOTAL_FORMS"')
            self.assertNotContains(page, 'id="questionnaire-legacy-mode"')
            self.assertTrue(page.context["profile_groups"])
            payload = {"revision": 0, "policy_sha256": page.context["revision_form"]["policy_sha256"].value()}
            for group in page.context["profile_groups"]:
                if "form" in group:
                    payload.update({field.html_name: "" for field in group["form"]})
                else:
                    prefix = group["prefix"]
                    payload[f"{prefix}-TOTAL_FORMS"] = 0
                    payload[f"{prefix}-INITIAL_FORMS"] = 0
            self.assertEqual(post(payload, token=False).status_code, 403)
            self.assertEqual(post(payload).status_code, 409)
            self.assertFalse(SyntheticQuestionnaireDraft.objects.filter(application=draft).exists())
            record_collection_consent(**scope, action_id=uuid4(), use_affirmed=True, use_version=USE_CONSENT_VERSION)
            self.assertEqual(post(payload | {"policy_sha256": "0" * 64}).status_code, 409)
            self.assertEqual(post(payload | {"income-TOTAL_FORMS": 0}).status_code, 400)
            response = post(payload | {"resume_step": "profile_circumstances"})
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response["Location"], url + "#questionnaire-resume-profile_circumstances")
            revision, answers = read_fictional_questionnaire(**scope, key=key)
            self.assertEqual(revision, 1)
            self.assertEqual(set(answers), {"financial_profile"})
            self.assertEqual(set(answers["financial_profile"]), {"version", "reporting_year"})
            self.assertEqual(post(payload).status_code, 409)
            changed = payload | {"revision": 1, "profile_income-wages": "12345.67",
                                 "profile_housing-tenure": "RENT", "profile_housing-rent_monthly": "1750"}
            self.assertEqual(post(changed).status_code, 302)
            snapshot = SyntheticQuestionnaireDraft.objects.get(application=draft)
            decoded, binding = _decode_snapshot(snapshot, draft, key)
            self.assertEqual(binding.revision_id, str(record.pk))
            self.assertEqual(binding.revision_sha256, record.policy_sha256)
            self.assertEqual(decoded["financial_profile"]["income"]["wages"], 1234567)
            self.assertNotIn(b"1234567", bytes(snapshot.ciphertext))
            self.assertContains(client.get(url, secure=True), "12345.67")
            self.assertEqual(post({"revision": 2, "policy_sha256": payload["policy_sha256"]}).status_code, 400)
            self.assertEqual(read_fictional_questionnaire(**scope, key=key)[0], 2)

            # One adult and three selected children, rather than the original
            # fixed two slots. New declaration IDs are assigned by the server.
            from jireh.schools.services import link_student_to_household

            links = []
            for index in range(3):
                student = Student.objects.create(school_id=record.school_id,
                    first_name=f"Fictional {index + 1}", last_name="Child")
                link = link_student_to_household(school_id=record.school_id,
                    household_id=household.pk, student_id=student.pk)
                select_student_for_draft(**scope, student_id=student.pk)
                links.append(str(link.pk))
            page = client.get(url, secure=True)
            self.assertContains(page, "Add household member")
            original_ids = tuple(form.initial["member_id"] for form in page.context["household_formset"].forms)
            roster = {"household-TOTAL_FORMS": 5, "household-INITIAL_FORMS": 2}
            for index in range(5):
                roster.update({f"household-{index}-{name}": value for name, value in {
                    "member_id": original_ids[index] if index < 2 else "",
                    "role": "ADULT" if index == 0 else "STUDENT" if index >= 2 else "",
                    "relationship": "PARENT_GUARDIAN" if index == 0 else "CHILD_DEPENDENT" if index >= 2 else "",
                    "resides_in_household": "yes" if index != 1 else "",
                    "financial_contributor": "yes" if index == 0 else "no" if index >= 2 else "",
                    "student_link_id": links[index - 2] if index >= 2 else "",
                }.items()})
            roster.update({"household-1-DELETE": "on", "household-0-employment": "PART_TIME",
                           "household-2-dependent_age_band": "AGE_6_11"})
            edit = changed | {"revision": 2} | roster
            self.assertEqual(post(edit | {"household-2-employment": "FULL_TIME"}).status_code, 400)
            self.assertEqual(post(edit | {"household-0-dependent_age_band": "AGE_6_11"}).status_code, 400)
            self.assertEqual(post(edit | {"household-2-member_id": str(uuid4())}).status_code, 400)
            self.assertEqual(post(edit | {"household-3-student_link_id": links[0]}).status_code, 400)
            self.assertEqual(post(edit | {"household-INITIAL_FORMS": 1}).status_code, 400)
            self.assertEqual(read_fictional_questionnaire(**scope, key=key)[0], 2)
            self.assertEqual(post(edit).status_code, 302)
            snapshot.refresh_from_db()
            decoded, binding = _decode_snapshot(snapshot, draft, key)
            members = decoded["household"]["members"]
            self.assertEqual(len(members), 4)
            self.assertEqual(members[0]["member_id"], original_ids[0])
            self.assertNotIn(original_ids[1], binding.member_ids)
            self.assertEqual(binding.member_ids, tuple(row["member_id"] for row in members))
            self.assertEqual([row["student_link_id"] for row in members[1:]], links)
            self.assertEqual(members[0]["employment"], "PART_TIME")
            self.assertEqual(members[1]["dependent_age_band"], "AGE_6_11")
            self.assertEqual(HouseholdAccess.objects.filter(household=household).count(), 1)
            page = client.get(url, secure=True)
            self.assertEqual(len(page.context["household_formset"].forms), 4)
            self.assertEqual(post(changed | {"revision": 3}).status_code, 409)
            self.assertEqual(decoded["financial_profile"]["income"]["wages"], 1234567)
            with self.settings(JIREH_FINANCIAL_FIXTURE_SCOPES=(tuple(self.scope[name] for name in
                                                                     ("school_id", "household_id", "academic_year_id")),)):
                self.assertEqual(client.get(url, secure=True).status_code, 404)

    @override_settings(JIREH_SYNTHETIC_DETAILED_POLICY_ACCEPTANCE=True,
                       JIREH_SYNTHETIC_CONTRIBUTOR_ACCEPTANCE=True,
                       JIREH_CUSTOMER_CORE_ACCEPTANCE=True,
                       JIREH_CUSTOMER_FAMILY_SESSION_ACCEPTANCE=True,
                       JIREH_OPERATOR_CREDENTIAL_RECOVERY_ENABLED=False,
                       SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True,
                       CSRF_COOKIE_SECURE=True, CSRF_COOKIE_HTTPONLY=True,
                       SECURE_SSL_REDIRECT=True, DEBUG=False,
                       SESSION_ENGINE="django.contrib.sessions.backends.db")
    def test_independent_contributor_session_has_no_household_financial_access(self):
        from django.test import Client
        from django.urls import reverse

        from jireh.runtime.customer_contributor_sessions import (
            CONTRIBUTOR_SESSION_KEY, ContributorFixtureGrant,
        )
        from jireh.runtime.customer_family_sessions import FAMILY_SESSION_KEY
        from jireh.schools.models import Household
        from .detailed_financial_profile import PROFILE_VERSION
        from .services import get_or_create_annual_draft
        from .synthetic_consent import record_collection_consent
        from .synthetic_questionnaire_storage import _policy_for_draft, save_fictional_questionnaire

        record = self.next_policy(self.staged_detailed_payload())
        password = "Fictional-Contributor-Session-01234!"
        parent = get_user_model().objects.create_user(username="fictional-contributor-parent", password=password)
        contributor = get_user_model().objects.create_user(username="fictional-external-contributor", password=password)
        stranger = get_user_model().objects.create_user(username="fictional-ungranted-contributor", password=password)
        household = Household.objects.create(school_id=record.school_id, name="Independent contributor fixture")
        HouseholdAccess.objects.create(user=parent, household=household)
        scope = self.scope | {"user": parent, "household_id": household.pk}
        ids = (record.school_id, household.pk, record.academic_year_id)
        member_ids = (str(uuid4()), str(uuid4()))
        key = settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY
        with self.settings(JIREH_FINANCIAL_FIXTURE_SCOPES=(*settings.JIREH_FINANCIAL_FIXTURE_SCOPES, ids)):
            draft = get_or_create_annual_draft(**scope)
            record_collection_consent(**scope, action_id=uuid4(), use_affirmed=True, use_version=USE_CONSENT_VERSION)
            policy = _policy_for_draft(draft, key, replace(self.policy, member_ids=member_ids))
            answers = {"financial_profile": {"version": PROFILE_VERSION, "reporting_year": 2026,
                                              "income": {"wages": 1234567}},
                       "household": {"members": [
                           {"member_id": member, "role": "ADULT", "relationship": relationship,
                            "resides_in_household": True, "financial_contributor": True, "student_link_id": None}
                           for member, relationship in zip(member_ids, ("PARENT_GUARDIAN", "SPOUSE_PARTNER"), strict=True)]}}
            save = dict(**scope, key=key, catalog=self.catalog, policy=policy, answers=answers)
            save_fictional_questionnaire(**save, expected_revision=0)
            grant = ContributorFixtureGrant(uuid4(), contributor.pk, *ids, draft.pk, UUID(member_ids[1]),
                                             1, timezone.now() + timedelta(minutes=10))
            login = reverse("jireh_customer_contributor_login", args=(grant.grant_id,))
            status = reverse("jireh_customer_contributor_status", args=(grant.grant_id,))
            family_url = reverse("jireh_workspace_questionnaire", args=ids)
            origin = {"secure": True, "HTTP_ORIGIN": "https://testserver"}

            def sign_in(client, user, *, token=True):
                headers = {"HTTP_X_CSRFTOKEN": client.get(login, secure=True).json()["csrf_token"]} if token else {}
                return client.post(login, json.dumps({"username": user.username, "password": password}),
                                   content_type="application/json", **origin, **headers)

            with self.settings(JIREH_SYNTHETIC_CONTRIBUTOR_GRANTS=(grant,)):
                client = Client(enforce_csrf_checks=True)
                self.assertEqual(client.get(status, secure=True).status_code, 403)
                self.assertEqual(sign_in(client, contributor, token=False).status_code, 403)
                self.assertEqual(sign_in(Client(enforce_csrf_checks=True), stranger).status_code, 401)
                self.assertEqual(sign_in(Client(enforce_csrf_checks=True), parent).status_code, 401)
                self.assertEqual(sign_in(client, contributor).status_code, 200)
                marker = client.session[CONTRIBUTOR_SESSION_KEY]
                self.assertEqual(marker["grant_id"], str(grant.grant_id))
                self.assertEqual(len(marker["binding"]), 64)
                self.assertNotIn(FAMILY_SESSION_KEY, client.session)
                self.assertEqual(client.get(status, secure=True).json(), {"authorized": True})
                self.assertEqual(client.get(family_url, secure=True).status_code, 403)
                director_url = reverse("jireh_workspace_director", args=(record.school_id, record.academic_year_id))
                self.assertEqual(client.get(director_url, secure=True).status_code, 403)
                self.assertFalse(HouseholdAccess.objects.filter(user=contributor).exists())
                other_status = reverse("jireh_customer_contributor_status", args=(uuid4(),))
                self.assertEqual(client.get(other_status, secure=True).status_code, 403)
                for grants in ((), (replace(grant, expires_at=timezone.now() - timedelta(seconds=1)),),
                               (replace(grant, member_id=uuid4()),),
                               (replace(grant, member_id=UUID(member_ids[0])),),
                               (replace(grant, expires_at=grant.expires_at + timedelta(minutes=1)),),
                               (replace(grant, household_id=uuid4()),), (grant, grant)):
                    with self.subTest(grants=len(grants)), self.settings(JIREH_SYNTHETIC_CONTRIBUTOR_GRANTS=grants):
                        self.assertEqual(client.get(status, secure=True).status_code, 404)
                from .synthetic_application_review import (
                    FictionalReviewError, confirm_fictional_application_review, read_fictional_application_review,
                )

                review_scope = dict(scope, key=key)
                hold = "Independent contributor financial review is required before submission."
                review = read_fictional_application_review(**review_scope)
                self.assertIn(hold, review["reasons"])
                self.assertIsNone(review["confirmation"])
                with self.assertRaisesRegex(FictionalReviewError, "review_incomplete"):
                    confirm_fictional_application_review(**review_scope, expected_digest=review["digest"], reviewed=True)
                with self.settings(JIREH_SYNTHETIC_CONTRIBUTOR_ACCEPTANCE=False):
                    self.assertEqual(client.get(status, secure=True).status_code, 404)
                    self.assertIn(hold, read_fictional_application_review(**review_scope)["reasons"])
                with self.settings(JIREH_SYNTHETIC_CONTRIBUTOR_GRANTS=()):
                    self.assertNotIn(hold, read_fictional_application_review(**review_scope)["reasons"])
                save_fictional_questionnaire(**save, expected_revision=1)
                self.assertEqual(client.get(status, secure=True).status_code, 404)

    def test_detailed_household_consent_settlement_submission_and_historical_correction(self):
        self._exercise_detailed_submission(geographic=False)

    @override_settings(JIREH_SYNTHETIC_GEOGRAPHIC_POLICY_ACCEPTANCE=True)
    def test_restricted_geographic_submission_uses_protected_adapter_and_requires_settlement(self):
        from .test_restricted_service_adapters import RestrictedGateway

        with RestrictedGateway(self) as gateway:
            self._exercise_detailed_submission(geographic=True, successor=True, restricted=True)
        self.assertEqual([name for name, _ in gateway.calls if name != "lock_authority"],
                         ["policy_publish", "submit", "residence_review_append"])

    def test_detailed_correction_manifest_requires_a_boolean_opt_in(self):
        from jireh.runtime.config import RuntimeConfigurationError
        from jireh.runtime.restricted_fixtures import MANIFEST_SCHEMA, _manifest

        scope = tuple(self.scope[name] for name in ("school_id", "household_id", "academic_year_id"))
        manifest = {"schema": MANIFEST_SCHEMA, "submitted_aid": [], "saved_need": None,
                    "legacy_income_review": False}
        def parse(value):
            return _manifest(json.dumps(value).encode("utf-8"), (scope,))[0]
        self.assertNotIn("detailed_corrections", parse(manifest))
        for enabled in (False, True):
            self.assertIs(parse(manifest | {"detailed_corrections": enabled})["detailed_corrections"], enabled)
        for invalid in (1, "true", None, []):
            with self.assertRaises(RuntimeConfigurationError):
                parse(manifest | {"detailed_corrections": invalid})

    @override_settings(JIREH_SYNTHETIC_GEOGRAPHIC_POLICY_ACCEPTANCE=True)
    def test_restricted_detailed_correction_requires_explicit_admission(self):
        from .test_restricted_service_adapters import RestrictedGateway

        self.fixture["director_a"].user_permissions.add(Permission.objects.get(
            content_type__app_label="financial_aid", content_type__model="syntheticamendmentdecision",
            codename="review_synthetic_submission_amendment"))
        with RestrictedGateway(self) as gateway:
            self._exercise_detailed_submission(geographic=True, successor=True, restricted=True,
                residence_login_check=self._exercise_restricted_detailed_correction)
        self.assertEqual([name for name, _ in gateway.calls if name.startswith("amend_")],
                         ["amend_collect", "amend_propose", "amend_correct", "amend_decide"])

    def _exercise_restricted_detailed_correction(self, director_scope, submitted, document, key):
        from types import SimpleNamespace
        from jireh.runtime.customer_financial_policy import durable_scope_mode
        from .submission_contract import SubmissionContractError
        from .synthetic_amendments import read_effective_family_submission, read_correction_proposal
        from .synthetic_final_submission import snapshot_evidence
        from .synthetic_questionnaire_storage import _decode_snapshot, _resolve_policy_reference

        app = submitted.application
        scope = {"user": submitted.actor_user, "school_id": app.school_id,
                 "household_id": app.household_id, "academic_year_id": app.academic_year_id}
        reviewer_scope = {"reviewer": director_scope["user"], "school_id": app.school_id,
                          "academic_year_id": app.academic_year_id, "application_id": app.pk}
        frozen = snapshot_evidence(submitted, key)
        original, binding = _decode_snapshot(SimpleNamespace(revision=submitted.questionnaire_revision,
            ciphertext=submitted.questionnaire_ciphertext), app, key)
        policy = _resolve_policy_reference(binding.revision_id, binding.revision_sha256, app, binding.member_ids)
        collection = record_amendment_collection_consent(**scope, action_id=uuid4(),
            use_affirmed=True, use_version=USE_CONSENT_VERSION)
        changed = deepcopy(original)
        changed["financial_profile"]["income"]["wages"] += 100
        proposal_args = dict(scope, action_id=uuid4(), expected_base_version=1,
            collection_id=collection.pk, answers=changed, catalog=self.catalog, policy=policy, key=key)
        flag = "JIREH_SYNTHETIC_DETAILED_CORRECTION_ACCEPTANCE"
        fixture_mode = not durable_scope_mode()
        if fixture_mode:
            with self.settings(**{flag: False}), self.assertRaises(SubmissionContractError):
                save_correction_proposal(**proposal_args)
        with self.settings(**{flag: fixture_mode}):
            proposal = save_correction_proposal(**proposal_args)
            self.assertEqual(save_correction_proposal(**proposal_args).pk, proposal.pk)
            evidence = read_correction_proposal(**scope, proposal_id=proposal.pk, key=key)
            self.assertEqual(evidence["answers"], changed)
            self.assertEqual(evidence["documents"], frozen["documents"])
            self.assertEqual(evidence["children"], frozen["children"])
            self.assertEqual(evidence["geographic_context"]["source_version"], 2)
            self.assertEqual(evidence["geographic_context"]["residence"]["evidence_status"], "applicant_reported")
        request_args = dict(scope, action_id=uuid4(), proposal_id=proposal.pk,
            expected_digest=proposal.review_digest, reviewed=True, use_affirmed=True, use_version=USE_CONSENT_VERSION,
            accuracy_affirmed=True, accuracy_version=ACCURACY_VERSION, reason="Fictional wage correction")
        if fixture_mode:
            with self.settings(**{flag: False}), self.assertRaises(SubmissionContractError):
                request_correction(**request_args)
        with self.settings(**{flag: fixture_mode}):
            request = request_correction(**request_args)
            self.assertEqual(request_correction(**request_args).pk, request.pk)
        decision_args = dict(reviewer_scope, action_id=uuid4(), request_id=request.pk,
            expected_base_version=1, outcome="APPROVED", reason="Reviewed fictional correction")
        if fixture_mode:
            with self.settings(**{flag: False}), self.assertRaises(SubmissionContractError):
                review_amendment_request(**decision_args)
        with self.settings(**{flag: fixture_mode}):
            with self.assertRaises((PermissionDenied, Http404)):
                review_amendment_request(**(decision_args | {"reviewer": self.fixture["director_b"]}))
            decision = review_amendment_request(**decision_args)
            self.assertEqual(review_amendment_request(**decision_args).pk, decision.pk)
        with self.settings(**{flag: False}):
            effective = read_effective_family_submission(**scope, key=key)
            self.assertEqual(effective["version"], 2)
            self.assertEqual(effective["answers"], changed)
            self.assertEqual(read_effective_family_submission(**scope, version=1, key=key)["answers"], original)
            self.assertEqual(snapshot_evidence(submitted, key), frozen)
        return proposal, decision

    def test_bennett_household_freezes_geographic_original_and_keeps_assessment_held(self):
        self._exercise_detailed_submission(geographic=True)

    @override_settings(JIREH_SYNTHETIC_GEOGRAPHIC_POLICY_ACCEPTANCE=True)
    def test_successor_policy_admits_bound_bennett_evidence_and_holds_calculation(self):
        self._exercise_detailed_submission(geographic=True, successor=True)

    @override_settings(JIREH_SYNTHETIC_GEOGRAPHIC_POLICY_ACCEPTANCE=True,
                       JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE=True)
    def test_geographic_typed_tax_receipt_is_policy_bound_and_legacy_calculation_held(self):
        self._exercise_detailed_submission(geographic=True, successor=True, typed_tax=True)

    @override_settings(JIREH_SYNTHETIC_GEOGRAPHIC_POLICY_ACCEPTANCE=True,
                       JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE=True)
    def test_geographic_reference_tax_policy_drives_assessment_and_award(self):
        self._exercise_detailed_submission(geographic=True, successor=True, typed_tax=True, reference_tax=True)

    @override_settings(JIREH_SYNTHETIC_DETAILED_POLICY_ACCEPTANCE=True)
    def test_successor_publication_rejects_disabled_profile_and_substituted_dataset(self):
        from importlib import import_module
        from django.apps import apps
        from django.db.migrations.exceptions import IrreversibleError

        payload = self._geographic_policy_payload()
        settings_key = "JIREH_SYNTHETIC_GEOGRAPHIC_POLICY_ACCEPTANCE"
        with self.settings(**{settings_key: False}):
            with self.assertRaisesRegex(SubmittedAidError, "geographic_policy_publication_held"):
                self.next_policy(payload)
        with self.settings(**{settings_key: True}):
            tampered = deepcopy(payload)
            tampered["geographic"]["aggregate_rows"][0][-1] += 1
            with self.assertRaises(SubmittedAidError):
                self.next_policy(tampered)
            record = self.next_policy(payload)
        record.refresh_from_db()
        self.assertEqual(record.policy_sha256, policy_digest(payload))
        migration = import_module("jireh.financial_aid.migrations.0030_geographic_policy_admission")
        with self.assertRaisesRegex(IrreversibleError, "Retain geographic policy history"):
            migration.restore_guards(apps, connection.schema_editor())
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SELECT jireh_sub_aid_policy_valid(%s::jsonb)", [json.dumps(payload)])
                self.assertTrue(cursor.fetchone()[0])
                cursor.execute("SELECT jireh_sub_aid_policy_valid(%s::jsonb)", [json.dumps(tampered)])
                self.assertFalse(cursor.fetchone()[0])
                substituted = deepcopy(payload)
                substituted["geographic"]["components"][0]["allowances"][0]["annual_cents"] += 1
                cursor.execute("SELECT jireh_sub_aid_policy_valid(%s::jsonb)", [json.dumps(substituted)])
                self.assertFalse(cursor.fetchone()[0])
                invalid_terms = deepcopy(payload)
                terms = invalid_terms["geographic"]["terms"]
                terms["regional"]["brackets"][0]["rate_bps"] = 10001
                invalid_terms["geographic"]["terms_sha256"] = sha256(canonical(terms)).hexdigest()
                cursor.execute("SELECT jireh_sub_aid_policy_valid(%s::jsonb)", [json.dumps(invalid_terms)])
                self.assertFalse(cursor.fetchone()[0])
                different_counts = self._geographic_policy_payload(children=3)
                cursor.execute("SELECT jireh_sub_aid_policy_valid(%s::jsonb)", [json.dumps(different_counts)])
                self.assertTrue(cursor.fetchone()[0])
                for scenario, row, invalid_integer in (("swapped counts", [3, 2, 3024000], False),
                                                       ("noninteger representation", [2, 3, 3024000.0], True)):
                    with self.subTest(scenario=scenario):
                        mismatched = deepcopy(different_counts)
                        geographic = mismatched["geographic"]
                        geographic["aggregate_rows"][0][1:] = row
                        terms = geographic["terms"]
                        regional = terms["regional"]
                        regional["dataset_sha256"] = digest([
                            regional["dataset_version"], regional["dataset_year"], geographic["aggregate_rows"],
                        ])
                        geographic["terms_sha256"] = sha256(canonical(terms)).hexdigest()
                        query = "SELECT jireh_sub_aid_policy_valid(%s::jsonb)"
                        args = [json.dumps(mismatched)]
                        if invalid_integer:
                            with self.assertRaisesRegex(IntegrityError, "integer cents required"), transaction.atomic():
                                cursor.execute(query, args)
                        else:
                            cursor.execute(query, args)
                            self.assertFalse(cursor.fetchone()[0])
                numeric_digest = deepcopy(payload)
                geographic = numeric_digest["geographic"]
                food = geographic["components"][0]["allowances"][1]
                food["dataset_sha256"] = int("1" * 64)
                terms = geographic["terms"]
                terms["allowance_breakdown_sha256"] = digest([
                    "geographic-allowance-breakdown-v1", [["METRO38300M38300", 2, 2, [
                        [["basic_utilities", "shelter"], "hud-fy2027-safmr", geographic["housing"]["extract_sha256"], 1824000],
                        [["food_at_home"], "fictional-food-v1", food["dataset_sha256"], 1200000],
                    ]]],
                ])
                geographic["terms_sha256"] = sha256(canonical(terms)).hexdigest()
                cursor.execute("SELECT jireh_sub_aid_policy_valid(%s::jsonb)", [json.dumps(numeric_digest)])
                self.assertFalse(cursor.fetchone()[0])
                cursor.execute("SELECT jireh_sub_assessment_result_valid('{}', %s::jsonb, '{}', '[]')",
                               [json.dumps(payload)])
                self.assertFalse(cursor.fetchone()[0])

    @override_settings(JIREH_SYNTHETIC_DETAILED_POLICY_ACCEPTANCE=True,
                       JIREH_SYNTHETIC_DETAILED_SUBMISSION_ACCEPTANCE=True,
                       JIREH_SYNTHETIC_DETAILED_AWARD_ACCEPTANCE=True)
    def _exercise_detailed_submission(self, *, geographic, successor=False, typed_tax=False, reference_tax=False,
                                      restricted=False, residence_login_check=None, submission_login_check=None):
        from jireh.schools.models import Household
        from jireh.schools.services import link_student_to_household
        from .detailed_financial_profile import PROFILE_VERSION
        from .document_lifecycle import create_synthetic_document
        from .models import AidApplication, SyntheticFinalSubmission, SyntheticFinalSubmissionAudit
        from .services import get_or_create_annual_draft
        from .submission_contract import SubmissionContractError
        from .synthetic_application_review import (
            confirm_fictional_application_review, read_fictional_application_review,
        )
        from .synthetic_consent import record_collection_consent, record_review_consent
        from .synthetic_document_views import _ALLOWED_FIXTURES, _POLICY, _backend
        from .synthetic_final_submission import snapshot_evidence, submit_fictional_application
        from .synthetic_pending_payment import prepare_pending_payment
        from .synthetic_prepayment_handoff import record_prepayment_handoff
        from .synthetic_questionnaire_storage import _policy_for_draft, save_fictional_questionnaire
        from .synthetic_settlement import record_fictional_payment_event
        from .synthetic_amendments import read_effective_family_submission

        if geographic:
            for fixture_key, name in (("school_a", "Providence Christian Academy"),
                                      ("school_b", "Covenant Christian Academy")):
                school = self.fixture[fixture_key]
                school.name = name
                school.save(update_fields=["name"])
            plan = replace(self.assessment_plan(), grade_bands=(
                FictionalGradeBand("elementary", "K–5", 20, 10, 1250000),
            ), required_fee_cents=0)
            self.plan = FictionalSchoolPlanRevision.objects.create(school_id=self.scope["school_id"],
                academic_year_id=self.scope["academic_year_id"], created_by=self.fixture["director_a"],
                revision=2, plan_payload=asdict(plan) | {"grade_bands": [asdict(band) for band in plan.grade_bands]})
        record = self.next_policy(self._geographic_policy_payload(reference_tax=reference_tax)
                                  if successor else self.staged_detailed_payload())
        user = get_user_model().objects.create_user(username="fictional-detailed-submission-parent")
        household = Household.objects.create(school_id=record.school_id,
            name="Bennett Family" if geographic else "Fictional detailed submission")
        HouseholdAccess.objects.create(household=household, user=user)
        students = ([Student.objects.create(school_id=record.school_id, first_name=name, last_name="Bennett")
                     for name in ("Jordan", "Taylor")] if geographic else [self.fixture["student_a2"]])
        links = [link_student_to_household(school_id=record.school_id, household_id=household.pk, student_id=student.pk)
                 for student in students]
        scope = {**self.scope, "user": user, "household_id": household.pk}
        identifiers = tuple(scope[name] for name in ("school_id", "household_id", "academic_year_id"))
        key = settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY
        member_ids = tuple(str(uuid4()) for _ in range(2 + len(students)))
        fixture_policy = replace(self.policy, member_ids=member_ids)
        profile = {
            "version": PROFILE_VERSION, "reporting_year": 2026,
            "circumstances": {"income_changed": "NO", "sources_distinct": "YES", "has_businesses": "NO",
                              "has_properties": "NO", "has_vehicles": "NO", "has_education_costs": "NO"},
            "housing": {"tenure": "RENT"}, "income": {"wages": 4567890, "complete": "YES"},
            "assets": {"complete": "YES"}, "debts": {"complete": "YES"}, "expenses": {"complete": "YES"},
        }
        answers = {"financial_profile": profile, "household": {"members": [
            {"member_id": member_ids[0], "role": "ADULT", "relationship": "PARENT_GUARDIAN",
             "resides_in_household": True, "financial_contributor": True, "student_link_id": None},
            {"member_id": member_ids[1], "role": "ADULT", "relationship": "SPOUSE_PARTNER",
             "resides_in_household": True, "financial_contributor": True, "student_link_id": None},
            *[{"member_id": member_id, "role": "STUDENT", "relationship": "CHILD_DEPENDENT",
               "resides_in_household": True, "financial_contributor": False, "student_link_id": str(link.pk)}
              for member_id, link in zip(member_ids[2:], links)],
        ]}}
        if geographic:
            profile["housing"].update(residential_zip5="15146", rent_monthly=215000)
            # The existing questionnaire stores gross wages as one household amount.
            profile["income"]["wages"] = 6200000 + 2400000
            profile["assets"].update(checking=120000, savings=250000, retirement=3200000, balance_date="2026-06-30")
            profile["debts"].update(credit_cards=380000, balance_date="2026-06-30")
            for category, monthly_cents in (("groceries", 115000), ("auto_insurance", 20000), ("fuel", 25000),
                                             ("health_insurance", 40000), ("medical", 15000), ("childcare", 15000)):
                profile["expenses"][category] = 12 * monthly_cents
            members = answers["household"]["members"]
            members[0]["employment"] = "FULL_TIME"
            members[1]["employment"] = "PART_TIME"
            for member in members[2:]:
                member["dependent_age_band"] = "AGE_6_11"
        with override_settings(JIREH_FINANCIAL_FIXTURE_SCOPES=(*settings.JIREH_FINANCIAL_FIXTURE_SCOPES, identifiers)):
            draft = get_or_create_annual_draft(**scope)
            for student in students:
                select_student_for_draft(**scope, student_id=student.pk)
            collection = record_collection_consent(**scope, action_id=uuid4(), use_affirmed=True,
                                                   use_version=USE_CONSENT_VERSION)
            policy = _policy_for_draft(draft, key, fixture_policy)
            args = dict(**scope, key=key, catalog=self.catalog, policy=policy)
            if geographic:
                from .synthetic_document_views import create_synthetic_residence_document

                residence_document = create_synthetic_residence_document(**scope, request_key=str(uuid4()))
                self.assertIn("Save a fictional tax sample PDF.",
                              read_fictional_application_review(**scope, key=key)["reasons"])
            tax_document = create_synthetic_document(**scope, request_key=str(uuid4()), category="FICTIONAL_TAX",
                data=_ALLOWED_FIXTURES[0], policy=_POLICY, backend=_backend())
            save_fictional_questionnaire(**args, expected_revision=0, answers=answers)
            if typed_tax:
                self._store_geographic_tax_fixture(scope, draft, member_ids)
            review_scope = dict(scope, key=key)
            with override_settings(JIREH_SYNTHETIC_DETAILED_SUBMISSION_ACCEPTANCE=False):
                self.assertTrue(read_fictional_application_review(**review_scope)["reasons"])
            review = read_fictional_application_review(**review_scope)
            self.assertFalse(review["reasons"])
            self.assertEqual(review["detailed_policy"].pk, record.pk)
            digest = review["digest"]
            confirm_fictional_application_review(**review_scope, expected_digest=digest, reviewed=True)
            receipt = record_review_consent(**scope, action_id=uuid4(), collection_id=collection.pk,
                expected_digest=digest, use_affirmed=True, use_version=USE_CONSENT_VERSION,
                accuracy_affirmed=True, accuracy_version=ACCURACY_VERSION)
            handoff = record_prepayment_handoff(**scope, expected_digest=digest,
                                               notice_version="fictional-handoff-v1")
            attempt = prepare_pending_payment(**scope, handoff_id=handoff.pk,
                                              disclosure_version="fictional-review-v1")
            submission_args = dict(scope, action_id=uuid4(), expected_digest=digest, confirmed=True)
            with self.assertRaises(SubmissionContractError):
                submit_fictional_application(**submission_args)
            draft.refresh_from_db()
            self.assertEqual(draft.status, AidApplication.STATUS_DRAFT)
            self.assertFalse(SyntheticFinalSubmission.objects.filter(application=draft).exists())
            settlement = record_fictional_payment_event(attempt_id=attempt.pk, event_key=uuid4(),
                kind="SETTLED", amount_cents=5500, currency="USD")
            if restricted:
                from jireh.runtime import restricted_transition_client as transitions

                with patch.object(transitions, "private_contributor_hold", return_value=True):
                    self.assertIn("Independent contributor financial review is required before submission.",
                                  read_fictional_application_review(**review_scope)["reasons"])
                    with self.assertRaises(SubmissionContractError):
                        submit_fictional_application(**submission_args)
                draft.refresh_from_db()
                self.assertEqual(draft.status, AidApplication.STATUS_DRAFT)
            submitted = (submission_login_check(draft, submission_args) if submission_login_check is not None
                         else submit_fictional_application(**submission_args))
            if connection.vendor == "postgresql":
                with connection.cursor() as cursor:
                    cursor.execute("SET CONSTRAINTS jireh_final_commit_guard IMMEDIATE")
                    cursor.execute("SET CONSTRAINTS jireh_final_commit_guard DEFERRED")
            self.assertEqual(submitted.consent_id, receipt.pk)
            self.assertEqual(submitted.settlement_id, settlement.pk)
            self.assertEqual(submitted.plan_id, record.plan_id)
            self.assertEqual(submit_fictional_application(**submission_args).pk, submitted.pk)
            self.assertEqual(SyntheticFinalSubmissionAudit.objects.filter(submission=submitted).count(), 1)
            self.assertEqual(snapshot_evidence(submitted, key)["answers"], answers)
            self.assertNotIn(b"4567890", bytes(submitted.questionnaire_ciphertext))
            from .submitted_aid_policy import published_detailed_source_digest

            frozen = snapshot_evidence(submitted, key)
            if geographic:
                context = frozen["geographic_context"]
                self.assertEqual(review["geographic_context"], context)
                self.assertEqual(context["questionnaire_revision"], submitted.questionnaire_revision)
                self.assertEqual(context["source_version"], 1)
                self.assertEqual(context["policy"]["sha256"], record.policy_sha256)
                self.assertEqual(context["residence"]["evidence_status"], "applicant_reported")
                self.assertEqual(context["residence"]["hud_reference"]["gross_monthly_cents_by_bedroom"][2], 152000)
                self.assertEqual(context["household"], {"resident_adults": 2, "resident_dependents": 2,
                    "adult_employment": ["FULL_TIME", "PART_TIME"],
                    "dependent_age_bands": ["AGE_6_11", "AGE_6_11"]})
                self.assertEqual(context["tuition_selection_ids"], submitted.selection_ids)
                self.assertEqual(len(submitted.selection_ids), 2)
                self.assertEqual(submitted.plan.as_plan().grade_bands[0].tuition_cents * 2, 2500000)
                self.assertNotIn(b"15146", bytes(submitted.evidence_ciphertext))
                director_scope = {**self.director_scope, "application_id": draft.pk}
                if residence_login_check is not None:
                    residence_login_check(director_scope, submitted, residence_document, key)
                    return
                if submission_login_check is not None:
                    return
                if restricted:
                    from .submitted_aid import record_submitted_residence_review, read_submitted_residence_review
                    self.assertEqual(read_effective_family_submission(**scope, key=key)["answers"], answers)
                    before = read_director_aid_decisions(**director_scope)
                    self.assertFalse(before["can_assess"])
                    source = before["residence_review_source"]
                    self.assertEqual(source["document_id"], str(residence_document.pk))
                    review_args = dict(director_scope, action_id=uuid4(), source_version=1,
                        source_digest=source["source_digest"], document_id=residence_document.pk, confirmed=True)
                    with self.assertRaises(SubmittedAidError):
                        record_submitted_residence_review(**(review_args | {"source_digest": "0" * 64}))
                    from .models import SyntheticResidenceReview
                    from jireh.runtime import restricted_transition_client as transitions
                    from jireh.runtime.restricted_transition_client import RestrictedTransitionUnavailable

                    with patch.object(SyntheticResidenceReview.objects, "filter",
                                      side_effect=AssertionError("Raw residence receipt read attempted")):
                        recorded = record_submitted_residence_review(**review_args)
                        self.assertEqual(record_submitted_residence_review(**review_args).pk, recorded.pk)
                        self.assertEqual(read_submitted_residence_review(**director_scope, source_version=1).pk, recorded.pk)
                        read_args = dict(actor_id=director_scope["user"].pk, submission_id=submitted.pk, source_version=1)
                        wire = transitions.residence_review_read(**read_args)
                        for invalid in ({}, wire | {"submission_id": str(uuid4())}):
                            with patch.object(transitions, "residence_review_read", return_value=invalid), \
                                    self.assertRaises(RestrictedTransitionUnavailable):
                                read_submitted_residence_review(**director_scope, source_version=1)
                        with patch.object(transitions, "residence_review_read", return_value=wire | {
                                "evidence_authenticator": "0" * 64}), self.assertRaises(SubmittedAidError):
                            read_submitted_residence_review(**director_scope, source_version=1)
                        after = read_director_aid_decisions(**director_scope)
                    self.assertEqual(after["geographic_summary"]["evidence_status"], "fictional_document_supported")
                    self.assertFalse(after["can_assess"])
                    self.assertIsNone(after["geographic_policy_admission"])
                    self.assertIsNone(after["reference_tax_assessment"])
                    return
                if successor:
                    with self._successor_clock():
                        projection = read_director_aid_decisions(**director_scope)
                else:
                    projection = read_director_aid_decisions(**director_scope)
                self.assertFalse(projection["can_assess"])
                self.assertEqual(projection["assessment_unavailable_reason"],
                    "submitted_aid_geographic_residence_review_required" if successor
                    else "submitted_aid_regional_need_residential_policy_unavailable")
                summary = projection["geographic_summary"]
                self.assertEqual(summary["zip5"], "15146")
                self.assertEqual(summary["evidence_status"], "applicant_reported")
                self.assertNotIn("adult_employment", summary)
                self.assertIsNone(read_family_aid_decisions(**scope)["geographic_summary"])
                from django.http import Http404
                from .submitted_aid import read_submitted_residence_review

                # Restored geographic submissions can be visible in a profile
                # whose journal has not admitted geographic evidence reads.
                # Model the existing capability boundary and forbid any attempt
                # to query the direct-only residence review or monetary service.
                with patch("jireh.financial_aid.submitted_aid._geographic_award_runtime_allowed", return_value=False), \
                        patch("jireh.financial_aid.submitted_aid._residence_review",
                              side_effect=AssertionError("Restricted residence review query")), \
                        patch("jireh.financial_aid.submitted_aid._geographic_policy_admission",
                              side_effect=AssertionError("Restricted geographic admission")):
                    restricted = read_director_aid_decisions(**director_scope)
                    self.assertFalse(restricted["can_assess"])
                    self.assertEqual(restricted["geographic_summary"]["evidence_status"], "review_unavailable")
                    self.assertIsNone(restricted["residence_review_source"])
                    self.assertIsNone(restricted["geographic_policy_admission"])
                    self.assertIsNone(restricted["reference_tax_assessment"])
                    with self.assertRaises(Http404):
                        read_submitted_residence_review(**director_scope, source_version=1)
                from .synthetic_amendments import read_effective_director_submission
                with self.assertRaises(Http404):
                    read_effective_director_submission(**(director_scope | {"user": self.fixture["director_b"]}), key=key)
                if successor:
                    from .submitted_geographic_policy import select_geographic_allowance

                    with self._successor_clock():
                        residence_review = self._post_signed_residence_review(
                            director_scope, {"document_id": residence_document.pk}, expect_geographic=True)
                        projection = read_director_aid_decisions(**director_scope)
                    self.assertEqual(projection["assessment_unavailable_reason"],
                                     "submitted_aid_geographic_financial_evidence_required")
                    self.assertEqual(projection["geographic_policy_admission"]["housing_annual_cents"], 1824000)
                    self.assertEqual(projection["geographic_policy_admission"]["allowance_annual_cents"], 3024000)
                    family = read_family_aid_decisions(**scope)
                    self.assertIsNone(family["geographic_policy_admission"])
                    self.assertEqual(family["assessment_unavailable_reason"], "submitted_aid_geographic_review_pending")
                    fixture = replace(self.aid_fixture, fixture_id=uuid4(), household_id=household.pk,
                        application_id=draft.pk, submission_id=submitted.pk, plan_id=record.plan_id)
                    self.use_fixture(fixture)
                    if typed_tax:
                        self._exercise_geographic_tax_evidence(director_scope, scope, submitted, record, key,
                                                               reference_tax=reference_tax)
                        return
                    with self._successor_clock(), self.assertRaisesRegex(
                            SubmittedAidError, "geographic_financial_evidence_required"):
                        record_submitted_assessment(**director_scope, action_id=uuid4(), policy_id=record.pk,
                            expected_source_version=1, fixture_id=fixture.fixture_id,
                            expected_fixture_revision=fixture.fixture_revision,
                            expected_fixture_digest=fixture_digest(fixture))
                    self.assertFalse(SyntheticSubmittedAssessment.objects.filter(submission=submitted).exists())
                    persisted = self._exercise_geographic_monetary_preview(
                        director_scope, scope, submitted, record, frozen, member_ids, tax_document,
                        residence_document, residence_review)
                    with self.assertRaisesRegex(SubmittedAidError, "geographic_policy_out_of_period"):
                        select_geographic_allowance(record.policy_payload["geographic"], school_id=record.school_id,
                            academic_year_id=record.academic_year_id, context=context, on=date(2027, 7, 1))
                    replacement = self.next_policy(self.staged_detailed_payload())
                    historical = snapshot_evidence(submitted, key)["geographic_context"]
                    self.assertEqual(historical["policy"]["id"], str(record.pk))
                    self.assertNotEqual(historical["policy"]["sha256"], replacement.policy_sha256)
                    historical_assessment = read_submitted_assessment(**director_scope, assessment_id=persisted.pk)
                    self.assertFalse(historical_assessment["current"])
                    self.assertEqual(historical_assessment["totals"]["recommendation_cents"], 290000)
                    # The old commitment remains auditable and may be released
                    # under the recorded policy, even with the new-award gate off.
                    prior_award = SyntheticStudentAidDecision.objects.get(assessment=persisted, revision=1)
                    release_args = dict(director_scope, action_id=uuid4(), assessment_id=persisted.pk,
                        selection_id=prior_award.selection_id, bucket=prior_award.bucket,
                        expected_revision=1, amount_cents=0, reason="Fictional release after policy supersession")
                    with self.settings(JIREH_SYNTHETIC_GEOGRAPHIC_AWARD_ACCEPTANCE=False):
                        release = record_student_bucket_decision(**release_args)
                        self.assertEqual(release.supersedes_id, prior_award.pk)
                        self.assertTrue(release.audit.metadata["release"])
                        self.assertEqual(record_student_bucket_decision(**release_args).pk, release.pk)
                        self.assertEqual(read_family_aid_decisions(**scope)["approved_total_cents"], 0)
                    return
                self._exercise_residence_review(director_scope, scope, submitted, residence_document, tax_document,
                                                answers, policy, key)
                return
            self.assertNotIn("geographic_context", frozen)
            selected = AidApplicationStudent.objects.active().get(application=draft)
            fixture = replace(self.aid_fixture, fixture_id=uuid4(), household_id=household.pk,
                application_id=draft.pk, submission_id=submitted.pk, policy_id=record.pk,
                authorized_member_ids=member_ids,
                students=(replace(self.aid_fixture.students[0], selection_id=selected.pk),))
            source_sha = published_detailed_source_digest(payload=record.policy_payload,
                                                         fixture=fixture, evidence=frozen)
            fixture = replace(fixture, students=tuple(replace(student, buckets=tuple(
                replace(row, source_sha256=source_sha,
                        document_ids=tuple(UUID(value) for value in submitted.document_ids))
                if row.bucket == "need" else row for row in student.buckets)) for student in fixture.students))
            self.use_fixture(fixture)
            director_scope = {**self.director_scope, "application_id": draft.pk}
            assessment_args = dict(director_scope, action_id=uuid4(), expected_source_version=1,
                policy_id=record.pk, fixture_id=fixture.fixture_id, expected_fixture_revision=fixture.fixture_revision,
                expected_fixture_digest=fixture_digest(fixture))
            with override_settings(JIREH_SYNTHETIC_DETAILED_AWARD_ACCEPTANCE=False):
                self.assertFalse(read_director_aid_decisions(**director_scope)["can_assess"])
                with self.assertRaisesRegex(SubmittedAidError, "detailed_policy_assessment_held"):
                    record_submitted_assessment(**assessment_args)
            projection = read_director_aid_decisions(**director_scope)
            self.assertTrue(projection["can_assess"])
            self.assertIsNone(projection["assessment_unavailable_reason"])
            invalid = replace(fixture, students=tuple(replace(student, buckets=tuple(
                replace(row, source_sha256="0" * 64) if row.bucket == "need" else row
                for row in student.buckets)) for student in fixture.students))
            self.use_fixture(invalid)
            with self.assertRaises(SubmittedAidError):
                record_submitted_assessment(**(assessment_args | {"expected_fixture_digest": fixture_digest(invalid)}))
            self.use_fixture(fixture)
            assessment = record_submitted_assessment(**assessment_args)
            self.assertEqual(assessment.result_payload["schema"], "synthetic-submitted-assessment-v3")
            self.assertEqual(assessment.result_payload["policy_sha256"], record.policy_sha256)
            self.assertTrue(read_submitted_assessment(**director_scope, assessment_id=assessment.pk)["ready"])
            self.assertEqual(record_submitted_assessment(**assessment_args).pk, assessment.pk)
            decision_args = dict(director_scope, action_id=uuid4(), assessment_id=assessment.pk,
                selection_id=selected.pk, bucket="need", expected_revision=0, amount_cents=40000,
                reason="Fictional detailed assessment award")
            with self.assertRaises(SubmittedAidError):
                record_student_bucket_decision(**(decision_args | {"amount_cents": 100001}))
            decision = record_student_bucket_decision(**decision_args)
            self.assertEqual(decision.amount_cents, 40000)
            self.assertEqual(record_student_bucket_decision(**decision_args).pk, decision.pk)
            self.assertEqual(SyntheticStudentAidDecisionAudit.objects.filter(decision=decision).count(), 1)
            # A different current school policy cannot reinterpret the immutable original.
            self.next_policy(deepcopy(self.payload))
            projection = read_director_aid_decisions(**director_scope)
            self.assertFalse(projection["can_assess"])
            self.assertEqual(projection["assessment_unavailable_reason"],
                             "submitted_aid_detailed_policy_source_mismatch")
            historical = read_submitted_assessment(**director_scope, assessment_id=assessment.pk)
            self.assertFalse(historical["current"])
            self.assertTrue(historical["ready"])
            with override_settings(JIREH_SYNTHETIC_DETAILED_SUBMISSION_ACCEPTANCE=False):
                self.assertEqual(read_effective_family_submission(**scope, key=key)["answers"], answers)
            collection = record_amendment_collection_consent(**scope, action_id=uuid4(),
                use_affirmed=True, use_version=USE_CONSENT_VERSION)
            changed = deepcopy(answers)
            changed["financial_profile"]["income"]["wages"] += 100
            changed["financial_profile"]["housing"]["residential_zip5"] = "15146"
            changed["household"]["members"][0]["employment"] = "FULL_TIME"
            changed["household"]["members"][1]["employment"] = "PART_TIME"
            changed["household"]["members"][1]["resides_in_household"] = False
            changed["household"]["members"][2]["dependent_age_band"] = "AGE_12_17"
            proposal = save_correction_proposal(**scope, action_id=uuid4(), expected_base_version=1,
                collection_id=collection.pk, answers=changed, catalog=self.catalog, policy=policy, key=key)
            self.assertEqual(proposal.submission_id, submitted.pk)
            self.assertEqual(snapshot_evidence(submitted, key)["answers"], answers)
            self.assertEqual(read_effective_family_submission(**scope, key=key)["version"], 1)
            self.assertEqual(SyntheticStudentAidDecision.objects.filter(submission=submitted).count(), 1)

            # Exercise the actual authenticated correction editor against a
            # historical V3 submission after a new school policy is published.
            from urllib.parse import urlencode

            from django.test import Client
            from django.urls import reverse
            from .synthetic_amendments import read_correction_proposal

            password = "Fictional-Correction-Portal-Password-01234!"
            user.set_password(password)
            user.save(update_fields=["password"])
            with self.settings(
                JIREH_CUSTOMER_CORE_ACCEPTANCE=True, JIREH_CUSTOMER_FAMILY_SESSION_ACCEPTANCE=True,
                JIREH_OPERATOR_CREDENTIAL_RECOVERY_ENABLED=False,
                SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True,
                CSRF_COOKIE_SECURE=True, CSRF_COOKIE_HTTPONLY=True, SECURE_SSL_REDIRECT=True,
                SESSION_ENGINE="django.contrib.sessions.backends.db", DEBUG=False,
                TEMPLATES=[{"BACKEND": "django.template.backends.django.DjangoTemplates", "APP_DIRS": True}],
            ):
                client = Client(enforce_csrf_checks=True)
                url = reverse("jireh_workspace_amendment_editor", args=identifiers)
                login = reverse("jireh_customer_family_login")
                csrf_url = reverse("jireh_customer_csrf")
                origin = {"secure": True, "HTTP_ORIGIN": "https://testserver"}
                login_token = client.get(login, secure=True).json()["csrf_token"]
                self.assertEqual(client.post(login, json.dumps({"username": user.username, "password": password}),
                    content_type="application/json", HTTP_X_CSRFTOKEN=login_token, **origin).status_code, 200)

                with self.settings(JIREH_SYNTHETIC_DETAILED_SUBMISSION_ACCEPTANCE=False):
                    self.assertEqual(client.get(url, secure=True).status_code, 409)
                page = client.get(url, secure=True)
                self.assertContains(page, 'data-detailed-only="yes"')
                self.assertContains(page, "45678.90")
                self.assertContains(page, "Household declarations retained")
                self.assertNotContains(page, 'name="income-TOTAL_FORMS"')
                self.assertNotContains(page, "Add household member")
                self.assertNotContains(page, 'id="questionnaire-save-next"')
                payload = {field.html_name: str(field.value()) for field in page.context["correction_form"]}
                for group in page.context["profile_groups"]:
                    if "form" in group:
                        for field in group["form"]:
                            payload[field.html_name] = "" if field.value() is None else str(field.value())
                    else:
                        prefix = group["prefix"]
                        payload[f"{prefix}-TOTAL_FORMS"] = 0
                        payload[f"{prefix}-INITIAL_FORMS"] = 0
                payload["profile_income-wages"] = "45680.90"

                def post_correction(fields, *, token=True):
                    headers = {"HTTP_X_CSRFTOKEN": client.get(csrf_url, secure=True).json()["csrf_token"]} if token else {}
                    return client.post(url, urlencode(fields), content_type="application/x-www-form-urlencoded",
                                       **origin, **headers)

                self.assertEqual(post_correction(payload, token=False).status_code, 403)
                self.assertEqual(post_correction(payload | {"base_version": 2}).status_code, 409)
                self.assertEqual(post_correction(payload | {"income-TOTAL_FORMS": 0}).status_code, 400)
                self.assertEqual(post_correction(payload | {"household-TOTAL_FORMS": 0}).status_code, 400)
                response = post_correction(payload)
                self.assertEqual(response.status_code, 302)
                saved_page = client.get(response["Location"], secure=True)
                self.assertContains(saved_page, "$45,680.90")
                saved_proposal = saved_page.context["proposal"]
                saved_evidence = read_correction_proposal(**scope, proposal_id=saved_proposal.pk, key=key)
                self.assertEqual(saved_evidence["answers"]["financial_profile"]["income"]["wages"], 4568090)
                self.assertEqual(saved_evidence["answers"]["household"], answers["household"])
                self.assertEqual(saved_evidence["children"], frozen["children"])
                self.assertEqual(saved_evidence["documents"], frozen["documents"])
                self.assertEqual(snapshot_evidence(submitted, key)["answers"], answers)
                self.assertEqual(read_effective_family_submission(**scope, key=key)["version"], 1)

            geographic = read_correction_proposal(**scope, proposal_id=proposal.pk, key=key)
            context = geographic["geographic_context"]
            self.assertEqual(context["source_version"], 2)
            self.assertEqual(context["questionnaire_revision"], submitted.questionnaire_revision)
            self.assertEqual(context["policy"]["sha256"], record.policy_sha256)
            self.assertEqual(context["residence"]["evidence_status"], "applicant_reported")
            self.assertEqual(context["residence"]["zip5"], "15146")
            self.assertEqual(context["residence"]["hud_reference"]["area"], "METRO38300M38300")
            self.assertEqual(context["household"], {"resident_adults": 1, "resident_dependents": 1,
                "adult_employment": ["FULL_TIME"], "dependent_age_bands": ["AGE_12_17"]})
            self.assertEqual(context["tuition_selection_ids"], [str(selected.pk)])
            director = director_scope["user"]
            director.user_permissions.add(Permission.objects.get(content_type__app_label="financial_aid",
                content_type__model="syntheticamendmentdecision", codename="review_synthetic_submission_amendment"))
            change_request = request_correction(**scope, action_id=uuid4(), proposal_id=proposal.pk,
                expected_digest=proposal.review_digest, reviewed=True, use_affirmed=True, use_version=USE_CONSENT_VERSION,
                accuracy_affirmed=True, accuracy_version=ACCURACY_VERSION, reason="Fictional residence and roster correction")
            review_amendment_request(reviewer=director, school_id=draft.school_id,
                academic_year_id=draft.academic_year_id, application_id=draft.pk, action_id=uuid4(),
                request_id=change_request.pk, expected_base_version=1, outcome="APPROVED",
                reason="Review of reported change")
            self.assertEqual(read_effective_family_submission(**scope, key=key)["geographic_context"], context)
            self.assertNotIn("geographic_context", read_effective_family_submission(**scope, version=1, key=key))
            historical = read_submitted_assessment(**director_scope, assessment_id=assessment.pk)
            self.assertEqual(historical["current_source_version"], 2)
            self.assertTrue(historical["stale"])
            self.assertTrue(historical["ready"])
            self.assertEqual(snapshot_evidence(submitted, key)["answers"], answers)

    def _store_geographic_tax_fixture(self, scope, draft, member_ids):
        from .synthetic_tax_income import (
            FictionalFilingUnit, FictionalIncomeReturn, FictionalSchedule1,
            FictionalTaxIncomePack, FictionalTaxPaymentReturn,
        )
        from .synthetic_tax_wage_documents import _forms, store_fictional_tax_wage_document

        unit = FictionalFilingUnit("JOINT", tuple(UUID(member) for member in member_ids[:2]),
            ((3025049, 970049), ()), FictionalIncomeReturn(3995100, 900000, 4895100, 16100, 4879000),
            FictionalSchedule1(1000000, -100000, 900000, 16100), 1000000, -100000,
            FictionalTaxPaymentReturn(240000, 60000, 300000, 250100, 0, 0, 250100, 100000, 0,
                                      350100, 50100, 40100, 10000, 0),
            ((200049, 50049), ()))
        pack = FictionalTaxIncomePack(scope["school_id"], scope["household_id"],
                                      scope["academic_year_id"], draft.pk, 2025, (unit,))
        self.enterContext(self.settings(JIREH_SYNTHETIC_TAX_WAGE_PACK=pack))
        for form in _forms(pack):
            store_fictional_tax_wage_document(**scope, variant=form.variant)
        return pack

    def _exercise_geographic_tax_evidence(self, director_scope, family_scope, submitted, record, key,
                                          *, reference_tax=False):
        from types import SimpleNamespace

        from .synthetic_tax_wage_documents import CATEGORY, read_submitted_tax_wage_case
        from .synthetic_tax_wage_receipts import (
            read_current_geographic_tax_evidence, record_submitted_tax_wage_review,
        )
        from .tax_wage_reconciliation import TaxWageReconciliationError
        from .submitted_aid import (
            _effective, _require_current_geographic_award, _require_legacy_geographic_tax_basis,
            preview_submitted_geographic_assessment, preview_submitted_geographic_need,
        )

        case = read_submitted_tax_wage_case(**director_scope, source_version=1)
        receipt = record_submitted_tax_wage_review(**director_scope, source_version=1, action_id=uuid4(),
            expected_review_digest=case.review_digest, confirmed=True)
        review_args = dict(director_scope, source_version=1, receipt_id=receipt.receipt_id,
                           expected_policy_id=record.pk)
        evidence = read_current_geographic_tax_evidence(**review_args)
        self.assertEqual(evidence.binding.scope, case.scope)
        self.assertEqual(evidence.binding.policy_id, record.pk)
        self.assertEqual(evidence.binding.review_digest, case.review_digest)
        self.assertEqual(evidence.binding.receipt_id, receipt.receipt_id)
        self.assertEqual(evidence.reporting_year, 2026)
        self.assertEqual(evidence.binding.scope.tax_year, 2025)
        self.assertFalse(evidence.reporting_year_matches)
        self.assertFalse(evidence.authorizes_deductions)
        self.assertFalse(evidence.authorizes_assessment)
        self.assertEqual(evidence.permitted_tax_categories, ("federal_income_tax",))
        amounts = {line.line: line.reported_cents for line in evidence.binding.lines}
        self.assertEqual(len(amounts), 19)
        self.assertEqual(tuple(amounts[line] for line in ("11a", "22", "24", "25d", "33", "35a", "37")),
                         (4879000, 240000, 300000, 250100, 350100, 40100, 0))
        self.assertTrue(all(line.source.field == "FORM_1040_LINE_1A" for line in evidence.binding.lines))
        with self.assertRaisesRegex(TaxWageReconciliationError, "^tax_review_policy_mismatch$"):
            read_current_geographic_tax_evidence(**(review_args | {"expected_policy_id": uuid4()}))
        with self.assertRaises((PermissionDenied, Http404)):
            read_current_geographic_tax_evidence(**(review_args | {"user": family_scope["user"]}))
        with self.assertRaises((PermissionDenied, Http404)):
            read_current_geographic_tax_evidence(**(review_args | {"user": self.fixture["director_b"]}))
        if reference_tax:
            self._exercise_reference_tax_assessment(director_scope, family_scope, submitted, record, key, receipt)
            return
        fixture = self.aid_fixture
        preview_args = dict(director_scope, expected_source_version=1, policy_id=record.pk,
            fixture_id=fixture.fixture_id, expected_fixture_revision=fixture.fixture_revision,
            expected_fixture_digest=fixture_digest(fixture), monetary_basis=None)
        held = "^submitted_aid_geographic_typed_tax_treatment_required$"
        # Neither an authenticated review nor disabling the review flag can
        # silently substitute a generic monetary basis for the typed documents.
        for enabled in (True, False):
            with self.settings(JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE=enabled,
                    JIREH_SYNTHETIC_GEOGRAPHIC_ASSESSMENT_ACCEPTANCE=True,
                    JIREH_SYNTHETIC_GEOGRAPHIC_AWARD_ACCEPTANCE=True):
                for preview in (preview_submitted_geographic_need, preview_submitted_geographic_assessment):
                    with self.assertRaisesRegex(SubmittedAidError, held):
                        preview(**preview_args)
                with self.assertRaisesRegex(SubmittedAidError, held):
                    record_submitted_assessment(**preview_args, action_id=uuid4())
                with self.assertRaisesRegex(SubmittedAidError, held):
                    _require_current_geographic_award(SimpleNamespace(submission=submitted, policy=record),
                        _effective(submitted, key), key, timezone.now())
        state = _effective(submitted, key)
        removed = state | {"version": 2, "documents": [row for row in state["documents"] if row["category"] != CATEGORY]}
        with self.settings(JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE=False), self.assertRaisesRegex(SubmittedAidError, held):
            _require_legacy_geographic_tax_basis(submitted, removed, key)
        self.assertFalse(SyntheticSubmittedAssessment.objects.filter(submission=submitted).exists())
        self.assertFalse(SyntheticStudentAidDecision.objects.filter(submission=submitted).exists())

    def _exercise_reference_tax_assessment(self, director_scope, family_scope, submitted, record, key, receipt,
                                           *, preview_check=None):
        from .submitted_aid import (_effective, _residence_review, prepare_submitted_geographic_tax_basis,
            preview_submitted_geographic_assessment, preview_submitted_geographic_need)
        from .submitted_geographic_policy import geographic_monetary_source_digest

        basis_args = dict(director_scope, source_version=1, policy_id=record.pk, receipt_id=receipt.receipt_id)
        if getattr(self, "durable_geographic", False):
            with self.actual_customer(key):
                basis = prepare_submitted_geographic_tax_basis(**basis_args)
        else:
            basis = prepare_submitted_geographic_tax_basis(**basis_args)
        self.assertEqual(basis.taxes[0].annual_cents, 240000)
        self.assertEqual((basis.income_cents, basis.assets_cents, basis.deductible_liabilities_cents),
                         (8600000, 370000, 380000))
        self.assertEqual(basis.reference_tax_review.tax_year, 2025)
        self.assertEqual(basis.reference_tax_review.receipt_id, receipt.receipt_id)
        self.assertEqual(len(basis.reference_tax_review.lines), 1)
        state = _effective(submitted, key)
        proof = _residence_review(submitted, state, key)
        now = timezone.now()
        member_ids = tuple(member["member_id"] for member in state["answers"]["household"]["members"])
        buckets = tuple(replace(row, observed_at=now, verified_at=now)
                        for row in self.aid_fixture.students[0].buckets)
        fixture = replace(self.aid_fixture, authorized_member_ids=member_ids, adults=2, children=2,
            context_observed_at=now, context_verified_at=now,
            students=tuple(SubmittedAidStudent(UUID(selection), "elementary", 0, 983200, buckets)
                           for selection in submitted.selection_ids))
        source_sha = geographic_monetary_source_digest(payload=record.policy_payload, fixture=fixture,
            evidence=state, plan=record.plan.as_plan(), basis=basis,
            residence_review_sha256=proof.evidence_authenticator)
        fixture = replace(fixture, students=tuple(replace(student, buckets=tuple(
            replace(row, source_sha256=source_sha, document_ids=basis.document_ids)
            if row.bucket == "need" else row for row in student.buckets)) for student in fixture.students))
        self.use_fixture(fixture)
        args = dict(director_scope, expected_source_version=1, policy_id=record.pk, fixture_id=fixture.fixture_id,
            expected_fixture_revision=fixture.fixture_revision, expected_fixture_digest=fixture_digest(fixture),
            monetary_basis=basis)
        if preview_check is not None:
            preview_check(args)
            return
        need = preview_submitted_geographic_need(**args)
        self.assertEqual((need.taxes_cents, need.available_income_cents, need.unmet_tuition_cents),
                         (240000, 5336000, 1966400))
        candidate = preview_submitted_geographic_assessment(**args)
        self.assertTrue(candidate.result["ready"])
        self.assertEqual(candidate.result["household_recommendation_cents"], 290000)
        for invalid in (replace(basis, taxes=(replace(basis.taxes[0], annual_cents=250100),)),
                        replace(basis, reference_tax_review=replace(basis.reference_tax_review, review_digest="0" * 64)),
                        replace(basis, document_ids=basis.document_ids[:-1])):
            with self.assertRaisesRegex(SubmittedAidError, "geographic_reference_tax_binding_mismatch"):
                preview_submitted_geographic_need(**(args | {"monetary_basis": invalid}))
        with self.assertRaisesRegex(SubmittedAidError, "geographic_typed_tax_treatment_required"):
            preview_submitted_geographic_need(**(args | {"monetary_basis": replace(basis, reference_tax_review=None)}))
        with self.assertRaises((PermissionDenied, Http404)):
            prepare_submitted_geographic_tax_basis(**(basis_args | {"user": family_scope["user"]}))
        with self.settings(JIREH_SYNTHETIC_GEOGRAPHIC_ASSESSMENT_ACCEPTANCE=True,
                           JIREH_SYNTHETIC_GEOGRAPHIC_AWARD_ACCEPTANCE=True):
            persisted = self._post_signed_reference_tax_assessment(director_scope, family_scope, basis, fixture)
            persist_args = dict(args, action_id=persisted.action_id)
            self.assertEqual(record_submitted_assessment(**persist_args).pk, persisted.pk)
            award_args = dict(director_scope, action_id=uuid4(), assessment_id=persisted.pk,
                selection_id=UUID(submitted.selection_ids[0]), bucket="need", expected_revision=0,
                amount_cents=40000, reason="Fictional reference-year assessment award")
            with self.settings(JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE=False):
                with self.assertRaises(Http404):
                    record_student_bucket_decision(**award_args)
                view = read_submitted_assessment(**director_scope, assessment_id=persisted.pk)
                self.assertTrue(view["ready"])
            award = record_student_bucket_decision(**award_args)
            self.assertEqual(award.audit.metadata["school_allocated_cents"], 40000)
            self.assertEqual(record_student_bucket_decision(**award_args).pk, award.pk)
            self.assertEqual(read_family_aid_decisions(**family_scope)["approved_total_cents"], 40000)
            # Model-level audit validation must tolerate the exact atomic
            # pending decision, but public review and unrelated new actions
            # must never ignore an orphan. Exercise both with the typed basis.
            with transaction.atomic():
                prospective = record_student_bucket_decision(**(award_args | {
                    "action_id": uuid4(), "bucket": "mission", "amount_cents": 30000}))
                decision_values = {field.attname: getattr(prospective, field.attname)
                                   for field in prospective._meta.concrete_fields}
                audit = prospective.audit
                audit_values = {field.attname: getattr(audit, field.attname)
                                for field in audit._meta.concrete_fields}
                transaction.set_rollback(True)
            with transaction.atomic():
                SyntheticStudentAidDecision.objects.bulk_create([SyntheticStudentAidDecision(**decision_values)])
                with self.assertRaisesRegex(SubmittedAidError, "audit_required$"):
                    prepare_submitted_geographic_tax_basis(**basis_args)
                with self.assertRaisesRegex(SubmittedAidError, "audit_required$"):
                    record_student_bucket_decision(**(award_args | {
                        "action_id": uuid4(), "bucket": "merit", "amount_cents": 1000}))
                SyntheticStudentAidDecisionAudit(**audit_values).save()
                self.assertEqual(prepare_submitted_geographic_tax_basis(**basis_args), basis)
                self.assertEqual(SyntheticStudentAidDecisionAudit.objects.get(
                    pk=audit_values["id"]).metadata["school_allocated_cents"], 70000)
                transaction.set_rollback(True)
        self.assertEqual(SyntheticSubmittedAssessment.objects.filter(submission=submitted).count(), 1)
        self.assertEqual(SyntheticStudentAidDecision.objects.filter(submission=submitted).count(), 1)

    def _post_signed_reference_tax_assessment(self, director_scope, family_scope, basis, fixture):
        from urllib.parse import urlencode

        from django.test import Client
        from django.urls import reverse
        from . import test_customer_director_sessions as sessions

        signature, client = self._signed_residence_client
        identifiers = tuple(director_scope[name] for name in ("school_id", "academic_year_id", "application_id"))
        page_url = reverse("jireh_workspace_case", args=identifiers)
        action_url = reverse("jireh_workspace_record_submitted_assessment", args=identifiers)
        self.assertIsNone(read_family_aid_decisions(**family_scope)["reference_tax_assessment"])
        with self.settings(ALLOWED_HOSTS=[sessions.RP], JIREH_CUSTOMER_CORE_ACCEPTANCE=True,
                JIREH_CUSTOMER_DIRECTOR_SESSION_ACCEPTANCE=True, JIREH_DIRECTOR_WEBAUTHN_ACCEPTANCE=True,
                JIREH_DIRECTOR_WEBAUTHN_RP_ID=sessions.RP, SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True,
                CSRF_COOKIE_SECURE=True, CSRF_COOKIE_HTTPONLY=True, SECURE_SSL_REDIRECT=True, DEBUG=False,
                SESSION_ENGINE="django.contrib.sessions.backends.db",
                TEMPLATES=[{"BACKEND": "django.template.backends.django.DjangoTemplates", "APP_DIRS": True}]):
            page = signature.get(client, page_url)
            self.assertContains(page, "reported 2025 federal income-tax reference amount")
            form = page.context["submitted_assessment_form"]
            self.assertIsNotNone(form)
            fields = {"action_id": str(form["action_id"].value()), "expected_source_version": 1,
                      "policy_id": str(fixture.policy_id),
                      "fixture_id": f"{fixture.fixture_id}:{fixture.fixture_revision}:{fixture_digest(fixture)}",
                      "confirmed": "yes", "reference_tax_receipt": str(form["reference_tax_receipt"].value()),
                      "reference_tax_review_digest": str(form["reference_tax_review_digest"].value())}
            self.assertEqual(fields["reference_tax_receipt"], str(basis.reference_tax_review.receipt_id))
            self.assertEqual(fields["reference_tax_review_digest"], basis.reference_tax_review.review_digest)
            headers = dict(secure=True, HTTP_HOST=sessions.RP, HTTP_ORIGIN=sessions.ORIGIN,
                           content_type="application/x-www-form-urlencoded")
            token = signature.token(client)

            def post(values, *, csrf=True):
                extra = {"HTTP_X_CSRFTOKEN": token} if csrf else {}
                return client.post(action_url, urlencode(values), **headers, **extra)

            self.assertEqual(signature.get(Client(), page_url).status_code, 403)
            self.assertEqual(post(fields, csrf=False).status_code, 403)
            for invalid in (fields | {"reference_tax_receipt": str(uuid4())},
                            fields | {"reference_tax_review_digest": "0" * 64},
                            fields | {"fixture_id": f"{fixture.fixture_id}:{fixture.fixture_revision}:{'0' * 64}"},
                            fields | {"taxes_cents": 0}):
                self.assertEqual(post(invalid).status_code, 400)
            with self.settings(JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE=False):
                self.assertNotContains(signature.get(client, page_url), "Record submitted assessment")
                self.assertEqual(post(fields).status_code, 409)
            saved = post(fields)
            self.assertEqual(saved.status_code, 302, saved.content)
            self.assertEqual(post(fields)["Location"], saved["Location"])
            self.assertEqual(signature.get(client, saved["Location"]).status_code, 200)
            persisted = SyntheticSubmittedAssessment.objects.get(action_id=fields["action_id"])
            self.assertEqual(persisted.result_payload["household_recommendation_cents"], 290000)
            return persisted

    def _exercise_geographic_monetary_preview(self, director_scope, family_scope, submitted, record, frozen,
                                              member_ids, tax_document, residence_document, residence_review):
        from datetime import datetime, timezone as utc_timezone

        from .detailed_financial_treatment import DetailedFinancialComponent
        from .geographic_need import ApprovedDeduction, ExpenseCategory
        from .submitted_aid import preview_submitted_geographic_assessment, preview_submitted_geographic_need
        from .submitted_geographic_policy import (
            GeographicDeductionDocument, ReviewedGeographicMonetaryBasis, geographic_monetary_source_digest,
        )

        at = datetime(2026, 12, 2, tzinfo=utc_timezone.utc)
        observed = at - timedelta(minutes=1)
        buckets = tuple(replace(row, observed_at=observed, verified_at=observed)
                        for row in self.aid_fixture.students[0].buckets)
        base = replace(self.aid_fixture, fixture_id=uuid4(), policy_id=record.pk, adults=2, children=2,
            context_observed_at=observed, context_verified_at=observed, authorized_member_ids=member_ids,
            students=tuple(SubmittedAidStudent(UUID(selection_id), "elementary", 0, 0, buckets)
                           for selection_id in submitted.selection_ids))
        proof = GeographicDeductionDocument("fictional-tax-line", tax_document.pk, tax_document.sha256)
        components = (
            DetailedFinancialComponent("assets", 0, (("checking", "VALUE", 120000),
                ("savings", "VALUE", 250000)), 0, 370000, 0),
            DetailedFinancialComponent("debts", 0, (("credit_cards", "VALUE", 380000),), 0, 0, 380000),
            DetailedFinancialComponent("income", 0, (("wages", "VALUE", 8600000),), 8600000, 0, 0),
        )
        basis = ReviewedGeographicMonetaryBasis(8600000, 370000, 380000, (tax_document.pk,),
            (ApprovedDeduction("fictional-tax-line", ExpenseCategory.FEDERAL_INCOME_TAX, 500000),), (), (proof,),
            components)

        def pin(source, monetary):
            source_sha = geographic_monetary_source_digest(payload=record.policy_payload, fixture=source,
                evidence=frozen, plan=record.plan.as_plan(), basis=monetary,
                residence_review_sha256=residence_review.evidence_authenticator)
            return replace(source, students=tuple(replace(student, buckets=tuple(
                replace(row, source_sha256=source_sha, document_ids=monetary.document_ids)
                if row.bucket == "need" else row for row in student.buckets)) for student in source.students))

        def preview(source, monetary, *, assessment=False, **changes):
            args = dict(director_scope, expected_source_version=1, policy_id=record.pk, fixture_id=source.fixture_id,
                expected_fixture_revision=source.fixture_revision, expected_fixture_digest=fixture_digest(source),
                monetary_basis=monetary)
            with self.settings(JIREH_SYNTHETIC_SUBMITTED_AID_FIXTURES={source.fixture_id: source}), self._successor_clock():
                evaluator = preview_submitted_geographic_assessment if assessment else preview_submitted_geographic_need
                return evaluator(**(args | changes))

        reviewed = pin(base, basis)
        result = preview(reviewed, basis)
        self.assertEqual(result.net_tuition_cents, 2500000)
        self.assertEqual(result.living_allowance_cents, 3024000)
        self.assertEqual(result.available_income_cents, 5076000)
        self.assertEqual(result.income_contribution_cents, 507600)
        self.assertEqual(result.unmet_tuition_cents, 1992400)
        # Allocation is explicitly reviewed; the calculation never chooses
        # how the household's unmet tuition is distributed among students.
        allocated = replace(base, students=tuple(replace(student, allocated_need_cents=996200)
                                                 for student in base.students))
        assessed = pin(allocated, basis)
        candidate = preview(assessed, basis, assessment=True)
        self.assertEqual(candidate.result["schema"], "fictional-geographic-submitted-candidate-v1")
        self.assertTrue(candidate.requires_school_authorization)
        self.assertTrue(candidate.result["ready"])
        self.assertEqual(candidate.result["household_recommendation_cents"], 290000)
        self.assertEqual(candidate.derived["geographic_need"]["unmet_tuition_cents"], 1992400)
        self.assertEqual(candidate.derived["financial_totals"],
                         {"income": 8600000, "assets": 370000, "liabilities": 380000, "expenses": 0})
        for student in candidate.result["students"]:
            self.assertEqual({row["bucket"]: row["recommendation_cents"] for row in student["buckets"]},
                             {"need": 100000, "mission": 10000, "marketing": 0, "merit": 15000, "hardship": 20000})
        self.assertEqual(candidate.valid_until, at + timedelta(minutes=30))
        from .submitted_aid_policy import replay_geographic_assessment_candidate

        review = json.loads(json.dumps(candidate.derived["geographic_review"]))
        replay_inputs = dict(payload=record.policy_payload, fixture=assessed, evidence=frozen,
            plan=record.plan.as_plan(), review=review, residence_review_sha256=residence_review.evidence_authenticator,
            expected_fixture_sha256=fixture_digest(assessed), expected_policy_sha256=record.policy_sha256,
            at=at, catalog=self.catalog)
        self.assertEqual(replay_geographic_assessment_candidate(**replay_inputs), candidate)
        for field, value in (("fixture_sha256", "0" * 64), ("policy_sha256", "0" * 64),
                             ("residence_review_sha256", "0" * 64), ("source_sha256", "0" * 64),
                             ("assessed_at", (at + timedelta(seconds=1)).isoformat())):
            with self.subTest(review_field=field), self.assertRaisesRegex(
                    SubmittedAidError, "geographic_review_binding_mismatch"):
                replay_geographic_assessment_candidate(**(replay_inputs | {"review": review | {field: value}}))
        for field, value in (("income_cents", True), ("assets_cents", 370001),
                             ("document_ids", [str(residence_document.pk)]),
                             ("financial_components", []), ("taxes", [])):
            changed = deepcopy(review)
            changed["basis"][field] = value
            with self.subTest(basis_field=field), self.assertRaises(SubmittedAidError):
                replay_geographic_assessment_candidate(**(replay_inputs | {"review": changed}))
        changed = deepcopy(review)
        changed["basis"]["financial_components"][0]["fields"][0][2] += 1
        changed["basis"]["financial_components"][0]["fields"][1][2] -= 1
        with self.assertRaises(SubmittedAidError):
            replay_geographic_assessment_candidate(**(replay_inputs | {"review": changed}))
        # A previously pinned need assertion cannot authorize a different split.
        shifted = replace(assessed, students=(replace(assessed.students[0], allocated_need_cents=996201),
                                             replace(assessed.students[1], allocated_need_cents=996199)))
        with self.assertRaisesRegex(SubmittedAidError, "geographic_financial_evidence_required"):
            preview(shifted, basis, assessment=True)
        with self.assertRaisesRegex(SubmittedAidError, "need_allocation_invalid"):
            preview(reviewed, basis, assessment=True)
        unresolved_student = replace(assessed.students[-1], buckets=tuple(
            replace(row, state="unverified", verified_at=None, verified_by_user_id=None, basis_cents=None)
            if row.bucket == "merit" else row for row in assessed.students[-1].buckets))
        unresolved = preview(replace(assessed, students=(*assessed.students[:-1], unresolved_student)),
                             basis, assessment=True)
        self.assertFalse(unresolved.result["ready"])
        self.assertIsNone(unresolved.result["household_recommendation_cents"])
        self.assertTrue(all(row["recommendation_cents"] is None
                            for student in unresolved.result["students"] for row in student["buckets"]))
        with self.assertRaises((PermissionDenied, Http404)):
            preview(assessed, basis, assessment=True, user=family_scope["user"])
        zero = replace(basis, taxes=(replace(basis.taxes[0], annual_cents=0),))
        zero_result = preview(pin(base, zero), zero)
        self.assertEqual(zero_result.taxes_cents, 0)
        self.assertEqual(zero_result.available_income_cents, 5576000)
        self.assertEqual(zero_result.unmet_tuition_cents, 1942400)
        with self.assertRaisesRegex(SubmittedAidError, "geographic_financial_evidence_required"):
            preview(reviewed, zero)
        with self.assertRaisesRegex(SubmittedAidError, "geographic_deduction_categories_incomplete"):
            pin(base, replace(basis, taxes=(), deduction_documents=()))
        with self.assertRaisesRegex(SubmittedAidError, "geographic_deduction_documents_required"):
            pin(base, replace(basis, deduction_documents=()))
        for binding in (replace(proof, document_sha256="0" * 64),
                        replace(proof, document_id=residence_document.pk),
                        replace(proof, document_id=uuid4()),
                        replace(proof, source_item_id="unreviewed-line")):
            with self.subTest(binding=binding), self.assertRaisesRegex(
                    SubmittedAidError, "geographic_deduction_documents_invalid"):
                pin(base, replace(basis, deduction_documents=(binding,)))
        with self.assertRaisesRegex(SubmittedAidError, "geographic_deduction_documents_invalid"):
            pin(base, replace(basis, deduction_documents=(proof, proof)))
        extra = ApprovedDeduction("fictional-extra", ExpenseCategory.CHILDCARE, 10000)
        with self.assertRaisesRegex(SubmittedAidError, "geographic_additional_evidence_unavailable"):
            pin(base, replace(basis, additional=(extra,)))
        self.assertFalse(SyntheticSubmittedAssessment.objects.filter(submission=submitted).exists())
        self.assertFalse(SyntheticStudentAidDecision.objects.filter(assessment__submission=submitted).exists())
        for monetary in (replace(basis, income_cents=basis.income_cents + 1),
                         replace(basis, taxes=()),
                         replace(basis, document_ids=(residence_document.pk,)),
                         replace(basis, document_ids=(uuid4(),))):
            with self.subTest(monetary=monetary), self.assertRaises(SubmittedAidError):
                preview(reviewed, monetary)
        for name in ("income_cents", "assets_cents", "deductible_liabilities_cents"):
            incorrect = replace(basis, **{name: getattr(basis, name) + 1})
            with self.subTest(field=name), self.assertRaisesRegex(
                    SubmittedAidError, "geographic_monetary_totals_mismatch"):
                preview(pin(base, incorrect), incorrect)
        offset = replace(components[0], fields=(("checking", "VALUE", 120001),
                                                ("savings", "VALUE", 249999)))
        incorrect = replace(basis, financial_components=(offset, *components[1:]))
        with self.assertRaisesRegex(SubmittedAidError, "geographic_financial_evidence_required"):
            preview(reviewed, incorrect)
        for rows in ((offset, *components[1:]), components[1:], tuple(reversed(components)),
                     (components[0], replace(components[1], row_index=1), components[2])):
            incorrect = replace(basis, financial_components=rows)
            with self.subTest(rows=len(rows)), self.assertRaisesRegex(
                    SubmittedAidError, "geographic_monetary_components_mismatch"):
                preview(pin(base, incorrect), incorrect)
        with self.assertRaisesRegex(SubmittedAidError, "geographic_monetary_components_required"):
            pin(base, replace(basis, financial_components=()))
        stale = replace(base, context_observed_at=at - timedelta(days=1), context_verified_at=at - timedelta(days=1))
        with self.assertRaisesRegex(SubmittedAidError, "geographic_financial_evidence_required"):
            preview(pin(stale, basis), basis)
        duplicate_tax = replace(basis, taxes=basis.taxes * 2)
        unapproved_tax = replace(basis, taxes=(replace(basis.taxes[0], category=ExpenseCategory.STATE_INCOME_TAX),))
        for monetary in (duplicate_tax, unapproved_tax):
            with self.subTest(monetary=monetary), self.assertRaises(SubmittedAidError):
                preview(pin(base, monetary), monetary)
        unverified_student = replace(reviewed.students[-1], buckets=tuple(
            replace(row, state="unverified", verified_at=None, verified_by_user_id=None)
            if row.bucket == "need" else row for row in reviewed.students[-1].buckets))
        with self.assertRaisesRegex(SubmittedAidError, "geographic_financial_evidence_required"):
            preview(replace(reviewed, students=(*reviewed.students[:-1], unverified_student)), basis)
        wrong_verifier = replace(reviewed, context_verified_by_user_id=self.fixture["director_b"].pk)
        with self.assertRaisesRegex(SubmittedAidError, "verifier_invalid"):
            preview(wrong_verifier, basis)
        with self.assertRaisesRegex(SubmittedAidError, "fixture_changed"):
            preview(reviewed, basis, expected_fixture_digest="0" * 64)
        with self.assertRaisesRegex(SubmittedAidError, "source_changed"):
            preview(reviewed, basis, expected_source_version=2)
        with self.assertRaises((PermissionDenied, Http404)):
            preview(reviewed, basis, user=family_scope["user"])
        with self.assertRaises((PermissionDenied, Http404)):
            preview(reviewed, basis, user=self.fixture["director_b"])
        with self._successor_clock():
            self.assertFalse(read_director_aid_decisions(**director_scope)["can_assess"])

        # Persistence must follow actual policy/submission/receipt creation
        # times; use a fresh verifier observation in the active fixture period.
        persisted_at = timezone.now()
        fresh = replace(allocated, context_observed_at=persisted_at, context_verified_at=persisted_at,
            students=tuple(replace(student, buckets=tuple(replace(row, observed_at=persisted_at,
                verified_at=persisted_at) for row in student.buckets)) for student in allocated.students))
        fresh = pin(fresh, basis)
        args = dict(director_scope, action_id=uuid4(), expected_source_version=1, policy_id=record.pk,
            fixture_id=fresh.fixture_id, expected_fixture_revision=fresh.fixture_revision,
            expected_fixture_digest=fixture_digest(fresh), monetary_basis=basis)
        with self.settings(JIREH_SYNTHETIC_SUBMITTED_AID_FIXTURES={fresh.fixture_id: fresh}):
            with self.settings(JIREH_SYNTHETIC_GEOGRAPHIC_ASSESSMENT_ACCEPTANCE=False):
                with self.assertRaisesRegex(SubmittedAidError, "geographic_assessment_persistence_held"):
                    record_submitted_assessment(**args)
            with self.settings(JIREH_SYNTHETIC_GEOGRAPHIC_ASSESSMENT_ACCEPTANCE=True):
                from jireh.runtime.restricted_transition_client import RestrictedTransitionUnavailable

                # An unconfigured restricted profile is rejected before case
                # authorization. Keep the established runtime failure contract.
                with patch("jireh.runtime.restricted_admission.restricted_profile_requested", return_value=True), \
                        patch("jireh.runtime.restricted_admission.restricted_profile_configured", return_value=False):
                    with self.assertRaises(RestrictedTransitionUnavailable):
                        record_submitted_assessment(**args)
                self.assertFalse(SyntheticSubmittedAssessment.objects.filter(submission=submitted).exists())
                persisted = record_submitted_assessment(**args)
                self.assertEqual(record_submitted_assessment(**args).pk, persisted.pk)
                self.assertEqual(persisted.result_payload["schema"], "synthetic-submitted-assessment-v4")
                self.assertEqual(persisted.result_payload["household_recommendation_cents"], 290000)
                with self.assertRaisesRegex(SubmittedAidError, "action_conflict"):
                    record_submitted_assessment(**(args | {"monetary_basis": replace(
                        basis, taxes=(replace(basis.taxes[0], annual_cents=0),))}))
                with self.assertRaisesRegex(SubmittedAidError, "source_changed"):
                    record_submitted_assessment(**(args | {"expected_source_version": 2}))
                with self.assertRaises((PermissionDenied, Http404)):
                    record_submitted_assessment(**(args | {"user": family_scope["user"]}))
                with self.assertRaisesRegex(SubmittedAidError, "geographic_award_integration_held"):
                    record_student_bucket_decision(**director_scope, action_id=uuid4(), assessment_id=persisted.pk,
                        selection_id=UUID(submitted.selection_ids[0]), bucket="need", expected_revision=0,
                        amount_cents=10000, reason="Fictional award must remain held")
        with self.settings(JIREH_SYNTHETIC_SUBMITTED_AID_FIXTURES={},
                           JIREH_SYNTHETIC_GEOGRAPHIC_ASSESSMENT_ACCEPTANCE=False):
            view = read_submitted_assessment(**director_scope, assessment_id=persisted.pk)
            self.assertTrue(view["ready"])
            self.assertEqual(view["totals"]["recommendation_cents"], 290000)
            self.assertIsNone(read_director_aid_decisions(**director_scope)["assessment"])
            self.assertIsNone(read_family_aid_decisions(**family_scope)["assessment"])
            with self.assertRaises((PermissionDenied, Http404)):
                read_submitted_assessment(**(director_scope | {"user": family_scope["user"]}),
                                          assessment_id=persisted.pk)
        self.assertEqual(SyntheticSubmittedAssessment.objects.filter(submission=submitted).count(), 1)
        self.assertNotIn(b"8600000", bytes(persisted.evidence_ciphertext))
        self.assertFalse(SyntheticStudentAidDecision.objects.filter(assessment=persisted).exists())
        if connection.vendor == "postgresql":
            from importlib import import_module
            from django.apps import apps
            from django.db.migrations.exceptions import IrreversibleError

            migration = import_module("jireh.financial_aid.migrations.0031_geographic_assessment_records")
            with self.assertRaisesRegex(IrreversibleError, "Retain geographic assessment history"):
                migration.restore_guards(apps, connection.schema_editor())
            with connection.cursor() as cursor:
                sql = "SELECT jireh_sub_assessment_result_valid(%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb)"
                values = [json.dumps(persisted.result_payload), json.dumps(record.policy_payload),
                          json.dumps(record.plan.plan_payload), json.dumps(submitted.selection_ids)]
                cursor.execute(sql, values)
                self.assertTrue(cursor.fetchone()[0])
                for schema in ("fictional-geographic-submitted-candidate-v1", "synthetic-submitted-assessment-v3"):
                    cursor.execute(sql, [json.dumps(persisted.result_payload | {"schema": schema}), *values[1:]])
                    self.assertFalse(cursor.fetchone()[0])
            # Raw inserts still cannot bypass the existing explicit award cap.
            with self.assertRaisesRegex(IntegrityError, "Student aid amount exceeds"), transaction.atomic():
                SyntheticStudentAidDecision.objects.bulk_create([SyntheticStudentAidDecision(
                    submission=submitted, assessment=persisted, selection_id=UUID(submitted.selection_ids[0]),
                    bucket="need", revision=1, amount_cents=100001, actor_user_id=persisted.actor_user_id,
                    actor_grant_id=persisted.actor_grant_id, action_id=uuid4(), reason_ciphertext=b"x" * 29)])

        award_args = dict(director_scope, action_id=uuid4(), assessment_id=persisted.pk,
            selection_id=UUID(submitted.selection_ids[0]), bucket="need", expected_revision=0,
            amount_cents=40000, reason="Explicit fictional geographic award")
        with self.settings(JIREH_SYNTHETIC_SUBMITTED_AID_FIXTURES={fresh.fixture_id: fresh},
                           JIREH_SYNTHETIC_GEOGRAPHIC_ASSESSMENT_ACCEPTANCE=True,
                           JIREH_SYNTHETIC_GEOGRAPHIC_AWARD_ACCEPTANCE=True):
            with patch("jireh.runtime.restricted_admission.restricted_profile_requested", return_value=True), \
                    patch("jireh.runtime.restricted_admission.restricted_profile_configured", return_value=False):
                with self.assertRaises(RestrictedTransitionUnavailable):
                    record_student_bucket_decision(**award_args)
            self.assertFalse(SyntheticStudentAidDecision.objects.filter(assessment=persisted).exists())
            with self.assertRaises((PermissionDenied, Http404)):
                record_student_bucket_decision(**(award_args | {"user": family_scope["user"]}))
            with self.assertRaises((PermissionDenied, Http404)):
                record_student_bucket_decision(**(award_args | {"user": self.fixture["director_b"]}))
            with self.settings(JIREH_SYNTHETIC_SUBMITTED_AID_FIXTURES={}):
                with self.assertRaises(SubmittedAidError):
                    record_student_bucket_decision(**award_args)
            self.assertFalse(SyntheticStudentAidDecision.objects.filter(assessment=persisted).exists())
            with self.assertRaisesRegex(SubmittedAidError, "award_cap_exceeded"):
                record_student_bucket_decision(**(award_args | {"amount_cents": 100001}))
            award = record_student_bucket_decision(**award_args)
            self.assertEqual(record_student_bucket_decision(**award_args).pk, award.pk)
            self.assertEqual(award.audit.metadata["school_allocated_cents"], 40000)
            self.assertEqual(award.audit.metadata["household_total_cents"], 40000)
            self.assertEqual(award.audit.metadata["student_total_cents"], 40000)
            self.assertFalse(award.audit.metadata["release"])
            with self.assertRaisesRegex(SubmittedAidError, "action_conflict"):
                record_student_bucket_decision(**(award_args | {"amount_cents": 40001}))
            with self.assertRaisesRegex(SubmittedAidError, "budget_exceeded"):
                record_student_bucket_decision(**(award_args | {"action_id": uuid4(),
                    "selection_id": UUID(submitted.selection_ids[1]), "amount_cents": 70000}))
            with patch("jireh.financial_aid.submitted_aid.timezone.now", return_value=persisted.valid_until):
                with self.assertRaisesRegex(SubmittedAidError, "assessment_not_current"):
                    record_student_bucket_decision(**(award_args | {"action_id": uuid4(),
                        "expected_revision": 1, "amount_cents": 40001}))
            self.assertEqual(read_director_aid_decisions(**director_scope)["approved_total_cents"], 40000)
        with self.settings(JIREH_SYNTHETIC_GEOGRAPHIC_AWARD_ACCEPTANCE=False):
            family = read_family_aid_decisions(**family_scope)
            self.assertEqual(family["approved_total_cents"], 40000)
            self.assertEqual(family["assessment"]["assessment"].pk, persisted.pk)
        return persisted

    def _successor_clock(self):
        from datetime import datetime, timezone as utc_timezone
        from types import SimpleNamespace

        at = datetime(2026, 12, 2, tzinfo=utc_timezone.utc)
        return patch("jireh.financial_aid.submitted_aid.timezone", SimpleNamespace(now=lambda: at))

    def _exercise_residence_review(self, director_scope, scope, submitted, residence_document, tax_document,
                                   answers, policy, key):
        from importlib import import_module
        from types import SimpleNamespace
        from django.apps import apps

        from .models import SyntheticResidenceReview
        from .submitted_aid import (
            read_submitted_residence_document, read_submitted_residence_review, record_submitted_residence_review,
        )
        from .synthetic_final_submission import snapshot_evidence

        review_args = dict(director_scope, action_id=uuid4(), source_version=1,
                           source_digest=submitted.review_digest, document_id=residence_document.pk, confirmed=True)
        self.assertIsNone(read_submitted_residence_review(**director_scope, source_version=1))
        with self.assertRaises((PermissionDenied, Http404)):
            record_submitted_residence_review(**(review_args | {"user": self.fixture["director_b"]}))
        with self.assertRaises((PermissionDenied, Http404)):
            record_submitted_residence_review(**(review_args | {"user": scope["user"]}))
        for overrides in ({"source_digest": "0" * 64}, {"document_id": tax_document.pk}, {"confirmed": False}):
            with self.assertRaises(SubmittedAidError):
                record_submitted_residence_review(**(review_args | overrides))

        with transaction.atomic():
            reviewer = director_scope["user"]
            grant = SchoolStaffAccess.objects.get(school_id=director_scope["school_id"], user=reviewer,
                                                 role="AID_DIRECTOR")
            SyntheticResidenceReview.objects.bulk_create([SyntheticResidenceReview(
                submission=submitted, document=residence_document, reviewer=reviewer, reviewer_grant=grant,
                source_version=1, source_digest=submitted.review_digest, document_sha256=residence_document.sha256,
                evidence_method="fictional-residence-document-v1", effective_on=date(2026, 12, 2),
                evidence_authenticator="0" * 64, action_id=uuid4(),
            )])
            with self.assertRaises(SubmittedAidError):
                read_submitted_residence_review(**director_scope, source_version=1)
            held = read_director_aid_decisions(**director_scope)
            self.assertEqual(held["geographic_summary"]["evidence_status"], "review_unavailable")
            self.assertIsNone(held["residence_review_source"])
            transaction.set_rollback(True)

        stored = self._post_signed_residence_review(director_scope, review_args)
        self.assertEqual(record_submitted_residence_review(**review_args).pk, stored.pk)
        self.assertEqual(stored.document_id, residence_document.pk)
        self.assertEqual(stored.source_digest, submitted.review_digest)
        migration = import_module("jireh.financial_aid.migrations.0029_synthetic_residence_review")
        with self.assertRaisesRegex(RuntimeError, "Retain submitted residence review history"):
            migration.remove_guard(apps, SimpleNamespace(connection=connection))
        with self.assertRaises(SubmittedAidError):
            record_submitted_residence_review(**(review_args | {"action_id": uuid4()}))
        with self.assertRaises(ValidationError):
            stored.delete()
        if connection.vendor == "postgresql":
            with self.assertRaises(IntegrityError), transaction.atomic():
                type(stored).objects.filter(pk=stored.pk).update(source_digest="1" * 64)
        summary = read_director_aid_decisions(**director_scope)
        self.assertEqual(summary["geographic_summary"]["evidence_status"], "fictional_document_supported")
        self.assertFalse(summary["can_assess"])
        self.assertIsNone(read_family_aid_decisions(**scope)["geographic_summary"])
        self.assertEqual(snapshot_evidence(submitted, key)["geographic_context"]["residence"]["evidence_status"],
                         "applicant_reported")

        collection = record_amendment_collection_consent(**scope, action_id=uuid4(), use_affirmed=True,
                                                         use_version=USE_CONSENT_VERSION)
        director = director_scope["user"]
        director.user_permissions.add(Permission.objects.get(content_type__app_label="financial_aid",
            content_type__model="syntheticamendmentdecision", codename="review_synthetic_submission_amendment"))

        def correct(changed, expected_version):
            proposal = save_correction_proposal(**scope, action_id=uuid4(), expected_base_version=expected_version,
                collection_id=collection.pk, answers=changed, catalog=self.catalog, policy=policy, key=key)
            request = request_correction(**scope, action_id=uuid4(), proposal_id=proposal.pk,
                expected_digest=proposal.review_digest, reviewed=True, use_affirmed=True, use_version=USE_CONSENT_VERSION,
                accuracy_affirmed=True, accuracy_version=ACCURACY_VERSION, reason="Fictional change of household evidence")
            amendment = review_amendment_request(
                **{name: value for name, value in director_scope.items() if name != "user"},
                reviewer=director, action_id=uuid4(), request_id=request.pk, expected_base_version=expected_version,
                outcome="APPROVED", reason="Reviewed corrected fictional household evidence")
            return proposal, amendment

        changed = deepcopy(answers)
        changed["household"]["members"][1]["employment"] = "FULL_TIME"
        proposal, amendment = correct(changed, 1)
        current = read_director_aid_decisions(**director_scope)["geographic_summary"]
        self.assertEqual(current["zip5"], "15146")
        self.assertEqual(current["evidence_status"], "applicant_reported")
        self.assertIsNone(read_submitted_residence_review(**director_scope, source_version=2))
        self.assertEqual(read_submitted_residence_review(**director_scope, source_version=1).pk, stored.pk)
        with self.assertRaises(SubmittedAidError):
            record_submitted_residence_review(**review_args)
        with self.assertRaises(SubmittedAidError):
            read_submitted_residence_document(**director_scope, source_version=1, document_id=residence_document.pk)
        second = record_submitted_residence_review(**(review_args | {
            "action_id": uuid4(), "source_version": 2, "source_digest": proposal.review_digest,
        }))
        self.assertEqual(second.amendment_id, amendment.pk)

        changed["financial_profile"]["housing"]["residential_zip5"] = "00601"
        proposal, _ = correct(changed, 2)
        current = read_director_aid_decisions(**director_scope)["geographic_summary"]
        self.assertEqual(current["zip5"], "00601")
        self.assertEqual(current["evidence_status"], "applicant_reported")
        with self.assertRaises(SubmittedAidError):
            record_submitted_residence_review(**(review_args | {
                "action_id": uuid4(), "source_version": 3, "source_digest": proposal.review_digest,
            }))
        self.assertEqual(read_submitted_residence_review(**director_scope, source_version=2).pk, second.pk)

    def _post_signed_residence_review(self, director_scope, review_args, *, expect_geographic=False):
        from urllib.parse import urlencode

        from cryptography.hazmat.primitives.asymmetric import ec
        from django.test import Client
        from django.urls import reverse
        from fido2.cose import ES256
        from fido2.webauthn import AttestedCredentialData
        from jireh.schools.models import DirectorWebAuthnCredential

        from . import test_customer_director_sessions as sessions
        from .submitted_aid import read_submitted_residence_review

        signature = sessions.DirectorSessionTests()
        signature.actor = director_scope["user"]
        signature.school = self.fixture["school_a"]
        signature.actor.set_password(sessions.PASSWORD)
        signature.actor.save(update_fields=["password"])
        signature.key = ec.generate_private_key(ec.SECP256R1())
        signature.digest = sha256(sessions.CREDENTIAL_ID).hexdigest()
        grant = SchoolStaffAccess.objects.get(school=signature.school, user=signature.actor, role="AID_DIRECTOR")
        DirectorWebAuthnCredential.objects.create(grant=grant, credential_id_digest=signature.digest,
            rp_id=sessions.RP, enrollment_verified_at=timezone.now(), credential_data=bytes(
                AttestedCredentialData.create(bytes(16), sessions.CREDENTIAL_ID, ES256.from_cryptography_key(
                    signature.key.public_key()))))
        case = tuple(director_scope[name] for name in ("school_id", "academic_year_id", "application_id"))
        url = reverse("jireh_workspace_review_submitted_residence", args=case)
        page_url = reverse("jireh_workspace_case", args=case)
        with self.settings(ALLOWED_HOSTS=[sessions.RP], JIREH_CUSTOMER_CORE_ACCEPTANCE=True,
                JIREH_CUSTOMER_DIRECTOR_SESSION_ACCEPTANCE=True, JIREH_DIRECTOR_WEBAUTHN_ACCEPTANCE=True,
                JIREH_DIRECTOR_WEBAUTHN_RP_ID=sessions.RP, SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True,
                CSRF_COOKIE_SECURE=True, CSRF_COOKIE_HTTPONLY=True, SECURE_SSL_REDIRECT=True, DEBUG=False,
                SESSION_ENGINE="django.contrib.sessions.backends.db",
                TEMPLATES=[{"BACKEND": "django.template.backends.django.DjangoTemplates", "APP_DIRS": True}]):
            client = Client(enforce_csrf_checks=True)
            signature.verified(client)
            page = signature.get(client, page_url)
            self.assertContains(page, "Record fictional residence review")
            fields = dict(page.context["submitted_aid"]["residence_review"], confirmed="yes")
            self.assertEqual(fields["document_id"], str(review_args["document_id"]))
            download_url = reverse("jireh_workspace_submitted_residence_document",
                                   args=(*case, fields["source_version"], fields["document_id"]))
            self.assertEqual(signature.get(Client(), download_url).status_code, 403)
            download = signature.get(client, download_url)
            self.assertEqual(download.status_code, 200)
            self.assertIn("no-store", download["Cache-Control"])
            self.assertIn(b"ZIP 15146", download.content)
            review_args["action_id"] = UUID(fields["action_id"])
            headers = dict(secure=True, HTTP_HOST=sessions.RP, HTTP_ORIGIN=sessions.ORIGIN,
                           content_type="application/x-www-form-urlencoded")
            self.assertEqual(client.post(url, urlencode(fields), **headers).status_code, 403)
            response = client.post(url, urlencode(fields), HTTP_X_CSRFTOKEN=signature.token(client), **headers)
            self.assertEqual(response.status_code, 302, response.content)
            reviewed = signature.get(client, page_url)
            self.assertContains(reviewed, "Supported by the fictional residence document")
            if expect_geographic:
                self.assertContains(reviewed, "$18,240.00")
                self.assertContains(reviewed, "The financial amounts still require authorized evidence.")
                self._signed_residence_client = (signature, client)
        return read_submitted_residence_review(**director_scope, source_version=1)

    @override_settings(JIREH_SYNTHETIC_DETAILED_POLICY_ACCEPTANCE=True)
    def test_postgresql_rejects_raw_detailed_policy_scope_and_treatment_substitution(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL trigger enforcement")
        valid = self.staged_detailed_payload()
        original = self.policy_record
        for kind in ("scope", "disposition", "digest"):
            bad = deepcopy(valid)
            if kind == "scope":
                bad["detailed_treatment"]["school_id"] = str(self.fixture["school_b"].pk)
            elif kind == "disposition":
                next(rule for rule in bad["detailed_treatment"]["fields"]
                     if rule[0] == "expenses.medical")[1] = "ASSET"
            if kind == "digest":
                bad["detailed_treatment_sha256"] = "0" * 64
            else:
                bad["detailed_treatment_sha256"] = sha256(canonical(bad["detailed_treatment"])).hexdigest()
            row = SyntheticAidPolicyRevision(school_id=original.school_id, academic_year_id=original.academic_year_id,
                plan_id=original.plan_id, revision=2, version="fictional-raw-" + kind,
                created_by_id=original.created_by_id, actor_grant_id=original.actor_grant_id,
                action_id=uuid4(), policy_payload=bad, policy_sha256=sha256(canonical(bad)).hexdigest())
            with self.subTest(kind=kind), self.assertRaises(IntegrityError), transaction.atomic():
                SyntheticAidPolicyRevision.objects.bulk_create([row])
        self.assertEqual(SyntheticAidPolicyRevision.objects.count(), 1)

    def test_pinned_questionnaire_policy_survives_new_school_revision(self):
        original = self.policy_record
        scope = dict(school_id=self.scope["school_id"], year_id=self.scope["academic_year_id"],
                     member_ids=self.aid_fixture.authorized_member_ids)
        payload = deepcopy(self.payload)
        payload["financial"].update(reporting_year=2025, balance_date="2025-12-31")
        newer = self.next_policy(payload)
        policy, balance = _questionnaire_policy_for_revision(
            **scope, policy_id=original.pk, expected_digest=original.policy_sha256)
        self.assertEqual(policy.reporting_year, 2026)
        self.assertEqual(balance.isoformat(), "2026-06-30")
        self.assertEqual(policy.revision_id, str(original.pk))
        self.assertEqual(policy.revision_sha256, original.policy_sha256)
        self.assertEqual(policy.balance_date, balance.isoformat())
        current, current_balance = _questionnaire_policy_for_revision(
            **scope, policy_id=newer.pk, expected_digest=newer.policy_sha256)
        self.assertEqual(current.reporting_year, 2025)
        self.assertEqual(current_balance.isoformat(), "2025-12-31")
        self.assertEqual(current.revision_id, str(newer.pk))
        self.assertNotEqual(current.revision_sha256, policy.revision_sha256)

    def test_pinned_questionnaire_policy_rejects_wrong_scope_or_digest(self):
        record = self.policy_record
        args = dict(policy_id=record.pk, school_id=self.scope["school_id"],
                    year_id=self.scope["academic_year_id"], expected_digest=record.policy_sha256,
                    member_ids=self.aid_fixture.authorized_member_ids)
        for field, value in (("school_id", self.fixture["school_b"].pk),
                             ("year_id", uuid4()), ("policy_id", uuid4())):
            with self.subTest(field=field), self.assertRaises(Http404):
                _questionnaire_policy_for_revision(**(args | {field: value}))
        with self.assertRaisesRegex(SubmittedAidError, "^submitted_aid_questionnaire_policy_binding_mismatch$"):
            _questionnaire_policy_for_revision(**(args | {"expected_digest": "0" * 64}))

    def test_revision_bound_questionnaire_validation_rejects_forged_provenance(self):
        record = self.policy_record
        policy, _ = _questionnaire_policy_for_revision(
            policy_id=record.pk, school_id=self.draft.school_id,
            year_id=self.draft.academic_year_id, expected_digest=record.policy_sha256,
            member_ids=self.aid_fixture.authorized_member_ids)
        self.assertEqual(json.loads(_encode({}, self.catalog, policy,
                                           draft=self.draft, previous={})), {})
        for changed, code in (
            (replace(policy, revision_id=str(uuid4())), "questionnaire_policy_invalid"),
            (replace(policy, revision_sha256="0" * 64), "questionnaire_policy_invalid"),
            (replace(policy, revision_id=None), "questionnaire_policy_invalid"),
            (replace(policy, max_cents=policy.max_cents + 1), "questionnaire_policy_binding_mismatch"),
            (replace(policy, balance_date="2026-07-01"), "questionnaire_policy_binding_mismatch"),
        ):
            with self.subTest(code=code), self.assertRaisesRegex(QuestionnaireValidationError, "^" + code + "$"):
                _encode({}, self.catalog, changed, draft=self.draft, previous={})
        projected, _ = project_questionnaire_policy(self.payload, member_ids=policy.member_ids)
        self.assertNotEqual(_policy_fingerprint(policy), _policy_fingerprint(projected))

    def test_revision_bound_questionnaire_enforces_valuation_date(self):
        record = self.policy_record
        policy, _ = _questionnaire_policy_for_revision(
            policy_id=record.pk, school_id=self.draft.school_id,
            year_id=self.draft.academic_year_id, expected_digest=record.policy_sha256,
            member_ids=self.aid_fixture.authorized_member_ids)
        for section, category, member_field in (
            ("assets", "CASH", "owner_member_id"),
            ("liabilities", "MORTGAGE", "responsible_member_id"),
        ):
            row = {"category": category, "balance": 100,
                   "as_of_date": policy.balance_date, member_field: policy.member_ids[0]}
            self.assertEqual(json.loads(_encode({section: [row]}, self.catalog, policy,
                                               draft=self.draft, previous={})), {section: [row]})
            with self.subTest(section=section), self.assertRaisesRegex(
                    QuestionnaireValidationError, "^questionnaire_balance_date_mismatch$"):
                _encode({section: [row | {"as_of_date": "2026-07-01"}]}, self.catalog,
                        policy, draft=self.draft, previous={})

    def test_revision_bound_snapshot_recovers_policy_after_new_publication(self):
        import secrets
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from jireh.schools.models import Household
        from .models import SyntheticQuestionnaireDraft, SyntheticQuestionnaireEvent
        from .services import get_or_create_annual_draft
        from .synthetic_consent import record_collection_consent
        from .synthetic_questionnaire_storage import _aad, save_fictional_questionnaire

        household = Household.objects.create(school=self.fixture["school_a"], name="Fictional policy household")
        HouseholdAccess.objects.create(household=household, user=self.fixture["parent"])
        scope = self.scope | {"household_id": household.pk}
        draft = get_or_create_annual_draft(**scope)
        identifiers = (draft.school_id, draft.household_id, draft.academic_year_id)
        self.enterContext(self.settings(JIREH_FINANCIAL_FIXTURE_SCOPES=(
            *settings.JIREH_FINANCIAL_FIXTURE_SCOPES, identifiers)))
        record_collection_consent(**scope, action_id=uuid4(), use_affirmed=True, use_version=USE_CONSENT_VERSION)
        record = self.policy_record
        policy, _ = _questionnaire_policy_for_revision(
            policy_id=record.pk, school_id=draft.school_id, year_id=draft.academic_year_id,
            expected_digest=record.policy_sha256, member_ids=self.policy.member_ids)
        key = settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY
        save = dict(scope, key=key, catalog=self.catalog, policy=policy)
        self.assertEqual(save_fictional_questionnaire(**save, expected_revision=0, answers=self.answers), 1)
        row = SyntheticQuestionnaireDraft.objects.get(application=draft)
        ciphertext = bytes(row.ciphertext)
        plain = json.loads(AESGCM(key).decrypt(ciphertext[:12], ciphertext[12:], _aad(draft, 1)))
        self.assertEqual(plain["schema"], "fictional-questionnaire-policy-v2")
        self.assertEqual(plain["policy_revision"], {"id": str(record.pk), "sha256": record.policy_sha256})
        self.assertNotIn(str(record.pk).encode(), ciphertext)

        from .synthetic_questionnaire_storage import _policy_for_snapshot

        changed = deepcopy(self.payload)
        changed["financial"].update(reporting_year=2025, balance_date="2025-12-31")
        self.next_policy(changed)
        self.assertEqual(_policy_for_snapshot(row, draft, key, self.policy), policy)
        self.assertEqual(save_fictional_questionnaire(**save, expected_revision=1, answers={}), 2)
        row.refresh_from_db()
        self.assertEqual(_policy_for_snapshot(row, draft, key, self.policy), policy)
        self.assertEqual(SyntheticQuestionnaireEvent.objects.filter(questionnaire=row).count(), 2)

        original = bytes(row.ciphertext)
        for revision in ({"id": str(uuid4()), "sha256": record.policy_sha256},
                         {"id": str(record.pk), "sha256": "0" * 64},
                         {"id": str(record.pk)},
                         {"id": "{" + str(record.pk) + "}", "sha256": record.policy_sha256}):
            with self.subTest(revision=revision):
                invalid = plain | {"answers": {}, "policy_revision": revision}
                nonce = secrets.token_bytes(12)
                row.ciphertext = nonce + AESGCM(key).encrypt(
                    nonce, json.dumps(invalid).encode(), _aad(draft, row.revision))
                with self.assertRaises(QuestionnaireValidationError):
                    _policy_for_snapshot(row, draft, key, self.policy)
        row.refresh_from_db()
        self.assertEqual(bytes(row.ciphertext), original)
        self.assertEqual(SyntheticQuestionnaireEvent.objects.filter(questionnaire=row).count(), 2)

    def test_need_grade_and_sibling_allocations_are_checked_against_submitted_answers(self):
        initial = self.aid_fixture
        for changes, code in (
            ({"allocated_need_cents": 999999}, "need_allocation_invalid"),
            ({"allocated_sibling_discount_cents": 1, "allocated_need_cents": 999999}, "discount_allocation_invalid"),
            ({"grade_band_code": "unknown"}, "grade_invalid"),
            ({"selection_id": uuid4()}, "selection_mismatch"),
        ):
            with self.subTest(code=code):
                self.use_fixture(replace(initial, students=(replace(initial.students[0], **changes),)))
                with self.assertRaisesRegex(SubmittedAidError, "^submitted_aid_" + code + "$"):
                    self.assess()
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())

    def test_unconfigured_fixture_and_cross_school_evidence_are_refused(self):
        with self.assertRaisesRegex(SubmittedAidError, "fixture_unavailable$"):
            self.assess(fixture_id=uuid4())
        self.use_fixture(replace(self.aid_fixture, school_id=self.fixture["school_b"].pk))
        with self.assertRaisesRegex(SubmittedAidError, "fixture_scope_mismatch$"):
            self.assess()
        with self.assertRaises((PermissionDenied, Http404)):
            self.assess(user=self.fixture["director_b"])
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())

    def test_new_assessment_requires_scoped_authorized_context_and_bucket_verifiers(self):
        permission = Permission.objects.get(content_type__app_label="financial_aid",
            content_type__model="syntheticsubmittedassessment", codename="assess_synthetic_submitted_aid")
        parent = self.scope["user"]
        SchoolStaffAccess.objects.create(user=parent, school_id=self.scope["school_id"], role="AID_DIRECTOR")
        parent.user_permissions.add(permission)
        self.fixture["director_b"].user_permissions.add(permission)
        unpermitted = get_user_model().objects.create_user(username="fixture-verifier-no-permission")
        SchoolStaffAccess.objects.create(user=unpermitted, school_id=self.scope["school_id"], role="AID_DIRECTOR")
        member = get_user_model().objects.create_user(username="fixture-verifier-family-member")
        SchoolStaffAccess.objects.create(user=member, school_id=self.scope["school_id"], role="AID_DIRECTOR")
        HouseholdAccess.objects.create(user=member, household_id=self.scope["household_id"])
        member.user_permissions.add(permission)
        initial = self.aid_fixture
        for user_id in (self.fixture["director_b"].pk, parent.pk, unpermitted.pk, member.pk, member.pk + 100000):
            for target in ("context", "ready", "ineligible"):
                with self.subTest(user_id=user_id, target=target):
                    if target == "context":
                        changed = replace(initial, context_verified_by_user_id=user_id)
                    else:
                        student = initial.students[0]
                        bucket = replace(student.buckets[1], verified_by_user_id=user_id, state=target,
                            basis_cents=None if target == "ineligible" else student.buckets[1].basis_cents)
                        changed = replace(initial, students=(replace(student,
                            buckets=(student.buckets[0], bucket, *student.buckets[2:])),))
                    self.use_fixture(changed)
                    with self.assertRaisesRegex(SubmittedAidError, "^submitted_aid_verifier_invalid$"):
                        self.assess()
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())

    def test_assessment_selection_binds_the_exact_fixture_id_revision_and_content(self):
        initial = self.aid_fixture
        choice = read_submitted_aid_fixture_choices(**self.director_scope)[0]
        self.assertEqual(choice["fixture_digest"], fixture_digest(initial))
        captured = dict(expected_fixture_revision=choice["fixture_revision"], expected_fixture_digest=choice["fixture_digest"])
        with self.assertRaisesRegex(SubmittedAidError, "fixture_unavailable$"):
            self.assess(fixture_id=uuid4(), **captured)
        for replacement in (
            replace(initial, fixture_revision=initial.fixture_revision + 1),
            replace(initial, context_source_revision=initial.context_source_revision + 1),
        ):
            self.use_fixture(replacement)
            with self.assertRaisesRegex(SubmittedAidError, "^submitted_aid_fixture_changed$"):
                self.assess(**captured)
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())
        accepted = self.assess()
        self.assertEqual(accepted.fixture_id, initial.fixture_id)
        self.assertEqual(SyntheticSubmittedAssessment.objects.count(), 1)

    def test_accepted_verifier_bindings_survive_revocation_and_registry_replacement(self):
        verifier = get_user_model().objects.create_user(username="independent-source-verifier")
        grant = SchoolStaffAccess.objects.create(user=verifier, school_id=self.scope["school_id"], role="AID_DIRECTOR")
        verifier.user_permissions.add(Permission.objects.get(content_type__app_label="financial_aid",
            content_type__model="syntheticsubmittedassessment", codename="assess_synthetic_submitted_aid"))
        accepted_fixture = replace(self.aid_fixture, context_verified_by_user_id=verifier.pk,
            students=tuple(replace(student, buckets=tuple(replace(bucket, verified_by_user_id=verifier.pk)
                for bucket in student.buckets)) for student in self.aid_fixture.students))
        self.use_fixture(accepted_fixture)
        assessment = self.assess()
        with transaction.atomic():
            prospective = self.assess()
            values = {field.attname: getattr(prospective, field.attname) for field in prospective._meta.concrete_fields}
            transaction.set_rollback(True)
        SchoolStaffAccess.objects.filter(pk=grant.pk).update(is_active=False)
        get_user_model().objects.filter(pk=verifier.pk).update(is_active=False)
        verifier.user_permissions.clear()
        with self.assertRaisesRegex(SubmittedAidError, "^submitted_aid_verifier_invalid$"):
            self.assess()
        with self.assertRaises(ValidationError):
            SyntheticSubmittedAssessment(**values).save()
        with self.settings(JIREH_SYNTHETIC_SUBMITTED_AID_FIXTURES={}):
            historical = read_submitted_assessment(**self.director_scope, assessment_id=assessment.pk)
            self.assertTrue(historical["ready"])
            self.assertEqual(self.assess(action_id=assessment.action_id).pk, assessment.pk)
            decision = self.decide_aid(assessment)
            self.assertEqual(decision.amount_cents, 40000)
        changed = replace(accepted_fixture, context_source_revision=2)
        self.use_fixture(changed)
        with self.assertRaisesRegex(SubmittedAidError, "^submitted_aid_action_conflict$"):
            self.assess(action_id=assessment.action_id)
        self.assertEqual(self.assess(action_id=assessment.action_id,
            expected_fixture_revision=accepted_fixture.fixture_revision,
            expected_fixture_digest=fixture_digest(accepted_fixture)).pk, assessment.pk)

    def test_expected_calculation_domain_errors_have_one_stable_public_failure(self):
        for change in (
            lambda value: value["limits"].update(student_review_ceiling_cents=1),
            lambda value: value["financial"].update(balance_date="2026-07-01"),
            lambda value: value["need"].update(crosswalk_sha256="0" * 64),
            lambda value: value["need"].update(dataset_sha256="0" * 64),
        ):
            payload = deepcopy(self.payload)
            change(payload)
            self.next_policy(payload)
            with self.assertRaisesRegex(SubmittedAidError, "^submitted_aid_calculation_unavailable$"):
                self.assess()
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())

    def test_named_permissions_are_independent_and_group_assignment_is_explicit(self):
        director = self.fixture["director_a"]
        assess_permission = Permission.objects.get(content_type__app_label="financial_aid",
            content_type__model="syntheticsubmittedassessment", codename="assess_synthetic_submitted_aid")
        director.user_permissions.remove(assess_permission)
        with self.assertRaises(PermissionDenied):
            self.assess()
        group = Group.objects.create(name="submitted-assessment-explicit-reviewers")
        group.permissions.add(assess_permission)
        director.groups.add(group)
        assessment = self.assess()
        decide_permission = Permission.objects.get(content_type__app_label="financial_aid",
            content_type__model="syntheticstudentaiddecision", codename="decide_synthetic_student_aid")
        director.user_permissions.remove(decide_permission)
        with self.assertRaises(PermissionDenied):
            self.decide_aid(assessment)
        get_user_model().objects.filter(pk=director.pk).update(is_superuser=True)
        with self.assertRaises(PermissionDenied):
            self.assess()

    def test_cached_revoked_director_and_own_family_cannot_assess_or_decide(self):
        assessment = self.assess()
        director = self.fixture["director_a"]
        HouseholdAccess.objects.create(user=director, household_id=self.scope["household_id"])
        with self.assertRaises(PermissionDenied):
            self.assess()
        with self.assertRaises(PermissionDenied):
            self.decide_aid(assessment)
        HouseholdAccess.objects.filter(user=director, household_id=self.scope["household_id"]).update(is_active=False)
        SchoolStaffAccess.objects.filter(user=director, school_id=self.scope["school_id"]).update(is_active=False)
        with self.assertRaises(PermissionDenied):
            self.decide_aid(assessment)
        self.assertFalse(SyntheticStudentAidDecision.objects.exists())

    def test_exact_retries_return_one_record_and_conflicting_actions_are_refused(self):
        assessment_action, decision_action = uuid4(), uuid4()
        assessment = self.assess(action_id=assessment_action)
        self.assertEqual(self.assess(action_id=assessment_action).pk, assessment.pk)
        decision = self.decide_aid(assessment, action_id=decision_action)
        self.assertEqual(self.decide_aid(assessment, action_id=decision_action).pk, decision.pk)
        for changes in ({"amount_cents": 40001}, {"reason": "Different review reason"}, {"bucket": "mission"}):
            with self.subTest(changes=tuple(changes)), self.assertRaisesRegex(SubmittedAidError, "action_conflict$"):
                self.decide_aid(assessment, action_id=decision_action, **changes)
        self.assertEqual(SyntheticSubmittedAssessment.objects.count(), 1)
        self.assertEqual(SyntheticStudentAidDecision.objects.count(), 1)
        self.assertEqual(SyntheticStudentAidDecisionAudit.objects.count(), 1)

    def test_amendment_requires_fresh_assessment_and_keeps_prior_commitment_reserved(self):
        assessment = self.assess()
        decision = self.decide_aid(assessment)
        self.amend()
        with self.assertRaisesRegex(SubmittedAidError, "assessment_not_current$"):
            self.decide_aid(assessment, action_id=decision.action_id)
        with self.assertRaisesRegex(SubmittedAidError, "source_changed$"):
            self.assess(action_id=assessment.action_id)
        family = read_family_aid_decisions(**self.scope)
        self.assertEqual((family["source_version"], family["approved_total_cents"]), (2, 40000))
        self.assertTrue(family["assessment"]["stale"])
        self.assertIsNone(family["recommended_total_cents"])
        self.use_fixture(replace(self.aid_fixture, source_version=2, fixture_revision=2))
        stale = self.assess(expected_source_version=2)
        self.assertFalse(stale.result_payload["ready"])
        self.assertTrue(all(row["state"] == "stale" for row in stale.result_payload["students"][0]["buckets"]))
        fresh = replace(self.aid_fixture, source_version=2, fixture_revision=2,
            students=tuple(replace(student, buckets=tuple(replace(row, bound_submission_version=2)
                for row in student.buckets)) for student in self.aid_fixture.students))
        self.use_fixture(fresh)
        reassessed = self.assess(expected_source_version=2)
        adjusted = self.decide_aid(reassessed, expected_revision=1, amount_cents=30000)
        self.assertEqual(adjusted.supersedes_id, decision.pk)
        family = read_family_aid_decisions(**self.scope)
        self.assertEqual(family["approved_total_cents"], 30000)
        self.assertEqual([row["kind"] for row in family["history"]], ["INITIAL", "ADJUSTMENT"])

    def test_withdrawal_preserves_commitment_until_explicit_historical_zero_release(self):
        assessment = self.assess()
        decision = self.decide_aid(assessment)
        self.amend(withdrawal=True)
        family = read_family_aid_decisions(**self.scope)
        self.assertTrue(family["withdrawn"])
        self.assertEqual(family["approved_total_cents"], 40000)
        with self.assertRaisesRegex(SubmittedAidError, "assessment_not_current$"):
            self.decide_aid(assessment, expected_revision=1, amount_cents=1)
        release = self.decide_aid(assessment, expected_revision=1, amount_cents=0, reason="Reviewed release after withdrawal")
        self.assertEqual(release.supersedes_id, decision.pk)
        self.assertTrue(release.audit.metadata["release"])
        self.assertEqual(read_family_aid_decisions(**self.scope)["approved_total_cents"], 0)
        self.assertEqual(self.decide_aid(assessment, action_id=release.action_id, expected_revision=1,
            amount_cents=0, reason="Reviewed release after withdrawal").pk, release.pk)
        with self.assertRaisesRegex(SubmittedAidError, "assessment_not_current$"):
            self.decide_aid(assessment, expected_revision=2, amount_cents=0, reason="A second zero cannot release again")
        director = read_director_aid_decisions(**self.director_scope)
        self.assertFalse(director["students"][0]["buckets"][0]["can_release"])
        self.assertEqual(SyntheticStudentAidDecision.objects.count(), 2)

    def test_policy_can_refuse_historical_release_and_expired_positive_approvals(self):
        payload = deepcopy(self.payload)
        payload["adjustments"]["allow_zero_release_from_historical_assessment"] = False
        self.next_policy(payload)
        assessment = self.assess()
        self.decide_aid(assessment)
        with patch("jireh.financial_aid.submitted_aid.timezone.now", return_value=assessment.valid_until):
            for amount in (0, 1):
                with self.assertRaisesRegex(SubmittedAidError, "assessment_not_current$"):
                    self.decide_aid(assessment, expected_revision=1, amount_cents=amount)
        self.assertEqual(read_family_aid_decisions(**self.scope)["approved_total_cents"], 40000)

    def test_budget_and_stacking_use_latest_slot_replacements(self):
        assessment = self.assess()
        first = self.decide_aid(assessment, amount_cents=70000)
        with self.assertRaisesRegex(SubmittedAidError, "budget_exceeded$"):
            self.decide_aid(assessment, bucket="mission", amount_cents=40000)
        self.decide_aid(assessment, expected_revision=1, amount_cents=20000)
        self.decide_aid(assessment, bucket="mission", amount_cents=40000)
        self.assertEqual(read_family_aid_decisions(**self.scope)["approved_total_cents"], 60000)
        self.assertEqual(SyntheticStudentAidDecision.objects.get(pk=first.pk).amount_cents, 70000)
        payload = deepcopy(self.payload)
        payload["stacking"]["mode"] = "SINGLE_NONZERO_BUCKET"
        self.next_policy(payload)
        assessment = self.assess()
        with self.assertRaisesRegex(SubmittedAidError, "stacking_conflict$"):
            self.decide_aid(assessment, expected_revision=2, amount_cents=10000)

    def test_policy_budget_cannot_drop_below_existing_school_commitment(self):
        assessment = self.assess()
        self.decide_aid(assessment)
        payload = deepcopy(self.plan.plan_payload)
        payload["annual_aid_budget_cents"] = 39999
        smaller = FictionalSchoolPlanRevision.objects.create(school_id=self.scope["school_id"],
            academic_year_id=self.scope["academic_year_id"], created_by=self.fixture["director_a"], revision=2, plan_payload=payload)
        with self.assertRaises(ValidationError):
            record_synthetic_aid_policy(user=self.fixture["director_a"], school_id=self.scope["school_id"],
                academic_year_id=self.scope["academic_year_id"], plan_id=smaller.pk, action_id=uuid4(), expected_revision=1,
                version="smaller-budget-v2", policy_payload=self.payload)
        self.assertEqual(SyntheticAidPolicyRevision.objects.count(), 1)

    def test_tuition_and_recommendation_caps_are_enforced_before_any_decision(self):
        payload = deepcopy(self.payload)
        payload["bucket_rules"]["need"]["maximum_award_cents"] = 2000000
        payload["limits"]["student_award_cap_cents"] = 2000000
        payload["limits"]["household_award_cap_cents"] = 2000000
        self.next_policy(payload)
        assessment = self.assess()
        with self.assertRaisesRegex(SubmittedAidError, "student_cap_exceeded$"):
            self.decide_aid(assessment, amount_cents=1000001)
        payload["stacking"]["allow_above_recommendation"] = False
        self.next_policy(payload)
        assessment = self.assess()
        with self.assertRaisesRegex(SubmittedAidError, "award_cap_exceeded$"):
            self.decide_aid(assessment, bucket="mission", amount_cents=10001)
        self.assertFalse(SyntheticStudentAidDecision.objects.exists())

    def test_audit_failure_rolls_back_the_decision_and_budget(self):
        assessment = self.assess()
        with patch.object(SyntheticStudentAidDecisionAudit, "save", side_effect=RuntimeError("fixture audit failure")):
            with self.assertRaisesRegex(RuntimeError, "fixture audit failure"):
                self.decide_aid(assessment)
        self.assertFalse(SyntheticStudentAidDecision.objects.exists())
        self.assertEqual(read_family_aid_decisions(**self.scope)["approved_total_cents"], 0)

    def test_authenticated_assessment_rejects_bad_key_and_modified_normalized_result(self):
        with transaction.atomic():
            prospective = self.assess()
            values = {field.attname: getattr(prospective, field.attname) for field in prospective._meta.concrete_fields}
            transaction.set_rollback(True)
        changed = deepcopy(values["result_payload"])
        changed["students"][0]["buckets"][0]["recommendation_cents"] -= 1
        with self.assertRaises(ValidationError):
            SyntheticSubmittedAssessment(**(values | {"result_payload": changed})).save()
        assessment = self.assess()
        with self.assertRaisesRegex(SubmittedAidError, "integrity_failed$"):
            read_submitted_assessment(**self.director_scope, assessment_id=assessment.pk, key=b"x" * 32)
        self.assertEqual(SyntheticSubmittedAssessment.objects.count(), 1)

    def test_model_validation_rechecks_fresh_authority_and_encrypted_reason(self):
        assessment = self.assess()
        with transaction.atomic():
            prospective = self.decide_aid(assessment)
            values = {field.attname: getattr(prospective, field.attname) for field in prospective._meta.concrete_fields}
            transaction.set_rollback(True)
        cached = SyntheticStudentAidDecision(**values)
        cached.actor_grant = prospective.actor_grant
        SchoolStaffAccess.objects.filter(pk=cached.actor_grant_id).update(is_active=False)
        self.assertTrue(cached.actor_grant.is_active)
        with self.assertRaises(ValidationError):
            cached.full_clean()
        SchoolStaffAccess.objects.filter(pk=cached.actor_grant_id).update(is_active=True)
        with self.assertRaises(ValidationError):
            SyntheticStudentAidDecision(**(values | {"reason_ciphertext": b"x" * len(values["reason_ciphertext"])})).full_clean()
        self.assertFalse(SyntheticStudentAidDecision.objects.exists())

    def test_historical_reads_ignore_mutation_flag_and_do_not_expose_plaintext_reasons(self):
        assessment = self.assess()
        decision = self.decide_aid(assessment, reason="Private fictional decision explanation")
        self.assertNotIn(b"Private fictional", bytes(decision.reason_ciphertext))
        with self.settings(JIREH_SYNTHETIC_SUBMITTED_AID_ACCEPTANCE=False):
            family = read_family_aid_decisions(**self.scope)
            director = read_director_aid_decisions(**self.director_scope)
            self.assertEqual(family["approved_total_cents"], director["approved_total_cents"])
            self.assertFalse(director["students"][0]["buckets"][0]["can_decide"])
            with self.assertRaises(Http404):
                self.decide_aid(assessment)
        self.assertTrue(all("reason" not in entry for entry in family["history"]))


@override_settings(**_SETTINGS)
class TwoStudentSubmittedAidTests(SubmittedAidFixtureMixin, TestCase):
    two_students = True

    def test_explicit_sibling_and_need_allocations_reconcile_two_frozen_children(self):
        assessment = self.assess()
        result = read_submitted_assessment(**self.director_scope, assessment_id=assessment.pk)
        self.assertEqual(len(result["students"]), 2)
        self.assertEqual(sum(row["sibling_discount_cents"] for row in result["students"]), 100000)
        self.assertEqual(sum(row["cost_ceiling_cents"] for row in result["students"]), 1900000)
        self.assertEqual([str(selection.pk) for selection in self.selections],
                         [row["selection_id"] for row in result["students"]])

    def test_v1_assessment_and_captured_bytes_replay_after_a_v2_policy_is_saved(self):
        assessment = self.assess()
        original = read_submitted_assessment(**self.director_scope, assessment_id=assessment.pk)
        payload = deepcopy(assessment.result_payload)
        ciphertext = bytes(assessment.evidence_ciphertext)
        policy = deepcopy(self.payload)
        policy.update(schema="synthetic-submitted-aid-policy-v2", calculation_version="synthetic-arithmetic-v2",
                      household_costs={"discount_mode": "VERIFIED_PER_STUDENT_AMOUNTS"})
        self.next_policy(policy)
        historical = read_submitted_assessment(**self.director_scope, assessment_id=assessment.pk)
        assessment.refresh_from_db()
        self.assertFalse(historical["current"])
        self.assertEqual(historical["students"], original["students"])
        self.assertEqual(historical["totals"], original["totals"])
        self.assertEqual(assessment.result_payload, payload)
        self.assertEqual(bytes(assessment.evidence_ciphertext), ciphertext)
        self.assertEqual(payload["schema"], "synthetic-submitted-assessment-v1")


class ThreeStudentFixtureMixin(SubmittedAidFixtureMixin):
    """Explicit three-student cost evidence shared by service and reader tests."""
    two_students = True

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        third = Student.objects.create(school=cls.fixture["school_a"], first_name="Casey", last_name="Sample")
        HouseholdStudent.objects.create(household=cls.fixture["household_a"], student=third)
        cls.fixture["student_a3"] = third
        select_student_for_draft(**cls.scope, student_id=third.pk)

    def assessment_plan(self):
        bands = (FictionalGradeBand("elementary", "K–5", 20, 10, 1000000),
                 FictionalGradeBand("middle", "6–8", 20, 10, 1200000),
                 FictionalGradeBand("high", "9–12", 20, 10, 1400000))
        return FictionalAnnualSchoolPlan("15145", bands, required_fee_cents=50000,
                                        sibling_discount_bps=1000, annual_aid_budget_cents=100000)

    def setUp(self):
        super().setUp()
        self.payload.update(schema="synthetic-submitted-aid-policy-v2", calculation_version="synthetic-arithmetic-v2",
                            household_costs={"discount_mode": "VERIFIED_PER_STUDENT_AMOUNTS"})
        self.next_policy(self.payload)
        students = tuple(replace(student, grade_band_code=grade, allocated_sibling_discount_cents=discount,
                                 allocated_need_cents=need)
                         for student, grade, discount, need in zip(self.aid_fixture.students,
                             ("elementary", "middle", "high"), (0, 120000, 280000),
                             (1000000, 1080000, 1120000), strict=True))
        self.use_fixture(replace(self.aid_fixture, students=students))


@override_settings(**_SETTINGS)
class ThreeStudentSubmittedAidTests(ThreeStudentFixtureMixin, TestCase):
    def test_explicit_three_student_assessment_and_decisions_reload_with_one_annual_fee(self):
        assessment = self.assess()
        view = read_submitted_assessment(**self.director_scope, assessment_id=assessment.pk)
        self.assertEqual(assessment.result_payload["schema"], "synthetic-submitted-assessment-v2")
        self.assertEqual([row["tuition_cents"] for row in view["students"]], [1000000, 1200000, 1400000])
        self.assertEqual([row["sibling_discount_cents"] for row in view["students"]], [0, 120000, 280000])
        self.assertEqual(sum(row["cost_ceiling_cents"] for row in view["students"]), 3200000)
        self.assertEqual(view["totals"]["recommendation_cents"], 435000)
        for selection, amount in zip(self.selections, (30000, 40000, 30000), strict=True):
            self.decide_aid(assessment, selection_id=selection.pk, amount_cents=amount)
        family = read_family_aid_decisions(**self.scope)
        director = read_director_aid_decisions(**self.director_scope)
        school = read_school_aid_totals(user=self.fixture["director_a"], school_id=self.scope["school_id"],
                                       academic_year_id=self.scope["academic_year_id"])
        self.assertEqual(len(family["students"]), 3)
        self.assertEqual(family["approved_total_cents"], 100000)
        self.assertEqual(director["approved_total_cents"], family["approved_total_cents"])
        self.assertEqual((school["allocated_cents"], school["remaining_cents"]), (100000, 0))
        self.assertEqual(SyntheticStudentAidDecision.objects.count(), 3)
        self.assertEqual(SyntheticStudentAidDecisionAudit.objects.count(), 3)
        self.assertEqual(len(self.original.selection_ids), 3)
        self.assertEqual(SyntheticPaymentEvent.objects.count(), 1)
        self.assertEqual(self.original.settlement.amount_cents, 5500)

    def test_third_student_cannot_exceed_remaining_household_budget(self):
        assessment = self.assess()
        self.decide_aid(assessment, selection_id=self.selections[0].pk, amount_cents=30000)
        self.decide_aid(assessment, selection_id=self.selections[1].pk, amount_cents=40000)
        with self.assertRaisesRegex(SubmittedAidError, "budget_exceeded$"):
            self.decide_aid(assessment, selection_id=self.selections[2].pk, amount_cents=30001)
        self.assertEqual(SyntheticStudentAidDecision.objects.count(), 2)
        self.assertEqual(SyntheticStudentAidDecisionAudit.objects.count(), 2)
        self.assertEqual(read_family_aid_decisions(**self.scope)["approved_total_cents"], 70000)

    def test_missing_over_tuition_or_mismatched_cost_and_need_inputs_leave_no_assessment(self):
        initial = self.aid_fixture
        for changes, code in (
            ({"allocated_sibling_discount_cents": None}, "integer_invalid"),
            ({"allocated_sibling_discount_cents": 1000001}, "integer_invalid"),
            ({"allocated_need_cents": 999999}, "need_allocation_invalid"),
            ({"selection_id": self.selections[1].pk}, "selection_mismatch"),
        ):
            with self.subTest(code=code):
                self.use_fixture(replace(initial, students=(replace(initial.students[0], **changes), *initial.students[1:])))
                with self.assertRaisesRegex(SubmittedAidError, "^submitted_aid_" + code + "$"):
                    self.assess()
        self.use_fixture(replace(initial, students=initial.students[:2]))
        with self.assertRaisesRegex(SubmittedAidError, "selection_mismatch$"):
            self.assess()
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())

    def test_missing_three_child_allowance_is_not_replaced_with_zero(self):
        row = replace(self.table.allowances[0], children=2)
        table = replace(self.table, allowances=(row,))
        payload = deepcopy(self.payload)
        payload["need"]["dataset_sha256"] = digest([table.dataset_version, table.dataset_year,
                                                    [[row.region_code, row.adults, row.children, row.annual_cents]]])
        self.next_policy(payload)
        self.use_fixture(replace(self.aid_fixture, allowance_table=table))
        with self.assertRaisesRegex(SubmittedAidError, "calculation_unavailable$"):
            self.assess()
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())

    def test_explicit_full_tuition_discounts_produce_valid_zero_need_and_block_positive_awards(self):
        students = tuple(replace(student, allocated_sibling_discount_cents=tuition, allocated_need_cents=0)
                         for student, tuition in zip(self.aid_fixture.students, (1000000, 1200000, 1400000), strict=True))
        self.use_fixture(replace(self.aid_fixture, students=students))
        assessment = self.assess()
        view = read_submitted_assessment(**self.director_scope, assessment_id=assessment.pk)
        self.assertTrue(view["ready"])
        self.assertEqual([row["cost_ceiling_cents"] for row in view["students"]], [0, 0, 0])
        self.assertEqual([row["buckets"][0]["recommendation_cents"] for row in view["students"]], [0, 0, 0])
        with self.assertRaisesRegex(SubmittedAidError, "student_cap_exceeded$"):
            self.decide_aid(assessment, amount_cents=1)
        self.decide_aid(assessment, amount_cents=0)
        self.assertEqual(read_family_aid_decisions(**self.scope)["approved_total_cents"], 0)
        self.assertEqual(SyntheticStudentAidDecision.objects.count(), 1)

    def test_v2_policy_is_explicit_and_v1_three_child_failure_is_stable(self):
        self.assertTrue(household_cost_supported(self.payload, 3))
        for change in (
            lambda p: p.pop("household_costs"),
            lambda p: p.update(calculation_version="synthetic-arithmetic-v1"),
            lambda p: p["household_costs"].update(discount_mode="INFER_FROM_SIBLING_RATE"),
            lambda p: p["household_costs"].update(assumed_discount_cents=0),
        ):
            payload = deepcopy(self.payload)
            change(payload)
            with self.subTest(change=change), self.assertRaises(SubmittedAidError):
                validate_policy(payload)
        for count in (0, -1, True, None, "3"):
            with self.subTest(count=count), self.assertRaisesRegex(SubmittedAidError, "integer_invalid$"):
                household_cost_supported(self.payload, count)
        payload = deepcopy(self.payload)
        payload.pop("household_costs")
        payload.update(schema="synthetic-submitted-aid-policy-v1", calculation_version="synthetic-arithmetic-v1")
        self.assertTrue(household_cost_supported(payload, 2))
        self.assertFalse(household_cost_supported(payload, 3))
        self.next_policy(payload)
        with self.assertRaisesRegex(SubmittedAidError, "^submitted_aid_household_cost_policy_required$"):
            self.assess()
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())


@override_settings(**_SETTINGS)
class SubmittedAidPostgresTests(SubmittedAidFixtureMixin, TransactionTestCase):
    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL independent transactions and guards required.")
        self.setUpTestData()
        super().setUp()

    def raw_insert(self, model, values):
        fields = model._meta.concrete_fields
        table = connection.ops.quote_name(model._meta.db_table)
        columns = ", ".join(connection.ops.quote_name(field.column) for field in fields)
        marks = ", ".join("%s" for _ in fields)
        parameters = [field.get_db_prep_save(values[field.attname], connection=connection) for field in fields]
        with connection.cursor() as cursor:
            cursor.execute(f"INSERT INTO {table} ({columns}) VALUES ({marks})", parameters)

    def prospective_decision(self, assessment):
        with transaction.atomic():
            row = self.decide_aid(assessment)
            values = {field.attname: getattr(row, field.attname) for field in row._meta.concrete_fields}
            transaction.set_rollback(True)
        return values

    def parallel_decisions(self, assessment, changes):
        barrier = Barrier(2)

        def worker(change):
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout = '5s'")
                    cursor.execute("SET statement_timeout = '15s'")
                barrier.wait(timeout=10)
                try:
                    return "ok", self.decide_aid(assessment, **change).pk
                except SubmittedAidError as exc:
                    return "rejected", str(exc)
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(worker, change) for change in changes]
            return [future.result(timeout=25) for future in futures]

    def test_concurrent_buckets_cannot_consume_the_same_remaining_budget(self):
        assessment = self.assess()
        results = self.parallel_decisions(assessment, [dict(bucket="need", amount_cents=60000),
                                                       dict(bucket="mission", amount_cents=60000)])
        self.assertEqual(sorted(kind for kind, _ in results), ["ok", "rejected"], results)
        self.assertIn(("rejected", "submitted_aid_budget_exceeded"), results)
        self.assertEqual(SyntheticStudentAidDecision.objects.count(), 1)
        self.assertEqual(SyntheticStudentAidDecisionAudit.objects.count(), 1)
        self.assertEqual(read_family_aid_decisions(**self.scope)["approved_total_cents"], 60000)

    def test_concurrent_exact_decision_retries_share_one_decision_and_audit(self):
        assessment = self.assess()
        action = uuid4()
        results = self.parallel_decisions(assessment, [dict(action_id=action), dict(action_id=action)])
        self.assertEqual([kind for kind, _ in results], ["ok", "ok"], results)
        self.assertEqual(results[0][1], results[1][1])
        self.assertEqual(SyntheticStudentAidDecision.objects.count(), 1)
        self.assertEqual(SyntheticStudentAidDecisionAudit.objects.count(), 1)

    def test_cross_school_verifier_deadlock_retries_the_whole_assessment(self):
        from . import submitted_aid

        assessor, verifier = self.fixture["director_a"], self.fixture["director_b"]
        other_school = self.fixture["school_b"]
        SchoolStaffAccess.objects.create(school_id=self.scope["school_id"], user=verifier, role="AID_DIRECTOR")
        verifier.user_permissions.add(Permission.objects.get(content_type__app_label="financial_aid",
            content_type__model="syntheticsubmittedassessment", codename="assess_synthetic_submitted_aid"))
        self.use_fixture(replace(self.aid_fixture, context_verified_by_user_id=verifier.pk))
        original_actor, original_permission = submitted_aid._actor, submitted_aid._permission
        workers, both_users_locked = local(), Barrier(2)

        def coordinate_permission(user, codename, *, lock=False):
            if not workers.synchronize_permission:
                return original_permission(user, codename, lock=lock)
            workers.synchronize_permission = False
            if user.pk == verifier.pk:
                both_users_locked.wait(timeout=10)
            granted = original_permission(user, codename, lock=lock)
            if user.pk == assessor.pk:
                both_users_locked.wait(timeout=10)
            return granted

        def coordinate_actor(user, school_id, permission=None):
            if user.pk == workers.user_id and school_id == self.scope["school_id"]:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT txid_current()")
                    workers.transactions.add(cursor.fetchone()[0])
            if workers.first:
                workers.first = False
                workers.synchronize_permission = True
                if user.pk == verifier.pk:
                    # The second school's real authority check holds this user while
                    # the first assessor holds the shared permission and needs them.
                    # Release the probe's locks before submitting the second action.
                    with transaction.atomic():
                        original_actor(user, other_school.pk, permission)
                        transaction.set_rollback(True)
            return original_actor(user, school_id, permission)

        def worker(user, action):
            workers.user_id, workers.first, workers.synchronize_permission = user.pk, True, False
            workers.transactions = set()
            deadlocks = []

            def observe_sql(execute, sql, params, many, context):
                try:
                    return execute(sql, params, many, context)
                except OperationalError as exc:
                    if getattr(exc.__cause__, "sqlstate", None) == "40P01":
                        deadlocks.append("40P01")
                    raise

            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout = '10s'")
                    cursor.execute("SET statement_timeout = '20s'")
                with connection.execute_wrapper(observe_sql):
                    assessment = self.assess(user=user, action_id=action)
                return assessment.pk, len(workers.transactions), deadlocks
            finally:
                connection.close()

        actions = (uuid4(), uuid4())
        with patch.object(submitted_aid, "_actor", coordinate_actor), patch.object(
                submitted_aid, "_permission", coordinate_permission), ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(worker, user, action) for user, action in zip((assessor, verifier), actions)]
            results = [future.result(timeout=35) for future in futures]
        self.assertEqual(sorted(count for _, count, _ in results), [1, 2])
        self.assertEqual([code for _, _, codes in results for code in codes], ["40P01"])
        self.assertEqual(dict(SyntheticSubmittedAssessment.objects.values_list("action_id", "pk")),
                         dict(zip(actions, (result[0] for result in results))))

    def test_policy_assessment_decision_and_audit_reject_raw_history_rewrites(self):
        assessment = self.assess()
        decision = self.decide_aid(assessment)
        for row in (self.policy_record, assessment, decision, decision.audit):
            table = connection.ops.quote_name(row._meta.db_table)
            for sql, parameters in ((f"UPDATE {table} SET action_id=%s WHERE id=%s", [uuid4(), row.pk]),
                                    (f"DELETE FROM {table} WHERE id=%s", [row.pk])):
                with self.subTest(model=row._meta.model_name, sql=sql):
                    with self.assertRaises(IntegrityError), transaction.atomic():
                        with connection.cursor() as cursor:
                            cursor.execute(sql, parameters)
        self.assertEqual(read_family_aid_decisions(**self.scope)["approved_total_cents"], 40000)

    def test_raw_decision_cannot_commit_without_its_required_audit(self):
        assessment = self.assess()
        values = self.prospective_decision(assessment)
        inserted = False
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self.raw_insert(SyntheticStudentAidDecision, values)
                inserted = True
        self.assertTrue(inserted, "The otherwise valid decision must reach the deferred audit check.")
        self.assertFalse(SyntheticStudentAidDecision.objects.exists())

    def test_raw_backdated_unresolved_assessment_cannot_be_inserted_behind_the_recorded_head(self):
        ready_fixture = self.aid_fixture
        student = ready_fixture.students[0]
        missing = replace(student.buckets[1], state="missing", source_id=None, source_revision=None, source_sha256=None,
            bound_submission_version=None, observed_at=None, verified_at=None, verified_by_user_id=None, basis_cents=None)
        self.use_fixture(replace(ready_fixture,
            students=(replace(student, buckets=(student.buckets[0], missing, *student.buckets[2:])),)))
        with transaction.atomic():
            prospective = self.assess()
            values = {field.attname: getattr(prospective, field.attname) for field in prospective._meta.concrete_fields}
            transaction.set_rollback(True)
        self.use_fixture(ready_fixture)
        current = self.assess()
        self.assertLess(values["created_at"], current.created_at)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.raw_insert(SyntheticSubmittedAssessment, values)
        self.assertEqual(SyntheticSubmittedAssessment.objects.count(), 1)
        self.assertTrue(read_submitted_assessment(**self.director_scope, assessment_id=current.pk)["current"])

    def test_raw_unaudited_action_blocks_next_decision_and_policy_and_preserves_sequential_totals(self):
        assessment = self.assess()
        with transaction.atomic():
            first = self.decide_aid(assessment)
            second = self.decide_aid(assessment, bucket="mission", amount_cents=30000)
            policy = record_synthetic_aid_policy(user=self.fixture["director_a"], school_id=self.scope["school_id"],
                academic_year_id=self.scope["academic_year_id"], plan_id=self.plan.pk, action_id=uuid4(), expected_revision=1,
                version="fixture-policy-prospective-v2", policy_payload=self.payload)
            values = [{field.attname: getattr(row, field.attname) for field in row._meta.concrete_fields}
                      for row in (first, first.audit, second, second.audit, policy)]
            transaction.set_rollback(True)
        with transaction.atomic():
            self.raw_insert(SyntheticStudentAidDecision, values[0])
            for model, attempted in ((SyntheticStudentAidDecision, values[2]), (SyntheticAidPolicyRevision, values[4])):
                with self.subTest(model=model._meta.model_name):
                    with self.assertRaises(IntegrityError), transaction.atomic():
                        self.raw_insert(model, attempted)
            self.raw_insert(SyntheticStudentAidDecisionAudit, values[1])
            self.raw_insert(SyntheticStudentAidDecision, values[2])
            self.raw_insert(SyntheticStudentAidDecisionAudit, values[3])
        self.assertEqual(SyntheticStudentAidDecisionAudit.objects.get(pk=values[1]["id"]).metadata["school_allocated_cents"], 40000)
        self.assertEqual(SyntheticStudentAidDecisionAudit.objects.get(pk=values[3]["id"]).metadata["school_allocated_cents"], 70000)
        self.assertEqual(read_family_aid_decisions(**self.scope)["approved_total_cents"], 70000)

    def test_raw_decision_insert_enforces_caps_selection_and_current_policy(self):
        assessment = self.assess()
        values = self.prospective_decision(assessment)
        for changes in ({"amount_cents": 100001}, {"selection_id": uuid4()}, {"revision": 2}):
            with self.subTest(changes=tuple(changes)):
                inserted = False
                with self.assertRaises(IntegrityError):
                    with transaction.atomic():
                        self.raw_insert(SyntheticStudentAidDecision, values | changes)
                        inserted = True
                self.assertFalse(inserted, "Financial/source guards must refuse before the deferred audit check.")
        self.next_policy(self.payload)
        inserted = False
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self.raw_insert(SyntheticStudentAidDecision, values)
                inserted = True
        self.assertFalse(inserted, "A retired policy must fail at decision insertion.")
        self.assertFalse(SyntheticStudentAidDecision.objects.exists())


class GeographicCustomerLoginFixture(RestrictedPostgresLoginMixin, SubmittedAidFixtureMixin):
    durable_geographic = False

    def _store_geographic_tax_fixture(self, scope, draft, member_ids):
        pack = SubmittedAidTests._store_geographic_tax_fixture(self, scope, draft, member_ids)
        if self.durable_geographic:
            from jireh.schools.models import SyntheticFinancialScopeAdmission
            from .synthetic_tax_wage_documents import build_durable_tax_pack_admission

            admission = SyntheticFinancialScopeAdmission.objects.create(
                school_id=draft.school_id, household_id=draft.household_id, academic_year_id=draft.academic_year_id,
                evidence_sha256="a" * 64)
            build_durable_tax_pack_admission(admission=admission, application=draft, pack=pack).save()

    def setUp(self):
        self.setUpTestData()
        super().setUp()

    @contextmanager
    def actual_customer(self, key):
        from contextlib import ExitStack
        from jireh.runtime.restricted_config import RestrictedRuntimeConfig
        from .synthetic_document_views import _backend

        backend = _backend()
        config = RestrictedRuntimeConfig(surface="customer", runtime=None,
            origin="", rp_id="", other_origin="", migration_role=self.migration_role,
            journal_role=self.journal_role, fixture_scopes=() if self.durable_geographic else settings.JIREH_FINANCIAL_FIXTURE_SCOPES,
            durable_scope=self.durable_geographic,
            questionnaire_key=key)
        connection.close()
        with ExitStack() as stack:
            stack.enter_context(patch.dict(connection.settings_dict, {
                "USER": self.customer_role, "PASSWORD": self.customer_password}))
            values = {"JIREH_RESTRICTED_CONFIG": config}
            if self.durable_geographic:
                values.update(JIREH_FINANCIAL_FIXTURE_SCOPES=(), JIREH_SYNTHETIC_SUBMITTED_AID_FIXTURES={},
                              JIREH_SYNTHETIC_TAX_WAGE_PACK=None, JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE=False)
            stack.enter_context(self.settings(**values))
            # Replace only the hosted startup and storage adapters. The
            # existing SQL authority, receipt lookups and locks run unchanged.
            for target in ("jireh.runtime.restricted_admission.restricted_profile_requested",
                "jireh.runtime.customer_contributor_sessions.restricted_profile_requested",
                "jireh.financial_aid.synthetic_tax_wage_documents.restricted_profile_requested",
                "jireh.runtime.restricted_admission.restricted_profile_configured",
                "jireh.runtime.restricted_admission.restricted_profile_available",
                "jireh.runtime.restricted_transition_client.restricted_profile_configured"):
                stack.enter_context(patch(target, return_value=True))
            stack.enter_context(patch("jireh.runtime.restricted_storage.restricted_document_backend",
                return_value=backend))
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT current_user, session_user")
                    self.assertEqual(cursor.fetchone(), (self.customer_role, self.customer_role))
                yield
            finally:
                connection.close()

    @override_settings(JIREH_SYNTHETIC_GEOGRAPHIC_POLICY_ACCEPTANCE=True,
                       JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE=True)
    def exercise_geographic_journey(self):
        from django.db import DatabaseError
        from jireh.runtime import restricted_transition_client as transitions
        from .durable_geographic_admission import issue_geographic_assessment_admission
        from .submitted_aid import read_submitted_aid_fixture_choices
        from psycopg.errors import InsufficientPrivilege
        from jireh.runtime.customer_contributor_sessions import ContributorFixtureGrant
        from .models import SyntheticResidenceReview, SyntheticTaxWageReview
        from .submitted_aid import (preview_submitted_geographic_assessment, preview_submitted_geographic_need,
                                    record_submitted_residence_review)
        from .synthetic_final_submission import snapshot_evidence
        from .synthetic_tax_wage_documents import read_submitted_tax_wage_case
        from .synthetic_tax_wage_receipts import record_submitted_tax_wage_review

        def check(director_scope, submitted, residence_document, key):
            frozen = snapshot_evidence(submitted, key)
            policy = SyntheticAidPolicyRevision.objects.get(pk=frozen["geographic_context"]["policy"]["id"])
            family_scope = dict(user=submitted.actor_user, school_id=director_scope["school_id"],
                household_id=submitted.application.household_id, academic_year_id=director_scope["academic_year_id"])
            with self.actual_customer(key):
                first_residence = record_submitted_residence_review(**director_scope, action_id=uuid4(), source_version=1,
                    source_digest=submitted.review_digest, document_id=residence_document.pk, confirmed=True)
                case = read_submitted_tax_wage_case(**director_scope, source_version=1)
                receipt = record_submitted_tax_wage_review(**director_scope, source_version=1, action_id=uuid4(),
                    expected_review_digest=case.review_digest, confirmed=True)
                for private in (SyntheticResidenceReview, SyntheticTaxWageReview):
                    with self.assertRaises(DatabaseError) as denied, transaction.atomic():
                        private.objects.count()
                    self.assertIsInstance(denied.exception.__cause__, InsufficientPrivilege)
            self.use_fixture(replace(self.aid_fixture, fixture_id=uuid4(), household_id=family_scope["household_id"],
                application_id=director_scope["application_id"], submission_id=submitted.pk,
                policy_id=policy.pk, plan_id=policy.plan_id))

            def preview_and_record(args):
                action = uuid4()
                durable = self.durable_geographic
                admission = None
                if durable:
                    from jireh.schools.models import SyntheticFinancialScopeAdmission

                    admission = SyntheticFinancialScopeAdmission.objects.get(household_id=family_scope["household_id"])
                    with self.actual_customer(key):
                        self.assertEqual(read_submitted_aid_fixture_choices(**director_scope), [])
                        with self.assertRaisesRegex(SubmittedAidError, "assessment_admission_unavailable"):
                            preview_submitted_geographic_assessment(**args)
                    admitted = issue_geographic_assessment_admission(admission=admission, original=submitted,
                        policy=policy, fixture=self.aid_fixture, monetary_basis=args["monetary_basis"])
                    self.assert_durable_admission_boundary(admitted, args, key)
                with self.actual_customer(key):
                    need = preview_submitted_geographic_need(**args)
                    self.assertEqual((need.taxes_cents, need.unmet_tuition_cents), (240000, 1966400))
                    result = preview_submitted_geographic_assessment(**args)
                    self.assertTrue(result.result["ready"])
                    self.assertEqual(result.result["household_recommendation_cents"], 290000)
                    self.assertEqual(preview_submitted_geographic_assessment(**args).result, result.result)
                    for changed in ({"user": self.fixture["director_b"]}, {"user": family_scope["user"]},
                                    {"application_id": uuid4()}, {"academic_year_id": uuid4()}):
                        with self.subTest(changed=tuple(changed)), self.assertRaises((PermissionDenied, Http404)):
                            preview_submitted_geographic_assessment(**(args | changed))
                    for changed in ({"expected_source_version": 2}, {"expected_fixture_digest": "0" * 64}):
                        with self.subTest(changed=tuple(changed)), self.assertRaises(SubmittedAidError):
                            preview_submitted_geographic_assessment(**(args | changed))
                    self.assertFalse(SyntheticSubmittedAssessment.objects.filter(submission=submitted).exists())
                    with self.assertRaises(DatabaseError) as denied, transaction.atomic():
                        with connection.cursor() as cursor:
                            cursor.execute("INSERT INTO financial_aid_syntheticsubmittedassessment DEFAULT VALUES")
                    self.assertIsInstance(denied.exception.__cause__, InsufficientPrivilege)
                    with transaction.atomic():
                        rolled_back = record_submitted_assessment(**args, action_id=uuid4())
                        self.assertTrue(read_submitted_assessment(**director_scope, assessment_id=rolled_back.pk)["ready"])
                        transaction.set_rollback(True)
                    self.assertFalse(SyntheticSubmittedAssessment.objects.filter(submission=submitted).exists())
                    saved = record_submitted_assessment(**args, action_id=action)
                    self.assertEqual(record_submitted_assessment(**args, action_id=action).pk, saved.pk)
                    with self.assertRaisesRegex(SubmittedAidError, "action_conflict"):
                        record_submitted_assessment(**(args | {"expected_fixture_digest": "0" * 64}), action_id=action)
                    view = read_submitted_assessment(**director_scope, assessment_id=saved.pk)
                    self.assertTrue(view["current"])
                    self.assertEqual(view["totals"]["recommendation_cents"], 290000)
                    projection = read_director_aid_decisions(**director_scope)
                    self.assertTrue(projection["can_assess"])
                    if durable:
                        self.assertEqual(read_submitted_aid_fixture_choices(**director_scope)[0]["fixture_digest"],
                                         args["expected_fixture_digest"])
                        with self.assertRaises(PermissionDenied):
                            read_submitted_aid_fixture_choices(**(director_scope | {"user": family_scope["user"]}))
                        with self.assertRaises(DatabaseError) as denied, transaction.atomic():
                            with connection.cursor() as cursor:
                                cursor.execute("UPDATE financial_aid_syntheticgeographicassessmentadmission "
                                               "SET revoked_at=clock_timestamp()")
                        self.assertIsInstance(denied.exception.__cause__, InsufficientPrivilege)
                    else:
                        self.assertFalse(any(bucket["can_decide"] for student in projection["students"]
                                             for bucket in student["buckets"]))
                        with self.assertRaises(Http404):
                            record_student_bucket_decision(**director_scope, action_id=uuid4(), assessment_id=saved.pk,
                                selection_id=UUID(submitted.selection_ids[0]), bucket="need", expected_revision=0,
                                amount_cents=100, reason="Fictional decision remains held")
                    contributor = ContributorFixtureGrant(uuid4(), self.fixture["parent"].pk,
                        director_scope["school_id"], family_scope["household_id"], director_scope["academic_year_id"],
                        director_scope["application_id"], case.scope.filing_member_ids[1],
                        submitted.questionnaire_revision, timezone.now() + timedelta(hours=1))
                    if not durable:
                        with self.settings(JIREH_SYNTHETIC_CONTRIBUTOR_GRANTS=(contributor,)):
                            with self.assertRaisesRegex(SubmittedAidError, "geographic_reference_tax_evidence_unavailable"):
                                preview_submitted_geographic_assessment(**args)
                    with self.settings(JIREH_SYNTHETIC_GEOGRAPHIC_AWARD_ACCEPTANCE=not durable):
                        award_args = dict(director_scope, action_id=uuid4(), assessment_id=saved.pk,
                            selection_id=UUID(submitted.selection_ids[0]), bucket="need", expected_revision=0,
                            amount_cents=40000, reason="Fictional restricted reference-year award")
                        self.assertTrue(any(bucket["can_decide"] for student in
                            read_director_aid_decisions(**director_scope)["students"] for bucket in student["buckets"]))
                        with self.assertRaises(DatabaseError) as denied, transaction.atomic():
                            with connection.cursor() as cursor:
                                cursor.execute("INSERT INTO financial_aid_syntheticstudentaiddecision DEFAULT VALUES")
                        self.assertIsInstance(denied.exception.__cause__, InsufficientPrivilege)
                        if not durable:
                            with self.settings(JIREH_SYNTHETIC_CONTRIBUTOR_GRANTS=(contributor,)):
                                with self.assertRaises(SubmittedAidError):
                                    record_student_bucket_decision(**award_args)
                        with self.assertRaises((PermissionDenied, Http404)):
                            record_student_bucket_decision(**(award_args | {"user": self.fixture["director_b"]}))
                        with transaction.atomic():
                            temporary = record_student_bucket_decision(**award_args)
                            self.assertEqual(temporary.audit.metadata["school_allocated_cents"], 40000)
                            transaction.set_rollback(True)
                        self.assertFalse(SyntheticStudentAidDecision.objects.filter(submission=submitted).exists())
                        award = record_student_bucket_decision(**award_args)
                        self.assertEqual(record_student_bucket_decision(**award_args).pk, award.pk)
                        self.assertEqual(award.audit.metadata["school_allocated_cents"], 40000)
                        self.assertEqual(read_family_aid_decisions(**family_scope)["approved_total_cents"], 40000)
                        if durable:
                            with self.assertRaisesRegex(SubmittedAidError, "budget_exceeded"):
                                record_student_bucket_decision(**(award_args | {"action_id": uuid4(),
                                    "bucket": "mission", "amount_cents": 70000}))
                        with self.assertRaisesRegex(SubmittedAidError, "action_conflict"):
                            record_student_bucket_decision(**(award_args | {"amount_cents": 40001}))
                        with self.assertRaisesRegex(SubmittedAidError, "revision_changed"):
                            record_student_bucket_decision(**(award_args | {"action_id": uuid4()}))
                        with self.assertRaisesRegex(SubmittedAidError, "award_cap_exceeded"):
                            record_student_bucket_decision(**(award_args | {"action_id": uuid4(),
                                "expected_revision": 1, "amount_cents": 100000000}))
                grant = SchoolStaffAccess.objects.get(pk=saved.actor_grant_id)
                SchoolStaffAccess.objects.filter(pk=grant.pk).update(is_active=False)
                with self.actual_customer(key), self.assertRaises(PermissionDenied):
                    read_submitted_assessment(**director_scope, assessment_id=saved.pk)
                SchoolStaffAccess.objects.filter(pk=grant.pk).update(is_active=True)
                with self.actual_customer(key):
                    self.assertFalse(read_submitted_assessment(**director_scope, assessment_id=saved.pk)["current"])
                    with self.assertRaises(Http404):
                        preview_submitted_geographic_assessment(**args)
                self.assertEqual(SyntheticSubmittedAssessment.objects.filter(submission=submitted).count(), 1)
                self.assertEqual(SyntheticStudentAidDecision.objects.filter(submission=submitted).count(), 1)
                self.assertEqual(SyntheticStudentAidDecisionAudit.objects.filter(decision__submission=submitted).count(), 1)

                # A reviewed wage correction invalidates original evidence
                # receipts and the award's current assessment.
                from .submitted_aid import _effective, prepare_submitted_geographic_tax_basis
                from .submitted_geographic_policy import geographic_monetary_source_digest
                from .tax_wage_reconciliation import TaxWageReconciliationError

                self.fixture["director_a"].user_permissions.add(Permission.objects.get(
                    content_type__app_label="financial_aid", content_type__model="syntheticamendmentdecision",
                    codename="review_synthetic_submission_amendment"))
                with self.actual_customer(key), self.settings(JIREH_SYNTHETIC_GEOGRAPHIC_AWARD_ACCEPTANCE=not durable):
                    proposal, amendment = SubmittedAidTests._exercise_restricted_detailed_correction(
                        self, director_scope, submitted, residence_document, key)
                    self.assertEqual(amendment.applied_version, 2)
                    self.assertFalse(read_submitted_assessment(**director_scope, assessment_id=saved.pk)["current"])
                    self.assertEqual(read_family_aid_decisions(**family_scope)["approved_total_cents"], 40000)
                    with self.assertRaises(SubmittedAidError):
                        record_student_bucket_decision(**(award_args | {"action_id": uuid4(), "expected_revision": 1}))
                    with self.assertRaises(SubmittedAidError):
                        preview_submitted_geographic_assessment(**args)
                    with self.assertRaises(TaxWageReconciliationError):
                        read_submitted_tax_wage_case(**director_scope, source_version=1)
                    current_residence = record_submitted_residence_review(**director_scope, action_id=uuid4(),
                        source_version=2, source_digest=proposal.review_digest,
                        document_id=residence_document.pk, confirmed=True)
                    current_case = read_submitted_tax_wage_case(**director_scope, source_version=2)
                    with self.assertRaises(TaxWageReconciliationError):
                        record_submitted_tax_wage_review(**director_scope, source_version=2, action_id=uuid4(),
                            expected_review_digest=case.review_digest, confirmed=True)
                    current_tax = record_submitted_tax_wage_review(**director_scope, source_version=2, action_id=uuid4(),
                        expected_review_digest=current_case.review_digest, confirmed=True)
                    self.assertNotEqual(current_tax.receipt_id, receipt.receipt_id)
                    basis_args = dict(director_scope, source_version=2, policy_id=policy.pk,
                                      receipt_id=current_tax.receipt_id)
                    with self.assertRaises((SubmittedAidError, Http404)):
                        prepare_submitted_geographic_tax_basis(**(basis_args | {"receipt_id": receipt.receipt_id}))
                    basis = prepare_submitted_geographic_tax_basis(**basis_args)
                    self.assertEqual((basis.income_cents, basis.taxes[0].annual_cents), (8600100, 240000))
                    if durable:
                        self.assertEqual(read_submitted_aid_fixture_choices(**director_scope), [])
                # The approved 10% marginal contribution: +100 cents income
                # gives +10 cents contribution and -10 cents unmet tuition.
                now = timezone.now()
                state = _effective(submitted, key)
                fixture = replace(self.aid_fixture, fixture_id=uuid4(), fixture_revision=2, source_version=2,
                    context_source_id=uuid4(), context_source_revision=2, context_observed_at=now,
                    context_verified_at=now, students=tuple(replace(student, allocated_need_cents=983195,
                        buckets=tuple(replace(row, source_id=uuid4(), source_revision=2, bound_submission_version=2,
                            observed_at=now, verified_at=now) for row in student.buckets))
                        for student in self.aid_fixture.students))
                source_sha = geographic_monetary_source_digest(payload=policy.policy_payload, fixture=fixture,
                    evidence=state, plan=policy.plan.as_plan(), basis=basis,
                    residence_review_sha256=current_residence.evidence_authenticator)
                fixture = replace(fixture, students=tuple(replace(student, buckets=tuple(
                    replace(row, source_sha256=source_sha, document_ids=basis.document_ids)
                    if row.bucket == "need" else row for row in student.buckets)) for student in fixture.students))
                self.use_fixture(fixture)
                if durable:
                    corrected_admission = issue_geographic_assessment_admission(admission=admission, original=submitted,
                        policy=policy, fixture=fixture, monetary_basis=basis)
                corrected_args = args | {"expected_source_version": 2, "fixture_id": fixture.fixture_id,
                    "expected_fixture_revision": fixture.fixture_revision, "expected_fixture_digest": fixture_digest(fixture),
                    "monetary_basis": basis}
                with self.actual_customer(key), self.settings(JIREH_SYNTHETIC_GEOGRAPHIC_AWARD_ACCEPTANCE=not durable):
                    need = preview_submitted_geographic_need(**corrected_args)
                    self.assertEqual(need.unmet_tuition_cents, 1966390)
                    self.assertTrue(preview_submitted_geographic_assessment(**corrected_args).result["ready"])
                    self.assertTrue(read_director_aid_decisions(**director_scope)["can_assess"])
                    corrected = record_submitted_assessment(**corrected_args, action_id=uuid4())
                    self.assertEqual((corrected.source_version, corrected.source_decision_id), (2, amendment.pk))
                    self.assertTrue(read_submitted_assessment(**director_scope, assessment_id=corrected.pk)["current"])
                    journal_args = dict(assessment_id=corrected.pk, action_id=corrected.action_id,
                        actor_id=corrected.actor_user_id, submission_id=submitted.pk, expected_source_version=2,
                        policy_id=corrected.policy_id, fixture_id=corrected.fixture_id,
                        fixture_revision=corrected.fixture_revision, assessed_at=corrected.assessed_at,
                        valid_until=corrected.valid_until, evidence_ciphertext=bytes(corrected.evidence_ciphertext),
                        result_payload=corrected.result_payload, residence_receipt_id=current_residence.pk,
                        tax_receipt_id=current_tax.receipt_id, tax_confirmation_digest=current_case.review_digest)
                    invalid_calls = [{"residence_receipt_id": first_residence.pk}, {"tax_receipt_id": receipt.receipt_id},
                                     {"tax_confirmation_digest": case.review_digest}, {"expected_source_version": 1}]
                    if durable:
                        payload = {"fixture_sha256": corrected_admission.fixture_sha256,
                                   "result": corrected.result_payload}
                        journal_args["result_payload"] = payload
                        invalid_calls.extend((
                            {"result_payload": payload | {"fixture_sha256": "0" * 64}},
                            {"result_payload": payload | {"result": corrected.result_payload | {"ready": False}}},
                            {"fixture_id": uuid4()}, {"policy_id": uuid4()},
                        ))
                    for invalid in invalid_calls:
                        with self.subTest(invalid=invalid), self.assertRaises(IntegrityError), transaction.atomic():
                            transitions.geographic_assessment_append(**(journal_args | invalid))
                    adjustment = record_student_bucket_decision(**(award_args | {"action_id": uuid4(),
                        "assessment_id": corrected.pk, "expected_revision": 1, "amount_cents": 50000}))
                    self.assertEqual(adjustment.supersedes_id, award.pk)
                    self.assertEqual(adjustment.audit.metadata["school_allocated_cents"], 50000)
                    self.assertEqual(read_family_aid_decisions(**family_scope)["approved_total_cents"], 50000)
                if durable:
                    corrected_admission.revoked_at = timezone.now()
                    corrected_admission.save()
                    with self.actual_customer(key):
                        self.assertEqual(read_submitted_aid_fixture_choices(**director_scope), [])
                        released_view = read_submitted_assessment(**director_scope, assessment_id=corrected.pk)
                        self.assertFalse(released_view["current"])
                        self.assertTrue(released_view["ready"])
                        self.assertEqual(read_family_aid_decisions(**family_scope)["approved_total_cents"], 50000)
                        with self.assertRaises(SubmittedAidError):
                            record_student_bucket_decision(**(award_args | {"action_id": uuid4(),
                                "assessment_id": corrected.pk, "expected_revision": 2, "amount_cents": 50001}))
                        with self.assertRaisesRegex(IntegrityError, "Durable geographic award input unavailable"), transaction.atomic():
                            transitions.geographic_student_decide(decision_id=uuid4(), action_id=uuid4(),
                                actor_id=director_scope["user"].pk, submission_id=submitted.pk,
                                assessment_id=corrected.pk, selection_id=award_args["selection_id"], bucket="need",
                                expected_revision=2, amount_cents=50001, reason_ciphertext=b"x" * 29,
                                residence_authenticator=current_residence.evidence_authenticator,
                                tax_receipt_id=current_tax.receipt_id, tax_confirmation_digest=current_case.review_digest)
                        release = record_student_bucket_decision(**(award_args | {"action_id": uuid4(),
                            "assessment_id": corrected.pk, "expected_revision": 2, "amount_cents": 0}))
                        self.assertTrue(release.audit.metadata["release"])
                        self.assertEqual(release.audit.metadata["school_allocated_cents"], 0)
                self.assertEqual(SyntheticResidenceReview.objects.filter(submission=submitted).count(), 2)
                self.assertEqual(SyntheticTaxWageReview.objects.filter(submission=submitted).count(), 2)
                self.assertEqual(SyntheticSubmittedAssessment.objects.filter(submission=submitted).count(), 2)
                self.assertEqual(SyntheticStudentAidDecisionAudit.objects.filter(decision__submission=submitted).count(),
                                 3 if durable else 2)

            SubmittedAidTests._exercise_reference_tax_assessment(self, director_scope, family_scope, submitted,
                policy, key, receipt, preview_check=preview_and_record)

        SubmittedAidTests._exercise_detailed_submission(self, geographic=True, successor=True, typed_tax=True,
                                                        reference_tax=True, residence_login_check=check)


@skipUnless(connection.vendor == "postgresql", "Requires the actual restricted PostgreSQL customer login")
@override_settings(**_SETTINGS)
class DurableGeographicPublicationTests(GeographicCustomerLoginFixture, TransactionTestCase):
    from jireh.runtime.restricted_transition_contract import DURABLE_CUSTOMER_ROLE_PREFIX as customer_role_prefix

    durable_geographic = True

    def assert_durable_admission_boundary(self, admission, args, key):
        from importlib import import_module
        from django.apps import apps
        from django.db import DatabaseError
        from psycopg import sql
        from psycopg.errors import InsufficientPrivilege
        from .models import SyntheticGeographicAssessmentAdmission as Admission
        from .submitted_aid import preview_submitted_geographic_assessment, read_submitted_aid_fixture_choices

        def clone(**changes):
            fields = {f.attname: getattr(admission, f.attname) for f in Admission._meta.concrete_fields
                      if f.name not in {"id", "fixture_id", "created_at", "updated_at"}}
            return Admission(**(fields | {"fixture_id": uuid4()} | changes))

        for invalid in ({"scope_id": uuid4()}, {"policy_id": uuid4()}, {"plan_id": self.original.plan_id}):
            with self.subTest(invalid=tuple(invalid)), self.assertRaises(IntegrityError), transaction.atomic():
                Admission.objects.bulk_create([clone(**invalid)])
        ciphertext = bytes(admission.fixture_ciphertext)
        corrupt = clone(fixture_ciphertext=ciphertext[:-1] + bytes([ciphertext[-1] ^ 1]))
        Admission.objects.bulk_create([corrupt])
        scope = {name: args[name] for name in ("user", "school_id", "academic_year_id", "application_id")}
        with self.actual_customer(key):
            self.assertEqual(Admission.objects.get(pk=admission.pk).fixture_sha256, admission.fixture_sha256)
            self.assertEqual([choice["fixture_id"] for choice in read_submitted_aid_fixture_choices(**scope)],
                             [admission.fixture_id])
            with self.assertRaisesRegex(SubmittedAidError, "assessment_admission_unavailable"):
                preview_submitted_geographic_assessment(**(args | {"fixture_id": corrupt.fixture_id}))
            with patch("jireh.financial_aid.durable_geographic_admission.timezone.now",
                       return_value=admission.expires_at):
                self.assertEqual(read_submitted_aid_fixture_choices(**scope), [])
        table = sql.Identifier("public", Admission._meta.db_table)
        for role in (self.customer_role, self.journal_role, self.operator_role):
            with self.subTest(role=role), transaction.atomic(), connection.cursor() as cursor:
                cursor.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role)))
                if role == self.journal_role:
                    cursor.execute(sql.SQL("SELECT fixture_sha256 FROM {} WHERE fixture_id=%s").format(table),
                                   [admission.fixture_id])
                    self.assertEqual(cursor.fetchone(), (admission.fixture_sha256,))
                statements = ["INSERT INTO {} DEFAULT VALUES", "UPDATE {} SET revoked_at=clock_timestamp()",
                              "DELETE FROM {}"]
                if role != self.customer_role:
                    statements.append("SELECT fixture_ciphertext FROM {}")
                for query in statements:
                    with self.assertRaises(DatabaseError) as denied, transaction.atomic():
                        cursor.execute(sql.SQL(query).format(table))
                    self.assertIsInstance(denied.exception.__cause__, InsufficientPrivilege)

        migration = import_module("jireh.financial_aid.migrations.0039_durable_geographic_assessment")
        with (self.assertRaisesRegex(RuntimeError, "Retain durable geographic assessment admission history"),
              connection.schema_editor() as editor):
            migration.remove_guard(apps, editor)

    def test_customer_login_publishes_school_questions_only_inside_current_authority(self):
        from psycopg.errors import CheckViolation, InsufficientPrivilege
        from psycopg.types.json import Jsonb
        from jireh.schools.models import AcademicYear, SyntheticFinancialScopeAdmission
        from .models import SyntheticSchoolQuestionRevision
        from .submitted_aid import publish_school_questions
        from .school_question_versions import school_question_catalog_digest

        school, old_year, household = (self.fixture[k] for k in ("school_a", "year_a", "household_a"))
        year = AcademicYear.objects.create(school=school, name="Next fictional question year",
            start_date=old_year.start_date + timedelta(days=366), end_date=old_year.end_date + timedelta(days=366))
        actor = self.fixture["director_a"]
        scope = dict(user=actor, school_id=school.pk, academic_year_id=year.pk)
        item = {"question_key": "fictional-checklist", "label": "Include fictional checklist?",
                "answer_type": "boolean", "enum_options": None}
        payload = {"questions": [item]}
        identity, action = uuid4(), uuid4()
        sql = "SELECT public.jireh_restricted_question_publish_v1(%s,%s,%s,%s,%s,%s,%s)"
        args = (identity, action, actor.pk, school.pk, year.pk, 0, Jsonb(payload))
        with self.assertRaises(CheckViolation), self.customer_connection() as customer:
            customer.execute(sql, args)
        SyntheticFinancialScopeAdmission.objects.create(school=school, household=household, academic_year=year,
            evidence_sha256="a" * 64)
        with self.assertRaises(InsufficientPrivilege), self.customer_connection() as customer:
            customer.execute("INSERT INTO public.financial_aid_syntheticschoolquestionrevision DEFAULT VALUES")
        for invalid in (args[:2] + (self.fixture["director_b"].pk, *args[3:]),
                        args[:5] + (1, args[-1]), args[:-1] + (Jsonb({"questions": [item, item]}),),
                        args[:-1] + (Jsonb({"questions": [item | {"question_key": "fictional-checklist-version"}]}),),
                        args[:-1] + (Jsonb({"questions": [item | {"enum_options": ["A"]}]}),)):
            with self.assertRaises(CheckViolation), self.customer_connection() as customer:
                customer.execute(sql, invalid)
        with self.actual_customer(settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY):
            first = publish_school_questions(**scope, action_id=action, expected_revision=0, catalog_payload=payload)
            second = publish_school_questions(**scope, action_id=uuid4(), expected_revision=1,
                catalog_payload={"questions": [item | {"label": "Revised fictional checklist?"}]})
            self.assertEqual((first.revision, second.revision), (1, 2))
            self.assertEqual(first.catalog_sha256, school_question_catalog_digest(payload))
        with self.customer_connection() as customer:
            self.assertEqual(customer.execute(sql, (first.pk, *args[1:])).fetchone(), (first.pk,))
        with self.assertRaises(CheckViolation), self.customer_connection() as customer:
            customer.execute(sql, (first.pk, *args[1:-1], Jsonb({"questions": []})))
        with self.assertRaises(IntegrityError), transaction.atomic():
            SyntheticSchoolQuestionRevision.objects.filter(pk=first.pk).update(catalog_payload={"questions": []})
        self.assertEqual(SyntheticSchoolQuestionRevision.objects.filter(academic_year=year).count(), 2)
        target = {"question_key": "fictional-worksheet", "label": "Choose a worksheet", "answer_type": "enum",
                  "enum_options": ["A", "B"]}
        condition = {"question_key": item["question_key"], "equals": False}
        conditional = {"questions": [item, target | {"required_when": condition}]}
        for bad_condition in (None, {"question_key": "missing", "equals": False},
                              {"question_key": target["question_key"], "equals": "A"},
                              condition | {"equals": 0}, condition | {"equals": "false"},
                              condition | {"expression": "invalid"}):
            with self.subTest(condition=bad_condition), self.assertRaises(CheckViolation), self.customer_connection() as customer:
                customer.execute(sql, (uuid4(), uuid4(), actor.pk, school.pk, year.pk, 2,
                    Jsonb({"questions": [item, target | {"required_when": bad_condition}]})))
        with self.assertRaises(CheckViolation), self.customer_connection() as customer:
            customer.execute(sql, (uuid4(), uuid4(), actor.pk, school.pk, year.pk, 2,
                Jsonb({"questions": [item | {"required_when": {"question_key": target["question_key"], "equals": "A"}},
                                    target | {"required_when": condition}]})))
        with self.actual_customer(settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY):
            third = publish_school_questions(**scope, action_id=uuid4(), expected_revision=2, catalog_payload=conditional)
            self.assertEqual(third.catalog_sha256, school_question_catalog_digest(conditional))
            self.assertIs(third.as_definitions()[1].required_when.equals, False)
        self.assertEqual(SyntheticSchoolQuestionRevision.objects.filter(academic_year=year).count(), 3)

    def test_customer_login_publishes_annual_plans_only_inside_current_authority(self):
        from psycopg.errors import CheckViolation, InsufficientPrivilege
        from psycopg.types.json import Jsonb
        from jireh.schools.models import AcademicYear, SyntheticFinancialScopeAdmission
        from .school_plan_revisions import school_plan_payload
        from .submitted_aid import publish_school_plan

        school, old_year, household = (self.fixture[k] for k in ("school_a", "year_a", "household_a"))
        year = AcademicYear.objects.create(school=school, name="Next fictional year",
            start_date=old_year.start_date + timedelta(days=366), end_date=old_year.end_date + timedelta(days=366))
        actor = self.fixture["director_a"]
        scope = dict(user=actor, school_id=school.pk, academic_year_id=year.pk)
        plan = self.assessment_plan()
        payload = school_plan_payload(plan)
        first_action = uuid4()
        sql = "SELECT public.jireh_restricted_plan_publish_v1(%s,%s,%s,%s,%s,%s)"
        args = (first_action, actor.pk, school.pk, year.pk, 0, Jsonb(payload))
        with self.assertRaises(CheckViolation), self.customer_connection() as customer:
            customer.execute(sql, args)
        SyntheticFinancialScopeAdmission.objects.create(school=school, household=household, academic_year=year,
            evidence_sha256="a" * 64)
        with self.assertRaises(InsufficientPrivilege), self.customer_connection() as customer:
            customer.execute("INSERT INTO public.financial_aid_fictionalschoolplanrevision DEFAULT VALUES")
        for invalid in (args[:1] + (self.fixture["director_b"].pk, *args[2:]),
                        args[:4] + (1, args[-1]),
                        args[:-1] + (Jsonb(payload | {"annual_aid_budget_cents": "90000"}),),
                        args[:-1] + (Jsonb(payload | {"grade_bands": payload["grade_bands"] * 2}),)):
            with self.assertRaises(CheckViolation), self.customer_connection() as customer:
                customer.execute(sql, invalid)
        second_plan = replace(plan, annual_aid_budget_cents=plan.annual_aid_budget_cents + 100)
        with self.actual_customer(settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY):
            first = publish_school_plan(**scope, action_id=first_action, expected_revision=0, plan=plan)
            second = publish_school_plan(**scope, action_id=uuid4(), expected_revision=1, plan=second_plan)
            self.assertEqual((first.pk, first.revision, second.revision), (first_action, 1, 2))
        with self.customer_connection() as customer:
            self.assertEqual(customer.execute(sql, args).fetchone(), (first_action,))
        with self.assertRaises(CheckViolation), self.customer_connection() as customer:
            customer.execute(sql, args[:-1] + (Jsonb(school_plan_payload(second_plan)),))
        self.assertEqual(list(FictionalSchoolPlanRevision.objects.filter(academic_year=year)
            .order_by("revision").values_list("plan_payload", flat=True)), [payload, school_plan_payload(second_plan)])
        policy_sql = "SELECT public.jireh_restricted_policy_publish_v1(%s,%s,%s,%s,%s,%s,%s,%s,%s)"
        policy_args = (uuid4(), uuid4(), actor.pk, school.pk, year.pk, first.pk, 0,
                       "restricted-first-policy", Jsonb(self.payload))
        with self.assertRaises(CheckViolation), self.customer_connection() as customer:
            customer.execute(policy_sql, policy_args)
        with self.actual_customer(settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY):
            policy = record_synthetic_aid_policy(**scope, plan_id=second.pk, action_id=policy_args[1],
                expected_revision=0, version="restricted-first-policy", policy_payload=self.payload)
            self.assertEqual((policy.revision, policy.plan_id), (1, second.pk))
        self.assertEqual(SyntheticAidPolicyRevision.objects.filter(academic_year=year).count(), 1)

    def test_customer_login_geographic_assessment_and_award_with_durable_admission(self):
        self.exercise_geographic_journey()


@skipUnless(connection.vendor == "postgresql", "Requires the actual restricted PostgreSQL customer login")
@override_settings(**_SETTINGS)
class RestrictedPolicyPublicationTests(GeographicCustomerLoginFixture, TransactionTestCase):
    def test_customer_login_previews_and_records_geographic_assessment_from_scoped_receipts(self):
        self.exercise_geographic_journey()

    @override_settings(JIREH_SYNTHETIC_GEOGRAPHIC_POLICY_ACCEPTANCE=True)
    def test_customer_login_commits_reviewed_detailed_correction(self):
        from django.db import DatabaseError
        from psycopg.errors import InsufficientPrivilege
        from .models import SyntheticAmendmentProposal, SyntheticAmendmentDecision

        self.fixture["director_a"].user_permissions.add(Permission.objects.get(
            content_type__app_label="financial_aid", content_type__model="syntheticamendmentdecision",
            codename="review_synthetic_submission_amendment"))

        def check(director_scope, submitted, document, key):
            with self.actual_customer(key):
                for model in (SyntheticAmendmentProposal, SyntheticAmendmentDecision):
                    with self.assertRaises(DatabaseError) as denied, transaction.atomic():
                        with connection.cursor() as cursor:
                            cursor.execute("INSERT INTO " + connection.ops.quote_name(model._meta.db_table) + " DEFAULT VALUES")
                    self.assertIsInstance(denied.exception.__cause__, InsufficientPrivilege)
                SubmittedAidTests._exercise_restricted_detailed_correction(self, director_scope, submitted, document, key)
            self.assertEqual(SyntheticAmendmentProposal.objects.filter(submission=submitted).count(), 1)
            self.assertEqual(SyntheticAmendmentDecision.objects.filter(submission=submitted).count(), 1)

        SubmittedAidTests._exercise_detailed_submission(self, geographic=True, successor=True,
                                                        residence_login_check=check)

    def test_customer_login_publishes_detailed_and_geographic_revisions(self):
        from psycopg.errors import CheckViolation
        from psycopg.types.json import Jsonb

        sql = "SELECT public.jireh_restricted_policy_publish_v1(%s,%s,%s,%s,%s,%s,%s,%s,%s)"
        for revision, payload in enumerate((self.staged_detailed_payload(), self._geographic_policy_payload()), 2):
            identity, action = uuid4(), uuid4()
            args = (identity, action, self.fixture["director_a"].pk, self.scope["school_id"],
                    self.scope["academic_year_id"], self.plan.pk, revision - 1,
                    f"restricted-fictional-v{revision}", Jsonb(payload))
            with self.customer_connection() as customer:
                self.assertEqual(customer.execute("SELECT current_user, session_user").fetchone(),
                                 (self.customer_role, self.customer_role))
                self.assertEqual(customer.execute(sql, args).fetchone(), (identity,))
                self.assertEqual(customer.execute(sql, args).fetchone(), (identity,))
            row = SyntheticAidPolicyRevision.objects.get(pk=identity)
            self.assertEqual((row.revision, row.policy_payload, row.policy_sha256),
                             (revision, payload, policy_digest(payload)))
            with self.assertRaises(CheckViolation), self.customer_connection() as customer:
                customer.execute(sql, (uuid4(), uuid4(), *args[2:]))
        self.assertEqual(SyntheticAidPolicyRevision.objects.count(), 3)

    @override_settings(JIREH_SYNTHETIC_GEOGRAPHIC_POLICY_ACCEPTANCE=True)
    def test_customer_login_commits_detailed_geographic_submission(self):
        from psycopg import IntegrityError as DatabaseIntegrityError
        from psycopg.errors import CheckViolation, InsufficientPrivilege
        from .models import AidApplication, SyntheticFinalSubmission, SyntheticFinalSubmissionAudit
        from .synthetic_final_submission import submit_fictional_application

        def check(draft, submission_args):
            # Generate authentic encrypted evidence using the existing service,
            # then roll back its privileged transition before using the login.
            with transaction.atomic():
                prospective = submit_fictional_application(**submission_args)
                args = (prospective.pk, prospective.action_id, prospective.actor_user_id,
                        draft.pk, prospective.consent_id, prospective.settlement_id,
                        prospective.questionnaire_id, prospective.questionnaire_revision,
                        prospective.review_digest, prospective.plan_id,
                        bytes(prospective.evidence_ciphertext))
                transaction.set_rollback(True)

            def assert_unsubmitted():
                draft.refresh_from_db()
                self.assertEqual(draft.status, AidApplication.STATUS_DRAFT)
                self.assertFalse(SyntheticFinalSubmission.objects.filter(application=draft).exists())
                self.assertFalse(SyntheticFinalSubmissionAudit.objects.filter(submission__application=draft).exists())

            assert_unsubmitted()
            sql = "SELECT public.jireh_restricted_submit_v1(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
            for position, bad, error in (
                (2, self.fixture["director_b"].pk, CheckViolation),
                (5, uuid4(), DatabaseIntegrityError),
                (7, prospective.questionnaire_revision + 1, CheckViolation),
                (9, uuid4(), CheckViolation),
            ):
                invalid = list(args)
                invalid[position] = bad
                with self.subTest(position=position), self.assertRaises(error), self.customer_connection() as customer:
                    customer.execute(sql, invalid)
                assert_unsubmitted()
            with self.assertRaises(InsufficientPrivilege), self.customer_connection() as customer:
                customer.execute("INSERT INTO public.financial_aid_syntheticfinalsubmission DEFAULT VALUES")
            assert_unsubmitted()

            with self.customer_connection() as customer:
                self.assertEqual(customer.execute("SELECT current_user, session_user").fetchone(),
                                 (self.customer_role, self.customer_role))
                self.assertEqual(customer.execute(sql, args).fetchone(), (prospective.pk,))
            with self.customer_connection() as customer:
                self.assertEqual(customer.execute(sql, args).fetchone(), (prospective.pk,))
            with self.assertRaises(CheckViolation), self.customer_connection() as customer:
                customer.execute(sql, (*args[:-1], b"x" * 29))

            draft.refresh_from_db()
            self.assertEqual(draft.status, AidApplication.STATUS_SUBMITTED)
            saved = SyntheticFinalSubmission.objects.get(application=draft)
            self.assertEqual(saved.pk, prospective.pk)
            self.assertEqual(bytes(saved.evidence_ciphertext), args[-1])
            self.assertEqual(SyntheticFinalSubmissionAudit.objects.filter(submission=saved,
                actor_user_id=prospective.actor_user_id).count(), 1)
            return saved

        SubmittedAidTests._exercise_detailed_submission(self, geographic=True, successor=True,
                                                        submission_login_check=check)

    @override_settings(JIREH_SYNTHETIC_GEOGRAPHIC_POLICY_ACCEPTANCE=True)
    def test_customer_login_appends_corrected_residence_review_with_current_source(self):
        from django.db import DatabaseError
        from psycopg.errors import CheckViolation, InsufficientPrivilege
        from .models import SyntheticResidenceReview
        from .submitted_aid import (
            read_submitted_residence_document, read_submitted_residence_review, record_submitted_residence_review,
        )

        self.fixture["director_a"].user_permissions.add(Permission.objects.get(
            content_type__app_label="financial_aid", content_type__model="syntheticamendmentdecision",
            codename="review_synthetic_submission_amendment"))

        def check(director_scope, submitted, document, key):
            args = dict(director_scope, action_id=uuid4(), source_version=1,
                        source_digest=submitted.review_digest, document_id=document.pk, confirmed=True, key=key)
            with self.actual_customer(key):
                first = record_submitted_residence_review(**args)
                proposal, amendment = SubmittedAidTests._exercise_restricted_detailed_correction(
                    self, director_scope, submitted, document, key)
                self.assertEqual(amendment.applied_version, 2)
                self.assertIsNone(read_submitted_residence_review(**director_scope, source_version=2, key=key))
                with self.assertRaises(Http404):
                    read_submitted_residence_review(**director_scope, source_version=1, key=key)
                with self.assertRaises(SubmittedAidError):
                    record_submitted_residence_review(**args)
                current = args | {"source_version": 2, "source_digest": proposal.review_digest, "action_id": uuid4()}
                for change in ({"source_digest": submitted.review_digest}, {"document_id": uuid4()},
                               {"confirmed": False}, {"source_version": 3}):
                    with self.subTest(change=change), self.assertRaises(SubmittedAidError):
                        record_submitted_residence_review(**(current | change))
                self.assertEqual(sha256(read_submitted_residence_document(**director_scope, source_version=2,
                    document_id=document.pk, key=key)).hexdigest(), document.sha256)
                second = record_submitted_residence_review(**current)
                self.assertEqual(second.amendment_id, amendment.pk)
                self.assertEqual(second.source_digest, proposal.review_digest)
                self.assertEqual(record_submitted_residence_review(**current).pk, second.pk)
                self.assertEqual(read_submitted_residence_review(**director_scope, source_version=2, key=key).pk,
                                 second.pk)
                with self.assertRaises(DatabaseError) as denied, transaction.atomic():
                    SyntheticResidenceReview.objects.count()
                self.assertIsInstance(denied.exception.__cause__, InsufficientPrivilege)
            # Independently exercise the actual restricted SQL boundary, not
            # only the Python service's validation.
            read_sql = "SELECT public.jireh_restricted_residence_review_read_v1(%s,%s,%s)"
            append_sql = "SELECT public.jireh_restricted_residence_review_append_v1(%s,%s,%s,%s,%s,%s,%s,%s)"
            actor = director_scope["user"].pk
            raw_args = (second.pk, second.action_id, actor, submitted.pk, 2, document.pk,
                        second.source_digest, second.evidence_authenticator)
            with self.customer_connection() as customer:
                self.assertEqual(customer.execute(append_sql, raw_args).fetchone(), (second.pk,))
                row = customer.execute(read_sql, (actor, submitted.pk, 2)).fetchone()[0]["receipt"]
                self.assertEqual(row["amendment_id"], str(amendment.pk))
                self.assertEqual(row["source_digest"], proposal.review_digest)
            for position, bad in ((2, submitted.actor_user_id), (2, self.fixture["director_b"].pk),
                                  (4, 1), (4, 3), (5, uuid4()), (6, submitted.review_digest)):
                invalid = list(raw_args)
                invalid[position] = bad
                with self.subTest(position=position), self.assertRaises(CheckViolation), self.customer_connection() as customer:
                    customer.execute(append_sql, invalid)
            for version in (1, 3):
                with self.assertRaises(CheckViolation), self.customer_connection() as customer:
                    customer.execute(read_sql, (actor, submitted.pk, version))
            self.assertEqual(SyntheticResidenceReview.objects.filter(submission=submitted).count(), 2)
            stored = SyntheticResidenceReview.objects.get(pk=first.pk)
            self.assertEqual((stored.source_version, stored.amendment_id, stored.source_digest),
                             (1, None, submitted.review_digest))
            self.assertEqual(stored.evidence_authenticator, first.evidence_authenticator)

        SubmittedAidTests._exercise_detailed_submission(self, geographic=True, successor=True,
                                                        residence_login_check=check)

    @override_settings(JIREH_SYNTHETIC_GEOGRAPHIC_POLICY_ACCEPTANCE=True)
    def test_customer_login_appends_original_residence_review_only(self):
        from psycopg.errors import CheckViolation, InsufficientPrivilege
        from .models import SyntheticResidenceReview
        from .submitted_aid import _residence_authenticator, read_submitted_residence_review
        from .synthetic_document_views import RESIDENCE_FIXTURE_EFFECTIVE_ON, RESIDENCE_FIXTURE_METHOD

        def check(director_scope, submitted, document, key):
            reviewer = director_scope["user"]
            grant = SchoolStaffAccess.objects.get(user=reviewer, school_id=director_scope["school_id"],
                                                 role="AID_DIRECTOR", is_active=True)
            row = SyntheticResidenceReview(action_id=uuid4(), submission=submitted, document=document,
                reviewer=reviewer, reviewer_grant=grant, source_version=1, source_digest=submitted.review_digest,
                document_sha256=document.sha256, evidence_method=RESIDENCE_FIXTURE_METHOD,
                effective_on=RESIDENCE_FIXTURE_EFFECTIVE_ON)
            row.evidence_authenticator = _residence_authenticator(key, row)
            args = (row.pk, row.action_id, reviewer.pk, submitted.pk, 1, document.pk,
                    row.source_digest, row.evidence_authenticator)
            sql = "SELECT public.jireh_restricted_residence_review_append_v1(%s,%s,%s,%s,%s,%s,%s,%s)"
            table = "public.financial_aid_syntheticresidencereview"
            for position, bad in ((2, submitted.actor_user_id), (2, self.fixture["director_b"].pk),
                                  (4, 2), (5, uuid4()), (6, "0" * 64)):
                invalid = list(args)
                invalid[position] = bad
                with self.subTest(position=position), self.assertRaises(CheckViolation), self.customer_connection() as customer:
                    customer.execute(sql, invalid)
            read_sql = "SELECT public.jireh_restricted_residence_review_read_v1(%s,%s,%s)"
            read_args = (reviewer.pk, submitted.pk, 1)
            for invalid in ((submitted.actor_user_id, submitted.pk, 1),
                            (self.fixture["director_b"].pk, submitted.pk, 1), (reviewer.pk, submitted.pk, 2)):
                with self.assertRaises(CheckViolation), self.customer_connection() as customer:
                    customer.execute(read_sql, invalid)
            with self.customer_connection() as customer:
                self.assertEqual(customer.execute("SELECT current_user, session_user").fetchone(),
                                 (self.customer_role, self.customer_role))
                self.assertEqual(customer.execute(read_sql, read_args).fetchone(), ({"receipt": None},))
                self.assertEqual(customer.execute(sql, args).fetchone(), (row.pk,))
                self.assertEqual(customer.execute(sql, args).fetchone(), (row.pk,))
                receipt = customer.execute(read_sql, read_args).fetchone()[0]["receipt"]
                self.assertEqual(receipt["id"], str(row.pk))
                self.assertEqual(receipt["evidence_authenticator"], row.evidence_authenticator)
            with self.assertRaises(InsufficientPrivilege), self.customer_connection() as customer:
                customer.execute("SELECT id FROM " + table + " WHERE id=%s", (row.pk,))
            with self.assertRaises(CheckViolation), self.customer_connection() as customer:
                customer.execute(sql, (*args[:-1], "1" * 64))
            with self.assertRaises(InsufficientPrivilege), self.customer_connection() as customer:
                customer.execute("DELETE FROM " + table + " WHERE id=%s", (row.pk,))
            with self.assertRaises(InsufficientPrivilege), self.customer_connection() as customer:
                customer.execute("INSERT INTO " + table + " DEFAULT VALUES")
            saved = read_submitted_residence_review(**director_scope, source_version=1, key=key)
            self.assertEqual(saved.pk, row.pk)
            self.assertEqual(SyntheticResidenceReview.objects.filter(submission=submitted).count(), 1)
            with connection.cursor() as cursor:
                cursor.execute("SELECT has_any_column_privilege(%s,%s,'SELECT'), has_any_column_privilege(%s,%s,'SELECT'), "
                               "has_table_privilege(%s,%s,'INSERT')", [self.operator_role, table,
                               self.customer_role, table, self.customer_role, table])
                self.assertEqual(cursor.fetchone(), (False, False, False))

        SubmittedAidTests._exercise_detailed_submission(self, geographic=True, successor=True,
                                                        residence_login_check=check)
