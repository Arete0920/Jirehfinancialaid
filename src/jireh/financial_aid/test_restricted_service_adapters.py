"""Adapter orchestration checks; real restricted-role PostgreSQL proof is separate."""
from contextlib import ExitStack
from copy import deepcopy
from inspect import signature
import secrets
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

from django.conf import settings
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connection
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone

from jireh.financial_aid import submitted_aid, synthetic_amendments
from jireh.financial_aid.models import (
    AidApplication, FictionalIncomeEvidenceReview, FictionalNeedDecision, SyntheticAidPolicyRevision,
    SyntheticContributorEvidence, SyntheticResidenceReview, SyntheticTaxWageReview,
    SyntheticAmendmentDecision, SyntheticAmendmentProposal, SyntheticAmendmentReceipt,
    SyntheticFinalSubmission, SyntheticFinalSubmissionAudit, SyntheticStudentAidDecision,
    SyntheticStudentAidDecisionAudit, SyntheticSubmittedAssessment,
)
from jireh.financial_aid.submission_contract import USE_CONSENT_VERSION
from jireh.financial_aid.test_final_submission import FinalSubmissionFixture, _FINAL_SETTINGS
from jireh.financial_aid.test_submitted_aid import SubmittedAidFixtureMixin, _SETTINGS
from jireh.financial_aid.test_synthetic_amendments import AmendmentFixture, _AMENDMENT_SETTINGS
from jireh.runtime import restricted_transition_client as transitions
from jireh.runtime.restricted_admission import RestrictedReadiness
from jireh.runtime.restricted_config import RestrictedRuntimeConfig
from jireh.runtime.restricted_transition_client import RestrictedTransitionUnavailable
from jireh.schools import fictional_income_reviews, fictional_need_decisions, workspace_contributor_exception
from jireh.schools.models import FictionalContributorDecision, FictionalContributorException
from jireh.schools import test_saved_need_workspace as saved_need_fixture


