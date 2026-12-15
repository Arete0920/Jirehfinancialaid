"""Actual restricted customer login: offer read and direct ACL denial."""
from dataclasses import replace
from datetime import UTC, timedelta
from hashlib import sha256
from unittest import skipUnless
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.http import Http404
from django.test import TransactionTestCase, override_settings
from psycopg.errors import InsufficientPrivilege

from jireh.runtime import restricted_transition_client
from jireh.runtime.restricted_transition_contract import AWARD_RESPONSE_TABLES, DURABLE_CUSTOMER_ROLE_PREFIX
from jireh.schools.models import HouseholdAccess, SchoolStaffAccess, SyntheticFinancialScopeAdmission

from .award_response_contract import Action, Authority, AwardScope, Event, Offer, Role, Status
from .award_response_db import record_award_response
from .award_response_economics import _DjangoLedger
from .award_response_persistence import OfferIdentity
from .award_response_restricted import read_restricted_award_response
from .submitted_aid import _key
from .test_submitted_aid import GeographicCustomerLoginFixture, _SETTINGS


@skipUnless(connection.vendor == "postgresql", "Actual PostgreSQL restricted customer login required")
@override_settings(**_SETTINGS)
class RestrictedAwardResponseReadTests(GeographicCustomerLoginFixture, TransactionTestCase):
    customer_role_prefix = DURABLE_CUSTOMER_ROLE_PREFIX
    durable_geographic = True

    def setUp(self):
        super().setUp()
        approved = self.decide_aid(self.assess())
        self.director = self.director_scope["user"]
        self.family = self.scope["user"]
        self.director_grant = SchoolStaffAccess.objects.get(user=self.director, school_id=self.scope["school_id"])
        self.family_grant = HouseholdAccess.objects.get(user=self.family, household_id=self.scope["household_id"])
        scope = AwardScope(self.scope["school_id"], self.scope["academic_year_id"],
            self.scope["household_id"], self.draft.pk, self.original.pk)
        key = _key()
        with transaction.atomic():
            evidence = _DjangoLedger(user=self.director, scope=scope, key=key).receipt(approved.pk).decision
            offer = Offer(uuid4(), evidence, "b" * 64)
            authority = Authority(scope, Role.DIRECTOR, self.director.pk, self.director_grant.pk,
                sha256(self.director_grant.updated_at.astimezone(UTC).isoformat(timespec="microseconds").encode("ascii")).hexdigest())
            record_award_response(offer=offer, event=Event(uuid4(), 1, Action.PUBLISH, authority,
                offer.digest(), True), current_authority=authority, current_decision=evidence)
        self.identity = OfferIdentity(scope, offer.offer_id, approved.pk)
        self.offer = offer

    def admit(self):
        return SyntheticFinancialScopeAdmission.objects.create(school_id=self.scope["school_id"],
            household_id=self.scope["household_id"], academic_year_id=self.scope["academic_year_id"],
            evidence_sha256="a" * 64)

    def read(self, role=Role.FAMILY, **changes):
        return read_restricted_award_response(**(dict(user=self.family if role is Role.FAMILY else self.director,
            identity=self.identity, role=role) | changes))

    def test_live_admission_and_current_actor_required_for_authenticated_read(self):
        key = settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY
        with self.assertRaises(Http404):
            self.read()
        with self.actual_customer(key), self.assertRaises((Http404, IntegrityError)):
            self.read()
        self.admit()
        with self.actual_customer(key):
            family = self.read()
            self.assertEqual(family.offer, self.offer)
            self.assertEqual(family.readback.state.status, Status.OFFERED)
            self.assertEqual(self.read(Role.DIRECTOR), family)
            for identity in (replace(self.identity, offer_id=uuid4()),
                             replace(self.identity, decision_id=uuid4()),
                             replace(self.identity, scope=replace(self.identity.scope, academic_year_id=uuid4()))):
                with self.assertRaises((Http404, IntegrityError, PermissionDenied)):
                    self.read(identity=identity)
            with self.assertRaises((PermissionDenied, Http404)):
                self.read(Role.DIRECTOR, user=self.family)

    def test_stale_epoch_and_raw_table_privileges_are_denied(self):
        self.admit()
        scope = self.identity.scope
        key = settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY
        args = dict(actor_id=self.family.pk, submission_id=scope.submission_id,
            grant_id=self.family_grant.pk, epoch=self.family_grant.updated_at, role="FAMILY",
            school_id=scope.school_id, academic_year_id=scope.academic_year_id,
            household_id=scope.household_id, application_id=scope.application_id,
            offer_id=self.identity.offer_id, decision_id=self.identity.decision_id)
        with self.actual_customer(key):
            with transaction.atomic():
                self.assertIsNotNone(restricted_transition_client.award_response_read(**args))
            for changes in ({"epoch": args["epoch"] - timedelta(seconds=1)},
                            {"grant_id": self.director_grant.pk}, {"school_id": uuid4()}):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    restricted_transition_client.award_response_read(**(args | changes))
            for table in AWARD_RESPONSE_TABLES:
                for command in ("SELECT * FROM {}", "INSERT INTO {} DEFAULT VALUES", "DELETE FROM {}"):
                    with self.assertRaises(DatabaseError) as denied, transaction.atomic(), connection.cursor() as cursor:
                        cursor.execute(command.format(table))
                    self.assertIsInstance(denied.exception.__cause__, InsufficientPrivilege)
        HouseholdAccess.objects.filter(pk=self.family_grant.pk).update(is_active=False)
        with self.actual_customer(key), self.assertRaises((Http404, PermissionDenied)):
            self.read()
