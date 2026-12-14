from dataclasses import replace
from hashlib import sha256
from unittest import TestCase
from uuid import uuid4

from .information_request_contract import (
    Action, Authority, Delivery, Event, InformationRequestError, RequestScope,
    Role, generic_notice, open_content, seal_content, transition,
)


class InformationRequestContractTests(TestCase):
    def setUp(self):
        self.scope = RequestScope(*(uuid4() for _ in range(6)), 1, "a" * 64)
        self.director = Authority(self.scope, Role.DIRECTOR, 11, uuid4(), "b" * 64)
        self.family = Authority(self.scope, Role.FAMILY, 12, uuid4(), "c" * 64)
        self.history = []
        self.content = "d" * 64
        self.manifest = "e" * 64
        self.recipient = "f" * 64
        self.attempt_id = uuid4()

    def event(self, action, **fields):
        authority = fields.pop("authority", self.family if action is Action.RESPOND else self.director)
        revision = fields.pop("revision", len(self.history) + 1)
        return Event(uuid4(), authority, revision, action, **fields)

    def propose(self, event, **override):
        args = dict(scope=self.scope, history=self.history, event=event,
                    current_scope=self.scope, current_authority=event.authority)
        args.update(override)
        return transition(**args)

    def add(self, action, **fields):
        event = self.event(action, **fields)
        result = self.propose(event)
        self.assertFalse(result.is_retry)
        self.history.append(event)
        return result

    def publish(self):
        self.add(Action.DRAFT, content_digest=self.content)
        return self.add(Action.PUBLISH, content_digest=self.content)

    def attempt(self):
        return self.add(Action.DELIVERY_ATTEMPT, delivery_attempt_id=self.attempt_id,
                        recipient_binding_digest=self.recipient)

    def outcome(self, outcome):
        return self.add(Action.DELIVERY_OUTCOME, delivery_attempt_id=self.attempt_id,
                        recipient_binding_digest=self.recipient, delivery_outcome=outcome,
                        delivery_evidence_digest="1" * 64)

    def test_draft_publish_response_resume_without_delivery(self):
        draft = self.add(Action.DRAFT, content_digest=self.content)
        self.assertIsNone(draft.state.delivery)
        self.assertFalse(draft.state.review_resumed)
        published = self.add(Action.PUBLISH, content_digest=self.content)
        self.assertIsNone(published.state.delivery)
        response = self.add(Action.RESPOND, response_manifest_digest=self.manifest)
        self.assertFalse(response.state.review_resumed)
        resumed = self.add(Action.RESUME, response_manifest_digest=self.manifest)
        self.assertTrue(resumed.state.review_resumed)
        self.assertIsNone(resumed.state.delivery)

    def test_no_response_or_wrong_response_cannot_resume(self):
        self.publish()
        with self.assertRaises(InformationRequestError):
            self.propose(self.event(Action.RESUME))
        with self.assertRaises(InformationRequestError):
            self.propose(self.event(Action.RESPOND))
        self.add(Action.RESPOND, content_digest=self.content, response_manifest_digest=self.manifest)
        for fields in ({"content_digest": self.content}, {"response_manifest_digest": self.manifest},
                       {"content_digest": "9" * 64, "response_manifest_digest": self.manifest}):
            with self.assertRaises(InformationRequestError):
                self.propose(self.event(Action.RESUME, **fields))
        self.assertTrue(self.add(Action.RESUME, content_digest=self.content,
                                 response_manifest_digest=self.manifest).state.review_resumed)

    def test_foreign_school_year_household_submission_and_stale_source(self):
        event = self.event(Action.DRAFT, content_digest=self.content)
        for name in ("school_id", "academic_year_id", "household_id", "application_id", "submission_id"):
            foreign = replace(self.scope, **{name: uuid4()})
            with self.assertRaises(InformationRequestError):
                self.propose(event, current_scope=foreign)
            authority = replace(self.director, scope=foreign)
            with self.assertRaises(InformationRequestError):
                self.propose(replace(event, authority=authority))
        with self.assertRaises(InformationRequestError):
            self.propose(event, current_scope=replace(self.scope, source_version=2))
        with self.assertRaises(InformationRequestError):
            self.propose(event, current_scope=replace(self.scope, source_digest="3" * 64))

    def test_roles_and_grant_epoch_change(self):
        event = self.event(Action.DRAFT, content_digest=self.content)
        for authority in (self.family, replace(self.director, grant_epoch_digest="9" * 64),
                          replace(self.director, grant_id=uuid4())):
            with self.assertRaises(InformationRequestError):
                self.propose(event, current_authority=authority)
        with self.assertRaises(InformationRequestError):
            self.propose(replace(event, authority=self.family))
        self.publish()
        with self.assertRaises(InformationRequestError):
            self.propose(self.event(Action.RESPOND, authority=self.director, content_digest=self.content))

    def test_exact_retry_is_read_only_and_conflict_denied(self):
        draft = self.add(Action.DRAFT, content_digest=self.content)
        self.add(Action.PUBLISH, content_digest=self.content)
        retry = self.propose(draft.event)
        self.assertTrue(retry.is_retry)
        self.assertEqual(retry.state.stage, Action.PUBLISH)
        with self.assertRaises(InformationRequestError):
            self.propose(replace(draft.event, content_digest="2" * 64))
        with self.assertRaises(InformationRequestError):
            self.propose(self.event(Action.RESPOND, revision=1, content_digest=self.content))

    def test_delivery_acceptance_does_not_equal_confirmation_or_response(self):
        self.publish()
        self.attempt()
        accepted = self.outcome(Delivery.SMTP_ACCEPTED)
        self.assertEqual(accepted.state.stage, Action.PUBLISH)
        self.assertEqual(accepted.state.delivery, Delivery.SMTP_ACCEPTED)
        self.assertFalse(accepted.state.review_resumed)
        with self.assertRaises(InformationRequestError):
            self.propose(self.event(Action.RESUME))
        confirmed = self.outcome(Delivery.CONFIRMED)
        self.assertEqual(confirmed.state.delivery, Delivery.CONFIRMED)
        self.assertFalse(confirmed.state.review_resumed)

    def test_no_ambiguous_or_pending_retry_without_reconciliation(self):
        self.publish()
        self.attempt()
        def new_attempt():
            return self.event(Action.DELIVERY_ATTEMPT, delivery_attempt_id=uuid4(),
                              recipient_binding_digest=self.recipient)
        with self.assertRaises(InformationRequestError):
            self.propose(new_attempt())
        self.outcome(Delivery.AMBIGUOUS)
        with self.assertRaises(InformationRequestError):
            self.propose(new_attempt())
        self.outcome(Delivery.FAILED)
        result = self.propose(new_attempt())
        self.assertEqual(result.state.delivery, Delivery.PENDING)
        with self.assertRaises(InformationRequestError):
            self.propose(self.event(Action.DELIVERY_ATTEMPT, delivery_attempt_id=self.attempt_id,
                                    recipient_binding_digest=self.recipient))

    def test_delivery_receipt_requires_exact_recipient_and_attempt(self):
        self.publish()
        self.attempt()
        event = self.event(Action.DELIVERY_OUTCOME, delivery_attempt_id=self.attempt_id,
                           recipient_binding_digest=self.recipient, delivery_outcome=Delivery.SMTP_ACCEPTED,
                           delivery_evidence_digest="1" * 64)
        for altered in (replace(event, recipient_binding_digest="9" * 64),
                        replace(event, delivery_attempt_id=uuid4()),
                        replace(event, delivery_evidence_digest=None),
                        replace(event, delivery_outcome=Delivery.CONFIRMED)):
            with self.assertRaises(InformationRequestError):
                self.propose(altered)
        result = self.propose(event)
        self.assertEqual(result.state.delivery, Delivery.SMTP_ACCEPTED)

    def test_corrupt_journal_and_wrong_digest_publication_denied(self):
        draft = self.add(Action.DRAFT, content_digest=self.content)
        with self.assertRaises(InformationRequestError):
            self.propose(self.event(Action.PUBLISH, content_digest="2" * 64))
        event = self.event(Action.PUBLISH, content_digest=self.content)
        for history in ([draft.event, draft.event], [replace(draft.event, revision=2)],
                        [replace(draft.event, action_id=[])], [None]):
            with self.assertRaises(InformationRequestError):
                self.propose(event, history=history)

    def test_authenticated_encrypted_portal_content_and_generic_notice(self):
        args = dict(scope=self.scope, authority=self.director, action_id=uuid4(), purpose=Action.DRAFT)
        key = b"k" * 32
        secret = "Fictional supplementary information request"
        ciphertext, digest = seal_content(**args, text=secret, key=key)
        self.assertNotIn(secret.encode(), ciphertext)
        self.assertEqual(open_content(**args, ciphertext=ciphertext, digest=digest, key=key), secret)
        changed = ciphertext[:-1] + bytes([ciphertext[-1] ^ 1])
        for override in ({"ciphertext": changed, "digest": sha256(changed).hexdigest()},
                         {"action_id": uuid4()}, {"key": b"z" * 32},
                         {"scope": replace(self.scope, household_id=uuid4())},
                         {"authority": replace(self.director, actor_id=15)},
                         {"authority": None}, {"purpose": "DRAFT"},
                         {"digest": "1" * 64}):
            params = dict(args, ciphertext=ciphertext, digest=digest, key=key)
            params.update(override)
            with self.assertRaises(InformationRequestError):
                open_content(**params)
        self.assertNotIn(secret, " ".join(generic_notice()))
        with self.assertRaises(TypeError):
            generic_notice(secret)
        for invalid in ("", "  ", "x" * 4097):
            with self.assertRaises(InformationRequestError):
                seal_content(**args, text=invalid, key=key)

    def test_invalid_types_and_extraneous_fields_fail(self):
        event = self.event(Action.DRAFT, content_digest=self.content)
        for changed in (replace(event, revision=True), replace(event, action="DRAFT"),
                        replace(event, content_digest="bad"),
                        replace(event, delivery_attempt_id=uuid4())):
            with self.assertRaises(InformationRequestError):
                self.propose(changed)
