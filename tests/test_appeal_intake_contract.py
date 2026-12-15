"""Pure AP-01 through AP-03 intake evidence tests; no database claims."""
from dataclasses import replace
import unittest
from uuid import UUID

from jireh.financial_aid.appeal_intake_contract import (
    AdmittedSupplement, AppealIntake, AppealIntakeError, CommunicatedDecision,
    DocumentReference, validate_appeal_intake,
)
from jireh.financial_aid.award_response_contract import AwardScope, Authority, DecisionEvidence, Role


def uid(value):
    return UUID(int=value)


class AppealIntakeContractTests(unittest.TestCase):
    def setUp(self):
        self.scope = AwardScope(uid(1), uid(2), uid(3), uid(4), uid(5))
        self.decision = DecisionEvidence(self.scope, uid(6), uid(7), uid(8), uid(9), uid(10),
                                         "need", 1, 1, None, 0, 12500, 11, uid(12), "a" * 64)
        self.target = CommunicatedDecision(self.decision, uid(13), "b" * 64)
        self.family = Authority(self.scope, Role.FAMILY, 14, uid(15), "c" * 64)
        self.document = DocumentReference(uid(16), 1, "d" * 64)
        self.request = AppealIntake(uid(17), uid(18), self.target, self.family,
                                   "Fictional employment circumstances changed.", (self.document,), True)
        self.admission = AdmittedSupplement(self.request.appeal_id, self.target, self.family,
                                            self.document, "e" * 64)
        self.inputs = dict(intake=self.request, current_target=self.target, current_authority=self.family,
                           admitted=(self.admission,), original_document_digests=frozenset(("f" * 64,)))

    def validate(self, **changes):
        return validate_appeal_intake(**(self.inputs | changes))

    def deny(self, **changes):
        with self.assertRaises(AppealIntakeError) as caught:
            self.validate(**changes)
        self.assertNotIn(str(self.scope.household_id), str(caught.exception))
        self.assertNotIn(self.request.rationale, str(caught.exception))

    def test_exact_intake_is_deterministic_and_does_not_authorize_financial_action(self):
        result = self.validate()
        self.assertEqual(result, self.validate())
        self.assertEqual((result.appeal_id, result.action_id), (self.request.appeal_id, self.request.action_id))
        self.assertRegex(result.intake_sha256, r"^[0-9a-f]{64}$")
        self.assertEqual(set(result.__dataclass_fields__), {"appeal_id", "action_id", "intake_sha256"})
        self.assertNotIn(self.request.rationale, repr(self.request))

    def test_communicated_zero_decision_is_supported_without_positive_offer(self):
        target = replace(self.target, decision=replace(self.decision, amount_cents=0))
        self.validate(intake=replace(self.request, target=target), current_target=target,
                      admitted=(replace(self.admission, target=target),))

    def test_uncommunicated_or_changed_decision_denied(self):
        self.deny(current_target=None)
        for decision in (replace(self.decision, selection_id=uid(99)),
                         replace(self.decision, decision_id=uid(99)),
                         replace(self.decision, amount_cents=123),
                         replace(self.decision, audit_sha256="0" * 64)):
            self.deny(current_target=replace(self.target, decision=decision))
        self.deny(current_target=replace(self.target, notice_sha256="0" * 64))
        self.deny(current_target=replace(self.target, communication_id=uid(99)))

    def test_cross_scope_authority_denied(self):
        for field in ("school_id", "academic_year_id", "household_id", "application_id", "submission_id"):
            with self.subTest(field=field):
                authority = replace(self.family, scope=replace(self.scope, **{field: uid(99)}))
                self.deny(intake=replace(self.request, authority=authority), current_authority=authority,
                          admitted=(replace(self.admission, authorized_for=authority),))

    def test_current_grant_actor_epoch_and_role_must_match(self):
        for authority in (None, replace(self.family, actor_id=99), replace(self.family, grant_id=uid(99)),
                          replace(self.family, grant_epoch_sha256="0" * 64)):
            self.deny(current_authority=authority)
        for authority in (replace(self.family, role=Role.DIRECTOR), replace(self.family, actor_id=11)):
            self.deny(intake=replace(self.request, authority=authority), current_authority=authority,
                      admitted=(replace(self.admission, authorized_for=authority),))

    def test_nonempty_rationale_and_explicit_confirmation_required(self):
        for rationale in (None, "", " \n\t", 123, "\ud800"):
            self.deny(intake=replace(self.request, rationale=rationale))
        for confirmed in (False, None, 1, "yes"):
            self.deny(intake=replace(self.request, confirmed=confirmed))

    def test_empty_and_unadmitted_documents_rejected(self):
        self.deny(intake=replace(self.request, documents=()), admitted=())
        self.deny(admitted=())
        self.deny(admitted=None)
        self.deny(admitted=(self.document,))

    def test_document_admission_cannot_be_transferred_to_another_appeal_or_actor(self):
        self.deny(admitted=(replace(self.admission, appeal_id=uid(99)),))
        self.deny(admitted=(replace(self.admission, authorized_for=replace(self.family, actor_id=99)),))
        self.deny(admitted=(replace(self.admission, target=replace(self.target, communication_id=uid(99))),))

    def test_document_id_version_digest_and_review_binding(self):
        for reference in (replace(self.document, document_id=uid(99)), replace(self.document, version=2),
                          replace(self.document, content_sha256="0" * 64)):
            self.deny(admitted=(replace(self.admission, document=reference),))
        for review in (None, "", "unreviewed", "A" * 64):
            self.deny(admitted=(replace(self.admission, review_sha256=review),))

    def test_old_content_rejected_even_with_new_id_or_version(self):
        self.deny(original_document_digests=frozenset((self.document.content_sha256,)))
        self.deny(original_document_digests=None)
        self.deny(original_document_digests=frozenset(("invalid",)))

    def test_duplicate_documents_or_content_denied(self):
        for duplicate in (self.document, replace(self.document, version=2, content_sha256="0" * 64),
                          replace(self.document, document_id=uid(99))):
            self.deny(intake=replace(self.request, documents=(self.document, duplicate)),
                      admitted=(self.admission, replace(self.admission, document=duplicate)))

    def test_extra_and_reordered_admissions_denied(self):
        second = replace(self.document, document_id=uid(99), content_sha256="0" * 64)
        extra = replace(self.admission, document=second)
        self.deny(admitted=(self.admission, extra))
        self.deny(intake=replace(self.request, documents=(self.document, second)),
                  admitted=(extra, self.admission))
        self.validate(intake=replace(self.request, documents=(self.document, second)),
                      admitted=(self.admission, extra))

    def test_invalid_identifiers_versions_and_hashes_rejected(self):
        for changes in ({"appeal_id": uid(0)}, {"action_id": "18"}):
            self.deny(intake=replace(self.request, **changes))
        for reference in (replace(self.document, document_id=uid(0)), replace(self.document, version=True),
                          replace(self.document, version=0), replace(self.document, content_sha256="x")):
            self.deny(intake=replace(self.request, documents=(reference,)),
                      admitted=(replace(self.admission, document=reference),))

    def test_receipt_digest_changes_with_rationale_action_review_or_inventory(self):
        digest = self.validate().intake_sha256
        for changes in (dict(intake=replace(self.request, rationale="Different fictional facts.")),
                        dict(intake=replace(self.request, action_id=uid(99))),
                        dict(admitted=(replace(self.admission, review_sha256="0" * 64),)),
                        dict(original_document_digests=frozenset(("0" * 64,)))):
            self.assertNotEqual(digest, self.validate(**changes).intake_sha256)


if __name__ == "__main__":
    unittest.main()
