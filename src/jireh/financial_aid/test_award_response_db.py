"""Real disposable SQLite diagnostics of the E08 SQL transaction adapter.

The fixture is intentionally minimal, not a Django migration or PostgreSQL
acceptance. The same parameterized adapter statements run through DB-API.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from uuid import UUID

from .award_response_contract import (
    Action, Authority, AwardResponseError, AwardScope, DecisionEvidence, Event, Offer, Role, Status,
)
from .award_response_db import (
    DECISION_TABLE, EVENT_TABLE, HEAD_TABLE, OFFER_TABLE, _apply, _load, _read, _record,
)
from .award_response_persistence import OfferIdentity, prepare_append


def uid(n):
    return UUID(int=n)


class Cursor:
    """Translate Django's DB-API parameter marker, not the SQL logic."""
    def __init__(self, db):
        self.cursor = db.cursor()

    def execute(self, sql, params=()):
        self.cursor.execute(sql.replace("%s", "?"), params)

    def __getattr__(self, name):
        return getattr(self.cursor, name)


class AwardResponseDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "disposable.sqlite3"
        self.db = self.connect()
        self.addCleanup(self.db.close)
        self.db.executescript(f"""
            CREATE TABLE financial_aid_aidapplication (
                id TEXT PRIMARY KEY, school_id TEXT NOT NULL, academic_year_id TEXT NOT NULL,
                household_id TEXT NOT NULL);
            CREATE TABLE financial_aid_syntheticfinalsubmission (
                id TEXT PRIMARY KEY, application_id TEXT NOT NULL REFERENCES financial_aid_aidapplication(id));
            CREATE TABLE {DECISION_TABLE} (
                id TEXT PRIMARY KEY, submission_id TEXT NOT NULL REFERENCES financial_aid_syntheticfinalsubmission(id),
                amount_cents INTEGER NOT NULL, supersedes_id TEXT UNIQUE REFERENCES {DECISION_TABLE}(id));
            CREATE TABLE {OFFER_TABLE} (
                id TEXT PRIMARY KEY, decision_id TEXT NOT NULL UNIQUE REFERENCES {DECISION_TABLE}(id),
                offer_sha256 TEXT NOT NULL, ciphertext BLOB NOT NULL);
            CREATE TABLE {HEAD_TABLE} (
                offer_id TEXT PRIMARY KEY REFERENCES {OFFER_TABLE}(id),
                count INTEGER NOT NULL CHECK(count BETWEEN 1 AND 3),
                tail_sha256 TEXT NOT NULL, authenticator TEXT NOT NULL);
            CREATE TABLE {EVENT_TABLE} (
                action_id TEXT PRIMARY KEY, offer_id TEXT NOT NULL REFERENCES {OFFER_TABLE}(id),
                revision INTEGER NOT NULL CHECK(revision BETWEEN 1 AND 3),
                previous_sha256 TEXT NOT NULL, ciphertext BLOB NOT NULL,
                successor_id TEXT UNIQUE REFERENCES {DECISION_TABLE}(id), UNIQUE(offer_id,revision));
        """)
        self.key = bytes(range(32))
        self.scope = AwardScope(uid(1), uid(2), uid(3), uid(4), uid(5))
        self.decision = DecisionEvidence(self.scope, uid(6), uid(7), uid(8), uid(9), uid(10),
            "need", 1, 1, None, 0, 12500, 11, uid(12), "a" * 64)
        self.offer = Offer(uid(13), self.decision, "b" * 64)
        self.identity = OfferIdentity(self.scope, self.offer.offer_id, self.decision.decision_id)
        self.director = Authority(self.scope, Role.DIRECTOR, 11, uid(12), "c" * 64)
        self.family = Authority(self.scope, Role.FAMILY, 14, uid(15), "d" * 64)
        self.publish = self.event(Action.PUBLISH, 1, self.director)
        self.accept = self.event(Action.ACCEPT, 2, self.family)
        self.decline = self.event(Action.DECLINE, 2, self.family)
        with self.db:
            self.db.execute("INSERT INTO financial_aid_aidapplication VALUES (?,?,?,?)",
                            (uid(4).hex, uid(1).hex, uid(2).hex, uid(3).hex))
            self.db.execute("INSERT INTO financial_aid_syntheticfinalsubmission VALUES (?,?)", (uid(5).hex, uid(4).hex))
            self.db.execute(f"INSERT INTO {DECISION_TABLE} VALUES (?,?,?,NULL)", (uid(6).hex, uid(5).hex, 12500))

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level="IMMEDIATE")
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def event(self, action, revision, authority):
        return Event(uid(100 + revision), revision, action, authority, self.offer.digest(), True)

    def record(self, event, *, db=None, **changes):
        db = self.db if db is None else db
        args = dict(offer=self.offer, event=event, current_authority=event.authority,
                    current_decision=self.decision, key=self.key, lock=False)
        with db:
            db.execute("BEGIN IMMEDIATE")
            return _record(Cursor(db), **(args | changes))

    def read(self, db=None, **changes):
        args = dict(identity=self.identity, key=self.key, lock=False)
        return _read(Cursor(self.db if db is None else db), **(args | changes))

    def counts(self):
        return tuple(self.db.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                     for t in (OFFER_TABLE, HEAD_TABLE, EVENT_TABLE, DECISION_TABLE))

    def test_publication_acceptance_and_independent_connection_readback(self):
        state, replay = self.record(self.publish)
        self.assertEqual(state.status, Status.OFFERED)
        self.assertFalse(replay)
        state, replay = self.record(self.accept)
        self.assertEqual((state.status, state.reserved_cents, state.accepted_cents), (Status.ACCEPTED, 12500, 12500))
        with closing(self.connect()) as second:
            self.assertEqual(self.read(second).readback.events, (self.publish, self.accept))
        self.assertEqual(self.counts(), (1, 1, 2, 1))

    def test_decline_preserves_reservation_and_exact_retries_write_nothing(self):
        self.record(self.publish)
        state, _ = self.record(self.decline)
        self.assertEqual((state.reserved_cents, state.accepted_cents, state.release_required), (12500, 0, True))
        before = self.db.total_changes
        self.assertTrue(self.record(self.publish)[1])
        self.assertTrue(self.record(self.decline)[1])
        self.assertEqual(self.db.total_changes, before)
        with self.assertRaises(AwardResponseError):
            self.record(self.accept)
        self.assertEqual(self.counts(), (1, 1, 2, 1))

    def test_duplicate_offer_for_decision_and_foreign_scope_denied(self):
        self.record(self.publish)
        other = replace(self.offer, offer_id=uid(99))
        with self.assertRaisesRegex(AwardResponseError, "offer_conflict"):
            self.record(replace(self.publish, offer_sha256=other.digest()), offer=other)
        wrong = replace(self.identity, scope=replace(self.scope, school_id=uid(99)))
        with self.assertRaisesRegex(AwardResponseError, "decision_scope_mismatch"):
            self.read(identity=wrong)
        self.assertEqual(self.counts(), (1, 1, 1, 1))

    def test_duplicate_action_across_offers_rolls_back_new_offer(self):
        self.record(self.publish)
        decision = replace(self.decision, decision_id=uid(90), action_id=uid(91), selection_id=uid(92))
        other = replace(self.offer, offer_id=uid(93), decision=decision)
        event = replace(self.publish, offer_sha256=other.digest())
        with self.db:
            self.db.execute(f"INSERT INTO {DECISION_TABLE} VALUES (?,?,?,NULL)",
                            (decision.decision_id.hex, uid(5).hex, 12500))
        with self.assertRaises(sqlite3.IntegrityError):
            self.record(event, offer=other, current_decision=decision)
        self.assertEqual(self.counts(), (1, 1, 1, 2))
        self.assertEqual(self.read().readback.events, (self.publish,))

    def test_stale_authority_and_superseded_decision_deny_new_response(self):
        self.record(self.publish)
        with self.assertRaises(AwardResponseError):
            self.record(self.accept, current_authority=replace(self.family, grant_epoch_sha256="f" * 64))
        with self.db:
            self.db.execute(f"INSERT INTO {DECISION_TABLE} VALUES (?,?,?,?)",
                            (uid(91).hex, uid(5).hex, 0, uid(6).hex))
        with self.assertRaisesRegex(AwardResponseError, "decision_not_current"):
            self.record(self.accept)
        self.assertTrue(self.record(self.publish)[1])
        self.assertEqual(self.counts(), (1, 1, 1, 2))

    def test_missing_head_or_tampered_head_fails_closed(self):
        self.record(self.publish)
        with self.db:
            self.db.execute(f"UPDATE {HEAD_TABLE} SET authenticator=?", ("0" * 64,))
        with self.assertRaises(AwardResponseError):
            self.read()
        with self.assertRaises(AwardResponseError):
            self.record(self.accept)
        with self.db:
            self.db.execute(f"DELETE FROM {HEAD_TABLE}")
        with self.assertRaisesRegex(AwardResponseError, "head_missing"):
            self.read()

    def test_existing_decision_amount_mismatch_denied(self):
        self.record(self.publish)
        with self.db:
            self.db.execute(f"UPDATE {DECISION_TABLE} SET amount_cents=12501")
        with self.assertRaisesRegex(AwardResponseError, "decision_amount_mismatch"):
            self.read()
        with self.assertRaisesRegex(AwardResponseError, "decision_amount_mismatch"):
            self.record(self.accept)
        self.assertEqual(self.counts(), (1, 1, 1, 1))

    def test_failed_head_insert_rolls_back_offer_and_first_event(self):
        self.db.execute(f"CREATE TRIGGER stop_head BEFORE INSERT ON {HEAD_TABLE} BEGIN SELECT RAISE(ABORT,'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.record(self.publish)
        self.assertEqual(self.counts(), (0, 0, 0, 1))

    def test_failed_head_update_rolls_back_event(self):
        self.record(self.publish)
        self.db.execute(f"CREATE TRIGGER stop_head BEFORE UPDATE ON {HEAD_TABLE} BEGIN SELECT RAISE(ABORT,'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.record(self.accept)
        self.assertEqual(self.counts(), (1, 1, 1, 1))
        self.assertEqual(self.read().readback.events, (self.publish,))

    def test_full_head_compare_and_swap_failure_rolls_back_event(self):
        self.record(self.publish)
        stored, head, rows = _load(Cursor(self.db), self.identity, lock=False)
        plan = prepare_append(stored_offer=stored, trusted_head=head, records=rows, expected_identity=self.identity,
                              event=self.accept, current_authority=self.family, current_decision=self.decision, key=self.key)
        stale = replace(plan, previous_head=replace(head, authenticator="0" * 64))
        with self.assertRaisesRegex(AwardResponseError, "head_changed"), self.db:
            self.db.execute("BEGIN IMMEDIATE")
            _apply(Cursor(self.db), self.identity, stale, lock=False)
        self.assertEqual(self.counts(), (1, 1, 1, 1))
        self.assertEqual(self.read().readback.events, (self.publish,))

    def test_release_and_reversal_fail_closed_without_economic_writer(self):
        self.record(self.publish)
        for action in (Action.RELEASE, Action.REVERSE):
            with self.assertRaisesRegex(AwardResponseError, "economic_writer_unavailable"):
                self.record(self.event(action, 2, self.director))
        self.assertEqual(self.counts(), (1, 1, 1, 1))

    def test_concurrent_conflicting_responses_serialize(self):
        self.record(self.publish)
        barrier = Barrier(2)

        def attempt(event):
            db = self.connect()
            try:
                barrier.wait(timeout=5)
                try:
                    self.record(event, db=db)
                    return "saved"
                except AwardResponseError:
                    return "denied"
            finally:
                db.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, (self.accept, self.decline)))
        self.assertCountEqual(results, ["saved", "denied"])
        self.assertEqual(self.counts(), (1, 1, 2, 1))
        self.assertIn(self.read().readback.state.status, (Status.ACCEPTED, Status.DECLINED))
