from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest import TestCase, main
from uuid import UUID
from jireh.financial_aid.fees import quote_application_submission_fee
from jireh.financial_aid.submission_contract import (
    OfflineReviewScope, OfflineSubmittedSnapshot, OfflineConsentRecord,
    OfflineReviewEvidence, OfflinePaymentReconciliation, ConsentPurpose,
    SubmissionContractError, USE_CONSENT_VERSION, USE_CONSENT_SHA256,
    ACCURACY_VERSION, ACCURACY_SHA256, validate_submission_intent,
)

SCOPE = OfflineReviewScope(*(UUID(int=i) for i in range(1, 5)), 1)
RECEIPT = UUID(int=5)
DIGEST = 'a' * 64
SNAPSHOT = OfflineSubmittedSnapshot(SCOPE, DIGEST, RECEIPT)
FEE = quote_application_submission_fee(application_id=SCOPE.application_id,
                                       school_id=SCOPE.school_id, household_id=SCOPE.household_id,
                                       academic_year_id=SCOPE.academic_year_id)
NOW = datetime(2026, 11, 28, 19, tzinfo=UTC)
COLLECTION = OfflineConsentRecord(SCOPE, ConsentPurpose.COLLECTION, USE_CONSENT_VERSION, USE_CONSENT_SHA256,
                                  None, True, NOW - timedelta(minutes=10))
USE = OfflineConsentRecord(SCOPE, ConsentPurpose.REVIEW_USE, USE_CONSENT_VERSION, USE_CONSENT_SHA256,
                           DIGEST, True, NOW - timedelta(minutes=1))
ACCURACY = OfflineConsentRecord(SCOPE, ConsentPurpose.REVIEW_ACCURACY, ACCURACY_VERSION, ACCURACY_SHA256,
                                DIGEST, True, NOW - timedelta(minutes=1))
REVIEW = OfflineReviewEvidence(SCOPE, DIGEST, COLLECTION, USE, ACCURACY, NOW, True, True)
PAYMENT = OfflinePaymentReconciliation(SCOPE.application_id, SCOPE.school_id, SCOPE.household_id,
                                      SCOPE.academic_year_id, FEE.obligation_key, 5500, 'USD', RECEIPT,
                                      True, True, True, DIGEST, True)
INPUTS = dict(current_state='DRAFT', accuracy_attested=True, consent_version=USE_CONSENT_VERSION,
              disclosure_is_approved=True, questionnaire_is_complete=True, authorized_household_scope=True,
              fee_obligation=FEE, payment_reconciliation=PAYMENT, review_evidence=REVIEW)

class HistoricalReadback(TestCase):
    def test_reproduce_current_submission_path_refuses_closed_intake(self):
        with self.assertRaisesRegex(SubmissionContractError, '^submission_window_closed$'):
            validate_submission_intent(**(INPUTS | dict(current_state='SUBMITTED', prior_submission=SNAPSHOT,
                                                        review_evidence=replace(REVIEW, intake_open=False))))

    def test_new_submission_still_requires_open_window_and_explicit_action(self):
        for changes, code in ((dict(intake_open=False), 'submission_window_closed'),
                              (dict(submission_requested=False), 'submission_action_required')):
            with self.subTest(changes=changes), self.assertRaisesRegex(SubmissionContractError, '^'+code+'$'):
                validate_submission_intent(**(INPUTS | dict(review_evidence=replace(REVIEW, **changes))))

    def test_readback_returns_immutable_original_without_new_submission_or_payment(self):
        from jireh.financial_aid.submission_contract import read_historical_submission
        result = read_historical_submission(current_state='SUBMITTED', scope=SCOPE,
                                            authorized_household_scope=True, prior_submission=SNAPSHOT)
        self.assertIs(result, SNAPSHOT)
        self.assertEqual(result.receipt_id, RECEIPT)
        self.assertEqual(result.review_digest, DIGEST)

    def test_readback_denies_revocation_and_invalid_authorization_flags(self):
        from jireh.financial_aid.submission_contract import read_historical_submission
        for flag in (False, None, 1, 'yes'):
            with self.subTest(flag=flag), self.assertRaisesRegex(SubmissionContractError, '^submission_access_denied$'):
                read_historical_submission(current_state='SUBMITTED', scope=SCOPE,
                                           authorized_household_scope=flag, prior_submission=SNAPSHOT)

    def test_readback_denies_wrong_scope(self):
        from jireh.financial_aid.submission_contract import read_historical_submission
        for field in ('school_id', 'household_id', 'application_id', 'academic_year_id', 'actor_user_id'):
            wrong = replace(SCOPE, **{field: 2 if field == 'actor_user_id' else UUID(int=9)})
            with self.subTest(field=field), self.assertRaisesRegex(SubmissionContractError, '^submission_prior_snapshot_conflict$'):
                read_historical_submission(current_state='SUBMITTED', scope=wrong,
                                           authorized_household_scope=True, prior_submission=SNAPSHOT)

    def test_readback_requires_real_snapshot_shape_and_submitted_state(self):
        from jireh.financial_aid.submission_contract import read_historical_submission
        for invalid in (None, {}, replace(SNAPSHOT, review_digest='bad'), replace(SNAPSHOT, receipt_id=UUID(int=0))):
            with self.subTest(invalid=type(invalid).__name__), self.assertRaisesRegex(SubmissionContractError, '^submission_prior_snapshot_conflict$'):
                read_historical_submission(current_state='SUBMITTED', scope=SCOPE,
                                           authorized_household_scope=True, prior_submission=invalid)
        with self.assertRaisesRegex(SubmissionContractError, '^submission_state_invalid$'):
            read_historical_submission(current_state='DRAFT', scope=SCOPE,
                                       authorized_household_scope=True, prior_submission=SNAPSHOT)

if __name__ == '__main__':
    main(verbosity=2)