class RestrictedGateway:
    """Simulate only wrapper writes; never substitute for PostgreSQL role proof.

    Every protected ORM save is forbidden. The simulated wrapper can only append
    the exact instance captured after real full_clean(), on the same connection.
    """
    operations = {
        "submit": SyntheticFinalSubmission,
        "residence_review_append": SyntheticResidenceReview,
        "tax_review_append": SyntheticTaxWageReview,
        "amend_collect": SyntheticAmendmentReceipt,
        "amend_propose": SyntheticAmendmentProposal,
        "amend_correct": SyntheticAmendmentReceipt,
        "amend_request_withdraw": SyntheticAmendmentReceipt,
        "amend_decide": SyntheticAmendmentDecision,
        "policy_publish": SyntheticAidPolicyRevision,
        "assessment_append": SyntheticSubmittedAssessment,
        "student_decide": SyntheticStudentAidDecision,
        "need_decide": FictionalNeedDecision,
        "income_review": FictionalIncomeEvidenceReview,
        "contributor_decide": FictionalContributorDecision,
    }

    def __init__(self, test, *, omit_audit=False, wrong_id=False, tamper=None, denied_authority=False):
        self.test = test
        self.omit_audit = omit_audit
        self.wrong_id = wrong_id
        self.tamper = tamper
        self.denied_authority = denied_authority
        self.validated = {}
        self.calls = []
        self.stack = ExitStack()

    def __enter__(self):
        from jireh.financial_aid.synthetic_document_views import _backend

        # Catalog/dependency readiness has separate acceptance tests. Preserve
        # this fixture's encrypted backend and key checks while simulating the
        # admitted customer boundary for service/wrapper orchestration only.
        backend = _backend()
        config = RestrictedRuntimeConfig(surface="customer", runtime=None,
            origin="", rp_id="", other_origin="", migration_role="", journal_role="",
            fixture_scopes=settings.JIREH_FINANCIAL_FIXTURE_SCOPES,
            questionnaire_key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
        self.stack.enter_context(override_settings(JIREH_RESTRICTED_CONFIG=config))
        self.stack.enter_context(patch("jireh.runtime.restricted_admission.restricted_profile_requested", return_value=True))
        self.stack.enter_context(patch("jireh.runtime.customer_contributor_sessions.restricted_profile_requested", return_value=True))
        self.stack.enter_context(patch("jireh.financial_aid.synthetic_tax_wage_documents.restricted_profile_requested", return_value=True))
        self.stack.enter_context(patch("jireh.runtime.restricted_admission.restricted_profile_configured", return_value=True))
        self.stack.enter_context(patch("jireh.runtime.restricted_admission.protected_transition_readiness",
            return_value=RestrictedReadiness(())))
        self.stack.enter_context(patch("jireh.runtime.restricted_storage.restricted_document_backend", return_value=backend))
        for model in set(self.operations.values()):
            original = model.full_clean

            def capture(row, *args, _model=model, _clean=original, **kwargs):
                _clean(row, *args, **kwargs)
                self.validated[_model] = row

            self.stack.enter_context(patch.object(model, "full_clean", capture))
            self.stack.enter_context(patch.object(model, "save", side_effect=AssertionError("Protected ORM save attempted")))
        self.stack.enter_context(patch.object(SyntheticStudentAidDecision, "_save_with_audit",
            side_effect=AssertionError("Protected ORM decision append attempted")))
        for name in self.operations:
            contract = signature(getattr(transitions, name))

            def append(*, _name=name, _contract=contract, **values):
                _contract.bind(**values)
                return self.append(_name, values)

            self.stack.enter_context(patch.object(transitions, name, side_effect=append))
        self.stack.enter_context(patch.object(transitions, "amend_revoke", side_effect=self.revoke))
        self.stack.enter_context(patch.object(transitions, "lock_authority", side_effect=self.lock))
        self.stack.enter_context(patch.object(transitions, "private_contributor_hold", side_effect=lambda *,
            actor_id, application_id: SyntheticContributorEvidence.objects.filter(application_id=application_id).exists()))
        self.stack.enter_context(patch.object(transitions, "residence_review_read", side_effect=self.residence_read))
        self.stack.enter_context(patch.object(transitions, "tax_review_read", side_effect=self.tax_read))
        for module, name in (
            (submitted_aid, "_permission"), (synthetic_amendments, "_permission"),
            (fictional_need_decisions, "decision_authorized"), (fictional_income_reviews, "decision_authorized"),
            (workspace_contributor_exception, "can_read_contributor_review"),
        ):
            original = getattr(module, name)

            def check(*args, _original=original, **kwargs):
                self.test.assertIs(kwargs.get("lock", False), False)
                return _original(*args, **kwargs)

            self.stack.enter_context(patch.object(module, name, side_effect=check))
        return self

    def __exit__(self, *args):
        return self.stack.__exit__(*args)

    def residence_read(self, *, actor_id, submission_id, source_version):
        self.test.assertTrue(connection.in_atomic_block)
        row = SyntheticResidenceReview._base_manager.filter(submission_id=submission_id, source_version=source_version).first()
        if row is None:
            return None
        from django.core.serializers.json import DjangoJSONEncoder
        import json

        return json.loads(json.dumps({field.attname: getattr(row, field.attname)
            for field in row._meta.concrete_fields}, cls=DjangoJSONEncoder))

    def tax_read(self, *, actor_id, submission_id, policy_id, confirmation_digest):
        self.test.assertTrue(connection.in_atomic_block)
        row = SyntheticTaxWageReview._base_manager.filter(reviewer_id=actor_id,
            submission_id=submission_id, policy_id=policy_id, confirmation_digest=confirmation_digest).first()
        self.calls.append(("tax_review_read", {"actor_id": actor_id, "submission_id": submission_id,
            "policy_id": policy_id, "confirmation_digest": confirmation_digest}))
        if row is None:
            return None
        wire = {field.attname: getattr(row, field.attname) for field in row._meta.concrete_fields}
        wire["review_ciphertext_hex"] = bytes(wire.pop("review_ciphertext")).hex()
        for name in ("id", "action_id", "submission_id", "policy_id", "reviewer_grant_id"):
            wire[name] = str(wire[name])
        for name in ("reviewed_at", "created_at", "updated_at"):
            wire[name] = wire[name].isoformat()
        return wire

    def lock(self, **values):
        self.test.assertTrue(connection.in_atomic_block)
        self.calls.append(("lock_authority", values))
        return not self.denied_authority

    def append(self, name, values):
        self.test.assertTrue(connection.in_atomic_block)
        model = self.operations[name]
        self.test.assertIn(model, self.validated, "SQL wrapper ran before full_clean")
        row = self.validated.pop(model)
        identity_key = {
            "submit": "snapshot_id", "residence_review_append": "review_id", "tax_review_append": "review_id",
            "amend_collect": "receipt_id", "amend_propose": "proposal_id",
            "amend_correct": "receipt_id", "amend_request_withdraw": "receipt_id", "amend_decide": "decision_id",
            "policy_publish": "policy_id", "assessment_append": "assessment_id", "student_decide": "decision_id",
            "need_decide": "decision_id", "income_review": "review_id", "contributor_decide": "decision_id",
        }[name]
        self.test.assertEqual(values[identity_key], row.pk)
        for field in ("action_id", "submission_id", "questionnaire_id", "questionnaire_revision", "review_digest",
                      "plan_id", "assessment_id", "selection_id", "bucket", "amount_cents", "need_cents",
                      "answers_ciphertext", "evidence_ciphertext", "reason_ciphertext", "result_payload",
                      "fixture_id", "fixture_revision", "assessed_at", "valid_until", "outcome",
                      "source_version", "document_id", "source_digest", "evidence_authenticator",
                      "confirmation_digest", "reviewed_at", "review_ciphertext"):
            if field in values and field != identity_key:
                self.test.assertEqual(values[field], getattr(row, field))
        if "actor_id" in values:
            actor = (row.collection.actor_user_id if name == "amend_propose" else row.created_by_id
                     if name == "policy_publish" else row.decided_by_id
                     if name == "contributor_decide" else row.reviewer_id
                     if name in ("residence_review_append", "tax_review_append") else row.actor_user_id)
            self.test.assertEqual(values["actor_id"], actor)
        self.calls.append((name, values))
        metadata = submitted_aid._decision_checks(row, settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY) if name == "student_decide" else None
        saved = model(**{field.attname: getattr(row, field.attname) for field in row._meta.concrete_fields
                         if field.name not in {"created_at", "updated_at"}})
        model.objects.bulk_create([saved])
        if name == "submit":
            if not self.omit_audit:
                SyntheticFinalSubmissionAudit.objects.bulk_create([
                    SyntheticFinalSubmissionAudit(submission=saved, actor_user_id=saved.actor_user_id)])
            AidApplication.objects.filter(pk=saved.application_id).update(status=AidApplication.STATUS_SUBMITTED,
                updated_at=timezone.now())
        if name == "student_decide" and not self.omit_audit:
            SyntheticStudentAidDecisionAudit.objects.bulk_create([
                SyntheticStudentAidDecisionAudit(decision=saved, actor_user_id=saved.actor_user_id,
                    action_id=saved.action_id, metadata=metadata)])
        if self.tamper:
            self.tamper(saved)
        return uuid4() if self.wrong_id else saved.pk

    def revoke(self, *, receipt_id, actor_id, expected_grant_epoch):
        self.test.assertTrue(connection.in_atomic_block)
        row = SyntheticAmendmentReceipt.objects.select_related("grant").get(pk=receipt_id)
        self.test.assertEqual((actor_id, expected_grant_epoch), (row.actor_user_id, row.grant.updated_at))
        now = timezone.now()
        SyntheticAmendmentReceipt.objects.filter(pk=receipt_id).update(withdrawn_at=now, updated_at=now)
        self.calls.append(("amend_revoke", {"receipt_id": receipt_id}))
        return receipt_id


@override_settings(**_SETTINGS)
class RestrictedServiceAdapterTests(SubmittedAidFixtureMixin, TestCase):
    def test_invalid_requested_profile_cannot_fall_back_to_ordinary_assessment_write(self):
        with patch("jireh.runtime.restricted_admission.restricted_profile_requested", return_value=True), \
                patch("jireh.runtime.restricted_admission.restricted_profile_configured", return_value=False):
            with self.assertRaises(RestrictedTransitionUnavailable):
                self.assess()

    def test_valid_claim_with_wrong_backend_cannot_fall_back_to_orm(self):
        with patch("jireh.runtime.restricted_admission.restricted_profile_requested", return_value=True), \
                patch("jireh.runtime.restricted_admission.restricted_profile_configured", return_value=True), \
                patch.object(transitions, "restricted_profile_configured", return_value=True), \
                patch.object(transitions, "connection", SimpleNamespace(
                    vendor="unsupported", alias="default", in_atomic_block=True)), \
                patch.object(SyntheticSubmittedAssessment, "save", side_effect=AssertionError("ORM fallback")):
            with self.assertRaises(RestrictedTransitionUnavailable):
                self.assess()
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())

    def test_policy_assessment_and_audited_decision_use_validated_sql_dispatch(self):
        with RestrictedGateway(self) as gateway:
            policy = self.next_policy(deepcopy(self.payload))
            action_id = uuid4()
            assessment = self.assess(action_id=action_id)
            self.assertEqual(self.assess(action_id=action_id).pk, assessment.pk)
            decision = self.decide_aid(assessment)
        self.assertEqual(policy.revision, 2)
        self.assertEqual(decision.audit.metadata["school_allocated_cents"], decision.amount_cents)
        operations = [name for name, values in gateway.calls if name != "lock_authority"]
        self.assertEqual(operations, ["policy_publish", "assessment_append", "student_decide"])
        self.assertTrue({"CONFIGURE_POLICY", "ASSESS_SUBMITTED", "DECIDE_STUDENT"}.issubset(
            {values["authority"] for name, values in gateway.calls if name == "lock_authority"}))

    def test_authority_lock_denial_prevents_assessment_and_orm_fallback(self):
        with RestrictedGateway(self, denied_authority=True) as gateway:
            with self.assertRaises(PermissionDenied):
                self.assess()
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())
        self.assertEqual([name for name, values in gateway.calls], ["lock_authority"])

    def test_bad_cipher_is_rejected_before_assessment_wrapper(self):
        with RestrictedGateway(self) as gateway, patch.object(submitted_aid, "_encrypt", return_value=b"x" * 64):
            with self.assertRaises((ValidationError, submitted_aid.SubmittedAidError)):
                self.assess()
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())
        self.assertNotIn("assessment_append", [name for name, values in gateway.calls])

    def test_wrong_identity_or_changed_saved_payload_rolls_back_assessment(self):
        for options in ({"wrong_id": True}, {"tamper": lambda row:
                SyntheticSubmittedAssessment.objects.filter(pk=row.pk).update(result_payload={})}):
            with self.subTest(options=tuple(options)), RestrictedGateway(self, **options):
                database_guard = connection.vendor == "postgresql" and "tamper" in options
                with self.assertRaises(IntegrityError if database_guard else RestrictedTransitionUnavailable) as raised:
                    self.assess()
                if database_guard:
                    self.assertEqual(raised.exception.__cause__.sqlstate, "23514")
                    self.assertIn("Submitted assessment evidence is immutable", str(raised.exception))
            self.assertFalse(SyntheticSubmittedAssessment.objects.exists())

    def test_missing_or_changed_audit_rolls_back_student_decision(self):
        assessment = self.assess()
        for options in ({"omit_audit": True}, {"tamper": lambda row:
                SyntheticStudentAidDecisionAudit.objects.filter(decision=row).update(metadata={})}):
            with self.subTest(options=tuple(options)), RestrictedGateway(self, **options):
                database_guard = connection.vendor == "postgresql" and "tamper" in options
                with self.assertRaises(IntegrityError if database_guard else RestrictedTransitionUnavailable) as raised:
                    self.decide_aid(assessment)
                if database_guard:
                    self.assertEqual(raised.exception.__cause__.sqlstate, "23514")
                    self.assertIn("Student aid decision audit is immutable", str(raised.exception))
            self.assertFalse(SyntheticStudentAidDecision.objects.exists())
            self.assertFalse(SyntheticStudentAidDecisionAudit.objects.exists())


