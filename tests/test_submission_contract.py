"""Pure synthetic tests only: no database, real family or live submission."""

import unittest
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta
from uuid import UUID

from jireh.financial_aid.fees import quote_application_submission_fee

from jireh.financial_aid.submission_contract import (
    ACCURACY_SHA256, ACCURACY_VERSION, USE_CONSENT_SHA256, USE_CONSENT_VERSION,
    ApplicationState, ConsentPurpose, OfflineConsentRecord, OfflineReviewEvidence,
    OfflineReviewScope, OfflineSubmittedSnapshot, validate_collection_consent,
    SubmissionContractError,
    OfflinePaymentReconciliation,
    validate_submission_intent,
)


SCHOOL = UUID("11111111-1111-4111-8111-111111111111")
HOUSEHOLD = UUID("22222222-2222-4222-8222-222222222222")
YEAR = UUID("33333333-3333-4333-8333-333333333333")
APPLICATION = UUID("44444444-4444-4444-8444-444444444444")
RECEIPT = UUID("55555555-5555-4555-8555-555555555555")
OBLIGATION = quote_application_submission_fee(
    application_id=APPLICATION, school_id=SCHOOL,
    household_id=HOUSEHOLD, academic_year_id=YEAR,
)


REVIEW_DIGEST = "a" * 64
OTHER_DIGEST = "b" * 64
NOW = datetime(2026, 11, 28, 19, 0, tzinfo=UTC)
SCOPE = OfflineReviewScope(APPLICATION, SCHOOL, HOUSEHOLD, YEAR, 1)
COLLECTION = OfflineConsentRecord(
    SCOPE, ConsentPurpose.COLLECTION, USE_CONSENT_VERSION, USE_CONSENT_SHA256,
    None, True, NOW - timedelta(minutes=10),
)
REAFFIRMATION = OfflineConsentRecord(
    SCOPE, ConsentPurpose.REVIEW_USE, USE_CONSENT_VERSION, USE_CONSENT_SHA256,
    REVIEW_DIGEST, True, NOW - timedelta(minutes=1),
)
ATTESTATION = OfflineConsentRecord(
    SCOPE, ConsentPurpose.REVIEW_ACCURACY, ACCURACY_VERSION, ACCURACY_SHA256,
    REVIEW_DIGEST, True, NOW - timedelta(minutes=1),
)
REVIEW = OfflineReviewEvidence(SCOPE, REVIEW_DIGEST, COLLECTION, REAFFIRMATION, ATTESTATION, NOW, True, True)
PRIOR = OfflineSubmittedSnapshot(SCOPE, REVIEW_DIGEST, RECEIPT)


def reconciled_fee(**changes):
    payment = OfflinePaymentReconciliation(
        application_id=APPLICATION,
        school_id=SCHOOL,
        household_id=HOUSEHOLD,
        academic_year_id=YEAR,
        obligation_key=OBLIGATION.obligation_key,
        amount_cents=5_500,
        currency="USD",
        receipt_id=RECEIPT,
        terminal_success=True,
        source_authenticated=True,
        durably_reconciled=True,
        originating_review_digest=REVIEW_DIGEST,
        attempt_is_current=True,
    )
    return replace(payment, **changes)


VALID = {
    "current_state": "DRAFT",
    "accuracy_attested": True,
    "consent_version": USE_CONSENT_VERSION,
    "disclosure_is_approved": True,
    "questionnaire_is_complete": True,
    "authorized_household_scope": True,
    "fee_obligation": OBLIGATION,
    "payment_reconciliation": reconciled_fee(),
    "review_evidence": REVIEW,
}


