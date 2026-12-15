"""Fictional persisted correspondence reuses the admitted submitted case."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.http import Http404
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from psycopg.errors import CheckViolation, InsufficientPrivilege

from jireh.runtime.restricted_transition_contract import DURABLE_CUSTOMER_ROLE_PREFIX
from jireh.schools.models import HouseholdAccess, SchoolStaffAccess, SyntheticFinancialScopeAdmission
from jireh.schools.test_restricted_redemption import RestrictedPostgresLoginMixin

from .information_request_contract import Action, Delivery, Event, InformationRequestError, Role, seal_content
from .information_request_storage import (
    _authority, _encode, _scope, draft_information_request, list_information_requests, publish_information_request,
    read_information_request,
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


def verified_notice_contact(user):
    from django.utils import timezone

    from jireh.schools.models import VerifiedRecoveryContact
    from jireh.schools.redemption import issue_mailbox_challenge

    proof, _ = issue_mailbox_challenge(user=user, email="correspondence-family@example.invalid")
    proof.consumed_at = timezone.now()
    proof.save(update_fields=["consumed_at", "updated_at"])
    return VerifiedRecoveryContact.objects.create(
        user=user, proof=proof, email=proof.email, verified_at=proof.consumed_at)


@override_settings(**(_AMENDMENT_SETTINGS | {"JIREH_SYNTHETIC_INFORMATION_REQUEST_ACCEPTANCE": True}))
class InformationRequestCompletionTests(AmendmentFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.director = dict(user=self.fixture["director_a"], school_id=self.scope["school_id"],
            academic_year_id=self.scope["academic_year_id"], application_id=self.draft.pk, request_id=uuid4())
        self.family = dict(self.scope, application_id=self.draft.pk, request_id=self.director["request_id"])
        first = draft_information_request(**self.director, expected_revision=0, action_id=uuid4(), text="Fictional request")
        self.published = publish_information_request(**self.director, expected_revision=1, action_id=uuid4(),
                                                    expected_digest=first.request_digest)

    def test_document_only_response_and_exact_review(self):
        from .information_request_storage import read_information_request_document
        from .synthetic_document_views import _ALLOWED_FIXTURES

        with self.assertRaisesRegex(InformationRequestError, "not_admitted"):
            respond_to_information_request(**self.family, action_id=uuid4(), expected_revision=2,
                                           document=b"%PDF-1.4\nnot an admitted fixture")
        self.assertEqual(Record.objects.count(), 2)
        action = uuid4()
        response = respond_to_information_request(**self.family, action_id=action, expected_revision=2,
                                                    document=_ALLOWED_FIXTURES[0])
        self.assertEqual(respond_to_information_request(**self.family, action_id=action, expected_revision=2,
            document=_ALLOWED_FIXTURES[0]), response)
        with self.assertRaisesRegex(InformationRequestError, "action_conflict"):
            respond_to_information_request(**self.family, action_id=action, expected_revision=2,
                                           document=_ALLOWED_FIXTURES[1])
        self.assertEqual(read_information_request_document(**self.director, role=Role.DIRECTOR), _ALLOWED_FIXTURES[0])
        with self.assertRaises(InformationRequestError):
            resume_information_request_review(**self.director, action_id=uuid4(), expected_revision=3,
                expected_digest=None, expected_manifest_digest="a" * 64, confirmed=True)
        result = resume_information_request_review(**self.director, action_id=uuid4(), expected_revision=3,
            expected_digest=None, expected_manifest_digest=response.response_manifest_digest, confirmed=True)
        self.assertEqual(result.stage, Action.RESUME)
        self.assert_no_extra_fee()

    def test_ambiguous_capture_reconciles_without_retry(self):
        from django.core import mail
        from django.core.mail.backends.locmem import EmailBackend

        from .information_request_contract import generic_notice
        from .information_request_delivery import claim_information_request_notice, reconcile_information_request_notice

        contact = verified_notice_contact(self.family["user"])
        EmailBackend()
        mail.outbox.clear()
        original_send = EmailBackend.send_messages

        def accepted_before_connection_loss(backend, messages):
            original_send(backend, messages)
            raise OSError("simulated disconnect after acceptance")

        action_id = uuid4()
        with patch.object(EmailBackend, "send_messages", accepted_before_connection_loss):
            with self.captureOnCommitCallbacks(execute=True) as callbacks:
                pending = claim_information_request_notice(**self.director, action_id=action_id, expected_revision=2)
            self.assertEqual(len(callbacks), 1)
        self.assertEqual(pending.delivery, Delivery.PENDING)
        receipt, _, _ = read_information_request(**self.director, role=Role.DIRECTOR)
        self.assertEqual(receipt.delivery, Delivery.AMBIGUOUS)
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual((message.subject, message.body), generic_notice())
        self.assertEqual(message.to, [contact.email])
        with self.captureOnCommitCallbacks(execute=True) as replay_callbacks:
            self.assertEqual(claim_information_request_notice(**self.director, action_id=action_id,
                                                              expected_revision=2), pending)
        self.assertEqual(replay_callbacks, [])
        with self.assertRaisesRegex(InformationRequestError, "delivery_retry_not_admitted"):
            claim_information_request_notice(**self.director, action_id=uuid4(), expected_revision=receipt.revision)
        mail.outbox.clear()
        result = reconcile_information_request_notice(**self.director, expected_revision=receipt.revision)
        self.assertEqual(result.delivery, Delivery.CONFIRMED)
        self.assertEqual(mail.outbox, [])
        for payload in Record.objects.values_list("payload_ciphertext", flat=True):
            self.assertNotIn(contact.email.encode(), bytes(payload))
        self.assert_no_extra_fee()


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
        with self.actual_customer(key), self.assertRaises((Http404, InformationRequestError, IntegrityError)):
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


_READ = "SELECT public.jireh_restricted_information_request_read_v1(%s,%s,%s,%s,%s,%s,%s)"
_APPEND = ("SELECT public.jireh_restricted_information_request_append_evidence_v1("
           "%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)")


@skipUnless(connection.vendor == "postgresql", "Actual PostgreSQL login required")
@override_settings(**(_AMENDMENT_SETTINGS | {"JIREH_SYNTHETIC_INFORMATION_REQUEST_ACCEPTANCE": True}))
class RestrictedInformationRequests(RestrictedPostgresLoginMixin, AmendmentFixture, TransactionTestCase):
    customer_role_prefix = DURABLE_CUSTOMER_ROLE_PREFIX

    def setUp(self):
        self.setUpTestData()
        super().setUp()
        self.parent, self.director = self.scope["user"], self.fixture["director_a"]
        self.family_grant = HouseholdAccess.objects.get(household_id=self.draft.household_id, user=self.parent)
        self.director_grant = SchoolStaffAccess.objects.get(school_id=self.draft.school_id, user=self.director,
                                                          role=SchoolStaffAccess.ROLE_AID_DIRECTOR)
        self.request_id = uuid4()
        self.key = settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY
        self.source, _ = _scope(self.original, self.request_id, self.key)

    def admit(self):
        return SyntheticFinancialScopeAdmission.objects.create(school_id=self.draft.school_id,
            household_id=self.draft.household_id, academic_year_id=self.draft.academic_year_id, evidence_sha256="a" * 64)

    def arguments(self, role):
        grant = self.family_grant if role is Role.FAMILY else self.director_grant
        return (grant.user_id, self.original.pk, grant.pk, grant.updated_at, self.request_id, role.value)

    def correspondence_event(self, action, revision, *, digest=None, text=None, attempt_id=None,
                             recipient_digest=None, outcome=None, evidence_digest=None):
        role = Role.FAMILY if action is Action.RESPOND else Role.DIRECTOR
        grant = self.family_grant if role is Role.FAMILY else self.director_grant
        row = Record(submission=self.original, request_id=self.request_id, action_id=uuid4(),
            revision=revision, stage=action.value, source_version=self.source.source_version,
            source_digest=self.source.source_digest, actor_user_id=grant.user_id, grant_epoch=grant.updated_at,
            director_grant=grant if role is Role.DIRECTOR else None, household_grant=grant if role is Role.FAMILY else None,
            delivery_attempt_id=attempt_id, recipient_binding_digest=recipient_digest,
            delivery_outcome=outcome.value if outcome else None)
        actor = _authority(self.source, role, grant.user_id, grant.pk, grant.updated_at)
        content = None
        if text:
            content, digest = seal_content(scope=self.source, authority=actor, text=text, action_id=row.action_id,
                                           purpose=action, key=self.key)
        event = Event(row.action_id, actor, revision, action, content_digest=digest, delivery_attempt_id=attempt_id,
                      recipient_binding_digest=recipient_digest, delivery_outcome=outcome,
                      delivery_evidence_digest=evidence_digest)
        payload = _encode(row, event=event, content=content, manifest=None, key=self.key)
        return (*self.arguments(role), row.pk, row.action_id, revision, action.value, row.source_version,
                row.source_digest, payload, attempt_id, recipient_digest, outcome.value if outcome else None), digest

    def test_durable_actual_login_scope_acls_and_history(self):
        director = self.arguments(Role.DIRECTOR)
        household = self.arguments(Role.FAMILY)
        with self.assertRaises(CheckViolation), self.customer_connection() as customer:
            customer.execute(_READ, (*director, "history"))
        admission = self.admit()
        for clause in ("SELECT * FROM {}", "UPDATE {} SET revision=1", "DELETE FROM {}", "INSERT INTO {} DEFAULT VALUES"):
            with self.assertRaises(InsufficientPrivilege), self.customer_connection() as customer:
                customer.execute(clause.format("public." + Record._meta.db_table))
        for args in ((director[0], uuid4(), *director[2:]), (self.parent.pk, *director[1:]),
                     (*director[:3], self.family_grant.updated_at, director[4], "FAMILY")):
            with self.assertRaises(CheckViolation), self.customer_connection() as customer:
                customer.execute(_READ, (*args, "history"))
        draft, digest = self.correspondence_event(Action.DRAFT, 1, text="Private synthetic request")
        with self.assertRaises(CheckViolation), self.customer_connection() as customer:
            customer.execute(_APPEND, (*draft[:11], "0" * 64, *draft[12:]))
        with self.customer_connection() as customer:
            self.assertEqual(customer.execute("SELECT session_user, current_setting('server_version_num')::int/10000")
                             .fetchone(), (self.customer_role, 16))
            self.assertEqual(customer.execute(_APPEND, draft).fetchone(), (draft[6],))
            self.assertEqual(customer.execute(_READ, (*household, "history")).fetchone()[0], {"receipt": {"events": []}})
        publish, _ = self.correspondence_event(Action.PUBLISH, 2, digest=digest)
        respond, response_digest = self.correspondence_event(Action.RESPOND, 3, text="Private synthetic response")
        resume, _ = self.correspondence_event(Action.RESUME, 4, digest=response_digest)
        with self.customer_connection() as customer:
            for args in (publish, respond, resume):
                self.assertEqual(customer.execute(_APPEND, args).fetchone(), (args[6],))
            rows = customer.execute(_READ, (*household, "history")).fetchone()[0]["receipt"]["events"]
            self.assertEqual([row["stage"] for row in rows], ["DRAFT", "PUBLISH", "RESPOND", "RESUME"])
            self.assertNotIn("Private synthetic", str(rows))
        receipt, message, answer = read_information_request(**self.scope, application_id=self.draft.pk,
                                                            request_id=self.request_id, role=Role.FAMILY)
        self.assertEqual((receipt.stage, message, answer),
                         (Action.RESUME, "Private synthetic request", "Private synthetic response"))
        admission.revoked_at = timezone.now()
        admission.save()
        with self.assertRaises(CheckViolation), self.customer_connection() as customer:
            customer.execute(_READ, (*director, "history"))
        self.assert_no_extra_fee()

    def test_durable_revocation_serializes_with_correspondence_read(self):
        admission = self.admit()
        director = self.arguments(Role.DIRECTOR)
        table = "public.schools_syntheticfinancialscopeadmission"
        # Separate actual customer and migration sessions: the scoped routine
        # must retain its admission lock until the customer transaction ends.
        with self.customer_connection() as customer:
            self.assertEqual(customer.execute(_READ, (*director, "history")).fetchone()[0],
                             {"receipt": {"events": []}})
            with self.assertRaises(DatabaseError) as blocked, transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '500ms'")
                    cursor.execute(f"UPDATE {table} SET revoked_at=clock_timestamp() WHERE id=%s",
                                   (admission.pk,))
            self.assertEqual(blocked.exception.__cause__.sqlstate, "55P03")
        admission.refresh_from_db()
        self.assertIsNone(admission.revoked_at)
        admission.revoked_at = timezone.now()
        admission.save(update_fields=["revoked_at"])
        with self.assertRaises(CheckViolation), self.customer_connection() as customer:
            customer.execute(_READ, (*director, "history"))
        self.assert_no_extra_fee()

    def test_concurrent_restricted_publications_serialize(self):
        self.admit()
        draft, digest = self.correspondence_event(Action.DRAFT, 1, text="One synthetic request")
        with self.customer_connection() as customer:
            customer.execute(_APPEND, draft)
        ready = Barrier(2)

        def publish(args):
            try:
                with self.customer_connection() as customer:
                    ready.wait(timeout=5)
                    customer.execute(_APPEND, args)
                return "published"
            except CheckViolation:
                return "rejected"

        contenders = [self.correspondence_event(Action.PUBLISH, 2, digest=digest)[0] for _ in range(2)]
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(publish, contenders))
        self.assertCountEqual(results, ["published", "rejected"])
        self.assertEqual(Record.objects.count(), 2)
        self.assert_no_extra_fee()


    def test_restricted_claim_evidence_and_assessment_hold(self):
        self.admit()
        self.director.user_permissions.add(Permission.objects.get(codename="assess_synthetic_submitted_aid"))
        hold = "SELECT public.jireh_restricted_information_request_hold_v1(%s,%s)"
        recipient = "SELECT public.jireh_restricted_information_request_recipient_v1(%s,%s,%s,%s,%s,%s)"
        assessment_scope = (self.original.pk, self.director.pk)
        draft, digest = self.correspondence_event(Action.DRAFT, 1, text="Review synthetic supporting evidence")
        publication, _ = self.correspondence_event(Action.PUBLISH, 2, digest=digest)
        with self.customer_connection() as customer:
            customer.execute(_APPEND, draft)
            self.assertEqual(customer.execute(hold, assessment_scope).fetchone(), (False,))
            customer.execute(_APPEND, publication)
            self.assertEqual(customer.execute(hold, assessment_scope).fetchone(), (True,))
        binding = "a" * 64
        attempt = uuid4()
        claim, _ = self.correspondence_event(Action.DELIVERY_ATTEMPT, 3, attempt_id=attempt, recipient_digest=binding)
        with self.assertRaises(CheckViolation), self.customer_connection() as customer:
            customer.execute(_APPEND, claim)
        contact = verified_notice_contact(self.parent)
        with self.customer_connection() as customer:
            proof = customer.execute(recipient, self.arguments(Role.DIRECTOR)).fetchone()[0]["receipt"]
            self.assertEqual((proof["email"], proof["proof_id"]), (contact.email, str(contact.proof_id)))
            customer.execute(_APPEND, claim)
        with self.assertRaises(InsufficientPrivilege), self.customer_connection() as customer:
            customer.execute("SELECT email FROM public.schools_verifiedrecoverycontact")
        ambiguous, _ = self.correspondence_event(Action.DELIVERY_OUTCOME, 4, attempt_id=attempt,
            recipient_digest=binding, outcome=Delivery.AMBIGUOUS, evidence_digest="b" * 64)
        retry, _ = self.correspondence_event(Action.DELIVERY_ATTEMPT, 5, attempt_id=uuid4(), recipient_digest=binding)
        wrong_binding, _ = self.correspondence_event(Action.DELIVERY_OUTCOME, 5, attempt_id=attempt,
            recipient_digest="c" * 64, outcome=Delivery.CONFIRMED, evidence_digest="d" * 64)
        with self.customer_connection() as customer:
            customer.execute(_APPEND, ambiguous)
        for rejected in (retry, wrong_binding):
            with self.assertRaises(CheckViolation), self.customer_connection() as customer:
                customer.execute(_APPEND, rejected)
        response, digest = self.correspondence_event(Action.RESPOND, 5, text="Synthetic evidence reviewed")
        reviewed, _ = self.correspondence_event(Action.RESUME, 6, digest=digest)
        with self.customer_connection() as customer:
            customer.execute(_APPEND, response)
            self.assertEqual(customer.execute(hold, assessment_scope).fetchone(), (True,))
            customer.execute(_APPEND, reviewed)
            self.assertEqual(customer.execute(hold, assessment_scope).fetchone(), (False,))
        self.assert_no_extra_fee()
