"""Prepared SQL/source checks; no PostgreSQL or persistent runtime proof."""
import ast
import json
from importlib import import_module
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import re
import unittest
from unittest.mock import Mock, patch

import test_restricted_transitions as catalog_fixtures
from jireh.runtime import restricted_sql
from jireh.runtime.restricted_transition_audit import audit_restricted_transition_boundary
from jireh.runtime.restricted_transition_contract import (
    APPROVED_BASELINE_TRIGGERS, CORE_OPERATIONS, GUARD_ROUTINES, SUBMITTED_AID_OPERATIONS,
)


class PackagedSqlSourceTests(unittest.TestCase):
    def test_every_restricted_operation_has_a_durable_scope_boundary(self):
        from jireh.runtime.restricted_sql.operations import OPERATIONS
        from jireh.runtime.restricted_transition_contract import DURABLE_CUSTOMER_ROLE_PREFIX

        for routine in OPERATIONS:
            with self.subTest(operation=routine.name):
                entry = routine.body.partition("\nBEGIN\n")[2]
                self.assertTrue(entry.lstrip().startswith(
                    f"IF pg_catalog.left(SESSION_USER::text,{len(DURABLE_CUSTOMER_ROLE_PREFIX)})='{DURABLE_CUSTOMER_ROLE_PREFIX}'"))
                self.assertIn("admission.revoked_at IS NULL", entry)
                self.assertIn("Durable financial scope unavailable", entry)
                self.assertIn("h.school_id=s.id AND h.is_active", entry)
                self.assertIn("y.school_id=s.id", entry)

    def test_durable_contributor_collection_remains_closed_without_grant_registry(self):
        for name in ("private_contributor_collect_read", "private_contributor_collect_append"):
            body = self.operation_body(name)
            self.assertIn("Durable contributor authorization unavailable", body)
            self.assertLess(body.index("FOR UPDATE"), body.index("Durable contributor authorization unavailable"))
            self.assertIn("g.binding_sha256=p_grant_sha256", body)
            self.assertIn("g.expires_at=p_expires_at", body)
            self.assertIn("g.revoked_at IS NULL", body)
        self.assertNotIn("Durable contributor authorization unavailable",
                         self.operation_body("private_contributor_hold"))

    def test_durable_reconciliation_requires_all_current_registered_contributors(self):
        hold = self.operation_body("private_contributor_hold")
        self.assertIn("financial_aid_syntheticcontributorgrant", hold)
        for name in ("private_contributor_reconciliation_append", "private_contributor_reconciliation_current"):
            body = self.operation_body(name)
            self.assertIn("count(DISTINCT g.member_id)", body)
            self.assertIn("g.binding_sha256=e.grant_sha256", body)
            self.assertIn("g.revoked_at IS NULL", body)
            self.assertIn("v_grant_expiry", body)
        self.assertIn("p_expires_at IS DISTINCT FROM v_grant_expiry",
                      self.operation_body("private_contributor_reconciliation_append"))
        self.assertIn("r.expires_at=v_grant_expiry",
                      self.operation_body("private_contributor_reconciliation_current"))

    def test_durable_tax_sql_binds_exact_receipt_inventory_and_frozen_source(self):
        for operation in ("submit", "tax_review_read", "tax_review_append"):
            with self.subTest(operation=operation):
                body = self.operation_body(operation)
                self.assertIn("admission.id=t.scope_id", body)
                self.assertIn("t.revoked_at IS NULL AND admission.revoked_at IS NULL", body)
                self.assertIn("count(*)=count(DISTINCT d.sha256)", body)
                self.assertIn("jsonb_object_agg(d.sha256,d.byte_count)=t.inventory", body)
                self.assertNotIn("/* frozen source */", body)
                self.assertEqual("AND v_source_documents ? d.id::text" in body, operation != "submit")

    def operation_body(self, name):
        return next(routine.body for routine in restricted_sql.routines()
                    if routine.name == "jireh_restricted_" + name + "_v1")

    def test_tax_journal_pins_current_guard_and_requires_current_grant_epoch(self):
        manifest = restricted_sql.manifest()
        guard = manifest["guard_source_provenance"]["public.jireh_tax_wage_review_guard()"]
        path = Path(__file__).resolve().parents[1] / guard["source_file"]
        source = path.read_bytes()
        self.assertEqual(sha256(source).hexdigest(), manifest["source_files"][guard["source_file"]])
        assignment = next(node for node in ast.parse(source).body if isinstance(node, ast.Assign)
            and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "GUARD")
        original = ast.literal_eval(assignment.value).split("$body$")[1]
        self.assertEqual(sha256(original.encode()).hexdigest(), guard["original_source_sha256"])
        routine = next(r for r in restricted_sql.routines() if r.name == "jireh_tax_wage_review_guard")
        expected = re.sub(r"(?<![\w.])((?:financial_aid_|schools_)[a-z0-9_]+|jireh_sub_aid_authority|jireh_amendment_scope)\b",
                          r"public.\1", original)
        durable = import_module("jireh.financial_aid.migrations.0038_durable_tax_pack")
        self.assertEqual(expected.count(durable._OLD_REVIEW_MINIMUM), 1)
        self.assertEqual(routine.body, expected.replace(durable._OLD_REVIEW_MINIMUM, durable._REVIEW_MINIMUM))
        self.assertIn("reviewed_at>=v_grant_epoch", self.operation_body("tax_review_read"))
        self.assertIn("p_reviewed_at<v_grant_epoch", self.operation_body("tax_review_append"))
        for operation in ("tax_review_read", "tax_review_append"):
            self.assertIn("GREATEST(v_grant_epoch, max(created_at))", self.operation_body(operation))
            self.assertIn("FROM public.schools_granttransitionevent", self.operation_body(operation))
            body = self.operation_body(operation)
            self.assertIn("v_source_version := public.jireh_amendment_scope(v_final.id,true)", body)
            self.assertIn("d.applied_version=v_source_version", body)
            self.assertIn("r.review_digest=p.review_digest", body)
            self.assertIn("v_source_documents ? id::text", body)
        self.assertIn("source_version=v_source_version", self.operation_body("tax_review_read"))
        self.assertIn("p_reviewed_at<v_source_created", self.operation_body("tax_review_append"))
        self.assertIn("NEW.reviewed_at<source_created", routine.body)


    def test_every_pin_covers_exact_emitted_body_names_properties_and_result(self):
        pins = restricted_sql.routine_pins()
        for routine in restricted_sql.routines():
            with self.subTest(signature=routine.signature):
                emitted = restricted_sql.definition(routine).split("$jireh_body$")[1]
                pin = pins[routine.signature]
                self.assertEqual(pin.source_sha256, sha256(emitted.encode("utf-8")).hexdigest())
                self.assertNotEqual(pin.source_sha256, sha256((emitted + " ").encode("utf-8")).hexdigest())
                self.assertEqual(pin.argument_names, tuple(name for name, _ in routine.arguments))
                self.assertEqual((pin.volatility, pin.set_returning, pin.result_type),
                    (routine.volatility, routine.set_returning, routine.result_type))
        self.assertFalse(restricted_sql.manifest()["database_executed"])

    def test_installer_uses_current_policy_and_assessment_migration_validators(self):
        manifest = restricted_sql.manifest()
        migration = import_module("jireh.financial_aid.migrations.0030_geographic_policy_admission")
        editor = Mock()
        editor.connection.vendor = "postgresql"
        migration.install_guards(None, editor)
        self.assertEqual(editor.execute.call_count, 3)
        for call in editor.execute.call_args_list:
            sql = call.args[0]
            name = re.search(r"CREATE OR REPLACE FUNCTION (\w+)\(", sql).group(1)
            routine = next(row for row in restricted_sql.routines() if row.name == name)
            provenance = manifest["guard_source_provenance"][routine.signature]
            path = Path(migration.__file__)
            self.assertEqual(provenance["source_file"], path.relative_to(Path(__file__).resolve().parents[1]).as_posix())
            self.assertEqual(sha256(path.read_bytes()).hexdigest(), manifest["source_files"][provenance["source_file"]])
            original = sql.split("$body$")[1]
            self.assertEqual(sha256(original.encode()).hexdigest(), provenance["original_source_sha256"])
            expected = original
            if name == "jireh_sub_aid_policy_guard":
                direct_only = "IF current_user <> session_user\n           OR terms->>"
                self.assertEqual(original.count(direct_only), 1)
                expected = original.replace(direct_only, "IF terms->>")
            if name == "jireh_sub_assessment_result_valid":
                geographic = import_module("jireh.financial_aid.migrations.0031_geographic_assessment_records")
                editor_v4 = Mock()
                editor_v4.connection.vendor = "postgresql"
                # Reuse the migration's result transformation without loading
                # unrelated historical ORM models in this settings-free suite.
                with patch.object(geographic, "_sources", return_value=(migration, migration.previous_guards()[2],
                    "    IF EXISTS (SELECT 1 FROM financial_aid_syntheticsubmittedassessment prior",
                    "    SELECT * INTO head FROM financial_aid_syntheticaidpolicyrevision")):
                    geographic.install_guards(None, editor_v4)
                expected = editor_v4.execute.call_args_list[0].args[0].split("$body$")[1]
            self.assertEqual(routine.body.replace("public.", ""), expected)

    def test_geographic_assessment_and_awards_use_scoped_journals(self):
        geographic = self.operation_body("geographic_assessment_append")
        self.assertIn("v_source_version IS DISTINCT FROM p_expected_source_version", geographic)
        self.assertIn("r.amendment_id IS NOT DISTINCT FROM v_source_decision", geographic)
        self.assertIn("r.source_version=v_source_version", geographic)
        self.assertIn("fictional-geographic-reference-tax-2025-line22-v1", geographic)
        self.assertIn("public.jireh_restricted_residence_review_read_v1(p_actor_id,v_final.id,v_source_version)", geographic)
        self.assertIn("public.jireh_restricted_tax_review_read_v1(p_actor_id,v_final.id,v_policy.id,", geographic)
        self.assertIn("IS DISTINCT FROM p_residence_receipt_id::text", geographic)
        self.assertIn("IS DISTINCT FROM p_tax_receipt_id::text", geographic)
        award = self.operation_body("geographic_student_decide")
        self.assertIn("p_residence_authenticator", award)
        self.assertIn("p_tax_confirmation_digest", award)
        self.assertIn("v_base IS DISTINCT FROM v_assessment.source_version", award)
        self.assertIn("r.amendment_id IS NOT DISTINCT FROM v_assessment.source_decision_id", award)
        self.assertIn("Restricted geographic award policy unavailable", next(
            row.body for row in restricted_sql.routines() if row.name == "jireh_sub_decision_guard"))

    def test_durable_geographic_journals_require_the_admitted_result_and_current_revision(self):
        assessment = self.operation_body("geographic_assessment_append")
        award = self.operation_body("geographic_student_decide")
        for body in (assessment, award):
            self.assertIn("g.result_sha256=pg_catalog.encode", body)
            self.assertIn("g.expires_at>pg_catalog.clock_timestamp()", body)
            self.assertIn("g.revoked_at IS NULL", body)
            self.assertIn("newer.fixture_revision>g.fixture_revision", body)
            self.assertIn("g.source_decision_id IS NOT DISTINCT FROM", body)
            self.assertIn("g.policy_revision=v_policy.revision", body)
        self.assertIn("g.fixture_sha256=p_result_payload->>'fixture_sha256'", assessment)
        self.assertIn("p_result_payload:=p_result_payload->'result'", assessment)
        self.assertIn("IF v_release IS DISTINCT FROM true THEN", award)

    def test_private_reconciliation_requires_current_bound_evidence(self):
        append = self.operation_body("private_contributor_reconciliation_append")
        current = self.operation_body("private_contributor_reconciliation_current")
        for body in (append, current):
            self.assertIn("v_count=v_valid", body)
            self.assertIn("v_basis_digest", body)
            self.assertIn("d.outcome='APPROVED'", body)
        self.assertIn("p_basis IS DISTINCT FROM v_basis", append)
        self.assertIn("p_registry_sha256 IS DISTINCT FROM v_registry", append)
        self.assertIn("r.outcome='INCLUDED'", current)
        self.assertIn("r.expires_at>pg_catalog.clock_timestamp()", current)
        self.assertIn("r.registry_sha256=v_registry", current)
        for operation in ("submit", "need_decide", "residence_review_read", "tax_review_read"):
            self.assertIn("private_contributor_reconciliation_current_v1", self.operation_body(operation))
        guard = next(row.body for row in restricted_sql.routines() if row.name == "jireh_sub_decision_guard")
        self.assertIn("private_contributor_reconciliation_current_v1", guard)

    def test_detailed_sql_catalog_matches_every_python_treatment_path(self):
        from jireh.financial_aid.detailed_financial_treatment import detailed_treatment_paths

        routine = next(row for row in restricted_sql.routines() if row.name == "jireh_sub_aid_policy_valid")
        allowed = re.search(r"detailed_allowed CONSTANT jsonb := '([^']+)'::jsonb;", routine.body)
        self.assertIsNotNone(allowed)
        self.assertEqual(json.loads(allowed.group(1)),
                         {path: dispositions[-1] for path, dispositions in detailed_treatment_paths()})
        self.assertIn("synthetic-submitted-aid-policy-v3", self.operation_body("policy_publish"))
        result = next(row for row in restricted_sql.routines() if row.name == "jireh_sub_assessment_result_valid")
        self.assertIn("synthetic-submitted-assessment-v3", result.body)
        self.assertIn("synthetic-submitted-aid-policy-v3", self.operation_body("assessment_append"))
        self.assertIn("Restricted detailed decision unavailable", self.operation_body("student_decide"))

    def test_installer_uses_explicit_owner_and_no_role_creation_or_transaction_control(self):
        for invalid in (None, "", 'owner"; DROP SCHEMA public;--', "OWNER", "x" * 64):
            with self.assertRaises(ValueError):
                restricted_sql.installation_statements(journal_role=invalid)
        statements = restricted_sql.installation_statements(journal_role="prepared_test_owner")
        self.assertEqual(len(statements), 3 * len(restricted_sql.routines()))
        self.assertTrue(all(statement.endswith('OWNER TO "prepared_test_owner";') for statement in statements[2::3]))
        self.assertTrue(all("FROM PUBLIC;" in statement for statement in statements[1::3]))
        self.assertFalse(any("CREATE ROLE " in statement or "SET ROLE " in statement or "COMMIT;" in statement
                             for statement in statements))

    def test_sql_contract_and_client_signatures_do_not_drift(self):
        operations = {operation.signature for operation in (*CORE_OPERATIONS, *SUBMITTED_AID_OPERATIONS)}
        self.assertEqual(operations, set(restricted_sql.manifest()["operation_signatures"]))
        for routine in restricted_sql.routines():
            if routine.signature in operations:
                self.assertTrue(routine.security_definer)
                self.assertNotIn("jsonb_populate_record", routine.body)
                self.assertNotIn("UPDATE public.auth_", routine.body)
                self.assertNotIn("DELETE FROM public.auth_", routine.body)

    def test_family_exact_retries_precede_open_scope_and_latest_base_checks(self):
        for name in ("amend_collect", "amend_propose", "amend_correct", "amend_request_withdraw"):
            with self.subTest(operation=name):
                body = self.operation_body(name)
                retry_end = body.index("RETURN v_prior.id;")
                self.assertLess(body.index("jireh_amendment_scope(v_final.id,false)"), retry_end)
                self.assertGreater(body.index("jireh_amendment_scope(v_final.id,true)"), retry_end)
        proposal = self.operation_body("amend_propose")
        self.assertIn("applied_version=p_expected_base_version", proposal[:proposal.index("RETURN v_prior.id;")])
        withdrawal = self.operation_body("amend_request_withdraw")
        self.assertIn("p_expected_base_version,p_reason_ciphertext", withdrawal[:withdrawal.index("RETURN v_prior.id;")])

    def test_correction_retry_requires_current_collection_and_receipt_history(self):
        body = self.operation_body("amend_correct")
        before_prior = body[:body.index("SELECT * INTO v_prior")]
        for binding in ("id=v_proposal.collection_id", "submission_id=v_final.id", "purpose='COLLECTION'",
                "actor_user_id=p_actor_id", "grant_id=v_grant.id", "grant_epoch=v_grant.updated_at",
                "withdrawn_at IS NULL", "use_version='jireh-financial-aid-consent-v1'",
                "v_grant.updated_at,v_collection.created_at"):
            with self.subTest(binding=binding):
                self.assertIn(binding, before_prior)
        retry = body[body.index("SELECT * INTO v_prior"):body.index("RETURN v_prior.id;")]
        self.assertIn("v_prior.withdrawn_at IS NOT NULL", retry)
        self.assertIn("v_grant.updated_at,v_prior.created_at", retry)
        self.assertIn("v_proposal.base_version,v_collection.id", retry)

    def test_terminal_decision_retry_keeps_fresh_authority_without_requiring_open_submission(self):
        body = self.operation_body("amend_decide")
        before_prior = body[:body.index("SELECT * INTO v_prior")]
        self.assertIn("jireh_restricted_lock_authority_v1", before_prior)
        self.assertIn("jireh_amendment_scope(v_final.id,false)", before_prior)
        self.assertNotIn("jireh_amendment_scope(v_final.id,true)", before_prior)
        new_write = body[body.index("RETURN v_prior.id;"):]
        self.assertLess(new_write.index("IF p_outcome='APPROVED' THEN"),
                        new_write.index("jireh_amendment_scope(v_final.id,true)"))

    def test_final_retry_preserves_pinned_plan_while_revalidating_consent_and_payment(self):
        body = self.operation_body("submit")
        retry = body[body.index("SELECT * INTO v_prior"):body.index("RETURN v_prior.id;")]
        self.assertIn("v_prior.plan_id", retry)
        self.assertNotIn("jireh_validate_final_snapshot", retry)
        self.assertNotIn("financial_aid_fictionalschoolplanrevision", retry)
        for gate in ("c.grant_epoch=v_grant.updated_at", "ge.created_at>cc.created_at", "cc.withdrawn_at IS NULL",
                "p.invalidated_at IS NULL", "p.fee_amount_cents=5500", "e.amount_cents=5500",
                "rev.original_id=e.id", "pg_catalog.clock_timestamp()<w.closes_at",
                "ph.confirmation_id=r.id", "w.version=(SELECT MAX(version)"):
            with self.subTest(gate=gate):
                self.assertIn(gate, retry)

    def test_need_retry_requires_current_handoff_family_and_contributor_clearance(self):
        body = self.operation_body("need_decide")
        before_prior = body[:body.index("SELECT * INTO v_prior")]
        for gate in ("handoff.id=p_handoff_id", "review.questionnaire_id=v_questionnaire.id",
                "review.questionnaire_revision=v_questionnaire.revision", "family_grant.is_active",
                "family_user.is_active", "NOT family_user.is_staff", "NOT family_user.is_superuser",
                "auth_user_groups ug", "auth_user_user_permissions up", "schools_schoolstaffaccess staff",
                "schools_fictionalcontributorexception marker", "FOR UPDATE OF family_grant,family_user"):
            with self.subTest(gate=gate):
                self.assertIn(gate, before_prior)

    def test_grant_capture_changes_only_attribution_and_pins_both_original_trigger_bindings(self):
        manifest = restricted_sql.manifest()
        signature = "public.jireh_capture_grant_transition()"
        provenance = manifest["guard_source_provenance"][signature]
        source = (Path(__file__).resolve().parents[1] / provenance["source_file"]).read_bytes()
        self.assertEqual(sha256(source).hexdigest(), manifest["source_files"][provenance["source_file"]])
        assignment = next(node for node in ast.parse(source).body if isinstance(node, ast.Assign)
            and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "CAPTURE_FUNCTION")
        original = ast.literal_eval(assignment.value).split("$body$")[1]
        self.assertEqual(sha256(original.encode()).hexdigest(), provenance["original_source_sha256"])
        capture = next(routine for routine in restricted_sql.routines() if routine.signature == signature)
        self.assertEqual(capture.body.replace("public.", ""), original.replace("CURRENT_USER", "SESSION_USER"))
        self.assertTrue(capture.security_definer)
        bindings = [trigger for trigger in manifest["triggers"] if trigger["routine_signature"] == signature]
        self.assertEqual({trigger["table"] for trigger in bindings},
            {"schools_householdaccess", "schools_schoolstaffaccess"})
        self.assertEqual(len(bindings), 2)
        self.assertTrue(all(trigger["trigger_type"] == 21 and trigger["update_columns"] == ["is_active"]
                            and trigger["deferred"] is False for trigger in bindings))

    def test_award_response_guard_pins_preserve_exact_migration_bodies(self):
        from jireh.financial_aid import award_response_db_guard as storage
        from jireh.runtime.restricted_transition_contract import AWARD_RESPONSE_TABLES, AWARD_RESPONSE_TRIGGERS

        interlock = import_module("jireh.financial_aid.migrations.0047_award_response_interlock")
        names = (storage.IMMUTABLE, storage.EVENT, storage.HEAD, storage.COMPLETE,
                 interlock.OFFER_GUARD, interlock.EVENT_GUARD, interlock.DECISION_GUARD)
        expected_deferred = {storage.COMPLETE, interlock.DECISION_GUARD}
        routines = {routine.name: routine for routine in restricted_sql.routines()}
        pins = restricted_sql.routine_pins()
        self.assertEqual(len(AWARD_RESPONSE_TRIGGERS), 10)
        for name, statement in zip(names, (*storage.SQL, *interlock.SQL), strict=True):
            with self.subTest(guard=name):
                routine = routines[name]
                self.assertEqual(routine.body, statement.split("$body$")[1])
                self.assertEqual(pins[routine.signature].source_sha256,
                    sha256(routine.body.encode("utf-8")).hexdigest())
                self.assertEqual(routine.security_definer, name in expected_deferred)
        complete = [trigger for trigger in AWARD_RESPONSE_TRIGGERS if trigger.name == storage.COMPLETE]
        self.assertEqual({trigger.table for trigger in complete}, set(AWARD_RESPONSE_TABLES))
        self.assertTrue(all(trigger.deferred and trigger.trigger_type == 21 for trigger in complete))
        successor = next(trigger for trigger in AWARD_RESPONSE_TRIGGERS if trigger.name == interlock.DECISION_GUARD)
        self.assertEqual((successor.table, successor.trigger_type, successor.deferred),
                         ("financial_aid_syntheticstudentaiddecision", 5, True))

    def test_baseline_bindings_have_reviewed_migration_provenance_without_live_body_pins(self):
        manifest = restricted_sql.manifest()
        expected = {(trigger.table, trigger.name, trigger.routine_signature, trigger.trigger_type)
                    for trigger in APPROVED_BASELINE_TRIGGERS}
        actual = set()
        for binding in manifest["baseline_trigger_bindings"]:
            actual.add((binding["table"], binding["name"], binding["routine_signature"], binding["trigger_type"]))
            source = (Path(__file__).resolve().parents[1] / binding["source_file"]).read_bytes()
            self.assertEqual(sha256(source).hexdigest(), binding["source_file_sha256"])
            self.assertIn(binding["name"].encode(), source)
            self.assertNotIn(binding["routine_signature"], restricted_sql.routine_pins())
        self.assertEqual(actual, expected)


