"""Declaration evidence must preserve member authority and historical provenance."""
from copy import deepcopy
from dataclasses import replace
import json
import os
from uuid import uuid4

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.test import TestCase, override_settings

from jireh.schools.models import HouseholdStudent, Student
from . import test_synthetic_amendments as amendment_fixture
from . import test_synthetic_questionnaire_storage as storage_fixture
from .models import SyntheticAmendmentProposal, SyntheticQuestionnaireDraft, SyntheticQuestionnaireEvent
from .questionnaire_validation import QuestionnaireValidationError
from .submission_contract import SubmissionContractError
from .synthetic_questionnaire_storage import (
    _aad, _decode_snapshot, _policy_fingerprint, _policy_for_snapshot,
    read_fictional_questionnaire,
)


@override_settings(JIREH_SYNTHETIC_QUESTIONNAIRE_STORAGE=True)
class HouseholdDeclarationStorageTests(TestCase):
    setUpTestData = classmethod(storage_fixture.FictionalQuestionnaireStorageTests.setUpTestData.__func__)
    setUp = storage_fixture.FictionalQuestionnaireStorageTests.setUp
    scope = storage_fixture.FictionalQuestionnaireStorageTests.scope
    save = storage_fixture.FictionalQuestionnaireStorageTests.save

    def declarations(self):
        return {"members": [
            {"member_id": member, "role": "ADULT", "relationship": "PARENT_GUARDIAN",
             "resides_in_household": True, "financial_contributor": False,
             "student_link_id": None}
            for member in self.policy.member_ids
        ]}

    def envelope(self, row):
        data = bytes(row.ciphertext)
        return json.loads(AESGCM(self.key).decrypt(data[:12], data[12:], _aad(self.draft, row.revision)))

    def install_envelope(self, envelope):
        nonce = os.urandom(12)
        ciphertext = nonce + AESGCM(self.key).encrypt(
            nonce, json.dumps(envelope).encode(), _aad(self.draft, 1))
        return SyntheticQuestionnaireDraft.objects.create(
            application=self.draft, revision=1, ciphertext=ciphertext)

    def test_encrypted_roster_survives_financial_only_edit_and_fixture_identity_change(self):
        self.policy = replace(self.policy, member_ids=(self.member, str(uuid4())))
        answers = deepcopy(self.answers)
        answers["household"] = self.declarations()
        self.assertEqual(self.save(answers=answers), 1)
        row = SyntheticQuestionnaireDraft.objects.get(application=self.draft)
        envelope = self.envelope(row)
        self.assertEqual(envelope["schema"], "fictional-questionnaire-policy-v3")
        self.assertEqual(envelope["member_ids"], list(self.policy.member_ids))
        self.assertEqual(envelope["policy_sha256"], _policy_fingerprint(self.policy))
        self.assertNotIn(self.member.encode(), bytes(row.ciphertext))
        self.assertEqual(read_fictional_questionnaire(**self.scope()), (1, answers))
        changed_fixture = replace(self.policy, member_ids=(str(uuid4()),))
        self.assertEqual(_policy_for_snapshot(row, self.draft, self.key, changed_fixture), self.policy)
        self.assertEqual(self.save(1), 2)
        self.assertEqual(read_fictional_questionnaire(**self.scope()), (2, answers))
        row.refresh_from_db()
        self.assertEqual(_decode_snapshot(row, self.draft, self.key)[1].member_ids, self.policy.member_ids)
        self.assertEqual(SyntheticQuestionnaireEvent.objects.count(), 2)
        self.assertEqual(self.save(2, answers={}), 3)
        self.assertEqual(read_fictional_questionnaire(**self.scope()), (3, {"household": answers["household"]}))
        row.refresh_from_db()
        self.assertEqual(self.envelope(row)["member_ids"], list(self.policy.member_ids))

    def test_raw_legacy_upgrade_keeps_unknown_policy_provenance(self):
        row = self.install_envelope(self.answers)
        self.assertEqual(_decode_snapshot(row, self.draft, self.key), (self.answers, None))
        answers = {**self.answers, "household": self.declarations()}
        self.assertEqual(self.save(1, answers=answers), 2)
        row.refresh_from_db()
        envelope = self.envelope(row)
        self.assertEqual(envelope["schema"], "fictional-questionnaire-policy-v3")
        self.assertIsNone(envelope["policy_sha256"])
        self.assertNotIn("policy_revision", envelope)
        self.assertEqual(self.save(2), 3)
        row.refresh_from_db()
        self.assertIsNone(self.envelope(row)["policy_sha256"])
        self.assertEqual(read_fictional_questionnaire(**self.scope()), (3, answers))
        with self.assertRaisesRegex(QuestionnaireValidationError, "questionnaire_policy_binding_mismatch"):
            self.save(3, policy=replace(self.policy, member_ids=(str(uuid4()),)))
        with self.assertRaisesRegex(QuestionnaireValidationError, "questionnaire_policy_invalid"):
            self.save(3, policy=None)

    def test_v1_upgrade_preserves_policy_fingerprint_and_financial_attribution(self):
        self.save()
        row = SyntheticQuestionnaireDraft.objects.get(application=self.draft)
        old = self.envelope(row)
        self.assertEqual(old["schema"], "fictional-questionnaire-policy-v1")
        self.assertNotIn("household", read_fictional_questionnaire(**self.scope())[1])
        self.save(1, answers={**self.answers, "household": self.declarations()})
        row.refresh_from_db()
        current = self.envelope(row)
        self.assertEqual(current["policy_sha256"], old["policy_sha256"])
        for section in self.answers:
            self.assertEqual(current["answers"][section], old["answers"][section])

    def test_invalid_declarations_cannot_change_ciphertext_revision_or_audit(self):
        self.policy = replace(self.policy, member_ids=(self.member, str(uuid4())))
        answers = {**self.answers, "household": self.declarations()}
        self.save(answers=answers)
        row = SyntheticQuestionnaireDraft.objects.get(application=self.draft)
        original = bytes(row.ciphertext)
        invalid = []
        for field, value in (
            ("member_id", str(uuid4())), ("member_id", self.policy.member_ids[1]),
            ("role", "GUARDIAN"), ("role", 1), ("relationship", "PARENT"),
            ("resides_in_household", 0), ("financial_contributor", "false"),
            ("student_link_id", str(uuid4())), ("student_link_id", 1),
            ("legal_name", "Unrequested identity"),
        ):
            value_set = deepcopy(answers)
            value_set["household"]["members"][0][field] = value
            invalid.append(value_set)
        for field in ("member_id", "role", "relationship", "resides_in_household", "financial_contributor"):
            value_set = deepcopy(answers)
            del value_set["household"]["members"][0][field]
            invalid.append(value_set)
        for members in ([], list(reversed(answers["household"]["members"])),
                        answers["household"]["members"][:1]):
            invalid.append({**answers, "household": {"members": members}})
        for value_set in invalid:
            with self.subTest(household=value_set["household"]):
                with self.assertRaises(QuestionnaireValidationError):
                    self.save(1, answers=value_set)
                row.refresh_from_db()
                self.assertEqual((row.revision, bytes(row.ciphertext)), (1, original))
                self.assertEqual(SyntheticQuestionnaireEvent.objects.count(), 1)

    def test_student_link_is_household_link_and_not_shared_student_identity(self):
        own = HouseholdStudent.objects.get(household=self.draft.household, student__first_name="Jordan")
        other = HouseholdStudent.objects.get(household=self.separate, student=own.student)
        answers = {**self.answers, "household": self.declarations()}
        for invalid in (str(own.student_id), str(other.pk)):
            answers["household"]["members"][0]["student_link_id"] = invalid
            with self.assertRaises(QuestionnaireValidationError):
                self.save(answers=answers)
        self.assertFalse(SyntheticQuestionnaireDraft.objects.filter(application=self.draft).exists())
        answers["household"]["members"][0]["student_link_id"] = str(own.pk)
        self.save(answers=answers)
        self.assertEqual(read_fictional_questionnaire(**self.scope())[1], answers)

    def test_removed_live_link_does_not_rewrite_history_or_block_unrelated_save(self):
        self.policy = replace(self.policy, member_ids=(self.member, str(uuid4())))
        own = HouseholdStudent.objects.get(household=self.draft.household, student__first_name="Jordan")
        answers = {**self.answers, "household": self.declarations()}
        answers["household"]["members"][0]["student_link_id"] = str(own.pk)
        self.save(answers=answers)
        own.delete()
        self.assertEqual(read_fictional_questionnaire(**self.scope())[1], answers)
        self.assertEqual(self.save(1), 2)
        reassigned = deepcopy(answers)
        reassigned["household"]["members"][1]["student_link_id"] = answers["household"]["members"][0]["student_link_id"]
        with self.assertRaises(QuestionnaireValidationError):
            self.save(2, answers=reassigned)

    def test_v3_reader_rejects_inconsistent_roster_and_unknown_provenance_reference(self):
        valid = {"schema": "fictional-questionnaire-policy-v3",
                 "answers": {**self.answers, "household": self.declarations()},
                 "member_ids": list(self.policy.member_ids), "policy_sha256": None}
        variants = []
        for field, value in (("member_ids", []), ("member_ids", [str(uuid4())]),
                             ("member_ids", [self.member, self.member]),
                             ("policy_sha256", "invalid"),
                             ("policy_revision", {"id": str(uuid4()), "sha256": "a" * 64})):
            variants.append({**valid, field: value})
        variants.append({**valid, "answers": self.answers})
        for envelope in variants:
            with self.subTest(envelope=envelope):
                row = self.install_envelope(envelope)
                with self.assertRaisesRegex(QuestionnaireValidationError, "questionnaire_integrity_failed"):
                    read_fictional_questionnaire(**self.scope())
                row.delete()