@override_settings(**_FINAL_SETTINGS)
class RestrictedFinalAdapterTests(FinalSubmissionFixture, TestCase):
    def test_snapshot_audit_and_status_are_one_validated_wrapper_operation(self):
        self.event()
        with RestrictedGateway(self) as gateway:
            row = self.submit()
            retry = self.submit(action_id=row.action_id)
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.status, AidApplication.STATUS_SUBMITTED)
        self.assertEqual(row.pk, retry.pk)
        self.assertEqual(row.audit.actor_user_id, self.scope["user"].pk)
        self.assertEqual([name for name, values in gateway.calls], ["submit"])

    def test_missing_snapshot_audit_rolls_back_snapshot_and_application_state(self):
        self.event()
        with RestrictedGateway(self, omit_audit=True):
            database_guard = connection.vendor == "postgresql"
            with self.assertRaises(IntegrityError if database_guard else RestrictedTransitionUnavailable) as raised:
                self.submit()
            if database_guard:
                self.assertEqual(raised.exception.__cause__.sqlstate, "23514")
                self.assertIn("Submitted state requires snapshot and audit", str(raised.exception))
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.status, AidApplication.STATUS_DRAFT)
        self.assertFalse(SyntheticFinalSubmission.objects.exists())

    def test_invalid_profile_denies_even_an_existing_submission_retry(self):
        self.event()
        row = self.submit()
        with patch("jireh.runtime.restricted_admission.restricted_profile_requested", return_value=True), \
                patch("jireh.runtime.restricted_admission.restricted_profile_configured", return_value=False):
            with self.assertRaises(RestrictedTransitionUnavailable):
                self.submit(action_id=row.action_id)

    def test_contributor_route_preserves_scoped_authority_retry_and_conflict(self):
        director = self.fixture["director_a"]
        director.user_permissions.add(Permission.objects.get(content_type__app_label="schools",
            content_type__model="fictionalcontributorexception", codename="view_fictionalcontributorexception"))
        marker = FictionalContributorException.objects.create(application=self.draft, requested_by=self.scope["user"])

        def decide(outcome):
            request = RequestFactory().post("/", urlencode({"decision": outcome}),
                content_type="application/x-www-form-urlencoded")
            request.user = director
            request._dont_enforce_csrf_checks = True
            return workspace_contributor_exception.workspace_contributor_decision(request,
                self.scope["school_id"], self.scope["academic_year_id"], self.draft.pk, signed=True)

        with RestrictedGateway(self) as gateway:
            self.assertEqual(decide(FictionalContributorDecision.Outcome.CONTRIBUTOR_EXCEPTION).status_code, 302)
            self.assertEqual(decide(FictionalContributorDecision.Outcome.CONTRIBUTOR_EXCEPTION).status_code, 302)
            self.assertEqual(decide(FictionalContributorDecision.Outcome.ALTERNATE_EVIDENCE).status_code, 409)
        self.assertEqual(FictionalContributorDecision.objects.filter(marker=marker).count(), 1)
        self.assertEqual([name for name, values in gateway.calls if name != "lock_authority"], ["contributor_decide"])