class PackagedManifestAuditTests(unittest.TestCase):
    def setUp(self):
        self.fixture = catalog_fixtures.TransitionAuditTests()
        self.fixture.setUp()
        self.fixture.pins = restricted_sql.routine_pins()
        operations = set(restricted_sql.manifest()["operation_signatures"])
        self.fixture.routines = []
        for routine in restricted_sql.routines():
            execute = routine.signature in operations
            self.fixture.routines.append(dict(signature=routine.signature, owner="transition_owner",
                security_definer=routine.security_definer, source=routine.body, language=routine.language,
                result_type=routine.result_type, argument_names=[name for name, _ in routine.arguments],
                input_only=True, set_returning=routine.set_returning, strict=False, planner_support=False,
                config=["search_path=pg_catalog, public, pg_temp"], public_execute=False,
                runtime_execute=execute, reachable_execute=execute, runtime_granted=execute, runtime_grant_option=False,
                kind="f", variadic=False, argument_defaults=0, volatility=routine.volatility, parallel="u", leakproof=False))
        self.fixture.triggers = [dict(table=value["table"], name=value["name"], routine=value["routine_signature"],
            trigger_type=value["trigger_type"], deferrable=value["deferred"], initially_deferred=value["deferred"],
            constraint=value["deferred"], enabled="O", condition=None, arguments=0,
            columns=value.get("update_columns", []), internal=False)
            for value in (*restricted_sql.manifest()["triggers"], *restricted_sql.manifest()["baseline_trigger_bindings"])]
        existing = {value["name"] for value in self.fixture.tables}
        for operation in restricted_sql.expected_operations():
            for name in operation.protected_tables:
                if name not in existing:
                    self.fixture.tables.append(dict(name=name, kind="r", owner_reachable=False,
                        raw_write=False, can_select=True, reachable_read=True))
                    existing.add(name)

    def audit(self, **overrides):
        arguments = dict(expected_operations=restricted_sql.expected_operations(),
            expected_guards=restricted_sql.expected_guards(), expected_triggers=restricted_sql.expected_triggers())
        return self.fixture.audit(**(arguments | overrides))

    def _assert_admitted_private_receipt(self, name, signature):
        self.assertIn(name, {table for op in restricted_sql.expected_operations() for table in op.protected_tables})
        table = next(row for row in self.fixture.tables if row["name"] == name)
        self.assertFalse(table["can_select"])
        self.assertTrue(self.audit().candidate_boundary_pass)
        for field in ("can_select", "reachable_read", "raw_write", "owner_reachable"):
            with self.subTest(field=field):
                table[field] = True
                self.assertIn("protected_table_acl_invalid:" + name, self.audit().blocking_reasons)
                table[field] = False
        self.assertTrue(self.audit().candidate_boundary_pass)
        read = next(row for row in self.fixture.routines if row["signature"] == signature)
        self.assertEqual(read["result_type"], "jsonb")
        read["result_type"] = "uuid"
        self.assertFalse(self.audit().candidate_boundary_pass)


    def test_award_response_manifest_denies_missing_guard_or_changed_binding(self):
        from jireh.runtime.restricted_transition_contract import AWARD_RESPONSE_TRIGGERS

        self.assertTrue(self.audit().candidate_boundary_pass)
        for trigger in AWARD_RESPONSE_TRIGGERS:
            row = next(value for value in self.fixture.triggers
                if (value["table"], value["name"]) == (trigger.table, trigger.name))
            with self.subTest(trigger=trigger.name, table=trigger.table):
                row["enabled"] = "D"
                self.assertIn("protected_trigger_invalid:" + trigger.table + ":" + trigger.name,
                              self.audit().blocking_reasons)
                row["enabled"] = "O"
        for name in ("jireh_award_response_complete", "jireh_award_successor_complete"):
            signature = "public." + name + "()"
            previous = self.fixture.pins[signature]
            self.fixture.pins[signature] = replace(previous, security_definer=False)
            self.assertFalse(self.audit().candidate_boundary_pass)
            self.fixture.pins[signature] = previous
        self.assertTrue(self.audit().candidate_boundary_pass)

    def test_admitted_tax_operations_do_not_admit_raw_table_reads(self):
        self._assert_admitted_private_receipt("financial_aid_synthetictaxwagereview",
            "public.jireh_restricted_tax_review_read_v1(integer,uuid,uuid,text)")

    def test_admitted_residence_operations_do_not_admit_raw_table_reads(self):
        self._assert_admitted_private_receipt("financial_aid_syntheticresidencereview",
            "public.jireh_restricted_residence_review_read_v1(integer,uuid,integer)")

    def test_legitimate_immutable_and_set_returning_helpers_require_exact_pins(self):
        result = self.audit()
        self.assertTrue(result.candidate_boundary_pass, result.blocking_reasons)
        immutable = next(row for row in self.fixture.routines if row["signature"] == "public.jireh_sub_aid_keys(jsonb,text[])")
        immutable["volatility"] = "v"
        self.assertFalse(self.audit().candidate_boundary_pass)
        immutable["volatility"] = "i"
        latest = next(row for row in self.fixture.routines if row["signature"] == "public.jireh_sub_aid_latest(uuid,uuid)")
        latest["set_returning"] = False
        self.assertFalse(self.audit().candidate_boundary_pass)
        latest["set_returning"] = True
        latest["result_type"] = "public.unreviewed_decision"
        self.assertFalse(self.audit().candidate_boundary_pass)

    def test_extra_manifest_cannot_drop_core_or_deferred_owner_context(self):
        self.assertFalse(self.audit(expected_guards=restricted_sql.expected_guards()[:-1]).candidate_boundary_pass)
        triggers = restricted_sql.expected_triggers()
        for index in range(len(triggers)):
            with self.subTest(omitted_trigger=triggers[index].name):
                result = self.audit(expected_triggers=triggers[:index] + triggers[index + 1:])
                self.assertEqual(result.blocking_reasons, ("reviewed_transition_manifest_missing_or_invalid",))
        self.fixture.connection.cursor.assert_not_called()
        signature = "public.jireh_sub_decision_atomic_guard()"
        self.fixture.pins[signature] = replace(self.fixture.pins[signature], security_definer=False)
        self.assertFalse(self.audit().candidate_boundary_pass)

    def test_core_mutating_guards_cannot_be_reclassified_as_immutable(self):
        signature = GUARD_ROUTINES[0].signature
        self.fixture.pins[signature] = replace(self.fixture.pins[signature], volatility="i")
        self.assertFalse(self.audit().candidate_boundary_pass)

    def test_grant_capture_cannot_be_reclassified_as_invoker(self):
        signature = "public.jireh_capture_grant_transition()"
        self.fixture.pins[signature] = replace(self.fixture.pins[signature], security_definer=False)
        self.assertEqual(self.audit().blocking_reasons, ("reviewed_transition_manifest_missing_or_invalid",))


if __name__ == "__main__":
    unittest.main()
