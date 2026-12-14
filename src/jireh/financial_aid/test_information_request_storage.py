"""Fictional persisted correspondence reuses the admitted submitted case."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.conf import settings
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.http import Http404
from django.test import TestCase, TransactionTestCase, override_settings

from jireh.schools.models import HouseholdAccess

from .information_request_contract import Action, InformationRequestError, Role
from .information_request_storage import (
    draft_information_request, list_information_requests, publish_information_request, read_information_request,
    respond_to_information_request, resume_information_request_review,
)
from .models import SyntheticInformationRequestEvent as Record
from .test_submitted_aid import GeographicCustomerLoginFixture, _SETTINGS
from .test_synthetic_amendments import AmendmentFixture, _AMENDMENT_SETTINGS


@override_settings(**(_AMENDMENT_SETTINGS | {"JIREH_SYNTHETIC_INFORMATION_REQUEST_ACCEPTANCE": True}))
class InformationRequestStorageTests(AmendmentFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.request_id = uuid4()
        self.director = dict(user=self.fixture["director_a"], school_id=self.scope["school_id"],
            academic_year_id=self.scope["academic_year_id"], application_id=self.draft.pk, request_id=self.request_id)
        self.family = dict(self.scope, application_id=self.draft.pk, request_id=self.request_id)
        self.text = "Private fictional supporting explanation requested."
        self.response = "Private fictional family explanation supplied."

    def draft_request(self, **changes):
        return draft_information_request(**(self.director | dict(action_id=uuid4(), expected_revision=0,
            text=self.text) | changes))

    def publish(self, draft=None, **changes):
        draft = draft or self.draft_request()
        return publish_information_request(**(self.director | dict(action_id=uuid4(), expected_revision=1,
            expected_digest=draft.request_digest) | changes))

    def respond(self, **changes):
        return respond_to_information_request(**(self.family | dict(action_id=uuid4(), expected_revision=2,
            text=self.response) | changes))

    def resume(self, response, **changes):
        return resume_information_request_review(**(self.director | dict(action_id=uuid4(), expected_revision=3,
            expected_digest=response.response_digest, confirmed=True) | changes))

    def read_family(self, **changes):
        return read_information_request(**(self.family | dict(role=Role.FAMILY) | changes))

    def read_director(self, **changes):
        return read_information_request(**(self.director | dict(role=Role.DIRECTOR) | changes))

    def test_complete_persisted_text_journey_preserves_submission_and_fee(self):
        initial = self.draft_request()
        self.assertEqual(initial.stage, Action.DRAFT)
        with self.assertRaises(Http404):
            self.read_family()
        self.assertEqual(self.read_director(), (initial, self.text, None))
        published = self.publish(initial)
        self.assertEqual(self.read_family(), (published, self.text, None))
        response = self.respond()
        self.assertEqual(self.read_director(), (response, self.text, self.response))
        resumed = self.resume(response)
        self.assertEqual(self.read_family(), (resumed, self.text, self.response))
        self.assertEqual(resumed.stage, Action.RESUME)
        self.assertEqual(list(Record.objects.order_by("revision").values_list("stage", flat=True)),
            ["DRAFT", "PUBLISH", "RESPOND", "RESUME"])
        for payload in Record.objects.values_list("payload_ciphertext", flat=True):
            self.assertNotIn(self.text.encode(), bytes(payload))
            self.assertNotIn(self.response.encode(), bytes(payload))
        self.assert_no_extra_fee()
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.status, "SUBMITTED")

    def test_exact_retries_return_original_receipt_without_reencrypting(self):
        draft_action, response_action = uuid4(), uuid4()
        draft = self.draft_request(action_id=draft_action)
        self.publish(draft)
        response = self.respond(action_id=response_action)
        self.resume(response)
        self.assertEqual(self.draft_request(action_id=draft_action), draft)
        self.assertEqual(self.respond(action_id=response_action), response)
        with self.assertRaises(InformationRequestError):
            self.respond(action_id=response_action, text="Conflicting fictional response")
        self.assertEqual(Record.objects.count(), 4)

    def test_response_and_resume_require_exact_published_and_reviewed_evidence(self):
        draft = self.draft_request()
        with self.assertRaises(InformationRequestError):
            self.respond()
        with self.assertRaises(InformationRequestError):
            self.publish(draft, expected_digest="0" * 64)
        self.publish(draft)
        response = self.respond()
        for changes in ({"confirmed": False}, {"expected_digest": "0" * 64}):
            with self.assertRaises(InformationRequestError):
                self.resume(response, **changes)
        self.assertEqual(Record.objects.count(), 3)
        self.assertEqual(self.resume(response).stage, Action.RESUME)

    def test_current_grant_and_explicit_director_permission_required(self):
        self.publish()
        self.fixture["director_a"].user_permissions.remove(self.review_permission)
        with self.assertRaises(PermissionDenied):
            self.read_director()
        self.fixture["director_b"].user_permissions.add(self.review_permission)
        with self.assertRaises((PermissionDenied, Http404)):
            self.read_director(user=self.fixture["director_b"])
        HouseholdAccess.objects.filter(household_id=self.scope["household_id"], user=self.scope["user"]).update(is_active=False)
        with self.assertRaises((PermissionDenied, Http404)):
            self.read_family()
        with self.assertRaises((PermissionDenied, Http404)):
            self.respond()
        self.assertEqual(Record.objects.count(), 2)

    def test_cross_case_and_unpublished_draft_are_denied(self):
        self.draft_request()
        for changes in ({"application_id": uuid4()}, {"household_id": uuid4()},
                        {"academic_year_id": uuid4()}, {"school_id": uuid4()}):
            with self.assertRaises((PermissionDenied, Http404)):
                self.read_family(**changes)
        with self.assertRaises(Http404):
            self.read_director(request_id=uuid4())
        with self.assertRaises(Http404):
            self.read_family()

    def test_correction_invalidates_old_write_but_preserves_authorized_history(self):
        self.publish()
        proposal = self.propose(self.collect())
        request = self.request(proposal)
        self.decide(request)
        receipt, text, _ = self.read_family()
        self.assertFalse(receipt.current_source)
        self.assertEqual(text, self.text)
        with self.assertRaisesRegex(InformationRequestError, "source_changed"):
            self.respond()
        self.assertEqual(Record.objects.count(), 2)

    def test_model_history_and_envelope_tampering_denied(self):
        initial = self.draft_request()
        row = Record.objects.get(pk=initial.event_id)
        with self.assertRaises(ValidationError):
            row.save()
        with self.assertRaises(ValidationError):
            row.delete()
        # Demonstrate authentication failure even if a privileged diagnostic
        # could alter SQLite bytes. PostgreSQL separately rejects this mutation.
        if connection.vendor == "sqlite":
            payload = bytes(row.payload_ciphertext)
            Record.objects.filter(pk=row.pk).update(payload_ciphertext=payload[:-1] + bytes([payload[-1] ^ 1]))
            with self.assertRaises(InformationRequestError):
                self.read_director()

    def test_restricted_profile_and_unconfigured_feature_fail_closed(self):
        with self.settings(JIREH_SYNTHETIC_INFORMATION_REQUEST_ACCEPTANCE=False):
            with self.assertRaises(Http404):
                self.draft_request()
        with patch("jireh.financial_aid.information_request_storage.restricted_profile_requested", return_value=True):
            with self.assertRaises(Http404):
                self.draft_request()
        self.assertFalse(Record.objects.exists())

    @skipUnless(connection.vendor == "postgresql", "PostgreSQL append-only trigger required")
    def test_postgresql_denies_raw_update_and_delete(self):
        initial = self.draft_request()
        with self.assertRaises(IntegrityError), transaction.atomic():
            Record.objects.filter(pk=initial.event_id).update(revision=2)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Record.objects.filter(pk=initial.event_id).delete()
        self.assertEqual(Record.objects.count(), 1)


@skipUnless(connection.vendor == "postgresql", "Actual PostgreSQL restricted customer login required")
@override_settings(**(_SETTINGS | {"JIREH_SYNTHETIC_INFORMATION_REQUEST_ACCEPTANCE": True}))
class RestrictedInformationRequestTests(GeographicCustomerLoginFixture, TransactionTestCase):
    from jireh.runtime.restricted_transition_contract import DURABLE_CUSTOMER_ROLE_PREFIX as customer_role_prefix

    durable_geographic = True

    def test_current_admitted_director_and_family_use_allowlisted_operations(self):
        from psycopg.errors import InsufficientPrivilege
        from jireh.runtime import restricted_transition_client as journal
        from jireh.schools.models import SchoolStaffAccess, SyntheticFinancialScopeAdmission

        user = self.director_scope["user"]
        user.user_permissions.add(self.review_permission_for_request())
        director_grant = SchoolStaffAccess.objects.get(user=user, school_id=self.scope["school_id"])
        family_grant = HouseholdAccess.objects.get(user=self.scope["user"], household_id=self.scope["household_id"])
        request_id = uuid4()
        director = self.director_scope | {"request_id": request_id}
        family = self.scope | {"application_id": self.draft.pk, "request_id": request_id}
        key = settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY
        first = dict(action_id=uuid4(), expected_revision=0, text="Synthetic request")
        with self.actual_customer(key), self.assertRaises(IntegrityError):
            draft_information_request(**director, **first)
        SyntheticFinancialScopeAdmission.objects.create(school_id=self.scope["school_id"],
            household_id=self.scope["household_id"], academic_year_id=self.scope["academic_year_id"],
            evidence_sha256="a" * 64)
        with self.actual_customer(key):
            draft = draft_information_request(**director, **first)
            family_journal = dict(actor_id=family["user"].pk, submission_id=self.original.pk,
                grant_id=family_grant.pk, epoch=family_grant.updated_at, request_id=request_id, role="FAMILY")
            with transaction.atomic():
                self.assertEqual(journal.information_request_read(**family_journal), {"events": []})
            with self.assertRaises(Http404):
                read_information_request(**family, role=Role.FAMILY)
            self.assertEqual(list_information_requests(role=Role.FAMILY,
                **{name: value for name, value in family.items() if name != "request_id"}), [])
            published = publish_information_request(**director, action_id=uuid4(), expected_revision=1,
                expected_digest=draft.request_digest)
            response = respond_to_information_request(**family, action_id=uuid4(), expected_revision=2,
                text="Synthetic response")
            final = resume_information_request_review(**director, action_id=uuid4(), expected_revision=3,
                expected_digest=response.response_digest, confirmed=True)
            self.assertEqual(final.stage, Action.RESUME)
            self.assertEqual(read_information_request(**family, role=Role.FAMILY),
                (final, "Synthetic request", "Synthetic response"))
            self.assertEqual(draft_information_request(**director, **first), draft)
            self.assertEqual(published.stage, Action.PUBLISH)
            self.assertEqual(list_information_requests(role=Role.FAMILY,
                **{name: value for name, value in family.items() if name != "request_id"}),
                [{"request_id": str(request_id), "stage": "RESUME"}])
            with self.assertRaises(IntegrityError), transaction.atomic():
                journal.information_request_read(**(family_journal | {"grant_id": director_grant.pk}))
            for command in ("SELECT * FROM {}", "INSERT INTO {} DEFAULT VALUES",
                            "UPDATE {} SET revision=revision", "DELETE FROM {}"):
                with self.assertRaises(DatabaseError) as denied, transaction.atomic(), connection.cursor() as cursor:
                    cursor.execute(command.format(Record._meta.db_table))
                self.assertIsInstance(denied.exception.__cause__, InsufficientPrivilege)
        self.assertEqual(Record.objects.filter(request_id=request_id).count(), 4)

    def review_permission_for_request(self):
        from django.contrib.auth.models import Permission

        return Permission.objects.get(content_type__app_label="financial_aid",
            content_type__model="syntheticamendmentdecision", codename="review_synthetic_submission_amendment")


@skipUnless(connection.vendor == "postgresql", "PostgreSQL concurrent connections required")
@override_settings(**(_AMENDMENT_SETTINGS | {"JIREH_SYNTHETIC_INFORMATION_REQUEST_ACCEPTANCE": True}))
class InformationRequestConcurrencyTests(AmendmentFixture, TransactionTestCase):
    def setUp(self):
        self.setUpTestData()
        super().setUp()

    def test_concurrent_publication_retries_share_one_receipt(self):
        scope = dict(user=self.fixture["director_a"], school_id=self.scope["school_id"],
            academic_year_id=self.scope["academic_year_id"], application_id=self.draft.pk, request_id=uuid4())
        draft = draft_information_request(**scope, action_id=uuid4(), expected_revision=0, text="Synthetic request")
        args = dict(scope, action_id=uuid4(), expected_revision=1, expected_digest=draft.request_digest)
        barrier = Barrier(2)

        def publish():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout = '5s'")
                barrier.wait(timeout=10)
                return publish_information_request(**args)
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = [pool.submit(publish) for _ in range(2)]
            self.assertEqual(first.result(timeout=20), second.result(timeout=20))
        self.assertEqual(Record.objects.filter(request_id=scope["request_id"]).count(), 2)