class SubmissionContractTests(unittest.TestCase):
    def test_pending_payment_proposal_pins_review_without_mutating_state(self):
        from jireh.financial_aid.submission_contract import validate_pending_payment_intent

        inputs = {key: value for key, value in VALID.items() if key not in ("payment_reconciliation", "review_evidence")}
        inputs.update(handoff_id=RECEIPT, review_revision=7, handoff_is_current=True)
        intent = validate_pending_payment_intent(**inputs)
        self.assertEqual((intent.handoff_id, intent.review_revision), (RECEIPT, 7))
        self.assertEqual(intent.fee_obligation, OBLIGATION)
        self.assertEqual(intent.consent_version, VALID["consent_version"])
        self.assertNotIn(str(RECEIPT), repr(intent))

    def test_pending_payment_proposal_denies_stale_or_unauthorized_facts(self):
        from jireh.financial_aid.submission_contract import validate_pending_payment_intent

        inputs = {key: value for key, value in VALID.items() if key not in ("payment_reconciliation", "review_evidence")}
        inputs.update(handoff_id=RECEIPT, review_revision=7, handoff_is_current=True)
        for changed, error in (
            ({"current_state": "SUBMITTED"}, "submission_state_invalid"),
            ({"authorized_household_scope": False}, "submission_access_denied"),
            ({"questionnaire_is_complete": False}, "submission_incomplete"),
            ({"disclosure_is_approved": False}, "submission_disclosure_not_approved"),
            ({"handoff_is_current": 1}, "submission_handoff_required"),
            ({"handoff_is_current": False}, "submission_handoff_required"),
            ({"handoff_id": UUID(int=0)}, "submission_handoff_required"),
            ({"review_revision": True}, "submission_handoff_required"),
            ({"fee_obligation": replace(OBLIGATION, amount_cents=0)}, "submission_fee_obligation_invalid"),
        ):
            with self.subTest(fields=tuple(changed)), self.assertRaisesRegex(SubmissionContractError, error):
                validate_pending_payment_intent(**(inputs | changed))

    def test_only_draft_to_submitted_intent_and_explicit_retry(self):
        first = validate_submission_intent(**VALID)
        self.assertIs(first.desired_state, ApplicationState.SUBMITTED)
        self.assertEqual(first.consent_version, USE_CONSENT_VERSION)
        self.assertFalse(first.is_retry)
        retry = validate_submission_intent(**(VALID | {"current_state": "SUBMITTED", "prior_submission": PRIOR}))
        self.assertIs(retry.desired_state, ApplicationState.SUBMITTED)
        self.assertTrue(retry.is_retry)
        with self.assertRaises(FrozenInstanceError):
            first.consent_version = "altered"
        self.assertNotIn(USE_CONSENT_VERSION, repr(first))

    def test_missing_or_other_lifecycle_states_fail_closed(self):
        for state in (None, "", "draft", "submitted", "REOPENED", "WITHDRAWN", "APPROVED", 1, True, {}, []):
            with self.subTest(state=state):
                self.assert_error("submission_state_invalid", current_state=state)

    def test_attestation_is_explicit_true_only(self):
        for value in (None, False, 1, "true", "yes", {}, []):
            with self.subTest(value=value):
                self.assert_error("submission_attestation_required", accuracy_attested=value)

    def test_disclosure_and_version_are_trusted_and_required(self):
        for value in (None, False, 1, "true", [], {}):
            self.assert_error("submission_disclosure_not_approved", disclosure_is_approved=value)
        for version in (None, "", " ", " v1", "v1 ", True, 1, [], {}, "x" * 65):
            with self.subTest(version=version):
                self.assert_error("submission_consent_version_invalid", consent_version=version)

    def test_authorization_and_completeness_fail_closed(self):
        for value in (None, False, 1, "yes", [], {}):
            self.assert_error("submission_access_denied", authorized_household_scope=value)
            self.assert_error("submission_incomplete", questionnaire_is_complete=value)

    def test_error_does_not_disclose_any_financial_or_personal_inputs(self):
        secret = "SYNTHETIC_PRIVATE_STUDENT_NAME"
        with self.assertRaises(SubmissionContractError) as cm:
            validate_submission_intent(**(VALID | {"consent_version": secret + " "}))
        self.assertEqual(str(cm.exception), "submission_consent_version_invalid")
        self.assertNotIn(secret, str(cm.exception))


    def test_missing_or_untrusted_offline_payment_never_submits(self):
        for value in (
            None, False, True, "paid", {"paid": True}, {}, [],
            reconciled_fee(terminal_success=False),
            reconciled_fee(source_authenticated=False),
            reconciled_fee(durably_reconciled=False),
            reconciled_fee(receipt_id=UUID(int=0)),
            reconciled_fee(receipt_id="payment-ref"),
        ):
            with self.subTest(value_type=type(value).__name__), self.assertRaisesRegex(
                SubmissionContractError, "^submission_payment_unreconciled$"
            ):
                validate_submission_intent(**(VALID | {"payment_reconciliation": value}))

    def test_fee_must_match_canonical_application_obligation(self):
        for obligation in (
            None, {}, True, replace(OBLIGATION, amount_cents=0),
            replace(OBLIGATION, currency="EUR"),
            replace(OBLIGATION, obligation_key="wrong"),
            replace(OBLIGATION, household_id=UUID(int=0)),
        ):
            with self.subTest(obligation=str(type(obligation))), self.assertRaisesRegex(
                SubmissionContractError, "^submission_fee_obligation_invalid$"
            ):
                validate_submission_intent(**(VALID | {"fee_obligation": obligation}))

    def test_payment_must_match_exact_case_scope(self):
        for changed in (
            {"application_id": UUID("66666666-6666-4666-8666-666666666666")},
            {"school_id": UUID("66666666-6666-4666-8666-666666666666")},
            {"household_id": UUID("66666666-6666-4666-8666-666666666666")},
            {"academic_year_id": UUID("66666666-6666-4666-8666-666666666666")},
            {"obligation_key": "jireh:forged"},
        ):
            with self.subTest(changed=list(changed)), self.assertRaisesRegex(
                SubmissionContractError, "^submission_payment_scope_mismatch$"
            ):
                validate_submission_intent(
                    **(VALID | {"payment_reconciliation": reconciled_fee(**changed)})
                )

    def test_amount_currency_and_bool_types_fail_closed(self):
        for value in (None, False, 5_499, 5_501, "5500", 5500.0):
            with self.subTest(amount=value), self.assertRaisesRegex(
                SubmissionContractError, "^submission_payment_amount_mismatch$"
            ):
                validate_submission_intent(
                    **(VALID | {"payment_reconciliation": reconciled_fee(amount_cents=value)})
                )
        for value in (None, 1, "EUR", "usd"):
            with self.subTest(currency=value), self.assertRaisesRegex(
                SubmissionContractError, "^submission_payment_currency_mismatch$"
            ):
                validate_submission_intent(
                    **(VALID | {"payment_reconciliation": reconciled_fee(currency=value)})
                )
        for key in ("terminal_success", "source_authenticated", "durably_reconciled"):
            for value in (1, "true", None):
                with self.subTest(key=key, value=value), self.assertRaisesRegex(
                    SubmissionContractError, "^submission_payment_unreconciled$"
                ):
                    validate_submission_intent(
                        **(VALID | {"payment_reconciliation": reconciled_fee(**{key: value})})
                    )

    def test_submitted_retry_requires_same_reconciled_obligation(self):
        result = validate_submission_intent(
            **(VALID | {"current_state": "SUBMITTED", "prior_submission": PRIOR})
        )
        self.assertTrue(result.is_retry)
        self.assertIs(result.desired_state, ApplicationState.SUBMITTED)
        with self.assertRaisesRegex(
            SubmissionContractError, "^submission_payment_unreconciled$"
        ):
            validate_submission_intent(
                **(VALID | {
                    "current_state": "SUBMITTED",
                    "payment_reconciliation": reconciled_fee(durably_reconciled=False),
                })
            )

    def test_reconciliation_is_only_offline_evidence_never_provider_approval(self):
        result = validate_submission_intent(**VALID)
        self.assertFalse(result.is_retry)
        self.assertNotIn(str(RECEIPT), repr(result))
        self.assertNotIn("5500", repr(result))
        with self.assertRaises(FrozenInstanceError):
            VALID["payment_reconciliation"].terminal_success = False

    def test_collection_requires_current_approved_affirmative_consent(self):
        inputs = dict(scope=SCOPE, record=COLLECTION, observed_at=NOW, disclosure_is_approved=True)
        self.assertIsNone(validate_collection_consent(**inputs))
        for changes, error in (
            ({"disclosure_is_approved": False}, "submission_disclosure_not_approved"),
            ({"scope": replace(SCOPE, actor_user_id=True)}, "submission_consent_evidence_invalid"),
            ({"scope": replace(SCOPE, household_id=YEAR)}, "submission_consent_evidence_invalid"),
            ({"record": None}, "submission_consent_evidence_invalid"),
            ({"record": replace(COLLECTION, affirmed=1)}, "submission_consent_evidence_invalid"),
            ({"record": replace(COLLECTION, withdrawn_at=NOW)}, "submission_consent_evidence_invalid"),
            ({"record": replace(COLLECTION, recorded_at=NOW + timedelta(seconds=1))}, "submission_consent_evidence_invalid"),
            ({"record": replace(COLLECTION, review_digest=REVIEW_DIGEST)}, "submission_review_changed"),
        ):
            with self.subTest(fields=tuple(changes)), self.assertRaisesRegex(SubmissionContractError, error):
                validate_collection_consent(**(inputs | changes))

    def test_distinct_review_clauses_cannot_be_substituted(self):
        for field, record in (("collection", COLLECTION), ("reaffirmation", REAFFIRMATION), ("attestation", ATTESTATION)):
            for changes in (
                {"affirmed": False}, {"affirmed": 1}, {"withdrawn_at": NOW},
                {"clause_version": "old"}, {"clause_sha256": OTHER_DIGEST},
                {"purpose": "REVIEW_USE"}, {"scope": replace(SCOPE, actor_user_id=2)},
                {"recorded_at": NOW.replace(tzinfo=None)}, {"recorded_at": NOW + timedelta(seconds=1)},
            ):
                with self.subTest(field=field, changes=tuple(changes)):
                    self.assert_error("submission_consent_evidence_invalid", review_evidence=replace(
                        REVIEW, **{field: replace(record, **changes)},
                    ))
        self.assert_error("submission_consent_evidence_invalid", review_evidence=replace(REVIEW, attestation=REAFFIRMATION))
        self.assert_error("submission_consent_version_invalid", consent_version="old-version")

    def test_current_review_and_explicit_action_are_required(self):
        self.assertEqual(validate_submission_intent(**VALID).review_digest, REVIEW_DIGEST)
        for changes, error in (
            ({"current_digest": OTHER_DIGEST}, "submission_review_changed"),
            ({"current_digest": None}, "submission_review_evidence_required"),
            ({"intake_open": False}, "submission_window_closed"),
            ({"intake_open": 1}, "submission_window_closed"),
            ({"submission_requested": False}, "submission_action_required"),
            ({"submission_requested": 1}, "submission_action_required"),
            ({"scope": replace(SCOPE, school_id=HOUSEHOLD)}, "submission_review_scope_mismatch"),
            ({"scope": replace(SCOPE, academic_year_id=HOUSEHOLD)}, "submission_review_scope_mismatch"),
            ({"scope": replace(SCOPE, application_id=HOUSEHOLD)}, "submission_review_scope_mismatch"),
            ({"attestation": replace(ATTESTATION, recorded_at=COLLECTION.recorded_at - timedelta(seconds=1))}, "submission_consent_evidence_invalid"),
            ({"observed_at": NOW.replace(tzinfo=None)}, "submission_review_evidence_required"),
        ):
            with self.subTest(fields=tuple(changes)):
                self.assert_error(error, review_evidence=replace(REVIEW, **changes))
        self.assert_error("submission_review_evidence_required", review_evidence=None)

    def test_stale_or_invalidated_payment_needs_exact_review_reconciliation(self):
        for changes in (
            {"attempt_is_current": False}, {"originating_review_digest": OTHER_DIGEST},
            {"attempt_is_current": False, "authorized_reconciliation_id": RECEIPT},
            {"attempt_is_current": False, "reconciled_review_digest": REVIEW_DIGEST},
            {"attempt_is_current": False, "authorized_reconciliation_id": RECEIPT, "reconciled_review_digest": OTHER_DIGEST},
        ):
            with self.subTest(fields=tuple(changes)):
                self.assert_error("submission_payment_exception_review_required", payment_reconciliation=reconciled_fee(**changes))
        for changes in ({"attempt_is_current": 1}, {"originating_review_digest": "bad"}):
            self.assert_error("submission_payment_review_required", payment_reconciliation=reconciled_fee(**changes))
        reconciled = reconciled_fee(attempt_is_current=False, originating_review_digest=OTHER_DIGEST,
                                    authorized_reconciliation_id=YEAR, reconciled_review_digest=REVIEW_DIGEST)
        result = validate_submission_intent(**(VALID | {"payment_reconciliation": reconciled}))
        self.assertEqual(result.receipt_id, RECEIPT)
        self.assert_error("submission_payment_unreconciled", payment_reconciliation=replace(reconciled, terminal_success=False))

    def test_retry_requires_original_snapshot_and_receipt(self):
        self.assert_error("submission_prior_snapshot_conflict", prior_submission=PRIOR)
        for prior in (None, replace(PRIOR, scope=replace(SCOPE, actor_user_id=2)),
                      replace(PRIOR, review_digest=OTHER_DIGEST), replace(PRIOR, receipt_id=YEAR)):
            with self.subTest(prior_type=type(prior).__name__):
                self.assert_error("submission_prior_snapshot_conflict", current_state="SUBMITTED", prior_submission=prior)
        self.assert_error("submission_prior_snapshot_conflict", current_state="SUBMITTED", prior_submission=PRIOR,
                          payment_reconciliation=reconciled_fee(receipt_id=YEAR))
        self.assertTrue(validate_submission_intent(**(VALID | {"current_state": "SUBMITTED", "prior_submission": PRIOR})).is_retry)

    def test_review_evidence_is_immutable_and_non_repr(self):
        for evidence in (SCOPE, COLLECTION, REAFFIRMATION, ATTESTATION, REVIEW, PRIOR):
            self.assertNotIn(str(APPLICATION), repr(evidence))
            self.assertNotIn(REVIEW_DIGEST, repr(evidence))
        with self.assertRaises(FrozenInstanceError):
            REVIEW.intake_open = False


    def assert_error(self, error, **overrides):
        with self.assertRaises(SubmissionContractError) as cm:
            validate_submission_intent(**(VALID | overrides))
        self.assertEqual(str(cm.exception), error)


if __name__ == "__main__":
    unittest.main()
