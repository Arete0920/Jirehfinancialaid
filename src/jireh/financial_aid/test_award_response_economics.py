"""SQLite transaction diagnostics with a fixture ledger, not Django acceptance."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import sqlite3
from threading import Barrier
import unittest
from uuid import UUID

from . import test_award_response_db as fixture
from .award_response_contract import Action, AwardResponseError, Role, Status
from .award_response_db import DECISION_TABLE, HEAD_TABLE
from .award_response_economics import _LedgerReceipt, _transition

uid = fixture.uid


class _FixtureLedger:
    def __init__(self, db, prior, *, corrupt=None):
        self.db, self.prior, self.corrupt = db, prior, corrupt

    def receipt(self, decision_id):
        if decision_id == self.prior.decision_id:
            return _LedgerReceipt(self.prior, "original", 12500, False)
        row = self.db.execute("SELECT action_id,reason,allocated FROM fixture_economic_audit WHERE id=?",
                              (decision_id.hex,)).fetchone()
        if row is None:
            raise AwardResponseError("fixture_missing_audit")
        decision = replace(self.prior, decision_id=decision_id, action_id=UUID(row[0]), revision=2,
            supersedes_id=self.prior.decision_id, previous_amount_cents=12500, amount_cents=0, audit_sha256="e" * 64)
        if self.corrupt == "successor":
            decision = replace(decision, bucket="merit")
        return _LedgerReceipt(decision, row[1], row[2], True)

    def inventory(self):
        return {UUID(row[0]): row[1] for row in self.db.execute(f"SELECT d.id,d.amount_cents FROM {DECISION_TABLE} d "
            f"WHERE NOT EXISTS(SELECT 1 FROM {DECISION_TABLE} n WHERE n.supersedes_id=d.id)")}

    def action_exists(self, action_id):
        return action_id == self.prior.action_id or self.db.execute(
            "SELECT 1 FROM fixture_economic_audit WHERE action_id=?", (action_id.hex,)).fetchone() is not None

    def write_zero(self, offer, action_id, reason):
        self.db.execute(f"INSERT INTO {DECISION_TABLE} VALUES (?,?,?,?)", (uid(90).hex,
            offer.decision.scope.submission_id.hex, 0, offer.decision.decision_id.hex))
        if self.corrupt == "inventory":
            self.db.execute(f"UPDATE {DECISION_TABLE} SET amount_cents=1 WHERE id=?", (uid(91).hex,))
        total = sum(self.inventory().values()) + (1 if self.corrupt == "audit" else 0)
        self.db.execute("INSERT INTO fixture_economic_audit VALUES (?,?,?,?)", (uid(90).hex, action_id.hex, reason, total))
        return uid(90)


class AwardResponseEconomicsTests(unittest.TestCase):
    connect = fixture.AwardResponseDatabaseTests.connect
    event = fixture.AwardResponseDatabaseTests.event
    record = fixture.AwardResponseDatabaseTests.record
    read = fixture.AwardResponseDatabaseTests.read
    counts = fixture.AwardResponseDatabaseTests.counts

    def setUp(self):
        fixture.AwardResponseDatabaseTests.setUp(self)
        self.db.execute("CREATE TABLE fixture_economic_audit (id TEXT PRIMARY KEY, action_id TEXT UNIQUE, "
                        "reason TEXT NOT NULL, allocated INTEGER NOT NULL)")
        with self.db:
            self.db.execute(f"INSERT INTO {DECISION_TABLE} VALUES (?,?,?,NULL)", (uid(91).hex, uid(5).hex, 50000))
        self.record(self.publish)

    def release(self, *, db=None, corrupt=None, **changes):
        db = self.db if db is None else db
        args = dict(identity=self.identity, action_id=uid(103), action=Action.RELEASE, revision=3,
            authority=self.director, offer_sha256=self.offer.digest(), confirmed=True,
            reason="Authorized fictional release", key=self.key, lock=False,
            ledger=_FixtureLedger(db, self.decision, corrupt=corrupt))
        with db:
            db.execute("BEGIN IMMEDIATE")
            return _transition(fixture.Cursor(db), **(args | changes))

    def assert_unreleased(self):
        self.assertEqual(self.counts(), (1, 1, 2, 2))
        self.assertEqual(self.db.execute("SELECT count(*) FROM fixture_economic_audit").fetchone()[0], 0)
        self.assertEqual(_FixtureLedger(self.db, self.decision).inventory(), {uid(6): 12500, uid(91): 50000})
        self.assertEqual(self.read().readback.state.reserved_cents, 12500)

    def test_decline_then_release_reconciles_full_inventory(self):
        self.record(self.decline)
        self.assert_unreleased()
        state, replay = self.release()
        self.assertFalse(replay)
        self.assertEqual((state.reserved_cents, state.accepted_cents, state.release_required), (0, 0, False))
        self.assertEqual(self.counts(), (1, 1, 3, 3))
        proof = self.read().readback.events[-1].release
        self.assertEqual((proof.allocated_before_cents, proof.allocated_after_cents), (62500, 50000))
        self.assertEqual(proof.decision.supersedes_id, self.decision.decision_id)

    def test_accepted_reversal(self):
        self.record(self.accept)
        state, _ = self.release(action=Action.REVERSE)
        self.assertEqual((state.status, state.reserved_cents, state.accepted_cents), (Status.REVERSED, 0, 0))

    def test_offered_reversal(self):
        state, _ = self.release(action=Action.REVERSE, revision=2)
        self.assertEqual(state.status, Status.REVERSED)
        self.assertEqual(self.counts(), (1, 1, 2, 3))

    def test_exact_retry_does_not_write_again(self):
        self.record(self.decline)
        state, _ = self.release()
        before = self.db.total_changes
        self.assertEqual(self.release(), (state, True))
        self.assertEqual(self.db.total_changes, before)
        for change in (dict(reason="Different reason"), dict(revision=2),
                       dict(authority=replace(self.director, grant_epoch_sha256="f" * 64))):
            with self.assertRaises(AwardResponseError):
                self.release(**change)

    def test_invalid_role_status_confirmation_and_action_conflict(self):
        self.record(self.decline)
        for change in (dict(authority=replace(self.director, role=Role.FAMILY)), dict(confirmed=False),
                       dict(action=Action.REVERSE), dict(action_id=self.decision.action_id),
                       dict(action_id=self.decline.action_id), dict(offer_sha256="f" * 64)):
            with self.assertRaises(AwardResponseError):
                self.release(**change)
        self.assert_unreleased()

    def test_invalid_successor_or_inventory_or_audit_rolls_back(self):
        self.record(self.decline)
        for corrupt in ("successor", "inventory", "audit"):
            with self.subTest(corrupt=corrupt), self.assertRaises(AwardResponseError):
                self.release(corrupt=corrupt)
            self.assert_unreleased()

    def test_journal_head_failure_rolls_back_ledger_and_event(self):
        self.record(self.decline)
        self.db.execute(f"CREATE TRIGGER reject_head BEFORE UPDATE ON {HEAD_TABLE} BEGIN SELECT RAISE(ABORT,'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.release()
        self.assert_unreleased()

    def test_ordinary_supersession_blocks_release(self):
        self.record(self.decline)
        with self.db:
            self.db.execute(f"INSERT INTO {DECISION_TABLE} VALUES (?,?,?,?)", (uid(92).hex, uid(5).hex, 0, uid(6).hex))
        with self.assertRaisesRegex(AwardResponseError, "transition_invalid"):
            self.release()
        self.assertEqual(self.counts(), (1, 1, 2, 3))

    def test_concurrent_releases_only_one_zero_successor(self):
        self.record(self.decline)
        barrier = Barrier(2)

        def attempt(action_id):
            db = self.connect()
            try:
                barrier.wait(timeout=5)
                try:
                    self.release(db=db, action_id=action_id)
                    return "saved"
                except AwardResponseError:
                    return "denied"
            finally:
                db.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(attempt, (uid(103), uid(104))))
        self.assertCountEqual(outcomes, ["saved", "denied"])
        self.assertEqual(self.counts(), (1, 1, 3, 3))
        self.assertEqual(self.read().readback.state.reserved_cents, 0)