@override_settings(**_AMENDMENT_SETTINGS)
class RestrictedAmendmentAdapterTests(AmendmentFixture, TestCase):
    def test_correction_and_reviewed_withdrawal_dispatch_without_protected_orm_writes(self):
        with RestrictedGateway(self) as gateway:
            collection = self.collect()
            proposal = self.propose(collection)
            request = self.request(proposal)
            decision = self.decide(request)
            self.assertEqual(self.decide(request, action_id=decision.action_id).pk, decision.pk)
            revoked = synthetic_amendments.withdraw_amendment_receipt(**self.scope, receipt_id=collection.pk)
            self.assertIsNotNone(revoked.withdrawn_at)
            withdrawal = self.withdrawal(expected_base_version=2)
            self.decide(withdrawal)
        state = synthetic_amendments.read_effective_family_submission(**self.scope)
        self.assertEqual((state["version"], state["withdrawn"]), (3, True))
        self.assertEqual([name for name, values in gateway.calls if name != "lock_authority"],
            ["amend_collect", "amend_propose", "amend_correct", "amend_decide", "amend_revoke",
             "amend_request_withdraw", "amend_decide"])

    def test_invalid_requested_profile_refuses_collection_write_and_existing_retry(self):
        collection = self.collect()
        with patch("jireh.runtime.restricted_admission.restricted_profile_requested", return_value=True), \
                patch("jireh.runtime.restricted_admission.restricted_profile_configured", return_value=False):
            for action_id in (uuid4(), collection.action_id):
                with self.subTest(retry=action_id == collection.action_id), self.assertRaises(RestrictedTransitionUnavailable):
                    self.collect(action_id=action_id)


