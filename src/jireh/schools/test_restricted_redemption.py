"""Actual-login PostgreSQL checks for the restricted first-household boundary."""
import os
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.db import connection, transaction
from django.test import TransactionTestCase
from django.utils import timezone

from jireh.runtime import restricted_sql
from jireh.runtime.restricted_sql.role_grants import acl_statements
from jireh.runtime.restricted_transition_audit import HTTP_PRIVATE_TABLES, _ROLE_SQL, _TABLE_SQL
from jireh.runtime.restricted_transition_contract import CORE_OPERATIONS, DURABLE_CUSTOMER_ROLE_PREFIX

from .attempt_budget import charge_redemption_attempt
from .invitations import issue_household_invitation, revoke_household_invitation
from .models import (
    GrantTransitionEvent, Household, HouseholdAccess, HouseholdInvitation,
    MailboxChallenge, RedemptionAttemptBudget, School, SchoolInvitationEvent,
    SchoolStaffAccess,
)
from .redemption import issue_mailbox_challenge


class RestrictedPostgresLoginMixin:
    """Install and restore the reviewed SQL and ACLs in the disposable PostgreSQL database."""

    customer_role_prefix = "jireh_redeem_customer_"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if (os.environ.get("JIREH_POSTGRES_CI_ONLY") != "1"
                or connection.settings_dict["HOST"] != "127.0.0.1"
                or connection.settings_dict["NAME"] != "test_jireh_ci"):
            raise AssertionError("The dedicated localhost disposable PostgreSQL configuration is required")
        from psycopg import sql

        suffix = uuid4().hex
        cls.customer_role = cls.customer_role_prefix + suffix
        cls.operator_role = "jireh_redeem_operator_" + suffix
        cls.journal_role = "jireh_redeem_journal_" + suffix
        cls.customer_password = secrets.token_urlsafe(32)
        cls.original_routines = []
        cls.created_roles = []
        cls.addClassCleanup(cls.restore_boundary)
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_user, session_user")
            cls.migration_role, session = cursor.fetchone()
            if cls.migration_role != session:
                raise AssertionError("The disposable migration session must retain its actual login")
            for routine in restricted_sql.routines():
                cursor.execute("SELECT pg_get_functiondef(p.oid), r.rolname, p.proacl IS NULL "
                               "OR EXISTS (SELECT 1 FROM aclexplode(p.proacl) a "
                               "WHERE a.grantee=0 AND a.privilege_type='EXECUTE') "
                               "FROM pg_proc p JOIN pg_roles r ON r.oid=p.proowner "
                               "WHERE p.oid=to_regprocedure(%s)", [routine.signature])
                cls.original_routines.append((routine.signature, cursor.fetchone()))
            cursor.execute(sql.SQL("CREATE ROLE {} LOGIN NOINHERIT PASSWORD {}").format(
                sql.Identifier(cls.customer_role), sql.Literal(cls.customer_password)))
            cls.created_roles.append(cls.customer_role)
            for role in (cls.operator_role, cls.journal_role):
                cursor.execute(sql.SQL("CREATE ROLE {} NOLOGIN NOINHERIT").format(sql.Identifier(role)))
                cls.created_roles.append(role)
            cursor.execute(sql.SQL("GRANT CREATE ON SCHEMA public TO {}").format(sql.Identifier(cls.journal_role)))
            for statement in restricted_sql.installation_statements(journal_role=cls.journal_role):
                cursor.execute(statement)
            for statement in acl_statements(customer_role=cls.customer_role, operator_role=cls.operator_role,
                                            journal_role=cls.journal_role, migration_role=cls.migration_role):
                cursor.execute(statement)

    @classmethod
    def restore_boundary(cls):
        from psycopg import sql

        with connection.cursor() as cursor:
            for signature, original in reversed(cls.original_routines):
                if original is None:
                    cursor.execute("DROP FUNCTION IF EXISTS " + signature)
                else:
                    definition, owner, public_execute = original
                    cursor.execute(definition)
                    cursor.execute(sql.SQL("ALTER FUNCTION " + signature + " OWNER TO {}").format(sql.Identifier(owner)))
                    if public_execute:
                        cursor.execute("GRANT EXECUTE ON FUNCTION " + signature + " TO PUBLIC")
            for role in reversed(cls.created_roles):
                cursor.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
                cursor.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))

    def customer_connection(self):
        import psycopg

        values = connection.settings_dict
        # Match Django's configured PostgreSQL login: prepared statements are
        # disabled, and the restricted profile forbids overriding that option.
        return psycopg.connect(host=values["HOST"], port=values["PORT"], dbname=values["NAME"],
            user=self.customer_role, password=self.customer_password, connect_timeout=5,
            prepare_threshold=None)


