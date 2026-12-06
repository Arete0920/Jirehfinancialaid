"""Prepared interface checks; mocked catalogs are not PostgreSQL acceptance."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

from jireh.runtime import restricted_transition_client as client
from jireh.runtime.restricted_transition_contract import (
    APPROVED_BASELINE_TRIGGERS, CORE_OPERATIONS, CORE_TRIGGERS, GUARD_ROUTINES, PROTECTED_TABLES,
    GuardRoutine, Operation, RoutinePin, Trigger, source_sha256,
)
from jireh.runtime.restricted_transition_audit import HTTP_PRIVATE_TABLES, audit_restricted_transition_boundary


class TransitionClientTests(unittest.TestCase):
    def setUp(self):
        self.connection = MagicMock(vendor="postgresql", alias="default", in_atomic_block=True)
        self.cursor = self.connection.cursor.return_value.__enter__.return_value
        self.row_id = uuid4()
        self.cursor.fetchone.return_value = (self.row_id,)
        self.profile = patch.object(client, "restricted_profile_configured", return_value=True)
        self.db = patch.object(client, "connection", self.connection)
        self.profile.start()
        self.db.start()
        self.addCleanup(self.profile.stop)
        self.addCleanup(self.db.stop)
        self.inputs = dict(snapshot_id=uuid4(), action_id=uuid4(), actor_id=7,
            application_id=uuid4(), consent_id=uuid4(), settlement_id=uuid4(),
            questionnaire_id=uuid4(), questionnaire_revision=2, review_digest="a" * 64,
            plan_id=uuid4(), evidence_ciphertext=b"z" * 45)

    def test_submission_uses_existing_connection_parameterized_operation_and_uuid_result(self):
        self.assertEqual(client.submit(**self.inputs), self.row_id)
        sql, values = self.cursor.execute.call_args.args
        sql = sql.as_string()
        self.assertIn('"public"."jireh_restricted_submit_v1"(', sql)
        self.assertEqual(values, tuple(self.inputs.values()))
        self.assertEqual(sql.count("%s"), 11)
        self.assertNotIn("a" * 64, sql)
        self.connection.commit.assert_not_called()
        self.connection.rollback.assert_not_called()

    def test_missing_profile_or_transaction_cannot_fall_back_to_database_write(self):
        from django.db import DatabaseError

        self.assertTrue(issubclass(client.RestrictedTransitionUnavailable, DatabaseError))
        for change in ("profile", "atomic", "vendor", "alias"):
            with self.subTest(change=change):
                self.cursor.execute.reset_mock()
                self.connection.in_atomic_block = change != "atomic"
                self.connection.vendor = "sqlite" if change == "vendor" else "postgresql"
                self.connection.alias = "writer" if change == "alias" else "default"
                with patch.object(client, "restricted_profile_configured", return_value=change != "profile"):
                    with self.assertRaises(client.RestrictedTransitionUnavailable):
                        client.submit(**self.inputs)
                self.cursor.execute.assert_not_called()

    def test_invalid_or_unbounded_values_are_rejected_before_sql(self):
        for field, value in (("actor_id", True), ("action_id", UUID(int=0)),
                ("questionnaire_revision", 0), ("review_digest", "x' OR 1=1--"),
                ("evidence_ciphertext", b"x" * 65565), ("evidence_ciphertext", b"short")):
            with self.subTest(field=field):
                self.cursor.execute.reset_mock()
                with self.assertRaises(client.RestrictedTransitionUnavailable):
                    client.submit(**(self.inputs | {field: value}))
                self.cursor.execute.assert_not_called()

    def test_driver_error_propagates_and_invalid_result_is_not_success(self):
        self.cursor.execute.side_effect = RuntimeError("database rejected transition")
        with self.assertRaisesRegex(RuntimeError, "database rejected"):
            client.submit(**self.inputs)
        self.cursor.execute.side_effect = None
        for result in (None, (), (str(self.row_id),), (self.row_id, "extra")):
            with self.subTest(result=result):
                self.cursor.fetchone.return_value = result
                with self.assertRaises(client.RestrictedTransitionUnavailable):
                    client.submit(**self.inputs)

    def test_household_redemption_binds_raw_proofs_without_interpolating_or_hashing_them(self):
        arguments = dict(actor_id=7, school_id=uuid4(), household_id=uuid4(),
            invitation_token="Ab_-0123" * 8, mailbox_token="Cz09_-xy" * 8)
        self.assertEqual(client.redeem_household(**arguments), self.row_id)
        sql, values = self.cursor.execute.call_args.args
        sql = sql.as_string()
        self.assertIn('"public"."jireh_restricted_redeem_household_v1"(', sql)
        self.assertEqual(values, tuple(arguments.values()))
        self.assertEqual(sql.count("%s"), 5)
        self.assertNotIn(arguments["invitation_token"], sql)
        self.assertNotIn(arguments["mailbox_token"], sql)
        self.connection.commit.assert_not_called()
        self.connection.rollback.assert_not_called()

    def test_household_redemption_rejects_invalid_raw_proofs_before_sql(self):
        arguments = dict(actor_id=7, school_id=uuid4(), household_id=uuid4(),
            invitation_token="Ab_-0123" * 8, mailbox_token="Cz09_-xy" * 8)
        for name in ("invitation_token", "mailbox_token"):
            for token in (None, b"a" * 64, "a" * 63, "a" * 65, "é" + "a" * 63,
                          "+" + "a" * 63, "a" * 63 + "\n"):
                with self.subTest(name=name, token_type=type(token).__name__):
                    self.cursor.execute.reset_mock()
                    with self.assertRaises(client.RestrictedTransitionUnavailable):
                        client.redeem_household(**(arguments | {name: token}))
                    self.cursor.execute.assert_not_called()

    def test_authority_lock_has_fixed_scope_boolean_result_and_no_caller_permission_identifier(self):
        self.cursor.fetchone.return_value = (False,)
        self.assertIs(client.lock_authority(actor_id=7, school_id=self.row_id,
            authority="AMENDMENT_REVIEW"), False)
        self.assertEqual(self.cursor.execute.call_args.args[1], (7, self.row_id, "AMENDMENT_REVIEW"))
        with self.assertRaises(client.RestrictedTransitionUnavailable):
            client.lock_authority(actor_id=7, school_id=self.row_id, authority="auth.add_permission")

    def test_private_contributor_hold_binds_only_actor_and_application_and_requires_boolean(self):
        self.cursor.fetchone.return_value = (True,)
        self.assertIs(client.private_contributor_hold(actor_id=7, application_id=self.row_id), True)
        statement, values = self.cursor.execute.call_args.args
        self.assertIn('"public"."jireh_restricted_private_contributor_hold_v1"(', statement.as_string())
        self.assertEqual(values, (7, self.row_id))
        self.cursor.execute.reset_mock()
        with self.assertRaises(client.RestrictedTransitionUnavailable):
            client.private_contributor_hold(actor_id=True, application_id=self.row_id)
        self.cursor.execute.assert_not_called()
        self.cursor.fetchone.return_value = (self.row_id,)
        with self.assertRaises(client.RestrictedTransitionUnavailable):
            client.private_contributor_hold(actor_id=7, application_id=self.row_id)

    def test_tax_receipt_read_and_append_are_fixed_and_validated(self):
        arguments = dict(actor_id=7, submission_id=self.row_id, policy_id=uuid4(),
                         confirmation_digest="a" * 64)
        for result in ({"receipt": None}, '{"receipt": null}', {"receipt": {"id": str(self.row_id)}}):
            self.cursor.fetchone.return_value = (result,)
            expected = json.loads(result) if isinstance(result, str) else result
            self.assertEqual(client.tax_review_read(**arguments), expected["receipt"])
            statement, parameters = self.cursor.execute.call_args.args
            self.assertIn('"public"."jireh_restricted_tax_review_read_v1"(', statement.as_string())
            self.assertEqual(parameters, tuple(arguments.values()))
        for result in (None, True, "{", [], {}, {"receipt": 7}, {"receipt": None, "extra": True}):
            self.cursor.fetchone.return_value = (result,)
            with self.subTest(result=result), self.assertRaises(client.RestrictedTransitionUnavailable):
                client.tax_review_read(**arguments)
        self.cursor.execute.reset_mock()
        for changes in ({"actor_id": True}, {"policy_id": UUID(int=0)}, {"confirmation_digest": "bad"}):
            with self.subTest(changes=changes), self.assertRaises(client.RestrictedTransitionUnavailable):
                client.tax_review_read(**(arguments | changes))
        self.cursor.execute.assert_not_called()
        self.cursor.fetchone.return_value = (self.row_id,)
        append = dict(review_id=self.row_id, action_id=uuid4(), **arguments,
                      reviewed_at=datetime.now(timezone.utc), review_ciphertext=b"x" * 32796)
        self.assertEqual(client.tax_review_append(**append), self.row_id)
        statement, parameters = self.cursor.execute.call_args.args
        self.assertIn('"public"."jireh_restricted_tax_review_append_v1"(', statement.as_string())
        self.assertEqual(parameters, tuple(append.values()))
        self.cursor.execute.reset_mock()
        for changes in ({"review_ciphertext": b"x" * 32797}, {"review_ciphertext": b"x" * 28},
                        {"reviewed_at": datetime(2026, 1, 1)}):
            with self.subTest(changes=tuple(changes)), self.assertRaises(client.RestrictedTransitionUnavailable):
                client.tax_review_append(**(append | changes))
        self.cursor.execute.assert_not_called()

    def test_residence_receipt_read_has_fixed_scope_and_json_envelope(self):
        arguments = dict(actor_id=7, submission_id=self.row_id, source_version=1)
        for result in ({"receipt": None}, '{"receipt": null}', {"receipt": {"id": str(self.row_id)}}):
            self.cursor.fetchone.return_value = (result,)
            expected = json.loads(result) if isinstance(result, str) else result
            self.assertEqual(client.residence_review_read(**arguments), expected["receipt"])
            statement, parameters = self.cursor.execute.call_args.args
            self.assertIn('"public"."jireh_restricted_residence_review_read_v1"(', statement.as_string())
            self.assertEqual(parameters, (7, self.row_id, 1))
        for result in (None, True, "{", [], {}, {"receipt": 7}, {"receipt": None, "extra": True}):
            self.cursor.fetchone.return_value = (result,)
            with self.subTest(result=result), self.assertRaises(client.RestrictedTransitionUnavailable):
                client.residence_review_read(**arguments)
        self.cursor.execute.reset_mock()
        with self.assertRaises(client.RestrictedTransitionUnavailable):
            client.residence_review_read(**(arguments | {"actor_id": True}))
        self.cursor.execute.assert_not_called()

    def test_epoch_requires_aware_timestamp_and_withdrawal_has_no_caller_timestamp_to_write(self):
        arguments = dict(receipt_id=self.row_id, actor_id=7, expected_grant_epoch=datetime.now(timezone.utc))
        self.assertEqual(client.amend_revoke(**arguments), self.row_id)
        with self.assertRaises(client.RestrictedTransitionUnavailable):
            client.amend_revoke(**(arguments | {"expected_grant_epoch": datetime(2026, 1, 1)}))

    def test_assessment_preserves_authenticated_instants_and_binds_json_as_data(self):
        assessed = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
        expiry = assessed + timedelta(minutes=10)
        inputs = dict(assessment_id=self.row_id, action_id=uuid4(), actor_id=7, submission_id=uuid4(),
            expected_source_version=2, policy_id=uuid4(), fixture_id=uuid4(), fixture_revision=1,
            assessed_at=assessed, valid_until=expiry, evidence_ciphertext=b"x" * 100,
            result_payload={"schema": "synthetic-submitted-assessment-v1", "ready": False})
        self.assertEqual(client.assessment_append(**inputs), self.row_id)
        sql, parameters = self.cursor.execute.call_args.args
        sql = sql.as_string()
        self.assertEqual(parameters[8:10], (assessed, expiry))
        self.assertEqual(json.loads(parameters[-1]), inputs["result_payload"])
        self.assertIn("%s::jsonb", sql)
        with self.assertRaises(client.RestrictedTransitionUnavailable):
            client.assessment_append(**(inputs | {"result_payload": {"invalid": float("nan")}}))

    def test_submitted_authorities_are_fixed_and_student_write_has_no_audit_input(self):
        for authority in ("CONFIGURE_POLICY", "ASSESS_SUBMITTED", "DECIDE_STUDENT"):
            self.cursor.fetchone.return_value = (True,)
            self.assertTrue(client.lock_authority(actor_id=7, school_id=self.row_id, authority=authority))
        self.cursor.fetchone.return_value = (self.row_id,)
        arguments = dict(decision_id=self.row_id, action_id=uuid4(), actor_id=7, submission_id=uuid4(),
            assessment_id=uuid4(), selection_id=uuid4(), bucket="need", expected_revision=0,
            amount_cents=100, reason_ciphertext=b"x" * 45)
        self.assertEqual(client.student_decide(**arguments), self.row_id)
        with self.assertRaises(TypeError):
            client.student_decide(**arguments, metadata={"school_budget_cents": 999999999})


    def test_contributor_decision_derives_marker_and_returns_existing_retry_identity(self):
        self.cursor.fetchone.return_value = (True,)
        self.assertTrue(client.lock_authority(actor_id=7, school_id=self.row_id, authority="CONTRIBUTOR_REVIEW"))
        self.cursor.fetchone.return_value = (self.row_id,)
        arguments = dict(decision_id=uuid4(), actor_id=7, application_id=uuid4(), academic_year_id=uuid4(),
            outcome="alternate_evidence_accepted")
        self.assertEqual(client.contributor_decide(**arguments), self.row_id)
        self.assertEqual(self.cursor.execute.call_args.args[1], tuple(arguments.values()))
        with self.assertRaises(TypeError):
            client.contributor_decide(**arguments, marker_id=uuid4())
        self.cursor.execute.reset_mock()
        with self.assertRaises(client.RestrictedTransitionUnavailable):
            client.contributor_decide(**(arguments | {"outcome": "APPROVED"}))
        self.cursor.execute.assert_not_called()


class TransitionAuditTests(unittest.TestCase):
    def setUp(self):
        runtime = SimpleNamespace(db_user="candidate_http", db_name="candidate_db",
            db_host="database.example.invalid", db_port=5432, db_sslrootcert="/external/ca.pem")
        self.config = SimpleNamespace(runtime=runtime, surface="customer",
            migration_role="migration_owner", journal_role="transition_owner")
        self.connection = MagicMock(vendor="postgresql", alias="default")
        self.connection.settings_dict = {
            "NAME": runtime.db_name, "USER": runtime.db_user, "HOST": runtime.db_host,
            "PORT": "5432", "OPTIONS": {"sslmode": "verify-full", "sslrootcert": runtime.db_sslrootcert},
        }
        self.role = dict(current_user=runtime.db_user, session_user=runtime.db_user,
            database=runtime.db_name, server_version=160016, ssl=True, tls_version="TLSv1.3",
            replication_role="origin", schema_present=True, configured_roles_present=True,
            session_tables_present=True, own_session_access=True, foreign_session_access_reachable=False,
            journal_no_login=True, journal_admin=False, administrative_role_reachable=False,
            owner_role_reachable=False, database_owner_reachable=False,
            database_create_reachable=False, journal_database_create=False, schema_owner_or_create_reachable=False,
            trigger_bypass_reachable=False, auth_assignment_write_reachable=False,
            auth_assignment_tables_present=True, authority_tables_present=True, authority_write_reachable=False,
            application_status_write_reachable=False, application_present=True,
            operator_financial_read_reachable=False, unexpected_definer_execution=False, unexpected_view_access=False)
        self.tables = [dict(name=name, kind="r", owner_reachable=False, raw_write=False,
                           can_select=True, reachable_read=True)
                       for name in PROTECTED_TABLES]
        self.tables.extend(dict(name=name, kind="r", owner_reachable=False, raw_write=False,
                                can_select=False, reachable_read=False) for name in HTTP_PRIVATE_TABLES)
        self.pins = {}
        self.routines = []
        for routine in (*CORE_OPERATIONS, *GUARD_ROUTINES):
            is_operation = isinstance(routine, Operation)
            body = "reviewed fixture body for " + routine.name
            arguments = tuple("argument_" + str(index) for index in range(len(routine.argument_types)))
            self.pins[routine.signature] = RoutinePin(source_sha256(body), True, routine.language, arguments,
                result_type=routine.result_type)
            self.routines.append(dict(signature=routine.signature, owner="transition_owner",
                security_definer=True, source=body, language=routine.language, result_type=routine.result_type,
                argument_names=list(arguments), input_only=True, set_returning=False, strict=False, planner_support=False,
                config=["search_path=pg_catalog, public, pg_temp"], public_execute=False,
                runtime_execute=is_operation, reachable_execute=is_operation,
                runtime_granted=is_operation, runtime_grant_option=False,
                kind="f", variadic=False, argument_defaults=0,
                volatility="v", parallel="u", leakproof=False))
        self.triggers = [dict(table=t.table, name=t.name, routine=t.routine_signature,
            enabled="O", trigger_type=t.trigger_type, deferrable=t.deferred,
            initially_deferred=t.deferred, constraint=t.deferred, condition=None,
            arguments=0, columns=list(t.update_columns), internal=False)
            for t in (*CORE_TRIGGERS, *APPROVED_BASELINE_TRIGGERS)]

    def audit(self, **kwargs):
        cursor = self.connection.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = (self.role,)
        cursor.fetchall.side_effect = [[(row,) for row in self.tables],
            [(row,) for row in self.routines], [(row,) for row in self.triggers]]
        return audit_restricted_transition_boundary(self.connection, config=self.config,
            expected_routines=self.pins, **kwargs)

    def test_candidate_can_read_but_has_no_raw_writes_and_does_not_authorize_release(self):
        result = self.audit()
        self.assertTrue(result.candidate_boundary_pass, result.blocking_reasons)
        self.assertFalse(result.authorizes_release)
        self.connection.commit.assert_not_called()
        self.connection.rollback.assert_not_called()

    def test_django_jsonb_text_is_decoded_before_catalog_validation(self):
        cursor = self.connection.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = (json.dumps(self.role),)
        cursor.fetchall.side_effect = [[(json.dumps(row),) for row in self.tables],
            [(json.dumps(row),) for row in self.routines], [(json.dumps(row),) for row in self.triggers]]
        result = audit_restricted_transition_boundary(self.connection, config=self.config,
            expected_routines=self.pins)
        self.assertTrue(result.candidate_boundary_pass, result.blocking_reasons)

    def test_missing_reviewed_sources_is_blocked_without_querying(self):
        result = audit_restricted_transition_boundary(self.connection, config=self.config)
        self.assertFalse(result.candidate_boundary_pass)
        self.connection.cursor.assert_not_called()

    def test_denies_missing_session_stores_and_direct_or_reachable_cross_surface_access(self):
        for key, bad in (("session_tables_present", False), ("own_session_access", False),
                         ("foreign_session_access_reachable", True)):
            prior = self.role[key]
            self.role[key] = bad
            with self.subTest(key=key):
                self.assertIn(key, self.audit().blocking_reasons)
            self.role[key] = prior
        query = self.connection.cursor.return_value.__enter__.return_value.execute.call_args_list[0].args[0]
        self.assertIn("('django_session','schools_restrictedcustomersession','schools_restrictedoperatorsession')", query)
        self.assertIn("SELECT oid FROM session_tables WHERE NOT own", query)
        self.assertIn("FROM forbidden_session_relations f JOIN pg_catalog.pg_depend d", query)
        self.assertIn("FROM forbidden_session_relations f JOIN pg_catalog.pg_class c ON c.oid=f.oid CROSS JOIN principals p", query)
        self.assertIn("pg_catalog.has_any_column_privilege(p.oid,c.oid,'SELECT,INSERT,UPDATE,REFERENCES')", query)

    def test_wrong_role_tls_membership_ownership_and_authorization_write_paths_fail(self):
        changes = {
            "current_user": "migration_owner", "session_user": "other", "database": "test_jireh_ci",
            "ssl": False, "tls_version": "TLSv1.1", "replication_role": "replica",
            "journal_no_login": False, "journal_admin": True,
            "administrative_role_reachable": True, "owner_role_reachable": True,
            "database_owner_reachable": True, "database_create_reachable": True, "journal_database_create": True,
            "schema_owner_or_create_reachable": True,
            "trigger_bypass_reachable": True, "auth_assignment_write_reachable": True,
            "authority_tables_present": False, "authority_write_reachable": True,
            "application_status_write_reachable": True, "unexpected_definer_execution": True,
            "operator_financial_read_reachable": True, "unexpected_view_access": True,
        }
        original = deepcopy(self.role)
        for key, value in changes.items():
            with self.subTest(key=key):
                self.role = original | {key: value}
                self.assertFalse(self.audit().candidate_boundary_pass)

    def test_table_and_column_write_evidence_and_absent_tables_fail(self):
        for change in ({"raw_write": True}, {"owner_reachable": True}, {"can_select": False}, {"kind": "v"}):
            original = self.tables[0]
            self.tables[0] = original | change
            self.assertFalse(self.audit().candidate_boundary_pass)
            self.tables[0] = original
        self.tables.pop()
        self.assertFalse(self.audit().candidate_boundary_pass)

    def test_same_function_name_cannot_hide_changed_source_owner_path_or_execution_acl(self):
        changes = {"source": "unreviewed row appender", "owner": "candidate_http",
            "security_definer": False, "public_execute": True, "runtime_execute": False,
            "config": ["search_path=public, pg_temp"], "result_type": "text", "kind": "p",
            "argument_defaults": 1, "variadic": True, "leakproof": True,
            "argument_names": ["swapped_actor_scope"], "set_returning": True, "input_only": False,
            "strict": True, "planner_support": True}
        original = self.routines[0]
        for field, value in changes.items():
            with self.subTest(field=field):
                self.routines[0] = original | {field: value}
                self.assertFalse(self.audit().candidate_boundary_pass)
        self.routines[0] = original

    def test_trigger_cannot_be_disabled_rebound_filtered_or_lose_deferred_commit_check(self):
        original = self.triggers[0]
        for change in ({"enabled": "D"}, {"routine": "public.attacker()"},
                {"condition": "false"}, {"arguments": 1}, {"trigger_type": 5}):
            self.triggers[0] = original | change
            self.assertFalse(self.audit().candidate_boundary_pass)
        self.triggers[0] = original
        deferred = next(row for row in self.triggers if row["deferrable"])
        deferred["initially_deferred"] = False
        self.assertFalse(self.audit().candidate_boundary_pass)

    def test_unexpected_enabled_amendment_trigger_blocks_instead_of_being_filtered_out(self):
        self.triggers.append(dict(table="financial_aid_syntheticamendmentreceipt", name="jireh_stale_amendment_guard",
            routine="public.jireh_stale_amendment_guard()", enabled="O", trigger_type=31,
            deferrable=False, initially_deferred=False, constraint=False, condition=None,
            arguments=0, columns=[], internal=False))
        result = self.audit()
        self.assertIn("unexpected_enabled_trigger:financial_aid_syntheticamendmentreceipt:jireh_stale_amendment_guard",
                      result.blocking_reasons)
        sql, parameters = self.connection.cursor.return_value.__enter__.return_value.execute.call_args_list[-1].args
        self.assertIn("FROM pg_catalog.pg_trigger t JOIN", sql)
        self.assertIn("NOT t.tgisinternal AND t.tgenabled<>'D'", sql)
        self.assertNotIn("t.tgname=", sql)
        self.assertEqual(len(parameters), 1)
        self.assertIn("financial_aid_syntheticamendmentreceipt", parameters[0])

    def test_approved_baseline_trigger_binding_is_required_and_cannot_be_rebound(self):
        key = APPROVED_BASELINE_TRIGGERS[0]
        row = next(row for row in self.triggers if (row["table"], row["name"]) == (key.table, key.name))
        row["routine"] = "public.unreviewed_replacement()"
        self.assertFalse(self.audit().candidate_boundary_pass)
        self.triggers.remove(row)
        self.assertIn("protected_triggers_missing", self.audit().blocking_reasons)

    def test_extra_operation_requires_pin_acl_source_and_cannot_replace_core(self):
        extra = Operation("jireh_restricted_prepare_v1", ("uuid",), "uuid", ("operator",))
        self.assertFalse(self.audit(expected_operations=(extra,)).candidate_boundary_pass)
        self.assertFalse(self.audit(expected_operations=(CORE_OPERATIONS[0],)).candidate_boundary_pass)
        self.pins.pop(CORE_OPERATIONS[0].signature)
        self.assertFalse(self.audit().candidate_boundary_pass)

    def test_operator_extension_keeps_core_contract_without_inheriting_customer_execute(self):
        extra = Operation("jireh_restricted_prepare_v1", ("uuid",), "uuid", ("operator",),
            ("schools_restrictedpreparation",))
        self.config.surface = "operator"
        for row in self.tables:
            row.update(can_select=False, reachable_read=False)
        for row in self.routines:
            row.update(runtime_execute=False, reachable_execute=False, runtime_granted=False)
        body = "reviewed operator fixture body"
        self.pins[extra.signature] = RoutinePin(source_sha256(body), True, argument_names=("candidate_id",), result_type="uuid")
        self.routines.append(dict(self.routines[0], signature=extra.signature, source=body,
            result_type=extra.result_type, argument_names=["candidate_id"], runtime_execute=True,
            reachable_execute=True, runtime_granted=True))
        self.tables.append(dict(name="schools_restrictedpreparation", kind="r",
            owner_reachable=False, raw_write=False, can_select=True, reachable_read=True))
        result = self.audit(expected_operations=(extra,))
        self.assertTrue(result.candidate_boundary_pass, result.blocking_reasons)
        self.routines[0]["reachable_execute"] = True
        self.assertFalse(self.audit(expected_operations=(extra,)).candidate_boundary_pass)

    def test_receipt_table_must_be_private_for_both_surfaces(self):
        receipt = "financial_aid_synthetictaxwagereview"
        table = next(row for row in self.tables if row["name"] == receipt)
        for surface in ("customer", "operator"):
            self.config.surface = surface
            if surface == "operator":
                for row in self.tables:
                    row.update(can_select=False, reachable_read=False)
                for row in self.routines:
                    row.update(runtime_execute=False, reachable_execute=False, runtime_granted=False)
            self.assertTrue(self.audit().candidate_boundary_pass)
            cursor = self.connection.cursor.return_value.__enter__.return_value
            self.assertIn(receipt, cursor.execute.call_args_list[-3].args[1][0])
            for field in ("can_select", "reachable_read", "raw_write", "owner_reachable"):
                with self.subTest(surface=surface, field=field):
                    table[field] = True
                    self.assertIn(f"protected_table_acl_invalid:{receipt}", self.audit().blocking_reasons)
                    table[field] = False
            self.assertTrue(self.audit().candidate_boundary_pass)

    def test_operator_cannot_read_even_one_protected_journal_column_through_a_reachable_role(self):
        self.config.surface = "operator"
        for row in self.routines:
            row.update(runtime_execute=False, reachable_execute=False, runtime_granted=False)
        for row in self.tables:
            row.update(can_select=False, reachable_read=False)
        self.assertTrue(self.audit().candidate_boundary_pass)
        self.tables[0]["reachable_read"] = True
        self.assertFalse(self.audit().candidate_boundary_pass)
        self.tables[0]["reachable_read"] = False
        self.tables[0]["can_select"] = True
        self.assertFalse(self.audit().candidate_boundary_pass)

    def test_role_query_covers_other_schemas_views_and_explicit_authority_column_policy(self):
        self.assertTrue(self.audit().candidate_boundary_pass)
        sql, parameters = self.connection.cursor.return_value.__enter__.return_value.execute.call_args_list[0].args
        self.assertEqual(parameters[2], "customer")
        for name, principals, alias in (("database_create_reachable", "principals", "p"),
                                       ("journal_database_create", "journal_principals", "j")):
            self.assertIn(f"'{name}', EXISTS (SELECT 1 FROM {principals} {alias} "
                          f"WHERE pg_catalog.has_database_privilege({alias}.oid,pg_catalog.current_database(),'CREATE'))",
                          " ".join(sql.split()))
        self.assertNotIn("n.nspname='public' AND f.prosecdef", sql)
        self.assertIn("n.nspname NOT IN ('pg_catalog','information_schema')", sql)
        self.assertIn("f.prosecdef AND pg_catalog.has_schema_privilege(p.oid,n.oid,'USAGE')", sql)
        self.assertNotIn("f.prokind='f'", sql)
        self.assertIn("c.relkind IN ('v','m')", sql)
        self.assertIn("('auth_permission'),('django_content_type'),('auth_group')", sql)
        self.assertIn("name='auth_user' THEN ARRAY['last_login']", sql)
        self.assertIn("name='schools_schoolstaffaccess' THEN ARRAY['id']", sql)
        self.assertIn("name='schools_householdaccess' THEN ARRAY['id']", sql)
        self.assertIn("name='schools_schoolsetupintent' THEN ARRAY['id']", sql)
        self.assertIn("name='schools_school' THEN ARRAY['updated_at']", sql)
        self.assertNotIn("ARRAY['id','is_active']", sql)
        self.assertIn("w.surface='operator' AND n.nspname='public' AND c.relname ~ '^financial_aid_'", sql)
        self.assertIn("NOT col.attname=ANY(a.update_columns)", sql)
        self.assertIn("INSERT WITH GRANT OPTION,UPDATE WITH GRANT OPTION", sql)

    def test_additional_capture_trigger_requires_exact_reviewed_update_columns(self):
        guard = GuardRoutine("jireh_capture_fixture_transition")
        body = "reviewed capture source using SESSION_USER"
        self.pins[guard.signature] = RoutinePin(source_sha256(body), True, result_type="trigger")
        self.routines.append(dict(self.routines[-1], signature=guard.signature, source=body,
            result_type="trigger", language="plpgsql", argument_names=[], security_definer=True))
        trigger = Trigger("schools_householdaccess", "jireh_capture_fixture_transition",
            guard.signature, 21, False, ("is_active",))
        row = dict(table=trigger.table, name=trigger.name, routine=guard.signature, trigger_type=21,
            deferrable=False, initially_deferred=False, constraint=False, enabled="O", condition=None,
            arguments=0, columns=["is_active"], internal=False)
        self.triggers.append(row)
        result = self.audit(expected_guards=(guard,), expected_triggers=(trigger,))
        self.assertTrue(result.candidate_boundary_pass, result.blocking_reasons)
        row["columns"] = ["user_id"]
        self.assertFalse(self.audit(expected_guards=(guard,), expected_triggers=(trigger,)).candidate_boundary_pass)

    def test_query_failure_and_wrong_connection_never_become_readiness(self):
        from django.db import DatabaseError

        self.connection.settings_dict["OPTIONS"] = {"sslmode": "require"}
        self.assertFalse(self.audit().candidate_boundary_pass)
        self.connection.cursor.assert_not_called()
        self.connection.settings_dict["OPTIONS"] = {"sslmode": "verify-full", "sslrootcert": "/external/ca.pem"}
        self.connection.cursor.side_effect = DatabaseError("unavailable")
        result = self.audit()
        self.assertEqual(result.blocking_reasons, ("transition_catalog_query_failed",))

    def test_unexpected_manifest_entries_and_malformed_catalog_fail_closed(self):
        self.pins["public.unreviewed()"] = RoutinePin("a" * 64, True)
        self.assertFalse(self.audit().candidate_boundary_pass)
        self.pins.pop("public.unreviewed()")
        self.role["journal_no_login"] = 1
        self.assertFalse(self.audit().candidate_boundary_pass)


if __name__ == "__main__":
    unittest.main()