@override_settings(
    ROOT_URLCONF="jireh.schools.customer_workspace_urls", JIREH_CUSTOMER_WORKSPACE_ACCEPTANCE=True,
    JIREH_SYNTHETIC_QUESTIONNAIRE_STORAGE=True, JIREH_SYNTHETIC_QUESTIONNAIRE_KEY=secrets.token_bytes(32),
    TEMPLATES=[{"BACKEND": "django.template.backends.django.DjangoTemplates", "DIRS": [], "APP_DIRS": True, "OPTIONS": {}}],
)
class RestrictedExistingReviewAdapterTests(TestCase):
    setUp = saved_need_fixture.SavedNeedWorkspaceTests.setUp
    save = saved_need_fixture.SavedNeedWorkspaceTests.save
    _prepare_current_review_and_receipt = saved_need_fixture.SavedNeedWorkspaceTests._prepare_current_review_and_receipt

    def test_income_review_uses_current_scope_and_sql_append_once(self):
        self.save(0, self.answers)
        values = dict(user=self.demo["director_a"], school_id=self.fixture.school_id,
            year_id=self.fixture.academic_year_id, application_id=self.draft.pk,
            questionnaire_revision=1, plan_revision=1, evidence_id=fictional_income_reviews.FICTIONAL_INCOME_EVIDENCE_ID)
        identifiers = (self.fixture.school_id, self.fixture.household_id, self.fixture.academic_year_id)
        with self.settings(JIREH_SAVED_NEED_FIXTURE=self.fixture, JIREH_FINANCIAL_FIXTURE_SCOPES=(identifiers,),
                JIREH_RESTRICTED_LEGACY_INCOME_REVIEW=True), RestrictedGateway(self) as gateway:
            fictional_income_reviews.record_income_evidence(**values)
            fictional_income_reviews.record_income_evidence(**values)
        self.assertEqual(FictionalIncomeEvidenceReview.objects.count(), 1)
        self.assertEqual([name for name, values in gateway.calls if name != "lock_authority"], ["income_review"])

    def test_existing_need_decision_keeps_validation_and_readback(self):
        from jireh.financial_aid.synthetic_application_review import read_fictional_application_review
        from jireh.financial_aid.synthetic_prepayment_handoff import record_prepayment_handoff

        self.save(0, self.answers)
        with self.settings(JIREH_SAVED_NEED_FIXTURE=self.fixture,
                JIREH_SYNTHETIC_APPLICATION_REVIEW=True, JIREH_SYNTHETIC_DOCUMENTS_ONLY=True):
            self._prepare_current_review_and_receipt(save=False)
            values = dict(user=self.demo["director_a"], school_id=self.fixture.school_id,
                year_id=self.fixture.academic_year_id, application_id=self.draft.pk,
                expected_revision=0, questionnaire_revision=1, plan_revision=1, amount_cents=250000)
            identifiers = tuple(self.scope[name] for name in ("school_id", "household_id", "academic_year_id"))
            with self.settings(**_FINAL_SETTINGS, JIREH_FINANCIAL_FIXTURE_SCOPES=(identifiers,)):
                review = read_fictional_application_review(**self.scope, key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
                handoff = record_prepayment_handoff(**self.scope, expected_digest=review["digest"],
                    notice_version="fictional-handoff-v1")
                values["handoff_id"] = handoff.pk
                with RestrictedGateway(self) as gateway:
                    row = fictional_need_decisions.record_fictional_need_decision(**values)
                    self.assertEqual(fictional_need_decisions.record_fictional_need_decision(**values).pk, row.pk)
        self.assertEqual((row.amount_cents, row.need_cents), (250000, 1395900))
        self.assertEqual(row.handoff_id, handoff.pk)
        self.assertIsNone(row.receipt_id)
        self.assertEqual([name for name, values in gateway.calls if name != "lock_authority"], ["need_decide"])
