"""Isolated E06 content-binding tests; no database or award authorization."""
from dataclasses import replace
import unittest
from uuid import UUID

from .director_award_preview import (
    DirectorAwardPreviewError, DirectorDecisionReadback, DirectorPreviewScope,
    DirectorStagedAward, build_director_award_preview, require_current_director_preview,
    verify_director_decision_readback,
)


def uid(n):
    return UUID(int=n)


class DirectorAwardPreviewTests(unittest.TestCase):
    def setUp(self):
        self.scope = DirectorPreviewScope(uid(1), uid(2), uid(3), 4, uid(5), uid(6),
                                          "a" * 64, uid(7), "b" * 64, 10000, 3000)
        self.first = DirectorStagedAward(uid(8), uid(9), uid(10), uid(11), "c" * 64, 1,
                                        uid(12), "need", 1, uid(13), 1000, 2000, "d" * 64)
        self.second = DirectorStagedAward(uid(14), uid(9), uid(10), uid(11), "c" * 64, 1,
                                         uid(12), "merit", 0, None, 0, 500, "e" * 64)

    def preview(self, *, scope=None, awards=None, buckets=("need", "merit")):
        return build_director_award_preview(scope=self.scope if scope is None else scope,
            buckets=buckets, awards=(self.first, self.second) if awards is None else awards)

    def readback(self, award, decision_id):
        s = self.scope
        return DirectorDecisionReadback(decision_id, award.action_id, s.school_id, s.academic_year_id,
            award.application_id, award.submission_id, award.assessment_id, award.source_version,
            award.selection_id, award.bucket, award.expected_revision + 1, award.previous_decision_id,
            award.previous_amount_cents, award.amount_cents, s.actor_id, s.actor_grant_id, s.policy_id)

    def require(self, saved, current, *, digest=None, confirm=True):
        return require_current_director_preview(saved=saved, current=current,
            expected_digest=saved.digest if digest is None else digest, confirm=confirm)

    def test_preview_is_deterministic_and_uses_deltas(self):
        a = self.preview()
        self.assertEqual(a, self.preview())
        self.assertEqual(a.projected_allocated_cents, 4500)
        self.assertEqual(len(a.digest), 64)
        self.assertEqual(self.require(a, self.preview()), a)
        self.assertNotEqual(a.digest, self.preview(awards=(self.second, self.first)).digest)

    def test_every_scope_change_invalidates_confirmation(self):
        a = self.preview()
        for changes in ({"session_id": uid(20)}, {"school_id": uid(20)}, {"academic_year_id": uid(20)},
                        {"actor_id": 20}, {"actor_grant_id": uid(20)}, {"policy_id": uid(20)},
                        {"policy_sha256": "f" * 64}, {"plan_id": uid(20)},
                        {"allocation_sha256": "f" * 64}, {"budget_cents": 11000},
                        {"allocated_cents": 3100}):
            with self.subTest(changes=changes), self.assertRaisesRegex(DirectorAwardPreviewError, "preview_changed"):
                self.require(a, self.preview(scope=replace(self.scope, **changes)))

    def test_staged_identity_and_reason_changes_invalidate_confirmation(self):
        a = self.preview()
        for changes in ({"action_id": uid(20)}, {"application_id": uid(20)}, {"submission_id": uid(20)},
                        {"assessment_id": uid(20)}, {"assessment_evidence_sha256": "f" * 64},
                        {"source_version": 2}, {"selection_id": uid(20)}, {"expected_revision": 2},
                        {"previous_decision_id": uid(20)}, {"previous_amount_cents": 1100},
                        {"amount_cents": 2100}, {"reason_ciphertext_sha256": "f" * 64}):
            with self.subTest(changes=changes), self.assertRaisesRegex(DirectorAwardPreviewError, "preview_changed"):
                self.require(a, self.preview(awards=(replace(self.first, **changes), self.second)))

    def test_confirmation_and_corrupted_preview_fail(self):
        a = self.preview()
        for confirm in (False, None, 1, "true"):
            with self.subTest(confirm=confirm), self.assertRaisesRegex(DirectorAwardPreviewError, "confirmation_required"):
                self.require(a, a, confirm=confirm)
        with self.assertRaisesRegex(DirectorAwardPreviewError, "preview_changed"):
            self.require(a, a, digest="0" * 64)
        with self.assertRaisesRegex(DirectorAwardPreviewError, "preview_invalid"):
            self.require(replace(a, projected_allocated_cents=1), a)

    def test_duplicate_slots_or_actions_fail(self):
        for second in (replace(self.first, action_id=uid(20)),
                       replace(self.second, action_id=self.first.action_id),
                       replace(self.second, expected_revision=1, previous_decision_id=self.first.previous_decision_id)):
            with self.subTest(), self.assertRaisesRegex(DirectorAwardPreviewError, "duplicate_award"):
                self.preview(awards=(self.first, second))

    def test_predecessor_scope_and_money_inputs_fail_closed(self):
        for first in (replace(self.first, previous_decision_id=None), replace(self.first, amount_cents=True),
                      replace(self.first, amount_cents=-1), replace(self.first, amount_cents=1 << 63),
                      replace(self.first, source_version=0), replace(self.first, action_id=uid(0)),
                      replace(self.first, assessment_evidence_sha256="A" * 64),
                      replace(self.first, previous_amount_cents=4000),
                      replace(self.first, expected_revision=0)):
            with self.subTest(), self.assertRaises(DirectorAwardPreviewError):
                self.preview(awards=(first,))
        for buckets in ((), ("need", "need"), ("unknown",), ["need"], ("merit",)):
            with self.subTest(), self.assertRaises(DirectorAwardPreviewError):
                self.preview(buckets=buckets)

    def test_zero_cycle_and_zero_release_remain_distinct(self):
        empty = self.preview(awards=())
        release = self.preview(awards=(replace(self.first, amount_cents=0),))
        self.assertEqual(empty.projected_allocated_cents, 3000)
        self.assertEqual(release.projected_allocated_cents, 2000)
        self.assertNotEqual(empty.digest, release.digest)
        self.assertEqual(verify_director_decision_readback(preview=empty, decisions=()), ())

    def test_over_budget_preview_is_not_an_authorization(self):
        a = self.preview(awards=(replace(self.first, amount_cents=12000),))
        self.assertGreater(a.projected_allocated_cents, a.scope.budget_cents)

    def test_readback_returns_ordered_historical_identities(self):
        a = self.preview()
        one, two = self.readback(self.first, uid(30)), self.readback(self.second, uid(31))
        self.assertEqual(verify_director_decision_readback(preview=a, decisions=(two, one)), (uid(30), uid(31)))
        for records in ((one,), (one, one), (one, replace(two, decision_id=one.decision_id)),
                        (one, replace(two, action_id=uid(40))), (one, replace(two, amount_cents=600)),
                        (one, replace(two, revision=2)), (one, replace(two, school_id=uid(40))),
                        (one, replace(two, actor_grant_id=uid(40))), (one, replace(two, policy_id=uid(40))),
                        (one, replace(two, source_version=2)), (one, replace(two, amount_cents=True))):
            with self.subTest(), self.assertRaises(DirectorAwardPreviewError):
                verify_director_decision_readback(preview=a, decisions=records)

    def test_actor_identity_matches_integer_django_primary_keys(self):
        for actor in (uid(4), True, 0, "4"):
            with self.subTest(actor=actor), self.assertRaises(DirectorAwardPreviewError):
                self.preview(scope=replace(self.scope, actor_id=actor))
        a = self.preview()
        one, two = self.readback(self.first, uid(30)), self.readback(self.second, uid(31))
        with self.assertRaises(DirectorAwardPreviewError):
            verify_director_decision_readback(preview=a, decisions=(replace(one, actor_id=True), two))

    def test_diagnostics_do_not_contain_financial_values(self):
        with self.assertRaises(DirectorAwardPreviewError) as error:
            self.preview(awards=(replace(self.first, amount_cents=-123456789),))
        self.assertNotIn("123456789", str(error.exception))
