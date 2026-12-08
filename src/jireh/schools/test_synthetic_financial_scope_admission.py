"""Synthetic admission evidence, with the existing fixture profile unchanged."""
from datetime import date, timedelta
from unittest.mock import patch
from uuid import UUID, uuid4

from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from jireh.runtime.customer_financial_policy import (
    durable_financial_school_allowed, durable_financial_scope_allowed, financial_scope_allowed,
    restrict_durable_financial_applications,
)
from .models import AcademicYear, Household, School, SyntheticFinancialScopeAdmission


class SyntheticFinancialScopeAdmissionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.school = School.objects.create(code="scope-a", name="Fictional scope A")
        cls.other_school = School.objects.create(code="scope-b", name="Fictional scope B")
        cls.household = Household.objects.create(school=cls.school, name="Fictional household")
        cls.other_household = Household.objects.create(school=cls.other_school, name="Other household")
        cls.unadmitted = Household.objects.create(school=cls.school, name="Unadmitted household")
        cls.year = AcademicYear.objects.create(school=cls.school, name="2026-27",
            start_date=date(2026, 7, 1), end_date=date(2027, 6, 30))
        cls.other_year = AcademicYear.objects.create(school=cls.other_school, name="2026-27",
            start_date=date(2026, 7, 1), end_date=date(2027, 6, 30))
        cls.scope = (cls.school.pk, cls.household.pk, cls.year.pk)

    def receipt(self, **overrides):
        return SyntheticFinancialScopeAdmission(**({
            "school": self.school, "household": self.household, "academic_year": self.year,
            "evidence_sha256": "a" * 64,
        } | overrides))

    def test_exact_scope_and_existing_fixture_gate_are_independent(self):
        self.assertFalse(durable_financial_scope_allowed(*self.scope))
        row = self.receipt()
        row.save()
        self.assertTrue(durable_financial_scope_allowed(*self.scope))
        for scope in (
            (self.other_school.pk, self.household.pk, self.year.pk),
            (self.school.pk, self.other_household.pk, self.year.pk),
            (self.school.pk, self.unadmitted.pk, self.year.pk),
            (self.school.pk, self.household.pk, self.other_year.pk),
            (self.school.pk, self.household.pk, uuid4()),
            (UUID(int=0), self.household.pk, self.year.pk),
            (str(self.school.pk), self.household.pk, self.year.pk),
        ):
            self.assertFalse(durable_financial_scope_allowed(*scope))
        with patch("jireh.runtime.customer_financial_policy.financial_profile_available", return_value=True):
            with override_settings(JIREH_FINANCIAL_FIXTURE_SCOPES=()):
                self.assertFalse(financial_scope_allowed(*self.scope))
            with override_settings(JIREH_FINANCIAL_FIXTURE_SCOPES=(self.scope,)):
                self.assertTrue(financial_scope_allowed(*self.scope))
                row.revoked_at = timezone.now()
                row.save()
                self.assertFalse(durable_financial_scope_allowed(*self.scope))
                self.assertTrue(financial_scope_allowed(*self.scope))

    def test_durable_school_and_application_queries_do_not_admit_other_households_or_years(self):
        from django.contrib.auth import get_user_model
        from jireh.financial_aid.models import AidApplication

        actor = get_user_model().objects.create_user(username="durable-scope-query-fixture")
        later = AcademicYear.objects.create(school=self.school, name="2027-28",
            start_date=date(2027, 7, 1), end_date=date(2028, 6, 30))

        def application(school, household, year):
            return AidApplication.objects.create(
                school=school, household=household, academic_year=year, created_by=actor)

        admitted = application(self.school, self.household, self.year)
        application(self.school, self.unadmitted, self.year)
        application(self.school, self.household, later)
        application(self.other_school, self.other_household, self.other_year)
        rows = AidApplication.objects.all()
        selected = restrict_durable_financial_applications(rows, school_id=self.school.pk,
                                                           academic_year_id=self.year.pk)
        self.assertFalse(selected.exists())
        self.assertFalse(durable_financial_school_allowed(self.school.pk))
        receipt = self.receipt()
        receipt.save()
        self.assertTrue(durable_financial_school_allowed(self.school.pk))
        self.assertTrue(durable_financial_school_allowed(self.school.pk, self.year.pk))
        self.assertFalse(durable_financial_school_allowed(self.school.pk, later.pk))
        self.assertFalse(durable_financial_school_allowed(self.other_school.pk, self.year.pk))
        self.assertFalse(durable_financial_school_allowed(str(self.school.pk), self.year.pk))
        self.assertEqual(set(selected.values_list("pk", flat=True)), {admitted.pk})
        self.assertEqual(selected.count(), 1)
        self.assertFalse(restrict_durable_financial_applications(
            rows, school_id=self.school.pk, academic_year_id=UUID(int=0)).exists())
        self.assertFalse(restrict_durable_financial_applications(
            rows, school_id=self.other_school.pk, academic_year_id=self.other_year.pk).exists())
        with self.assertRaises(TypeError):
            restrict_durable_financial_applications(Household.objects.all(),
                school_id=self.school.pk, academic_year_id=self.year.pk)
        Household.objects.filter(pk=self.household.pk).update(is_active=False)
        self.assertFalse(selected.exists())
        self.assertFalse(durable_financial_school_allowed(self.school.pk))
        Household.objects.filter(pk=self.household.pk).update(is_active=True)
        self.assertTrue(selected.exists())
        receipt.revoked_at = timezone.now()
        receipt.save()
        self.assertFalse(selected.exists())
        self.assertFalse(durable_financial_school_allowed(self.school.pk, self.year.pk))

    def test_durable_profile_routes_and_home_projection_follow_live_receipt(self):
        from django.contrib.auth import get_user_model
        from jireh.financial_aid.models import AidApplication
        from jireh.runtime.customer_financial_policy import (
            durable_route_scope_allowed, durable_family_home_rows, durable_director_home_rows,
            financial_school_allowed, profile_application_scope,
        )
        from .models import HouseholdAccess

        actor = get_user_model().objects.create_user(username="durable-route-family")
        HouseholdAccess.objects.create(household=self.household, user=actor)
        HouseholdAccess.objects.create(household=self.unadmitted, user=actor)
        app = AidApplication.objects.create(school=self.school, household=self.household,
            academic_year=self.year, created_by=actor)
        other = AidApplication.objects.create(school=self.school, household=self.unadmitted,
            academic_year=self.year, created_by=actor)
        route = dict(school_id=self.school.pk, academic_year_id=self.year.pk)
        family = route | {"household_id": self.household.pk}
        receipt = self.receipt()
        with patch("jireh.runtime.customer_financial_policy.durable_scope_mode", return_value=True), patch(
                "jireh.runtime.customer_financial_policy.financial_profile_available", return_value=True):
            with override_settings(JIREH_FINANCIAL_FIXTURE_SCOPES=()):
                self.assertFalse(financial_scope_allowed(*self.scope))
                self.assertFalse(durable_route_scope_allowed(**family))
                self.assertEqual(durable_family_home_rows(actor.pk, 100), [])
                receipt.save()
                self.assertTrue(financial_scope_allowed(*self.scope))
                self.assertTrue(financial_school_allowed(self.school.pk, self.year.pk))
                self.assertTrue(durable_route_scope_allowed(**family))
                self.assertTrue(durable_route_scope_allowed(school_id=self.school.pk, household_id=self.household.pk))
                self.assertTrue(durable_route_scope_allowed(**route, application_id=app.pk))
                self.assertFalse(durable_route_scope_allowed(**route, application_id=other.pk))
                self.assertFalse(durable_route_scope_allowed(**(family | {"household_id": self.unadmitted.pk})))
                self.assertFalse(durable_route_scope_allowed(**(family | {"academic_year_id": self.other_year.pk})))
                self.assertFalse(durable_route_scope_allowed(grant_id=uuid4()))
                self.assertEqual([row["household_id"] for row in durable_family_home_rows(actor.pk, 100)],
                                 [self.household.pk])
                self.assertEqual([row["school__academic_years__pk"]
                                  for row in durable_director_home_rows(self.school.pk, 100)], [self.year.pk])
                records = profile_application_scope(AidApplication.objects.all(), **route)
                self.assertEqual(list(records.values_list("pk", flat=True)), [app.pk])
                receipt.revoked_at = timezone.now()
                receipt.save()
                self.assertFalse(durable_route_scope_allowed(**family))
                self.assertFalse(durable_route_scope_allowed(**route, application_id=app.pk))
                self.assertFalse(records.exists())
                self.assertFalse(financial_scope_allowed(*self.scope))
                self.assertEqual(durable_family_home_rows(actor.pk, 100), [])
                self.assertEqual(durable_director_home_rows(self.school.pk, 100), [])

    def test_active_identity_is_required_on_each_read(self):
        self.receipt().save()
        for model, pk in ((School, self.school.pk), (Household, self.household.pk)):
            with self.subTest(model=model):
                model.objects.filter(pk=pk).update(is_active=False)
                self.assertFalse(durable_financial_scope_allowed(*self.scope))
                model.objects.filter(pk=pk).update(is_active=True)
                self.assertTrue(durable_financial_scope_allowed(*self.scope))

    def test_issuance_rejects_invalid_evidence_and_scope(self):
        for changes in (
            {"household": self.other_household}, {"academic_year": self.other_year},
            {"evidence_sha256": "A" * 64}, {"evidence_sha256": "a" * 63},
            {"revoked_at": timezone.now()}, {"id": UUID(int=0)},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                self.receipt(**changes).save()
        School.objects.filter(pk=self.school.pk).update(is_active=False)
        with self.assertRaises(ValidationError):
            self.receipt().save()
        School.objects.filter(pk=self.school.pk).update(is_active=True)
        Household.objects.filter(pk=self.household.pk).update(is_active=False)
        with self.assertRaises(ValidationError):
            self.receipt().save()
        self.assertFalse(SyntheticFinancialScopeAdmission.objects.exists())

    def test_identity_and_revocation_history_cannot_be_rewritten(self):
        row = self.receipt()
        row.save()
        with self.assertRaises(ValidationError):
            self.receipt(evidence_sha256="b" * 64).save()
        for field, value in (("id", uuid4()), ("household_id", self.unadmitted.pk),
                             ("evidence_sha256", "b" * 64)):
            current = SyntheticFinancialScopeAdmission.objects.get(pk=row.pk)
            setattr(current, field, value)
            with self.assertRaises(ValidationError):
                current.save()
        row.revoked_at = timezone.now()
        row.save()
        for value in (None, row.revoked_at + timedelta(seconds=1)):
            current = SyntheticFinancialScopeAdmission.objects.get(pk=row.pk)
            current.revoked_at = value
            with self.assertRaises(ValidationError):
                current.save()
        with self.assertRaises(ValidationError):
            row.delete()
        with self.assertRaises(ValidationError):
            self.receipt(evidence_sha256="b" * 64).save()
        self.assertFalse(durable_financial_scope_allowed(*self.scope))

    def test_postgresql_guard_rejects_raw_scope_and_history_mutation(self):
        if connection.vendor != "postgresql":
            self.skipTest("Requires PostgreSQL trigger enforcement.")
        for changes in ({"household": self.other_household}, {"academic_year": self.other_year},
                        {"revoked_at": timezone.now()}, {"evidence_sha256": "X" * 64}):
            with self.subTest(changes=changes), self.assertRaises(IntegrityError), transaction.atomic():
                SyntheticFinancialScopeAdmission.objects.bulk_create([self.receipt(**changes)])
        row = self.receipt()
        row.save()
        query = SyntheticFinancialScopeAdmission.objects.filter(pk=row.pk)
        for changes in ({"evidence_sha256": "b" * 64}, {"household_id": self.unadmitted.pk},
                        {"id": uuid4()}, {"revoked_at": row.created_at - timedelta(seconds=1)}):
            with self.subTest(changes=changes), self.assertRaises(IntegrityError), transaction.atomic():
                query.update(**changes)
        query.update(revoked_at=timezone.now())
        for changes in ({"revoked_at": None}, {"revoked_at": timezone.now() + timedelta(seconds=1)}):
            with self.subTest(changes=changes), self.assertRaises(IntegrityError), transaction.atomic():
                query.update(**changes)
        with self.assertRaises(IntegrityError), transaction.atomic():
            query.delete()
        self.assertFalse(durable_financial_scope_allowed(*self.scope))
        self.assertEqual(query.count(), 1)