@skipUnless(connection.vendor == "postgresql", "Actual PostgreSQL runtime login required")
class RestrictedRedemptionPostgresTests(RestrictedPostgresLoginMixin, TransactionTestCase):
    def setUp(self):
        self.parent = get_user_model().objects.create_user(
            username="restricted-redemption-parent", email="not-the-proof@example.invalid")
        self.director = get_user_model().objects.create_user(username="restricted-redemption-director")
        self.school = School.objects.create(code="restricted-redemption", name="Fictional redemption school")
        self.household = Household.objects.create(school=self.school, name="Fictional redemption household")
        SchoolStaffAccess.objects.create(school=self.school, user=self.director,
                                        role=SchoolStaffAccess.ROLE_AID_DIRECTOR)

    def proofs(self, *, email="family@example.invalid", school=None, household=None,
               user=None, invitation_time=None, mailbox_time=None):
        school, household = school or self.school, household or self.household
        invitation_clock = (nullcontext() if invitation_time is None else
                            patch("jireh.schools.invitations.timezone.now", return_value=invitation_time))
        mailbox_clock = (nullcontext() if mailbox_time is None else
                         patch("jireh.schools.redemption.timezone.now", return_value=mailbox_time))
        with invitation_clock:
            invitation, invitation_token = issue_household_invitation(
                actor=self.director, school_id=school.pk, household_id=household.pk, email=email)
        with mailbox_clock:
            proof, mailbox_token = issue_mailbox_challenge(user=user or self.parent, email=email)
        return invitation, proof, invitation_token, mailbox_token

    def invoke(self, customer, proofs, *, actor_id=None, school_id=None, household_id=None,
               invitation_token=None, mailbox_token=None):
        return customer.execute(
            "SELECT public.jireh_restricted_redeem_household_v1(%s,%s,%s,%s,%s)",
            (self.parent.pk if actor_id is None else actor_id,
             self.school.pk if school_id is None else school_id,
             self.household.pk if household_id is None else household_id,
             proofs[2] if invitation_token is None else invitation_token,
             proofs[3] if mailbox_token is None else mailbox_token)).fetchone()[0]

    def authority_rows(self):
        return tuple(tuple(model.objects.order_by("pk").values_list()) for model in (
            HouseholdAccess, HouseholdInvitation, MailboxChallenge,
            SchoolInvitationEvent, GrantTransitionEvent))

    def assert_transition_denied(self, proofs, **overrides):
        import psycopg

        before = self.authority_rows()
        with self.customer_connection() as customer:
            try:
                with self.assertRaises(psycopg.errors.CheckViolation) as caught:
                    self.invoke(customer, proofs, **overrides)
                self.assertEqual(caught.exception.sqlstate, "23514")
                self.assertEqual(caught.exception.diag.message_primary, "Restricted invitation unavailable")
            finally:
                customer.rollback()
        self.assertEqual(self.authority_rows(), before)

    def assert_acl_denied(self, statement, parameters):
        import psycopg

        before = self.authority_rows()
        with self.customer_connection() as customer:
            try:
                with self.assertRaises(psycopg.errors.InsufficientPrivilege) as caught:
                    customer.execute(statement, parameters)
                self.assertEqual(caught.exception.sqlstate, "42501")
            finally:
                customer.rollback()
        self.assertEqual(self.authority_rows(), before)

    def test_actual_login_synthetic_financial_scope_is_read_only(self):
        from datetime import date

        import psycopg

        from .models import AcademicYear, SyntheticFinancialScopeAdmission

        year = AcademicYear.objects.create(school=self.school, name="Fictional scope year",
            start_date=date(2026, 7, 1), end_date=date(2027, 6, 30))
        receipt = SyntheticFinancialScopeAdmission.objects.create(
            school=self.school, household=self.household, academic_year=year, evidence_sha256="a" * 64,
        )
        table = "public.schools_syntheticfinancialscopeadmission"
        with self.customer_connection() as customer:
            self.assertEqual(customer.execute(
                f"SELECT school_id, household_id, academic_year_id, evidence_sha256, revoked_at FROM {table} WHERE id=%s",
                (receipt.pk,)).fetchone(), (self.school.pk, self.household.pk, year.pk, "a" * 64, None))
        for statement, parameters in (
            (f"INSERT INTO {table} DEFAULT VALUES", ()),
            (f"UPDATE {table} SET revoked_at=clock_timestamp() WHERE id=%s", (receipt.pk,)),
            (f"UPDATE {table} SET evidence_sha256=%s WHERE id=%s", ("b" * 64, receipt.pk)),
            (f"UPDATE {table} SET id=%s WHERE id=%s", (uuid4(), receipt.pk)),
            (f"DELETE FROM {table} WHERE id=%s", (receipt.pk,)),
            (f"TRUNCATE {table}", ()),
        ):
            with self.subTest(statement=statement):
                with self.assertRaises(psycopg.errors.InsufficientPrivilege) as caught:
                    with self.customer_connection() as customer:
                        customer.execute(statement, parameters)
                self.assertEqual(caught.exception.sqlstate, "42501")
        with connection.cursor() as cursor:
            for role in (self.operator_role, self.journal_role):
                is_journal = role == self.journal_role
                cursor.execute("SELECT rolcanlogin, rolinherit, rolsuper, rolcreaterole, rolcreatedb, rolbypassrls "
                               "FROM pg_roles WHERE rolname=%s", (role,))
                self.assertEqual(cursor.fetchone(), (False,) * 6)
                cursor.execute("SELECT pg_has_role(%s,%s,'MEMBER')", (self.customer_role, role))
                self.assertEqual(cursor.fetchone(), (False,))
                cursor.execute("SELECT has_table_privilege(%s,%s,"
                               "'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')", (role, table))
                self.assertEqual(cursor.fetchone(), (False,))
                cursor.execute(
                    "SELECT a.attname::text, has_column_privilege(%s,%s,a.attname::text,'SELECT'), "
                    "has_column_privilege(%s,%s,a.attname::text,'INSERT'), "
                    "has_column_privilege(%s,%s,a.attname::text,'UPDATE'), "
                    "has_column_privilege(%s,%s,a.attname::text,'REFERENCES') "
                    "FROM pg_attribute a WHERE a.attrelid=to_regclass(%s) "
                    "AND a.attnum>0 AND NOT a.attisdropped",
                    (role, table, role, table, role, table, role, table, table))
                grants = {name: (select, insert, update, references)
                          for name, select, insert, update, references in cursor.fetchall()}
                self.assertEqual(set(grants), {
                    "id", "created_at", "updated_at", "school_id", "household_id",
                    "academic_year_id", "evidence_sha256", "revoked_at",
                })
                allowed_reads = {"id", "school_id", "household_id", "academic_year_id", "revoked_at"}
                for name, privileges in grants.items():
                    with self.subTest(role=role, column=name):
                        self.assertEqual(privileges, (
                            is_journal and name in allowed_reads, False,
                            is_journal and name == "id", False,
                        ))
            cursor.execute("SELECT pg_has_role(%s,%s,'MEMBER')", (self.operator_role, self.journal_role))
            self.assertEqual(cursor.fetchone(), (False,))
            cursor.execute("SELECT tgname FROM pg_trigger WHERE tgrelid=%s::regclass "
                           "AND tgname='jireh_synthetic_financial_scope_guard' "
                           "AND tgenabled IN ('O','A') AND NOT tgisinternal", (table,))
            self.assertEqual(cursor.fetchone(), ("jireh_synthetic_financial_scope_guard",))

        # The NOLOGIN function owner may lock the admission row, but cannot
        # change its immutable identity or the migration-owned revocation.
        from psycopg import sql

        values = connection.settings_dict
        # Exercise the NOLOGIN operator's effective privileges in a real DB session.
        with psycopg.connect(host=values["HOST"], port=values["PORT"], dbname=values["NAME"],
                             user=values["USER"], password=values["PASSWORD"], connect_timeout=5) as operator:
            operator.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(self.operator_role)))
            self.assertEqual(operator.execute("SELECT current_user, session_user").fetchone(),
                             (self.operator_role, self.migration_role))
            for statement, parameters in (
                (f"UPDATE {table} SET id=%s WHERE id=%s", (uuid4(), receipt.pk)),
                (f"UPDATE {table} SET revoked_at=clock_timestamp() WHERE id=%s", (receipt.pk,)),
                (f"UPDATE {table} SET evidence_sha256=%s WHERE id=%s", ("b" * 64, receipt.pk)),
                (f"DELETE FROM {table} WHERE id=%s", (receipt.pk,)),
            ):
                with self.subTest(operator_statement=statement):
                    with self.assertRaises(psycopg.errors.InsufficientPrivilege) as denied, operator.transaction():
                        operator.execute(statement, parameters)
                    self.assertEqual(denied.exception.sqlstate, "42501")
        with psycopg.connect(host=values["HOST"], port=values["PORT"], dbname=values["NAME"],
                             user=values["USER"], password=values["PASSWORD"], connect_timeout=5) as journal:
            journal.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(self.journal_role)))
            self.assertEqual(journal.execute("SELECT current_user, session_user").fetchone(),
                             (self.journal_role, self.migration_role))
            self.assertEqual(journal.execute(f"SELECT id FROM {table} WHERE id=%s FOR SHARE",
                                             (receipt.pk,)).fetchone(), (receipt.pk,))
            for statement, parameters in (
                (f"SELECT evidence_sha256 FROM {table} WHERE id=%s", (receipt.pk,)),
                (f"INSERT INTO {table} DEFAULT VALUES", ()),
                (f"UPDATE {table} SET revoked_at=clock_timestamp() WHERE id=%s", (receipt.pk,)),
                (f"UPDATE {table} SET evidence_sha256=%s WHERE id=%s", ("b" * 64, receipt.pk)),
                (f"DELETE FROM {table} WHERE id=%s", (receipt.pk,)),
                (f"TRUNCATE {table}", ()),
            ):
                with self.subTest(statement=statement):
                    with self.assertRaises(psycopg.errors.InsufficientPrivilege) as denied, journal.transaction():
                        journal.execute(statement, parameters)
                    self.assertEqual(denied.exception.sqlstate, "42501")
            with self.assertRaises(psycopg.errors.CheckViolation) as denied, journal.transaction():
                journal.execute(f"UPDATE {table} SET id=%s WHERE id=%s", (uuid4(), receipt.pk))
            self.assertEqual(denied.exception.sqlstate, "23514")
        receipt.refresh_from_db()
        self.assertIsNone(receipt.revoked_at)
        self.assertEqual(receipt.evidence_sha256, "a" * 64)

    def test_actual_login_private_contributor_hold_is_scoped_and_read_only(self):
        from datetime import date
        from psycopg.errors import CheckViolation
        from jireh.financial_aid.models import AidApplication, SyntheticContributorEvidence
        from .models import AcademicYear

        year = AcademicYear.objects.create(school=self.school, name="Fictional year",
            start_date=date(2026, 7, 1), end_date=date(2027, 6, 30))
        HouseholdAccess.objects.create(household=self.household, user=self.parent)
        app = AidApplication.objects.create(school=self.school, household=self.household,
            academic_year=year, created_by=self.parent)
        outsider = get_user_model().objects.create_user(username="private-hold-outsider")
        sql = "SELECT public.jireh_restricted_private_contributor_hold_v1(%s,%s)"
        with self.customer_connection() as customer:
            self.assertEqual(customer.execute(sql, (self.parent.pk, app.pk)).fetchone(), (False,))
            self.assertEqual(customer.execute(sql, (self.director.pk, app.pk)).fetchone(), (False,))
        with self.assertRaises(CheckViolation), self.customer_connection() as customer:
            customer.execute(sql, (outsider.pk, app.pk))
        # Emulate an opaque immutable row restored by the migration role. The
        # hold must not depend on whether the HTTP profile has a grant registry.
        SyntheticContributorEvidence.objects.bulk_create([SyntheticContributorEvidence(
            application=app, actor_user=outsider, grant_id=uuid4(), member_id=uuid4(), action_id=uuid4(),
            questionnaire_revision=1, revision=1, grant_sha256="a" * 64, policy_sha256="b" * 64,
            reporting_year=2026, balance_date="2026-06-30", ciphertext=b"opaque-test-evidence")])
        with self.customer_connection() as customer:
            self.assertEqual(customer.execute(sql, (self.parent.pk, app.pk)).fetchone(), (True,))
            self.assertEqual(customer.execute(sql, (self.director.pk, app.pk)).fetchone(), (True,))
        with self.assertRaises(CheckViolation), self.customer_connection() as customer:
            customer.execute(sql, (outsider.pk, app.pk))
        self.assert_acl_denied("SELECT application_id FROM public.financial_aid_syntheticcontributorevidence", ())
        self.assert_acl_denied("SELECT ciphertext FROM public.financial_aid_syntheticcontributorevidence", ())
        with connection.cursor() as cursor:
            cursor.execute("SELECT has_column_privilege(%s,%s,%s,'SELECT'), "
                           "has_column_privilege(%s,%s,%s,'SELECT'), "
                           "has_column_privilege(%s,%s,%s,'SELECT')", (
                self.journal_role, "public.financial_aid_syntheticcontributorevidence", "application_id",
                self.journal_role, "public.financial_aid_syntheticcontributorevidence", "ciphertext",
                self.journal_role, "public.financial_aid_syntheticcontributorevidence", "action_id"))
            self.assertEqual(cursor.fetchone(), (True, True, True))

    def test_restricted_customer_login_has_no_private_evidence_access(self):
        self.assertEqual(set(HTTP_PRIVATE_TABLES), {
            "financial_aid_syntheticawardresponseoffer",
            "financial_aid_syntheticawardresponsehead",
            "financial_aid_syntheticawardresponseevent",
            "financial_aid_syntheticinformationrequestevent",
            "schools_verifiedrecoverycontact",
            "financial_aid_syntheticcontributorevidence",
            "financial_aid_syntheticcontributorevidencereview",
            "financial_aid_syntheticcontributorreconciliation",
            "financial_aid_synthetictaxwagereview",
            "financial_aid_syntheticresidencereview",
        })
        for name in HTTP_PRIVATE_TABLES:
            table = "public." + name
            for statement in (f"SELECT * FROM {table}", f"INSERT INTO {table} DEFAULT VALUES",
                              f"DELETE FROM {table}"):
                with self.subTest(statement=statement):
                    self.assert_acl_denied(statement, ())

    def test_actual_login_award_response_guard_catalog_matches_reviewed_source(self):
        from hashlib import sha256

        from jireh.runtime.restricted_transition_audit import _ROUTINE_SQL, _TRIGGER_SQL
        from jireh.runtime.restricted_transition_contract import AWARD_RESPONSE_TRIGGERS

        expected = {(item.table, item.name): item for item in AWARD_RESPONSE_TRIGGERS}
        signatures = sorted({item.routine_signature for item in expected.values()})
        tables = sorted({item.table for item in expected.values()})
        pins = restricted_sql.routine_pins()
        with self.customer_connection() as customer:
            rows = [row[0] for row in customer.execute(_TRIGGER_SQL, (tables,)).fetchall()]
            observed = {(row["table"], row["name"]): row for row in rows
                        if row["name"].startswith("jireh_award_")}
            self.assertEqual(set(observed), set(expected))
            for identity, trigger in expected.items():
                row = observed[identity]
                self.assertEqual((row["routine"], row["trigger_type"], row["deferrable"],
                    row["initially_deferred"], row["constraint"], row["enabled"]),
                    (trigger.routine_signature, trigger.trigger_type, trigger.deferred,
                     trigger.deferred, trigger.deferred, "O"))
                self.assertEqual((row["condition"], row["arguments"], row["columns"], row["internal"]),
                                 (None, 0, [], False))
            routines = [row[0] for row in customer.execute(_ROUTINE_SQL, (signatures,)).fetchall()]
            self.assertEqual({row["signature"] for row in routines}, set(signatures))
            for row in routines:
                pin = pins[row["signature"]]
                self.assertEqual(row["owner"], self.journal_role)
                self.assertEqual(sha256(row["source"].encode("utf-8")).hexdigest(), pin.source_sha256)
                self.assertEqual(row["security_definer"], pin.security_definer)
                self.assertFalse(row["public_execute"])
                self.assertFalse(row["runtime_execute"])
                self.assertFalse(row["reachable_execute"])
        # Only the NOLOGIN function owner can take the identity-column lock;
        # the existing append-only decision trigger still rejects UPDATE.
        with connection.cursor() as cursor:
            cursor.execute("SELECT has_column_privilege(%s,%s,'id','UPDATE'), "
                           "has_column_privilege(%s,%s,'amount_cents','UPDATE'), "
                           "has_column_privilege(%s,%s,'id','UPDATE')", (
                self.journal_role, "public.financial_aid_syntheticstudentaiddecision",
                self.journal_role, "public.financial_aid_syntheticstudentaiddecision",
                self.customer_role, "public.financial_aid_syntheticstudentaiddecision"))
            self.assertEqual(cursor.fetchone(), (True, False, False))

    def test_unadmitted_residence_acl_is_reset_and_derived_view_reads_are_detected(self):
        from psycopg import sql

        table = "financial_aid_syntheticresidencereview"
        view = "jireh_private_evidence_" + uuid4().hex
        nested = "jireh_nested_evidence_" + uuid4().hex
        resets = [statement for statement in acl_statements(customer_role=self.customer_role,
            operator_role=self.operator_role, journal_role=self.journal_role, migration_role=self.migration_role)
            if statement.startswith("REVOKE ALL PRIVILEGES") and f'ON TABLE "public"."{table}" FROM ' in statement]
        self.assertEqual(len(resets), 2)
        with connection.cursor() as cursor:
            cursor.execute(sql.SQL("GRANT SELECT (id) ON public.{} TO {}").format(
                sql.Identifier(table), sql.Identifier(self.customer_role)))
        try:
            with self.customer_connection() as customer:
                def access():
                    row = customer.execute(_TABLE_SQL, ([table],)).fetchone()[0]
                    return row["can_select"], row["reachable_read"], row["raw_write"]

                self.assertEqual(access(), (False, True, False))
                with connection.cursor() as cursor:
                    for statement in resets:
                        cursor.execute(statement)
                self.assertEqual(access(), (False, False, False))
                with connection.cursor() as cursor:
                    cursor.execute(sql.SQL("CREATE VIEW public.{} AS SELECT id FROM public.{}").format(
                        sql.Identifier(view), sql.Identifier(table)))
                    cursor.execute(sql.SQL("CREATE VIEW public.{} AS SELECT id FROM public.{}").format(
                        sql.Identifier(nested), sql.Identifier(view)))
                    cursor.execute(sql.SQL("GRANT SELECT (id) ON public.{} TO {}").format(
                        sql.Identifier(nested), sql.Identifier(self.customer_role)))
                self.assertEqual(access(), (False, True, False))
                with connection.cursor() as cursor:
                    cursor.execute(sql.SQL("REVOKE SELECT (id) ON public.{} FROM {}").format(
                        sql.Identifier(nested), sql.Identifier(self.customer_role)))
                self.assertEqual(access(), (False, False, False))
        finally:
            with connection.cursor() as cursor:
                for name in (nested, view):
                    cursor.execute(sql.SQL("DROP VIEW IF EXISTS public.{}").format(sql.Identifier(name)))
                for statement in resets:
                    cursor.execute(statement)

    def test_tax_receipt_catalog_detects_and_clears_privilege_drift(self):
        from psycopg import sql

        table = "financial_aid_synthetictaxwagereview"
        delegate = "jireh_receipt_delegate_" + uuid4().hex
        with connection.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(delegate)))
        try:
            with connection.cursor() as cursor:
                cursor.execute(sql.SQL("GRANT {} TO {} WITH INHERIT FALSE").format(
                    sql.Identifier(delegate), sql.Identifier(self.customer_role)))
            with self.customer_connection() as customer:
                def access():
                    row = customer.execute(_TABLE_SQL, ([table],)).fetchone()[0]
                    return row["can_select"], row["reachable_read"], row["raw_write"]

                self.assertEqual(access(), (False, False, False))
                cases = (("SELECT", self.customer_role, (True, True, False)),
                         ("SELECT (id)", delegate, (False, True, False)),
                         ("UPDATE (review_ciphertext)", delegate, (False, False, True)))
                for privilege, recipient, expected in cases:
                    with self.subTest(privilege=privilege, recipient=recipient):
                        grant = sql.SQL("GRANT {} ON public.{} TO {}").format(
                            sql.SQL(privilege), sql.Identifier(table), sql.Identifier(recipient))
                        revoke = sql.SQL("REVOKE {} ON public.{} FROM {}").format(
                            sql.SQL(privilege), sql.Identifier(table), sql.Identifier(recipient))
                        with connection.cursor() as cursor:
                            cursor.execute(grant)
                        try:
                            self.assertEqual(access(), expected)
                        finally:
                            with connection.cursor() as cursor:
                                cursor.execute(revoke)
                        self.assertEqual(access(), (False, False, False))
        finally:
            with connection.cursor() as cursor:
                cursor.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(delegate)))

    def attempt(self, customer, proofs, **scope):
        import psycopg

        try:
            grant_id = self.invoke(customer, proofs, **scope)
            customer.commit()
            return "committed", grant_id
        except psycopg.errors.CheckViolation as error:
            customer.rollback()
            return error.sqlstate, None

    def wait_for_lock(self, backend_pid):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            with connection.cursor() as cursor:
                cursor.execute("SELECT cardinality(pg_catalog.pg_blocking_pids(%s)) > 0", [backend_pid])
                if cursor.fetchone()[0]:
                    return
            time.sleep(0.01)
        self.fail("The independent customer operation did not reach the held database lock")

    def test_customer_raw_initial_grant_insert_is_denied(self):
        import psycopg

        grant_id, now = uuid4(), timezone.now()
        with self.customer_connection() as customer:
            self.assertEqual(customer.execute("SELECT current_user, session_user").fetchone(),
                             (self.customer_role, self.customer_role))
            try:
                with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                    customer.execute("INSERT INTO public.schools_householdaccess "
                        "(id,created_at,updated_at,household_id,user_id,is_active) VALUES (%s,%s,%s,%s,%s,true)",
                        (grant_id, now, now, self.household.pk, self.parent.pk))
            finally:
                # The baseline demonstration may succeed; it must still leave
                # no forged grant or journal row after the failing assertion.
                customer.rollback()
        self.assertFalse(HouseholdAccess.objects.filter(pk=grant_id).exists())
        self.assertFalse(GrantTransitionEvent.objects.filter(grant_id=grant_id).exists())

    def test_customer_cannot_forge_or_consume_proofs_or_append_invitation_audit(self):
        invitation, proof, _, _ = self.proofs()
        now = timezone.now()
        cases = (
            ("invitation consumption", "UPDATE public.schools_householdinvitation "
             "SET redeemed_at=%s,redeemed_by_id=%s WHERE id=%s", (now, self.parent.pk, invitation.pk)),
            ("mailbox consumption", "UPDATE public.schools_mailboxchallenge SET consumed_at=%s WHERE id=%s",
             (now, proof.pk)),
            ("mailbox forgery", "INSERT INTO public.schools_mailboxchallenge "
             "(id,created_at,updated_at,user_id,email,token_digest,expires_at,consumed_at) "
             "VALUES (%s,%s,%s,%s,%s,%s,%s,NULL)",
             (uuid4(), now, now, self.parent.pk, "forged@example.invalid", "a" * 64, now + timedelta(minutes=5))),
            ("invitation forgery", "INSERT INTO public.schools_householdinvitation "
             "(id,created_at,updated_at,school_id,household_id,email,token_digest,invited_by_id,expires_at) "
             "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
             (uuid4(), now, now, self.school.pk, self.household.pk, "forged@example.invalid", "b" * 64,
              self.director.pk, now + timedelta(minutes=5))),
            ("redemption audit forgery", "INSERT INTO public.schools_schoolinvitationevent "
             "(id,created_at,updated_at,school_id,invitation_id,actor_user_id,action) "
             "VALUES (%s,%s,%s,%s,%s,%s,'REDEEMED')",
             (uuid4(), now, now, self.school.pk, invitation.pk, self.parent.pk)),
        )
        for label, statement, parameters in cases:
            with self.subTest(boundary=label):
                self.assert_acl_denied(statement, parameters)

    def test_dual_proof_commit_is_scoped_audited_once_and_replay_denied(self):
        proofs = self.proofs()
        invitation, proof, _, _ = proofs
        with self.customer_connection() as customer:
            self.assertEqual(customer.execute("SELECT current_user, session_user").fetchone(),
                             (self.customer_role, self.customer_role))
            grant_id = self.invoke(customer, proofs)
        grant = HouseholdAccess.objects.get(pk=grant_id)
        self.assertEqual((grant.user_id, grant.household_id, grant.is_active),
                         (self.parent.pk, self.household.pk, True))
        invitation.refresh_from_db()
        proof.refresh_from_db()
        self.assertEqual(invitation.redeemed_by_id, self.parent.pk)
        self.assertIsNotNone(invitation.redeemed_at)
        self.assertEqual(invitation.redeemed_at, proof.consumed_at)
        event = SchoolInvitationEvent.objects.get(invitation=invitation, action="REDEEMED")
        self.assertEqual((event.actor_user_id, event.school_id), (self.parent.pk, self.school.pk))
        capture = GrantTransitionEvent.objects.get(grant_id=grant_id, action="CREATED")
        self.assertEqual((capture.database_role, capture.subject_user_id, capture.scope_id),
                         (self.customer_role, str(self.parent.pk), self.household.pk))
        self.assert_transition_denied(proofs)
        self.assertEqual(HouseholdAccess.objects.filter(user=self.parent).count(), 1)
        self.assertEqual(SchoolInvitationEvent.objects.filter(action="REDEEMED").count(), 1)

    def test_readable_digests_and_mismatched_or_malformed_proofs_are_not_authority(self):
        proofs = self.proofs()
        invitation, proof, _, _ = proofs
        other = get_user_model().objects.create_user(username="restricted-redemption-other")
        other_school = School.objects.create(code="redemption-mismatch", name="Other fictional scope school")
        other_household = Household.objects.create(school=other_school, name="Other fictional scope household")
        _, other_token = issue_mailbox_challenge(user=self.parent, email="different@example.invalid")
        with self.customer_connection() as customer:
            digests = customer.execute("SELECT i.token_digest,p.token_digest "
                "FROM public.schools_householdinvitation i,public.schools_mailboxchallenge p "
                "WHERE i.id=%s AND p.id=%s", (invitation.pk, proof.pk)).fetchone()
        cases = (
            ("both stored digests", {"invitation_token": digests[0], "mailbox_token": digests[1]}),
            ("stored invitation digest", {"invitation_token": digests[0]}),
            ("stored mailbox digest", {"mailbox_token": digests[1]}),
            ("unknown invitation", {"invitation_token": "x" * 64}),
            ("unknown mailbox proof", {"mailbox_token": "y" * 64}),
            ("wrong proof mailbox", {"mailbox_token": other_token}),
            ("wrong account", {"actor_id": other.pk}),
            ("missing account", {"actor_id": 0}),
            ("wrong school", {"school_id": uuid4()}),
            ("wrong household", {"household_id": uuid4()}),
            ("cross-school household", {"school_id": other_school.pk}),
            ("cross-household scope", {"household_id": other_household.pk}),
            ("other existing scope", {"school_id": other_school.pk, "household_id": other_household.pk}),
            ("short token", {"invitation_token": "short"}),
            ("non ASCII token", {"mailbox_token": "é" * 64}),
            ("invalid character", {"invitation_token": "/" * 64}),
        )
        for label, overrides in cases:
            with self.subTest(proof=label):
                self.assert_transition_denied(proofs, **overrides)

    def test_sql_enforces_nonprivileged_active_account_and_active_scope(self):
        proofs = self.proofs()
        for field, rejected, restored in (("is_active", False, True), ("is_staff", True, False),
                                          ("is_superuser", True, False)):
            with self.subTest(account=field):
                get_user_model().objects.filter(pk=self.parent.pk).update(**{field: rejected})
                try:
                    self.assert_transition_denied(proofs)
                finally:
                    get_user_model().objects.filter(pk=self.parent.pk).update(**{field: restored})
        group = Group.objects.create(name="Restricted redemption disallowed group")
        self.parent.groups.add(group)
        self.assert_transition_denied(proofs)
        self.parent.groups.remove(group)
        permission = Permission.objects.order_by("pk").first()
        self.assertIsNotNone(permission)
        self.parent.user_permissions.add(permission)
        self.assert_transition_denied(proofs)
        self.parent.user_permissions.remove(permission)
        staff = SchoolStaffAccess.objects.create(school=self.school, user=self.parent,
                                                 role=SchoolStaffAccess.ROLE_AID_DIRECTOR)
        self.assert_transition_denied(proofs)
        SchoolStaffAccess.objects.filter(pk=staff.pk).update(is_active=False)
        for model, instance in ((School, self.school), (Household, self.household)):
            with self.subTest(scope=model.__name__):
                model.objects.filter(pk=instance.pk).update(is_active=False)
                try:
                    self.assert_transition_denied(proofs)
                finally:
                    model.objects.filter(pk=instance.pk).update(is_active=True)

    def test_any_prior_household_grant_including_inactive_other_school_blocks_first_redemption(self):
        proofs = self.proofs()
        other_school = School.objects.create(code="redemption-history", name="Other fictional school")
        other_household = Household.objects.create(school=other_school, name="Prior fictional household")
        prior = HouseholdAccess.objects.create(household=other_household, user=self.parent, is_active=False)
        self.assert_transition_denied(proofs)
        prior.refresh_from_db()
        self.assertFalse(prior.is_active)
        HouseholdAccess.objects.filter(pk=prior.pk).update(is_active=True)
        self.assert_transition_denied(proofs)
        self.assertEqual(HouseholdAccess.objects.filter(user=self.parent).count(), 1)

    def test_revoked_expired_or_consumed_proofs_are_rejected_without_side_effects(self):
        revoked = self.proofs(email="revoked@example.invalid")
        revoke_household_invitation(actor=self.director, school_id=self.school.pk, invitation_id=revoked[0].pk)
        self.assert_transition_denied(revoked)
        expired_invitation = self.proofs(email="expired-invitation@example.invalid",
                                        invitation_time=timezone.now() - timedelta(days=2))
        self.assert_transition_denied(expired_invitation)
        expired_mailbox = self.proofs(email="expired-proof@example.invalid",
                                     mailbox_time=timezone.now() - timedelta(hours=1))
        self.assert_transition_denied(expired_mailbox)
        consumed = self.proofs(email="consumed@example.invalid")
        MailboxChallenge.objects.filter(pk=consumed[1].pk).update(consumed_at=timezone.now())
        self.assert_transition_denied(consumed)

    def test_repeatable_read_and_serializable_callers_are_refused(self):
        import psycopg

        proofs = self.proofs()
        before = self.authority_rows()
        for isolation in (psycopg.IsolationLevel.REPEATABLE_READ, psycopg.IsolationLevel.SERIALIZABLE):
            with self.subTest(isolation=isolation.name), self.customer_connection() as customer:
                customer.isolation_level = isolation
                try:
                    with self.assertRaises(psycopg.errors.CheckViolation) as caught:
                        self.invoke(customer, proofs)
                    self.assertEqual(caught.exception.sqlstate, "23514")
                finally:
                    customer.rollback()
        self.assertEqual(self.authority_rows(), before)

    def test_attempt_debit_commits_before_rejected_sql_transition(self):
        proofs = self.proofs()
        self.assertEqual(charge_redemption_attempt(user=self.parent), (True, 0))
        budget = RedemptionAttemptBudget.objects.get(user=self.parent)
        before = (budget.window_started_at, budget.attempt_count, budget.updated_at)
        self.assert_transition_denied(proofs, invitation_token="x" * 64)
        budget.refresh_from_db()
        self.assertEqual((budget.window_started_at, budget.attempt_count, budget.updated_at), before)
        self.assertEqual(budget.attempt_count, 1)

    def test_late_audit_failure_and_caller_rollback_preserve_all_authority_rows(self):
        from psycopg import sql

        proofs = self.proofs()
        before = self.authority_rows()
        with connection.cursor() as cursor:
            cursor.execute(sql.SQL("REVOKE INSERT (action) ON public.schools_schoolinvitationevent FROM {}")
                           .format(sql.Identifier(self.journal_role)))
        try:
            self.assert_acl_denied("SELECT public.jireh_restricted_redeem_household_v1(%s,%s,%s,%s,%s)",
                                  (self.parent.pk, self.school.pk, self.household.pk, proofs[2], proofs[3]))
        finally:
            with connection.cursor() as cursor:
                cursor.execute(sql.SQL("GRANT INSERT (action) ON public.schools_schoolinvitationevent TO {}")
                               .format(sql.Identifier(self.journal_role)))
        self.assertEqual(self.authority_rows(), before)
        with self.customer_connection() as customer:
            grant_id = self.invoke(customer, proofs)
            self.assertEqual(customer.execute("SELECT count(*) FROM public.schools_householdaccess WHERE id=%s",
                                             (grant_id,)).fetchone()[0], 1)
            customer.rollback()
        self.assertEqual(self.authority_rows(), before)
        with self.customer_connection() as customer:
            committed_id = self.invoke(customer, proofs)
        self.assertTrue(HouseholdAccess.objects.filter(pk=committed_id, user=self.parent).exists())

    def test_two_schools_competing_for_first_grant_leave_losing_proofs_unused(self):
        first = self.proofs()
        other_school = School.objects.create(code="redemption-race", name="Other fictional race school")
        other_household = Household.objects.create(school=other_school, name="Other fictional race household")
        SchoolStaffAccess.objects.create(school=other_school, user=self.director,
                                        role=SchoolStaffAccess.ROLE_AID_DIRECTOR)
        second = self.proofs(email="other-school@example.invalid", school=other_school, household=other_household)
        with self.customer_connection() as first_connection, self.customer_connection() as second_connection:
            for customer in (first_connection, second_connection):
                customer.execute("SET statement_timeout='5s'")
            with ThreadPoolExecutor(max_workers=2) as pool:
                with transaction.atomic():
                    get_user_model().objects.select_for_update().get(pk=self.parent.pk)
                    futures = (
                        pool.submit(self.attempt, first_connection, first),
                        pool.submit(self.attempt, second_connection, second,
                                    school_id=other_school.pk, household_id=other_household.pk),
                    )
                    self.wait_for_lock(first_connection.info.backend_pid)
                    self.wait_for_lock(second_connection.info.backend_pid)
                results = tuple(future.result(timeout=6) for future in futures)
        self.assertCountEqual([result[0] for result in results], ["committed", "23514"])
        self.assertEqual(HouseholdAccess.objects.filter(user=self.parent).count(), 1)
        self.assertEqual(SchoolInvitationEvent.objects.filter(action="REDEEMED").count(), 1)
        for proofs, (status, grant_id) in zip((first, second), results, strict=True):
            invitation, proof, _, _ = proofs
            invitation.refresh_from_db()
            proof.refresh_from_db()
            if status == "committed":
                self.assertIsNotNone(invitation.redeemed_at)
                self.assertEqual(invitation.redeemed_at, proof.consumed_at)
                self.assertTrue(HouseholdAccess.objects.filter(pk=grant_id).exists())
            else:
                self.assertIsNone(invitation.redeemed_at)
                self.assertIsNone(invitation.redeemed_by_id)
                self.assertIsNone(proof.consumed_at)

    def test_expiry_is_rechecked_after_waiting_for_mailbox_lock(self):
        with patch("jireh.schools.redemption.MAILBOX_PROOF_LIFETIME", timedelta(seconds=2)):
            proofs = self.proofs()
        before = self.authority_rows()
        with self.customer_connection() as customer, ThreadPoolExecutor(max_workers=1) as pool:
            customer.execute("SET statement_timeout='5s'")
            with transaction.atomic():
                MailboxChallenge.objects.select_for_update().get(pk=proofs[1].pk)
                pending = pool.submit(self.attempt, customer, proofs)
                self.wait_for_lock(customer.info.backend_pid)
                self.assertLess(timezone.now(), proofs[1].expires_at)
                # The transaction began while the proof was valid. Release its
                # lock only after expiry; transaction_timestamp() would be stale.
                while timezone.now() <= proofs[1].expires_at:
                    time.sleep(0.02)
            self.assertEqual(pending.result(timeout=6), ("23514", None))
        self.assertEqual(self.authority_rows(), before)

    def test_authority_audit_rejects_reintroduced_grant_or_proof_write_privileges(self):
        from psycopg import sql

        allowed = sorted(operation.signature for operation in
                         (*CORE_OPERATIONS, *restricted_sql.expected_operations())
                         if "customer" in operation.surfaces)
        parameters = (self.migration_role, self.journal_role, "customer", allowed)
        cases = (("schools_householdaccess", "INSERT", "id"),
                 ("schools_householdinvitation", "UPDATE", "redeemed_at"),
                 ("schools_mailboxchallenge", "UPDATE", "consumed_at"),
                 ("schools_schoolinvitationevent", "INSERT", "id"))
        with self.customer_connection() as customer:
            initial = customer.execute(_ROLE_SQL, parameters).fetchone()[0]
            self.assertTrue(initial["authority_tables_present"])
            self.assertFalse(initial["authority_write_reachable"])
            for table, privilege, column in cases:
                with self.subTest(table=table):
                    grant = sql.SQL("GRANT {} ({}) ON public.{} TO {}").format(
                        sql.SQL(privilege), sql.Identifier(column), sql.Identifier(table),
                        sql.Identifier(self.customer_role))
                    revoke = sql.SQL("REVOKE {} ({}) ON public.{} FROM {}").format(
                        sql.SQL(privilege), sql.Identifier(column), sql.Identifier(table),
                        sql.Identifier(self.customer_role))
                    with connection.cursor() as cursor:
                        cursor.execute(grant)
                    try:
                        self.assertTrue(customer.execute(_ROLE_SQL, parameters).fetchone()[0]
                                        ["authority_write_reachable"])
                    finally:
                        with connection.cursor() as cursor:
                            cursor.execute(revoke)
                    self.assertFalse(customer.execute(_ROLE_SQL, parameters).fetchone()[0]
                                     ["authority_write_reachable"])