@override_settings(**amendment_fixture._AMENDMENT_SETTINGS)
class HouseholdDeclarationAmendmentTests(amendment_fixture.AmendmentFixture, TestCase):
    def test_exact_proposal_retry_retains_accepted_link_without_authorizing_new_payload(self):
        student = Student.objects.create(school_id=self.draft.school_id, first_name="Fictional", last_name="Retained")
        link = HouseholdStudent.objects.create(household_id=self.draft.household_id, student=student)
        answers = {**self.changed_answers, "household": {"members": [
            {"member_id": self.policy.member_ids[0], "role": "DEPENDENT", "relationship": "CHILD_DEPENDENT",
             "resides_in_household": True, "financial_contributor": False, "student_link_id": str(link.pk)}]}}
        collection, action = self.collect(), uuid4()
        proposal = self.propose(collection, action_id=action, answers=answers)
        original = bytes(proposal.answers_ciphertext)
        link.delete()
        self.assertEqual(self.propose(collection, action_id=action, answers=answers).pk, proposal.pk)
        changed = deepcopy(answers)
        changed["household"]["members"][0]["resides_in_household"] = False
        with self.assertRaisesRegex(SubmissionContractError, "amendment_action_conflict"):
            self.propose(collection, action_id=action, answers=changed)
        with self.assertRaises(QuestionnaireValidationError):
            self.propose(collection, answers=answers)
        proposal.refresh_from_db()
        self.assertEqual(bytes(proposal.answers_ciphertext), original)
        self.assertEqual(SyntheticAmendmentProposal.objects.count(), 1)
