"""PostgreSQL enforcement and history-preserving explicit-cost downgrade checks."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from hashlib import sha256
from importlib import import_module
import json
from uuid import uuid4

from django.apps import apps
from django.db import IntegrityError, OperationalError, connection, transaction
from django.db.migrations.exceptions import IrreversibleError
from django.test import TransactionTestCase, override_settings

from . import test_submitted_aid as aid_fixtures
from .models import SyntheticAidPolicyRevision, SyntheticSubmittedAssessment
from .submitted_aid import read_submitted_assessment, record_synthetic_aid_policy
from .submitted_aid_policy import canonical


def _policy_valid(payload):
    with connection.cursor() as cursor:
        cursor.execute("SELECT jireh_sub_aid_policy_valid(%s::jsonb)", [json.dumps(payload)])
        return cursor.fetchone()[0]


def _result_valid(result, policy, plan, selections):
    with connection.cursor() as cursor:
        cursor.execute("SELECT jireh_sub_assessment_result_valid(%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb)",
                       [json.dumps(value) for value in (result, policy, plan, selections)])
        return cursor.fetchone()[0]


def _raw_insert(model, values):
    fields = model._meta.concrete_fields
    table = connection.ops.quote_name(model._meta.db_table)
    columns = ", ".join(connection.ops.quote_name(field.column) for field in fields)
    marks = ", ".join("%s" for _ in fields)
    parameters = [field.get_db_prep_save(values[field.attname], connection=connection) for field in fields]
    with connection.cursor() as cursor:
        cursor.execute(f"INSERT INTO {table} ({columns}) VALUES ({marks})", parameters)


def _row_values(row):
    return {field.attname: getattr(row, field.attname) for field in row._meta.concrete_fields}


def _explicit_policy(payload):
    result = deepcopy(payload)
    result.update(schema="synthetic-submitted-aid-policy-v2", calculation_version="synthetic-arithmetic-v2",
                  household_costs={"discount_mode": "VERIFIED_PER_STUDENT_AMOUNTS"})
    return result


def _restore_v1():
    migration = import_module("jireh.financial_aid.migrations.0024_explicit_household_costs")
    with connection.schema_editor(atomic=False) as schema_editor:
        migration.restore_v1_guards(apps, schema_editor)


def _validator_definitions():
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_get_functiondef('jireh_sub_aid_policy_valid(jsonb)'::regprocedure), "
                       "pg_get_functiondef('jireh_sub_assessment_result_valid(jsonb,jsonb,jsonb,jsonb)'::regprocedure)")
        return cursor.fetchone()


class _PostgresFixture:
    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL raw-write and transactional migration guards required.")
        self.setUpTestData()
        super().setUp()

    def prospective_assessment(self):
        with transaction.atomic():
            values = _row_values(self.assess())
            transaction.set_rollback(True)
        self.assertTrue(_result_valid(values["result_payload"], self.payload,
                                      self.plan.plan_payload, self.original.selection_ids))
        with transaction.atomic():
            _raw_insert(SyntheticSubmittedAssessment, values)
            self.assertTrue(SyntheticSubmittedAssessment.objects.filter(pk=values["id"]).exists())
            transaction.set_rollback(True)
        return values

    def prospective_policy(self, payload):
        with transaction.atomic():
            row = record_synthetic_aid_policy(user=self.fixture["director_a"],
                school_id=self.scope["school_id"], academic_year_id=self.scope["academic_year_id"],
                plan_id=self.plan.pk, action_id=uuid4(), expected_revision=self.policy_record.revision,
                version=f"fixture-prospective-{self.policy_record.revision + 1}", policy_payload=payload)
            values = _row_values(row)
            transaction.set_rollback(True)
        self.assertTrue(_policy_valid(payload))
        with transaction.atomic():
            _raw_insert(SyntheticAidPolicyRevision, values)
            self.assertTrue(SyntheticAidPolicyRevision.objects.filter(pk=values["id"]).exists())
            transaction.set_rollback(True)
        return values

    def assert_result_refused(self, values, result):
        self.assertFalse(_result_valid(result, self.payload, self.plan.plan_payload, self.original.selection_ids))
        with self.assertRaisesRegex(IntegrityError, "Bound encrypted assessment and normalized result required"), transaction.atomic():
            _raw_insert(SyntheticSubmittedAssessment, values | {"result_payload": result})
        self.assertFalse(SyntheticSubmittedAssessment.objects.filter(pk=values["id"]).exists())


@override_settings(**aid_fixtures._SETTINGS)
class ExplicitCostPostgresTests(_PostgresFixture, aid_fixtures.ThreeStudentFixtureMixin, TransactionTestCase):
    def test_raw_assessments_require_v2_schema_bounded_discounts_and_exact_selected_children(self):
        values = self.prospective_assessment()
        invalid = {}
        result = deepcopy(values["result_payload"])
        result["schema"] = "synthetic-submitted-assessment-v1"
        invalid["v1_result_with_v2_policy"] = result
        result = deepcopy(values["result_payload"])
        result["students"][0]["sibling_discount_cents"] = result["students"][0]["tuition_cents"] + 1
        invalid["discount_exceeds_tuition"] = result
        result = deepcopy(values["result_payload"])
        del result["students"][0]["sibling_discount_cents"]
        invalid["missing_explicit_discount"] = result
        result = deepcopy(values["result_payload"])
        result["household_recommendation_cents"] -= result["students"].pop()["recommendation_cents"]
        invalid["missing_selected_child"] = result
        result = deepcopy(values["result_payload"])
        result["students"][2]["selection_id"] = result["students"][0]["selection_id"]
        invalid["duplicate_selected_child"] = result
        result = deepcopy(values["result_payload"])
        result["students"][2]["selection_id"] = str(uuid4())
        invalid["unselected_child"] = result
        for reason, result in invalid.items():
            with self.subTest(reason=reason):
                self.assert_result_refused(values, result)
        self.assertEqual(SyntheticSubmittedAssessment.objects.count(), 0)

    def test_raw_policy_requires_exact_explicit_cost_mode_with_matching_calculation_version(self):
        values = self.prospective_policy(self.payload)
        invalid = {}
        payload = deepcopy(self.payload)
        del payload["household_costs"]
        invalid["missing_cost_mode"] = payload
        payload = deepcopy(self.payload)
        payload["household_costs"] = {"discount_mode": "INFER_SIBLING_RATE"}
        invalid["inferred_cost_mode"] = payload
        payload = deepcopy(self.payload)
        payload["household_costs"]["fallback_discount_cents"] = 0
        invalid["extra_cost_default"] = payload
        payload = deepcopy(self.payload)
        payload["calculation_version"] = "synthetic-arithmetic-v1"
        invalid["v1_calculation_with_v2_policy"] = payload
        for reason, payload in invalid.items():
            with self.subTest(reason=reason):
                self.assertFalse(_policy_valid(payload))
                changed = values | {"policy_payload": payload, "policy_sha256": sha256(canonical(payload)).hexdigest()}
                with self.assertRaisesRegex(IntegrityError, "Exact scoped policy version and complete rules required"), transaction.atomic():
                    _raw_insert(SyntheticAidPolicyRevision, changed)
        self.assertEqual(SyntheticAidPolicyRevision.objects.count(), 2)

    def test_reverse_refuses_explicit_policy_and_retains_assessment_decision_and_audit_history(self):
        definitions = _validator_definitions()
        policy_values = _row_values(self.policy_record)
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())
        with self.assertRaisesRegex(IrreversibleError, "Retain explicit household-cost history"), transaction.atomic():
            _restore_v1()
        self.policy_record.refresh_from_db()
        self.assertEqual(_row_values(self.policy_record), policy_values)
        assessment = self.assess()
        decision = self.decide_aid(assessment)
        history = [(row, _row_values(row)) for row in (self.original, self.policy_record, assessment, decision, decision.audit)]
        with self.assertRaisesRegex(IrreversibleError, "Retain explicit household-cost history"), transaction.atomic():
            _restore_v1()
        for row, before in history:
            row.refresh_from_db()
            self.assertEqual(_row_values(row), before)
        self.assertEqual(_validator_definitions(), definitions)
        self.assertTrue(_policy_valid(self.payload))
        self.assertTrue(read_submitted_assessment(**self.director_scope, assessment_id=assessment.pk)["current"])


@override_settings(**aid_fixtures._SETTINGS)
class ExplicitCostV1PostgresTests(_PostgresFixture, aid_fixtures.SubmittedAidFixtureMixin, TransactionTestCase):
    def test_raw_v2_result_is_refused_under_an_otherwise_valid_v1_policy(self):
        values = self.prospective_assessment()
        result = deepcopy(values["result_payload"])
        result["schema"] = "synthetic-submitted-assessment-v2"
        self.assert_result_refused(values, result)

    def test_reverse_permits_v1_history_and_preserves_replay(self):
        assessment = self.assess()
        decision = self.decide_aid(assessment)
        history = [(row, _row_values(row)) for row in (self.original, self.policy_record, assessment, decision, decision.audit)]
        original = read_submitted_assessment(**self.director_scope, assessment_id=assessment.pk)
        definitions = _validator_definitions()
        explicit_policy = _explicit_policy(self.payload)
        self.assertTrue(_policy_valid(explicit_policy))
        with transaction.atomic():
            _restore_v1()
            self.assertTrue(_policy_valid(self.payload))
            self.assertFalse(_policy_valid(explicit_policy))
            self.assertTrue(_result_valid(assessment.result_payload, self.payload,
                                          self.plan.plan_payload, self.original.selection_ids))
            self.assertEqual(read_submitted_assessment(**self.director_scope, assessment_id=assessment.pk), original)
            transaction.set_rollback(True)
        for row, before in history:
            row.refresh_from_db()
            self.assertEqual(_row_values(row), before)
        self.assertEqual(_validator_definitions(), definitions)
        self.assertTrue(_policy_valid(explicit_policy))

    def test_reverse_locks_block_a_competing_v2_insert_until_transaction_finishes(self):
        values = self.prospective_policy(_explicit_policy(self.payload))

        def competing_insert():
            try:
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute("SET LOCAL lock_timeout = '250ms'")
                        cursor.execute("SET LOCAL statement_timeout = '3s'")
                    _raw_insert(SyntheticAidPolicyRevision, values)
                    transaction.set_rollback(True)
                return "inserted"
            except OperationalError as exc:
                return getattr(exc.__cause__, "sqlstate", None)
            finally:
                connection.close()

        definitions = _validator_definitions()
        with transaction.atomic():
            _restore_v1()
            with connection.cursor() as cursor:
                cursor.execute("SELECT relation::regclass::text FROM pg_locks WHERE pid=pg_backend_pid() "
                               "AND mode='ShareRowExclusiveLock' AND granted AND relation IN "
                               "('financial_aid_syntheticaidpolicyrevision'::regclass, "
                               "'financial_aid_syntheticsubmittedassessment'::regclass)")
                self.assertEqual({row[0] for row in cursor.fetchall()}, {
                    "financial_aid_syntheticaidpolicyrevision", "financial_aid_syntheticsubmittedassessment"})
            with ThreadPoolExecutor(max_workers=1) as executor:
                outcome = executor.submit(competing_insert).result(timeout=10)
            self.assertEqual(outcome, "55P03", "The competing writer must be blocked by the retained table lock.")
            transaction.set_rollback(True)
        self.assertEqual(_validator_definitions(), definitions)
        with transaction.atomic():
            _raw_insert(SyntheticAidPolicyRevision, values)
            self.assertTrue(SyntheticAidPolicyRevision.objects.filter(pk=values["id"]).exists())
            transaction.set_rollback(True)
        self.assertEqual(SyntheticAidPolicyRevision.objects.count(), 1)


class ExplicitCostEmptyReversePostgresTests(TransactionTestCase):
    def test_reverse_permits_empty_history_and_rollback_restores_v2_validators(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL transactional migration guards required.")
        self.assertFalse(SyntheticAidPolicyRevision.objects.exists())
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())
        definitions = _validator_definitions()
        with transaction.atomic():
            _restore_v1()
            self.assertNotEqual(_validator_definitions(), definitions)
            self.assertFalse(SyntheticAidPolicyRevision.objects.exists())
            self.assertFalse(SyntheticSubmittedAssessment.objects.exists())
            transaction.set_rollback(True)
        self.assertEqual(_validator_definitions(), definitions)