@skipUnless(connection.vendor == "postgresql", "Actual PostgreSQL runtime login required")
class DurableRestrictedScopePostgresTests(RestrictedPostgresLoginMixin, TransactionTestCase):
    customer_role_prefix = DURABLE_CUSTOMER_ROLE_PREFIX

    def test_all_protected_journals_fail_closed_before_unscoped_transition(self):
        from psycopg import sql
        from psycopg.errors import CheckViolation
        from jireh.runtime.restricted_sql.operations import OPERATIONS

        for routine in OPERATIONS:
            statement = sql.SQL("SELECT {}({})").format(
                sql.Identifier("public", routine.name),
                sql.SQL(",").join(sql.SQL("%s::{}").format(sql.SQL(kind))
                                 for _, kind in routine.arguments),
            )
            with self.subTest(operation=routine.name):
                with self.assertRaises(CheckViolation) as denied, self.customer_connection() as customer:
                    customer.execute(statement, (None,) * len(routine.arguments))
                self.assertEqual(denied.exception.diag.message_primary, "Durable financial scope unavailable")

    def test_actual_durable_login_requires_current_exact_household_year_receipt(self):
        from datetime import date
        from psycopg.errors import CheckViolation, InsufficientPrivilege
        from jireh.financial_aid.models import AidApplication
        from .models import AcademicYear, SyntheticFinancialScopeAdmission

        school = School.objects.create(code="durable-scope", name="Fictional durable school")
        other_school = School.objects.create(code="durable-other", name="Fictional other school")
        household = Household.objects.create(school=school, name="Admitted family")
        sibling = Household.objects.create(school=school, name="Unadmitted family")
        foreign = Household.objects.create(school=other_school, name="Other school family")
        year = AcademicYear.objects.create(school=school, name="2026-27",
            start_date=date(2026, 7, 1), end_date=date(2027, 6, 30))
        later = AcademicYear.objects.create(school=school, name="2027-28",
            start_date=date(2027, 7, 1), end_date=date(2028, 6, 30))
        other_year = AcademicYear.objects.create(school=other_school, name="2026-27",
            start_date=date(2026, 7, 1), end_date=date(2027, 6, 30))
        actor = get_user_model().objects.create_user(username="durable-scope-family")
        director = get_user_model().objects.create_user(username="durable-scope-director")
        for family in (household, sibling, foreign):
            HouseholdAccess.objects.create(household=family, user=actor)
        for institution in (school, other_school):
            SchoolStaffAccess.objects.create(school=institution, user=director,
                                            role=SchoolStaffAccess.ROLE_AID_DIRECTOR)

        def application(institution, family, period):
            return AidApplication.objects.create(school=institution, household=family,
                academic_year=period, created_by=actor)

        admitted = application(school, household, year)
        unadmitted = (application(school, sibling, year), application(school, household, later),
                      application(other_school, foreign, other_year))
        statement = "SELECT public.jireh_restricted_private_contributor_hold_v1(%s,%s)"

        def denied(app, user):
            with self.assertRaises(CheckViolation) as caught, self.customer_connection() as customer:
                customer.execute(statement, (user.pk, app.pk))
            self.assertEqual(caught.exception.diag.message_primary, "Durable financial scope unavailable")

        denied(admitted, actor)
        receipt = SyntheticFinancialScopeAdmission.objects.create(
            school=school, household=household, academic_year=year, evidence_sha256="a" * 64)
        with self.customer_connection() as customer:
            self.assertEqual(customer.execute("SELECT SESSION_USER").fetchone(), (self.customer_role,))
            for user in (actor, director):
                self.assertEqual(customer.execute(statement, (user.pk, admitted.pk)).fetchone(), (False,))
        for app in unadmitted:
            for user in (actor, director):
                denied(app, user)
        for model, pk in ((School, school.pk), (Household, household.pk)):
            model.objects.filter(pk=pk).update(is_active=False)
            denied(admitted, actor)
            model.objects.filter(pk=pk).update(is_active=True)
        with self.assertRaises(InsufficientPrivilege), self.customer_connection() as customer:
            customer.execute("UPDATE public.schools_syntheticfinancialscopeadmission "
                             "SET revoked_at=clock_timestamp() WHERE id=%s", (receipt.pk,))
        receipt.revoked_at = timezone.now()
        receipt.save()
        for user in (actor, director):
            denied(admitted, user)
