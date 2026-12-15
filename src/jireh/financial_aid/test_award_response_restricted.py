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

from .award_response_contract import Action, Authority, AwardResponseError, AwardScope, Event, Offer, Role, Status
from .award_response_db import record_award_response
from .award_response_economics import _DjangoLedger
from .award_response_persistence import OfferIdentity
from .award_response_restricted import read_restricted_award_response
from .award_response_restricted_write import publish_restricted_award, respond_restricted_award
from .models import (SyntheticAwardResponseEvent, SyntheticAwardResponseHead, SyntheticAwardResponseOffer,
                     SyntheticPaymentEvent, SyntheticStudentAidDecision, SyntheticStudentAidDecisionAudit)
from .submitted_aid import _key
from .test_submitted_aid import GeographicCustomerLoginFixture, _SETTINGS


class RestrictedAwardResponseFixture(GeographicCustomerLoginFixture):
    seed_publication = True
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
            if self.seed_publication:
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


@skipUnless(connection.vendor == "postgresql", "Actual PostgreSQL restricted customer login required")
@override_settings(**_SETTINGS)
class RestrictedAwardResponseReadTests(RestrictedAwardResponseFixture, TransactionTestCase):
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


@skipUnless(connection.vendor == "postgresql", "Actual PostgreSQL restricted customer login required")
@override_settings(**_SETTINGS)
class RestrictedAwardResponseWriteTests(RestrictedAwardResponseFixture, TransactionTestCase):
    seed_publication = False

    def ledger(self):
        return (
            tuple(SyntheticStudentAidDecision.objects.order_by("pk").values_list()),
            tuple(SyntheticStudentAidDecisionAudit.objects.order_by("pk").values_list()),
            tuple(SyntheticPaymentEvent.objects.order_by("pk").values_list()),
        )

    def exercise(self, action, status):
        key = settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY
        before = self.ledger()
        publication = dict(user=self.director, identity=self.identity, action_id=uuid4(),
                           notice_sha256=self.offer.notice_sha256, confirmed=True)
        response = dict(user=self.family, identity=self.identity, action_id=uuid4(),
                        action=action, revision=2, offer_sha256=self.offer.digest(), confirmed=True)
        with self.actual_customer(key), self.assertRaises((Http404, IntegrityError, PermissionDenied)):
            publish_restricted_award(**publication)
        self.admit()
        with self.actual_customer(key):
            with self.assertRaises((PermissionDenied, Http404)):
                publish_restricted_award(**(publication | {"user": self.family}))
            with transaction.atomic():
                self.assertEqual(publish_restricted_award(**publication)[0].status, Status.OFFERED)
                transaction.set_rollback(True)
            with self.assertRaises(Http404):
                self.read()
            offered, retry = publish_restricted_award(**publication)
            self.assertEqual((offered.status, retry), (Status.OFFERED, False))
            self.assertEqual(publish_restricted_award(**publication), (offered, True))
            self.assertEqual(self.read().offer, self.offer)
            with self.assertRaises(AwardResponseError):
                respond_restricted_award(**(response | {"offer_sha256": "c" * 64}))
            with self.assertRaises((PermissionDenied, Http404)):
                respond_restricted_award(**(response | {"user": self.director}))
            with self.assertRaises(AwardResponseError):
                respond_restricted_award(**(response | {"action": Action.RELEASE}))
            state, retry = respond_restricted_award(**response)
            self.assertEqual((state.status, retry), (status, False))
            self.assertEqual(state.reserved_cents, self.offer.decision.amount_cents)
            self.assertEqual(state.accepted_cents, self.offer.decision.amount_cents if action is Action.ACCEPT else 0)
            self.assertEqual(state.release_required, action is Action.DECLINE)
            self.assertEqual(respond_restricted_award(**response), (state, True))
            with self.assertRaises(AwardResponseError):
                respond_restricted_award(**(response | {"action": Action.DECLINE if action is Action.ACCEPT else Action.ACCEPT}))
            with self.assertRaises(AwardResponseError):
                respond_restricted_award(**(response | {"action_id": uuid4()}))
            self.assertEqual(self.read(Role.DIRECTOR).readback.state, state)
        self.assertEqual(self.ledger(), before)
        self.assertEqual(SyntheticAwardResponseOffer.objects.filter(pk=self.identity.offer_id).count(), 1)
        self.assertEqual(SyntheticAwardResponseHead.objects.get(offer_id=self.identity.offer_id).count, 2)
        self.assertEqual(SyntheticAwardResponseEvent.objects.filter(offer_id=self.identity.offer_id).count(), 2)
        self.assertFalse(SyntheticAwardResponseEvent.objects.filter(offer_id=self.identity.offer_id,
            successor_id__isnull=False).exists())
        HouseholdAccess.objects.filter(pk=self.family_grant.pk).update(is_active=False)
        with self.actual_customer(key), self.assertRaises((Http404, PermissionDenied)):
            respond_restricted_award(**response)

    def test_actual_login_publication_and_acceptance_preserve_ledger(self):
        self.exercise(Action.ACCEPT, Status.ACCEPTED)

    def test_actual_login_decline_retains_reservation_and_fee(self):
        self.exercise(Action.DECLINE, Status.DECLINED)
