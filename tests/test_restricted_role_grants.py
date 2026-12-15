"""Offline boundary checks; no database connection or SQL execution."""
import json
from importlib.resources import files
import re
import unittest

from jireh.runtime.restricted_sql import routines
from jireh.runtime.restricted_sql.role_grants import (
    CUSTOMER, JOURNAL_OWNER, OPERATOR, OPERATION_SIGNATURES, PROTECTED_TABLES,
    ROLE_GRANTS, acl_statements, privilege_inventory,
)


SCHEMA = files("jireh.runtime.restricted_sql").joinpath("schema_snapshot.json")
ROLES = dict(customer_role="fixture_customer", operator_role="fixture_operator",
             journal_role="fixture_journal", migration_role="fixture_migration")


class RoleGrantsTests(unittest.TestCase):
    def test_explicit_columns_exist_and_insert_lists_cover_current_orm_rows(self):
        schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
        inventory = privilege_inventory()
        for surface, grants in inventory.items():
            for table, grant in grants.items():
                with self.subTest(surface=surface, table=table):
                    columns = {column["name"] for column in schema[table]["columns"]}
                    self.assertLessEqual(set(grant["update"]), columns)
                    if grant["insert"]:
                        self.assertEqual(set(grant["insert"]), columns)
                        self.assertTrue(all(column["type"] not in ("AutoField", "BigAutoField", "SmallAutoField")
                                            for column in schema[table]["columns"] if column["primary_key"]))

    def test_private_contributor_evidence_is_append_only_for_the_journal(self):
        table = "financial_aid_syntheticcontributorevidence"
        self.assertNotIn(table, CUSTOMER)
        self.assertNotIn(table, OPERATOR)
        grant = JOURNAL_OWNER[table]
        self.assertEqual(set(grant.select), {"id", "application_id", "actor_user_id", "grant_id", "member_id",
            "action_id", "questionnaire_revision", "revision", "grant_sha256", "policy_sha256",
            "reporting_year", "balance_date", "ciphertext"})
        self.assertEqual(set(grant.insert), set(grant.select) | {"created_at", "updated_at"})
        self.assertEqual((grant.update, grant.delete), ((), False))
        statements = acl_statements(**ROLES)
        columns = ", ".join(f'"{column}"' for column in grant.select)
        inserts = ", ".join(f'"{column}"' for column in grant.insert)
        self.assertIn(f'GRANT SELECT ({columns}), INSERT ({inserts}) ON TABLE "public"."{table}" TO "fixture_journal";',
                      statements)

    def _assert_private_receipt_is_journal_only(self, table):
        self.assertNotIn(table, CUSTOMER)
        self.assertNotIn(table, OPERATOR)
        grant = JOURNAL_OWNER[table]
        self.assertTrue(grant.select)
        self.assertTrue(grant.insert)
        self.assertEqual((grant.update, grant.delete), ((), False))
        statements = acl_statements(**ROLES)
        grants = [sql for sql in statements if sql.startswith("GRANT") and f'ON TABLE "public"."{table}"' in sql]
        self.assertTrue(grants)
        self.assertTrue(all(sql.endswith('TO "fixture_journal";') for sql in grants))


    def test_private_correspondence_is_journal_only(self):
        self._assert_private_receipt_is_journal_only("financial_aid_syntheticinformationrequestevent")
        self.assertNotIn("schools_verifiedrecoverycontact", CUSTOMER)
        self.assertNotIn("schools_verifiedrecoverycontact", OPERATOR)
        self.assertEqual(JOURNAL_OWNER["schools_verifiedrecoverycontact"].update, ())

    def test_award_response_has_no_raw_http_access_and_bounded_journal_grants(self):
        from jireh.runtime.restricted_transition_contract import AWARD_RESPONSE_APPEND, AWARD_RESPONSE_READ, AWARD_RESPONSE_TABLES

        self.assertIn(AWARD_RESPONSE_READ.signature, OPERATION_SIGNATURES)
        self.assertIn(AWARD_RESPONSE_APPEND.signature, OPERATION_SIGNATURES)
        for table, update in zip(AWARD_RESPONSE_TABLES, (("id",), ("count", "tail_sha256", "authenticator"), ())):
            self.assertNotIn(table, CUSTOMER)
            self.assertNotIn(table, OPERATOR)
            grant = JOURNAL_OWNER[table]
            self.assertTrue(grant.select)
            self.assertTrue(grant.insert)
            self.assertEqual((grant.update, grant.delete), (update, False))

    def test_private_tax_receipt_is_journal_only(self):
        self._assert_private_receipt_is_journal_only("financial_aid_synthetictaxwagereview")

    def test_private_residence_receipt_is_journal_only(self):
        self._assert_private_receipt_is_journal_only("financial_aid_syntheticresidencereview")

    def test_private_contributor_receipt_is_journal_only(self):
        self._assert_private_receipt_is_journal_only("financial_aid_syntheticcontributorevidencereview")

    def test_private_reconciliation_receipt_is_journal_only(self):
        self._assert_private_receipt_is_journal_only("financial_aid_syntheticcontributorreconciliation")

    def test_synthetic_financial_scope_is_customer_read_only(self):
        table = "schools_syntheticfinancialscopeadmission"
        grant = CUSTOMER[table]
        self.assertEqual((grant.select, grant.insert, grant.update, grant.delete), (True, (), (), False))
        self.assertNotIn(table, OPERATOR)
        journal = JOURNAL_OWNER[table]
        self.assertEqual(journal.select, ("id", "school_id", "household_id", "academic_year_id", "revoked_at"))
        self.assertEqual((journal.insert, journal.update, journal.delete), ((), ("id",), False))
        statements = acl_statements(**ROLES)
        grants = [sql for sql in statements if sql.startswith("GRANT") and f'ON TABLE "public"."{table}"' in sql]
        self.assertEqual(grants, [
            f'GRANT SELECT ON TABLE "public"."{table}" TO "fixture_customer";',
            'GRANT SELECT ("id", "school_id", "household_id", "academic_year_id", "revoked_at"), UPDATE ("id") '
            f'ON TABLE "public"."{table}" TO "fixture_journal";',
        ])

    def test_tax_pack_customer_reads_and_journal_reads_only_inventory_metadata(self):
        table = "financial_aid_synthetictaxpackadmission"
        self.assertNotIn(table, OPERATOR)
        for grants in (CUSTOMER, JOURNAL_OWNER):
            grant = grants[table]
            self.assertEqual((grant.insert, grant.update, grant.delete), ((), (), False))
        self.assertIs(CUSTOMER[table].select, True)
        self.assertEqual(JOURNAL_OWNER[table].select, ("scope_id", "application_id", "inventory", "revoked_at"))

    def test_geographic_admission_limits_journal_to_relation_and_digest_metadata(self):
        table = "financial_aid_syntheticgeographicassessmentadmission"
        self.assertIs(CUSTOMER[table].select, True)
        self.assertNotIn(table, OPERATOR)
        self.assertEqual(set(JOURNAL_OWNER[table].select), {
            "scope_id", "submission_id", "source_version", "source_decision_id", "policy_id", "policy_revision",
            "plan_id", "created_at", "fixture_id", "fixture_revision", "fixture_sha256", "result_sha256",
            "expires_at", "revoked_at",
        })
        for grants in (CUSTOMER, JOURNAL_OWNER):
            grant = grants[table]
            self.assertEqual((grant.insert, grant.update, grant.delete), ((), (), False))

    def test_durable_contributor_grant_is_read_only(self):
        table = "financial_aid_syntheticcontributorgrant"
        self.assertEqual((CUSTOMER[table].select, CUSTOMER[table].insert,
                          CUSTOMER[table].update, CUSTOMER[table].delete), (True, (), (), False))
        self.assertNotIn(table, OPERATOR)
        grant = JOURNAL_OWNER[table]
        self.assertEqual(grant.select, ("id", "application_id", "user_id", "member_id",
                                       "questionnaire_revision", "expires_at", "binding_sha256", "revoked_at"))
        self.assertEqual((grant.insert, grant.update, grant.delete), ((), (), False))

    def test_supporting_document_admission_is_customer_read_only(self):
        table = "financial_aid_syntheticsupportingdocumentadmission"
        grant = CUSTOMER[table]
        self.assertEqual((grant.select, grant.insert, grant.update, grant.delete), (True, (), (), False))
        self.assertNotIn(table, OPERATOR)
        self.assertNotIn(table, JOURNAL_OWNER)
        grants = [statement for statement in acl_statements(**ROLES)
                  if statement.startswith("GRANT") and f'ON TABLE "public"."{table}"' in statement]
        self.assertEqual(grants, [f'GRANT SELECT ON TABLE "public"."{table}" TO "fixture_customer";'])

    def test_customer_protected_tables_are_select_only(self):
        for table in PROTECTED_TABLES:
            with self.subTest(table=table):
                grant = CUSTOMER[table]
                self.assertTrue(grant.select)
                self.assertEqual((grant.insert, grant.update, grant.delete), ((), (), False))

    def test_operator_has_no_financial_or_grant_transition_access(self):
        self.assertFalse(any(table.startswith("financial_aid_") for table in OPERATOR))
        self.assertNotIn("schools_granttransitionevent", OPERATOR)
        self.assertFalse(PROTECTED_TABLES.intersection(OPERATOR))

    def test_http_auth_user_can_only_record_login_and_lock(self):
        for grants in (CUSTOMER, OPERATOR):
            grant = grants["auth_user"]
            self.assertEqual((grant.insert, grant.update, grant.delete), ((), ("last_login",), False))

    def test_http_permission_memberships_are_read_only_and_private_lock_owner_is_narrow(self):
        tables = ("auth_permission", "auth_group", "django_content_type", "auth_user_groups",
                  "auth_user_user_permissions", "auth_group_permissions")
        for table in tables:
            self.assertEqual((CUSTOMER[table].insert, CUSTOMER[table].update, CUSTOMER[table].delete), ((), (), False))
            self.assertNotIn(table, OPERATOR)
        for table in ("auth_permission", "auth_user_groups", "auth_user_user_permissions", "auth_group_permissions"):
            self.assertEqual(JOURNAL_OWNER[table].update, ("id",))
            self.assertFalse(JOURNAL_OWNER[table].insert)

    def test_grants_allow_id_locks_but_no_direct_creation_or_revocation(self):
        self.assertFalse(CUSTOMER["schools_householdaccess"].insert)
        self.assertEqual(CUSTOMER["schools_householdaccess"].update, ("id",))
        self.assertEqual(CUSTOMER["schools_schoolstaffaccess"].update, ("id",))
        self.assertFalse(CUSTOMER["schools_schoolstaffaccess"].insert)
        self.assertNotIn("schools_householdaccess", OPERATOR)
        self.assertFalse(OPERATOR["schools_schoolstaffaccess"].update)
        self.assertNotIn("schools_schoolgrantdecisionevent", CUSTOMER)

    def test_customer_status_is_function_only(self):
        grant = CUSTOMER["financial_aid_aidapplication"]
        self.assertEqual(grant.update, ("updated_at",))
        self.assertIn("status", grant.insert)
        self.assertEqual(JOURNAL_OWNER["financial_aid_aidapplication"].update, ("status", "updated_at"))
        self.assertFalse(JOURNAL_OWNER["financial_aid_aidapplication"].insert)

    def test_operator_writes_match_only_mounted_login_and_preparation(self):
        writable = {table for table, grant in OPERATOR.items() if grant.insert or grant.update or grant.delete}
        self.assertEqual(writable, {
            "auth_user", "schools_restrictedoperatorsession", "schools_loginattemptbudget", "schools_school",
            "schools_operatorwebauthncredential", "schools_operatorwebauthnchallenge",
            "schools_schoolsetupintent", "schools_schoolpreparationevent",
        })
        self.assertEqual(OPERATOR["schools_school"].update, ("updated_at",))
        self.assertEqual(OPERATOR["schools_schoolsetupintent"].update, ("id",))
        self.assertFalse(OPERATOR["schools_operatorwebauthnactionintent"].insert)

    def test_customer_cannot_directly_issue_consume_or_rebind_proofs(self):
        for table in ("schools_householdinvitation", "schools_mailboxchallenge", "schools_schoolinvitationevent"):
            self.assertFalse(CUSTOMER[table].insert)
            self.assertFalse(CUSTOMER[table].update)
            self.assertFalse(CUSTOMER[table].delete)

    def test_owner_covers_reviewed_sql_reads_but_not_fixture_issuance(self):
        schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
        references = {table for table in schema if any(
            re.search(r"(?<![a-z0-9_])" + re.escape(table) + r"(?![a-z0-9_])", row.body)
            for row in routines())}
        self.assertEqual(set(JOURNAL_OWNER), set(references))
        self.assertEqual({table for table, grant in JOURNAL_OWNER.items() if grant.insert},
                         (PROTECTED_TABLES - {"financial_aid_syntheticpaymentevent", "financial_aid_syntheticintakewindow"})
                         | {"schools_householdaccess", "schools_schoolinvitationevent", "financial_aid_syntheticresidencereview",
                            "financial_aid_synthetictaxwagereview", "financial_aid_syntheticcontributorevidencereview",
                            "financial_aid_syntheticcontributorevidence", "financial_aid_syntheticcontributorreconciliation",
                            "financial_aid_syntheticdirectorawardsessionevent", "financial_aid_syntheticinformationrequestevent",
                            "financial_aid_syntheticawardresponseoffer", "financial_aid_syntheticawardresponsehead",
                            "financial_aid_syntheticawardresponseevent"})
        self.assertEqual({table for table, grant in JOURNAL_OWNER.items() if grant.delete}, set())

    def test_director_award_events_are_scoped_journal_only(self):
        table = "financial_aid_syntheticdirectorawardsessionevent"
        self.assertNotIn(table, CUSTOMER)
        self.assertNotIn(table, OPERATOR)
        grant = JOURNAL_OWNER[table]
        self.assertTrue(grant.select)
        self.assertIn("payload_ciphertext", grant.insert)
        self.assertFalse(grant.update)
        self.assertFalse(grant.delete)
        routine = next(row for row in routines() if row.name == "jireh_director_session_event_guard")
        self.assertFalse(routine.security_definer)
        self.assertIn("prior.stage='PREVIEWED' AND NEW.stage='COMMITTED'", routine.body)
        self.assertIn("prior.stage='COMMITTED' AND NEW.stage='VERIFIED'", routine.body)

    def test_session_columns_and_roles_are_isolated(self):
        statements = acl_statements(**ROLES)
        session_tables = {"django_session", "schools_restrictedcustomersession", "schools_restrictedoperatorsession"}
        for surface, grants in ROLE_GRANTS.items():
            allowed = "schools_restricted" + surface + "session"
            self.assertEqual(set(grants) & session_tables,
                             set() if surface == "journal_owner" else {allowed})
            if surface != "journal_owner":
                columns = '"session_key", "session_data", "expire_date"'
                updates = '"session_data", "expire_date"'
                self.assertIn(f'GRANT SELECT ({columns}), INSERT ({columns}), UPDATE ({updates}), DELETE '
                              f'ON TABLE "public"."{allowed}" TO "fixture_{surface}";', statements)

    def test_session_is_the_only_delete_grant(self):
        for surface, grants in ROLE_GRANTS.items():
            expected = set() if surface == "journal_owner" else {"schools_restricted" + surface + "session"}
            self.assertEqual({table for table, grant in grants.items() if grant.delete}, expected)

    def test_operations_are_exact_and_only_customer_gets_execute(self):
        statements = acl_statements(**ROLES)
        execute = [sql for sql in statements if sql.startswith("GRANT EXECUTE")]
        self.assertEqual(len(execute), 42)
        self.assertEqual(len(set(OPERATION_SIGNATURES)), 42)
        self.assertEqual(set(execute), {
            f'GRANT EXECUTE ON FUNCTION {signature} TO "fixture_customer";'
            for signature in OPERATION_SIGNATURES
        })
        for signature in OPERATION_SIGNATURES:
            self.assertIn(f'REVOKE ALL PRIVILEGES ON FUNCTION {signature} FROM PUBLIC, "fixture_customer", "fixture_operator";', statements)

    def test_sql_resets_table_and_column_acls_and_has_no_wildcard_mutation_grants(self):
        statements = acl_statements(**ROLES)
        schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
        for table in schema:
            target = f'ON TABLE "public"."{table}" FROM PUBLIC, "fixture_customer", "fixture_operator", "fixture_journal";'
            self.assertIn("REVOKE ALL PRIVILEGES " + target, statements)
            self.assertTrue(any(sql.startswith("REVOKE ALL PRIVILEGES (") and sql.endswith(target) for sql in statements))
        for sql in statements:
            if sql.startswith("GRANT"):
                self.assertNotRegex(sql, r"\b(?:INSERT|UPDATE)\s*(?:,|ON)")
                self.assertNotRegex(sql, r"\b(?:ALL|CREATE|REFERENCES|TRIGGER|TRUNCATE|SEQUENCE)\b")
                self.assertNotIn("WITH GRANT OPTION", sql)
            self.assertNotIn('TO "fixture_migration"', sql)
            self.assertNotRegex(sql, r"^(?:ALTER|CREATE|DROP|BEGIN|COMMIT)\b")
            self.assertNotIn("ALL TABLES IN SCHEMA", sql)
            self.assertNotIn("CASCADE", sql)

    def test_identifiers_are_explicit_distinct_and_nonadministrative(self):
        for invalid in (None, "", "Role", "x; DROP ROLE x", "x\"", "a.b", "a" * 64,
                        "public", "postgres", "current_user", "session_user", "pg_write_all_data"):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    acl_statements(**(ROLES | {"customer_role": invalid}))
        with self.assertRaises(ValueError):
            acl_statements(**(ROLES | {"journal_role": ROLES["customer_role"]}))
        with self.assertRaises(ValueError):
            acl_statements(**(ROLES | {"migration_role": ROLES["operator_role"]}))

if __name__ == "__main__":
    unittest.main()
