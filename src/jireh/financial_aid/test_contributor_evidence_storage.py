"""Private evidence persistence using an actual disposable contributor grant."""
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
import json
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.http import Http404
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from jireh.runtime.customer_contributor_sessions import ContributorFixtureGrant, independent_contributor_review_required
from jireh.schools.models import Household, HouseholdAccess
from jireh.schools.test_restricted_redemption import RestrictedPostgresLoginMixin
from . import test_submitted_aid as fixtures
from . import test_customer_director_sessions as sessions
from .contributor_evidence_storage import read_private_contributor_evidence, save_private_contributor_evidence
from .contributor_financial_evidence import ContributorEvidenceError
from .detailed_financial_profile import PROFILE_VERSION
from .models import SyntheticContributorEvidence
from .services import get_or_create_annual_draft
from .submission_contract import ACCURACY_VERSION, USE_CONSENT_VERSION
from .synthetic_application_review import read_fictional_application_review
from .synthetic_consent import record_collection_consent
from .synthetic_questionnaire_storage import _policy_for_draft, save_fictional_questionnaire


_PRIVATE_CONTRIBUTOR_SETTINGS = fixtures._SETTINGS | {
    "JIREH_SYNTHETIC_DETAILED_POLICY_ACCEPTANCE": True,
    "JIREH_SYNTHETIC_CONTRIBUTOR_ACCEPTANCE": True,
}


class PrivateContributorStorageFixture(fixtures.SubmittedAidFixtureMixin):
    staged_detailed_payload = fixtures.SubmittedAidTests.staged_detailed_payload
    route = sessions.DirectorSessionTests.route
    get = sessions.DirectorSessionTests.get
    token = sessions.DirectorSessionTests.token
    post = sessions.DirectorSessionTests.post
    password = sessions.DirectorSessionTests.password
    begin = sessions.DirectorSessionTests.begin
    signed = sessions.DirectorSessionTests.signed
    verified = sessions.DirectorSessionTests.verified

    def setUp(self):
        super().setUp()
        record = self.next_policy(self.staged_detailed_payload())
        parent = get_user_model().objects.create_user(username="private-evidence-parent")
        self.contributor = get_user_model().objects.create_user(username="private-evidence-contributor")
        household = Household.objects.create(school_id=record.school_id, name="Private fictional household")
        HouseholdAccess.objects.create(user=parent, household=household)
        self.private_scope = self.scope | {"user": parent, "household_id": household.pk}
        ids = (record.school_id, household.pk, record.academic_year_id)
        self.enterContext(self.settings(JIREH_FINANCIAL_FIXTURE_SCOPES=(*settings.JIREH_FINANCIAL_FIXTURE_SCOPES, ids)))
        self.private_draft = get_or_create_annual_draft(**self.private_scope)
        key = settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY
        members = (str(uuid4()), str(uuid4()))
        record_collection_consent(**self.private_scope, action_id=uuid4(), use_affirmed=True, use_version=USE_CONSENT_VERSION)
        policy = _policy_for_draft(self.private_draft, key, replace(self.policy, member_ids=members))
        answers = {"financial_profile": {"version": PROFILE_VERSION, "reporting_year": 2026,
                                         "income": {"wages": 1234567}},
                   "household": {"members": [
                       {"member_id": member, "role": "ADULT", "relationship": relationship,
                        "resides_in_household": True, "financial_contributor": True, "student_link_id": None}
                       for member, relationship in zip(members, ("PARENT_GUARDIAN", "SPOUSE_PARTNER"), strict=True)]}}
        self.save_household = dict(**self.private_scope, key=key, catalog=self.catalog, policy=policy, answers=answers)
        save_fictional_questionnaire(**self.save_household, expected_revision=0)
        from uuid import UUID
        self.grant = ContributorFixtureGrant(uuid4(), self.contributor.pk, *ids, self.private_draft.pk,
                                              UUID(members[1]), 1, timezone.now() + timedelta(minutes=10))
        self.enterContext(self.settings(JIREH_SYNTHETIC_CONTRIBUTOR_GRANTS=(self.grant,)))
        self.access = dict(user=self.contributor, grant_id=self.grant.grant_id)
        self.profile = {"version": PROFILE_VERSION, "reporting_year": 2026, "income": {"wages": 7654321}}
        self.args = dict(**self.access, action_id=uuid4(), expected_revision=0, profile=self.profile,
                         use_affirmed=True, use_version=USE_CONSENT_VERSION,
                         accuracy_affirmed=True, accuracy_version=ACCURACY_VERSION, exclusively_attributable=True)


@override_settings(**_PRIVATE_CONTRIBUTOR_SETTINGS)
class PrivateContributorStorageTests(PrivateContributorStorageFixture, TestCase):
    def test_restricted_collection_requires_explicit_manifest_admission(self):
        from types import SimpleNamespace
        from jireh.runtime.customer_contributor_sessions import (
            CONTRIBUTOR_SESSION_KEY, _session_binding, require_contributor_session,
        )
        from jireh.runtime.restricted_fixtures import _manifest, MANIFEST_SCHEMA
        from jireh.runtime.config import RuntimeConfigurationError

        grant = self.grant
        scope = (grant.school_id, grant.household_id, grant.academic_year_id)
        row = {name: str(getattr(grant, name)) for name in (
            "grant_id", "school_id", "household_id", "academic_year_id", "application_id", "member_id")}
        row.update(user_id=grant.user_id, questionnaire_revision=grant.questionnaire_revision,
                   expires_at=grant.expires_at.strftime("%Y-%m-%dT%H:%M:%SZ"))
        manifest = {"schema": MANIFEST_SCHEMA, "submitted_aid": [], "saved_need": None,
                    "legacy_income_review": False, "contributor_grants": [row]}
        def parse(value):
            return _manifest(json.dumps(value).encode(), (scope,))
        self.assertEqual(len(parse(manifest)[3]), 1)
        self.assertTrue(parse(manifest | {"contributor_collection": True})[0]["contributor_collection"])
        for changes in ({"contributor_collection": 1}, {"contributor_collection": True, "contributor_grants": []}):
            with self.assertRaises(RuntimeConfigurationError):
                parse(manifest | changes)
        request = SimpleNamespace(user=self.contributor, GET={},
                                  session={CONTRIBUTOR_SESSION_KEY: _session_binding(grant)})
        with patch("jireh.runtime.customer_contributor_sessions.restricted_profile_requested", return_value=True):
            with self.settings(JIREH_SYNTHETIC_CONTRIBUTOR_COLLECTION_ACCEPTANCE=False):
                with self.assertRaises(Http404):
                    require_contributor_session(request, grant.grant_id)
            with self.settings(JIREH_SYNTHETIC_CONTRIBUTOR_COLLECTION_ACCEPTANCE=True):
                self.assertEqual(require_contributor_session(request, grant.grant_id), grant)
                with self.settings(JIREH_SYNTHETIC_CONTRIBUTOR_GRANTS=()):
                    with self.assertRaises(Http404):
                        require_contributor_session(request, grant.grant_id)

    def test_encrypted_revision_retry_and_revocation_hold(self):
        self.assertEqual(read_private_contributor_evidence(**self.access), {"revision": 0, "profile": None})
        first = save_private_contributor_evidence(**self.args)
        self.assertEqual(first, {"revision": 1, "profile": self.profile})
        self.assertEqual(save_private_contributor_evidence(**self.args), first)
        self.assertEqual(read_private_contributor_evidence(**self.access), first)
        row = SyntheticContributorEvidence.objects.get(application=self.private_draft)
        self.assertNotIn(b"7654321", bytes(row.ciphertext))
        with self.assertRaisesRegex(ContributorEvidenceError, "contributor_action_conflict"):
            save_private_contributor_evidence(**(self.args | {"profile": self.profile | {"income": {"wages": 1}}}))
        with self.assertRaisesRegex(ContributorEvidenceError, "contributor_revision_changed"):
            save_private_contributor_evidence(**(self.args | {"action_id": uuid4()}))
        revised = self.profile | {"income": {"wages": 0}}
        second = save_private_contributor_evidence(**(self.args | {"action_id": uuid4(), "expected_revision": 1,
                                                                 "profile": revised}))
        self.assertEqual(second, {"revision": 2, "profile": revised})
        self.assertEqual(SyntheticContributorEvidence.objects.filter(application=self.private_draft).count(), 2)
        with self.assertRaises(ValidationError):
            row.save()
        with self.assertRaises(ValidationError):
            row.delete()
        if connection.vendor == "postgresql":
            with self.assertRaises(IntegrityError), transaction.atomic():
                SyntheticContributorEvidence.objects.filter(pk=row.pk).update(ciphertext=b"tampered")
            with self.assertRaises(IntegrityError), transaction.atomic():
                SyntheticContributorEvidence.objects.filter(pk=row.pk).delete()
        with self.assertRaises(Http404):
            read_private_contributor_evidence(**(self.access | {"user": self.private_scope["user"]}))
        hold = "Independent contributor financial review is required before submission."
        self.assertTrue(independent_contributor_review_required(self.private_draft))
        with self.settings(JIREH_SYNTHETIC_CONTRIBUTOR_GRANTS=(), JIREH_SYNTHETIC_CONTRIBUTOR_ACCEPTANCE=False):
            with self.assertRaises(Http404):
                read_private_contributor_evidence(**self.access)
            review = read_fictional_application_review(**self.private_scope, key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
            self.assertIn(hold, review["reasons"])
            self.assertIsNone(review["confirmation"])
            self.assertNotIn("7654321", str(review["detailed_profile"]))

    def test_invalid_consent_and_changed_grant_or_questionnaire_fail_closed(self):
        with self.assertRaises(ContributorEvidenceError):
            save_private_contributor_evidence(**(self.args | {"accuracy_affirmed": False}))
        self.assertFalse(SyntheticContributorEvidence.objects.filter(application=self.private_draft).exists())
        save_private_contributor_evidence(**self.args)
        with self.settings(JIREH_SYNTHETIC_CONTRIBUTOR_GRANTS=(replace(self.grant, expires_at=self.grant.expires_at + timedelta(minutes=1)),)):
            with self.assertRaises(Http404):
                read_private_contributor_evidence(**self.access)
        save_fictional_questionnaire(**self.save_household, expected_revision=1)
        with self.assertRaises(Http404):
            read_private_contributor_evidence(**self.access)
        self.assertTrue(independent_contributor_review_required(self.private_draft))

    @override_settings(JIREH_CUSTOMER_CORE_ACCEPTANCE=True,
                       JIREH_CUSTOMER_FAMILY_SESSION_ACCEPTANCE=True,
                       JIREH_OPERATOR_CREDENTIAL_RECOVERY_ENABLED=False,
                       SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True,
                       CSRF_COOKIE_SECURE=True, CSRF_COOKIE_HTTPONLY=True,
                       SECURE_SSL_REDIRECT=True, DEBUG=False,
                       SESSION_ENGINE="django.contrib.sessions.backends.db")
    def test_authenticated_private_collection_and_readback(self):
        from jireh.runtime.customer_contributor_sessions import CONTRIBUTOR_SESSION_KEY
        from jireh.runtime.customer_family_sessions import FAMILY_SESSION_KEY

        password = "Fictional-Private-Evidence-Only!"
        self.contributor.set_password(password)
        self.contributor.save(update_fields=["password"])
        grant_id = self.grant.grant_id
        login = reverse("jireh_customer_contributor_login", args=(grant_id,))
        url = reverse("jireh_customer_contributor_evidence", args=(grant_id,))
        other = reverse("jireh_customer_contributor_evidence", args=(uuid4(),))
        client = Client(enforce_csrf_checks=True)
        origin = {"secure": True, "HTTP_ORIGIN": "https://testserver"}
        self.assertEqual(client.get(url, secure=True).status_code, 403)
        token = client.get(login, secure=True).json()["csrf_token"]
        response = client.post(login, json.dumps({"username": self.contributor.username, "password": password}),
            content_type="application/json", HTTP_X_CSRFTOKEN=token, **origin)
        self.assertEqual(response.status_code, 200)
        response = client.get(url, secure=True)
        self.assertEqual(response.status_code, 200)
        initial = response.json()
        self.assertEqual((initial["revision"], initial["profile"], initial["fictional_only"]), (0, None, True))
        self.assertNotIn("1234567", response.content.decode())
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(response.headers["X-Frame-Options"], "DENY")
        token = initial["csrf_token"]
        values = {k: v for k, v in self.args.items() if k not in ("user", "grant_id")}
        values["action_id"] = str(values["action_id"])

        def post(body, *, csrf=True):
            if not isinstance(body, str):
                body = json.dumps(body)
            headers = {"HTTP_X_CSRFTOKEN": token} if csrf else {}
            return client.post(url, body, content_type="application/json", **origin, **headers)

        self.assertEqual(post(values, csrf=False).status_code, 403)
        self.assertEqual(post(values | {"accuracy_affirmed": False}).status_code, 400)
        self.assertEqual(post(values | {"household_id": str(self.private_draft.household_id)}).status_code, 400)
        self.assertEqual(post(values | {"profile": {"income": {"wages": True}}}).status_code, 400)
        self.assertEqual(post('{"profile":{"wages":1,"wages":2}}').status_code, 400)
        self.assertEqual(post(' ' * 65537).status_code, 400)
        self.assertFalse(SyntheticContributorEvidence.objects.filter(application=self.private_draft).exists())
        saved = post(values)
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.json(), {"revision": 1, "profile": self.profile})
        self.assertEqual(post(values).json(), saved.json())
        self.assertEqual(post(values | {"action_id": str(uuid4())}).status_code, 409)
        self.assertEqual(client.get(url, secure=True).json()["profile"], self.profile)
        self.assertEqual(client.get(other, secure=True).status_code, 403)
        self.assertEqual(client.get(url + "?scope=other", secure=True).status_code, 404)
        with self.settings(JIREH_SYNTHETIC_CONTRIBUTOR_GRANTS=(replace(self.grant, expires_at=self.grant.expires_at + timedelta(minutes=1)),)):
            self.assertEqual(client.get(url, secure=True).status_code, 404)
        family = Client()
        family.force_login(self.private_scope["user"])
        session = family.session
        session[FAMILY_SESSION_KEY] = True
        session.save()
        self.assertEqual(family.get(url, secure=True).status_code, 403)
        director = Client()
        director.force_login(self.fixture["director_a"])
        self.assertEqual(director.get(url, secure=True).status_code, 403)
        review = read_fictional_application_review(**self.private_scope, key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
        self.assertNotIn("7654321", str(review["detailed_profile"]))
        self.assertIn("Independent contributor financial review is required before submission.", review["reasons"])
        self.assertIsNone(review["confirmation"])
        marker = client.session
        marker[FAMILY_SESSION_KEY] = True
        marker.save()
        self.assertEqual(client.get(url, secure=True).status_code, 403)
        self.assertIn(CONTRIBUTOR_SESSION_KEY, client.session)
        logout = reverse("jireh_customer_contributor_logout", args=(grant_id,))
        self.assertEqual(client.get(logout, secure=True).status_code, 405)
        with self.settings(JIREH_SYNTHETIC_CONTRIBUTOR_GRANTS=()):
            self.assertEqual(client.post(logout, **origin).status_code, 403)
            wrong = reverse("jireh_customer_contributor_logout", args=(uuid4(),))
            self.assertEqual(client.post(wrong, HTTP_X_CSRFTOKEN=token, **origin).status_code, 403)
            self.assertEqual(client.post(logout + "?scope=other", HTTP_X_CSRFTOKEN=token, **origin).status_code, 400)
            self.assertEqual(client.post(logout, {"grant_id": str(grant_id)},
                                         HTTP_X_CSRFTOKEN=token, **origin).status_code, 400)
            self.assertEqual(client.post(logout, "{}", content_type="application/json",
                                         HTTP_X_CSRFTOKEN=token, **origin).status_code, 400)
            self.assertIn(CONTRIBUTOR_SESSION_KEY, client.session)
            self.assertEqual(client.post(logout, HTTP_X_CSRFTOKEN=token, **origin).status_code, 200)
        self.assertNotIn(CONTRIBUTOR_SESSION_KEY, client.session)
        self.assertEqual(client.get(url, secure=True).status_code, 403)
        self.assertEqual(SyntheticContributorEvidence.objects.filter(application=self.private_draft).count(), 1)

    def test_case_reconciliation_requires_every_current_private_review(self):
        from uuid import UUID
        from django.contrib.auth.models import Permission
        from . import contributor_evidence_review as service

        compare = getattr(service, "read_private_contributor_reconciliation", None)
        self.assertIsNotNone(compare, "Case-level private reconciliation comparison is missing")
        reviewer = self.fixture["director_a"]
        reviewer.user_permissions.add(Permission.objects.get(content_type__app_label="financial_aid",
            codename="review_private_contributor_evidence"))
        scope = self.director_scope | {"application_id": self.private_draft.pk}
        second_user = get_user_model().objects.create_user(username="second-private-review-contributor")
        member = self.save_household["answers"]["household"]["members"][0]["member_id"]
        second_grant = replace(self.grant, grant_id=uuid4(), user_id=second_user.pk, member_id=UUID(member))
        second_profile = {"version": PROFILE_VERSION, "reporting_year": 2026,
                          "income": {"wages": 0, "gifts": 0}}
        with self.settings(JIREH_SYNTHETIC_CONTRIBUTOR_GRANTS=(self.grant, second_grant)):
            save_private_contributor_evidence(**self.args)
            first = SyntheticContributorEvidence.objects.get(application=self.private_draft)
            first_scope = scope | {"evidence_id": first.pk}
            initial = service.read_private_contributor_review(**first_scope)
            service.record_private_contributor_review(**first_scope, action_id=uuid4(),
                expected_digest=initial["evidence_sha256"], outcome="VERIFIED", confirmed=True)
            self.assertEqual(compare(**scope)["status"], "EVIDENCE_UNAVAILABLE")
            self.assertEqual(compare(**scope)["lines"], [])
            save_private_contributor_evidence(**(self.args | {"user": second_user,
                "grant_id": second_grant.grant_id, "action_id": uuid4(), "profile": second_profile}))
            self.assertEqual(compare(**scope)["status"], "REVIEW_REQUIRED")
            self.assertEqual(compare(**scope)["lines"], [])
            second = SyntheticContributorEvidence.objects.get(grant_id=second_grant.grant_id)
            second_scope = scope | {"evidence_id": second.pk}
            observed = service.read_private_contributor_review(**second_scope)
            service.record_private_contributor_review(**second_scope, action_id=uuid4(),
                expected_digest=observed["evidence_sha256"], outcome="VERIFIED", confirmed=True)
            result = compare(**scope)
            self.assertEqual(result["status"], "COMPARISON_ONLY")
            self.assertTrue(result["reconciliation_required"])
            self.assertEqual(result["contributor_count"], 2)
            self.assertEqual(result["questionnaire_revision"], 1)
            self.assertEqual(compare(**scope), result)
            self.assertEqual(result["lines"], [
                {"group": "income", "field": "gifts", "household_cents": None,
                 "private_reported_cents": 0, "reported_count": 1, "comparison": "PRIVATE_REPORTING_INCOMPLETE"},
                {"group": "income", "field": "wages", "household_cents": 1234567,
                 "private_reported_cents": 7654321, "reported_count": 2,
                 "comparison": "PRIVATE_REPORTED_EXCEEDS_HOUSEHOLD"},
            ])
            decision = dict(action_id=uuid4(), expected_digest=result["basis_sha256"], confirmed=True)
            with self.assertRaisesRegex(ContributorEvidenceError, "contributor_reconciliation_unresolved"):
                service.record_private_contributor_reconciliation(**scope, **decision, outcome="INCLUDED")
            held = service.record_private_contributor_reconciliation(**scope, **decision, outcome="NEEDS_CORRECTION")
            self.assertEqual(held["decision"]["outcome"], "NEEDS_CORRECTION")
            self.assertTrue(held["reconciliation_required"])
            with self.assertRaises(Http404):
                compare(**(scope | {"user": self.private_scope["user"]}))
            with self.assertRaises(Http404):
                compare(**(scope | {"user": self.fixture["director_b"]}))
            with self.settings(JIREH_SYNTHETIC_CONTRIBUTOR_GRANTS=(self.grant,)):
                self.assertEqual(compare(**scope)["status"], "EVIDENCE_UNAVAILABLE")
            save_private_contributor_evidence(**(self.args | {"action_id": uuid4(), "expected_revision": 1}))
            self.assertEqual(compare(**scope)["status"], "REVIEW_REQUIRED")
            self.assertEqual(compare(**scope)["lines"], [])
        self.assertTrue(independent_contributor_review_required(self.private_draft))
        review = read_fictional_application_review(**self.private_scope, key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
        self.assertNotIn("7654321", str(review["detailed_profile"]))

    def test_explicit_reconciliation_binds_current_evidence_and_never_aggregates(self):
        from django.contrib.auth.models import Permission
        from . import contributor_evidence_review as service

        decide = getattr(service, "record_private_contributor_reconciliation", None)
        self.assertIsNotNone(decide, "Case-level reconciliation decision is missing")
        reviewer = self.fixture["director_a"]
        reviewer.user_permissions.add(Permission.objects.get(content_type__app_label="financial_aid",
            codename="review_private_contributor_evidence"))
        scope = self.director_scope | {"application_id": self.private_draft.pk}
        profile = self.profile | {"income": {"wages": 100000}}
        save_private_contributor_evidence(**(self.args | {"profile": profile}))
        row = SyntheticContributorEvidence.objects.get(application=self.private_draft)
        evidence_scope = scope | {"evidence_id": row.pk}
        review = service.read_private_contributor_review(**evidence_scope)
        service.record_private_contributor_review(**evidence_scope, action_id=uuid4(),
            expected_digest=review["evidence_sha256"], outcome="VERIFIED", confirmed=True)
        observed = service.read_private_contributor_reconciliation(**scope)
        self.assertTrue(independent_contributor_review_required(self.private_draft))
        args = dict(action_id=uuid4(), expected_digest=observed["basis_sha256"],
                    outcome="INCLUDED", confirmed=True)
        with self.assertRaises(ContributorEvidenceError):
            decide(**scope, **(args | {"confirmed": False}))
        with self.assertRaises(ContributorEvidenceError):
            decide(**scope, **(args | {"expected_digest": "0" * 64}))
        with self.assertRaises(Http404):
            decide(**(scope | {"user": self.private_scope["user"]}), **args)
        with transaction.atomic():
            decide(**scope, **args)
            transaction.set_rollback(True)
        self.assertTrue(independent_contributor_review_required(self.private_draft))
        saved = decide(**scope, **args)
        self.assertEqual(saved["decision"]["outcome"], "INCLUDED")
        self.assertEqual(decide(**scope, **args), saved)
        self.assertFalse(independent_contributor_review_required(self.private_draft))
        from .models import SyntheticContributorReconciliation
        receipt = SyntheticContributorReconciliation.objects.get(application=self.private_draft)
        self.assertNotIn("100000", str(receipt.basis))
        with self.assertRaises(ValidationError):
            receipt.save()
        with self.settings(JIREH_SYNTHETIC_CONTRIBUTOR_GRANTS=()):
            self.assertTrue(independent_contributor_review_required(self.private_draft))
        self.assertFalse(independent_contributor_review_required(self.private_draft))
        save_private_contributor_evidence(**(self.args | {"action_id": uuid4(), "expected_revision": 1}))
        self.assertTrue(independent_contributor_review_required(self.private_draft))
        self.assertEqual(service.read_private_contributor_reconciliation(**scope)["status"], "REVIEW_REQUIRED")

    def test_school_private_review_is_scoped_version_bound_and_does_not_clear_hold(self):
        from django.contrib.auth.models import Permission

        from .contributor_evidence_review import (
            list_private_contributor_reviews, read_private_contributor_review, record_private_contributor_review,
        )
        from .models import SyntheticContributorEvidenceReview

        save_private_contributor_evidence(**self.args)
        row = SyntheticContributorEvidence.objects.get(application=self.private_draft)
        director = self.fixture["director_a"]
        scope = self.director_scope | {"application_id": self.private_draft.pk, "evidence_id": row.pk}
        permission = Permission.objects.get(content_type__app_label="financial_aid",
            codename="review_private_contributor_evidence")
        with self.assertRaises(Http404):
            read_private_contributor_review(**scope)
        director.user_permissions.add(permission)
        self.fixture["director_b"].user_permissions.add(permission)
        for change in ({"user": self.private_scope["user"]}, {"user": self.contributor},
                       {"user": self.fixture["director_b"]}, {"academic_year_id": uuid4()},
                       {"application_id": self.draft.pk}, {"evidence_id": uuid4()}):
            with self.subTest(change=change), self.assertRaises(Http404):
                read_private_contributor_review(**(scope | change))
        index_scope = {name: value for name, value in scope.items() if name != "evidence_id"}
        index = list_private_contributor_reviews(**index_scope)
        self.assertEqual(index, {"entries": [{"evidence_id": str(row.pk), "revision": 1, "outcome": None}],
                                 "unavailable": False})
        self.assertNotIn("7654321", str(index))
        with self.assertRaises(Http404):
            list_private_contributor_reviews(**(index_scope | {"user": self.private_scope["user"]}))
        with transaction.atomic():
            HouseholdAccess.objects.create(user=director, household=self.private_draft.household)
            with self.assertRaises(Http404):
                read_private_contributor_review(**scope)
            with self.assertRaises(Http404):
                list_private_contributor_reviews(**index_scope)
            transaction.set_rollback(True)
        readback = read_private_contributor_review(**scope)
        self.assertEqual(readback["profile"], self.profile)
        self.assertIsNone(readback["review"])
        self.assertTrue(readback["reconciliation_required"])
        args = dict(**scope, action_id=uuid4(), expected_digest=readback["evidence_sha256"],
                    outcome="VERIFIED", confirmed=True)
        for change in ({"expected_digest": "0" * 64}, {"confirmed": False}, {"outcome": "APPROVED"}):
            with self.assertRaises(ContributorEvidenceError):
                record_private_contributor_review(**(args | change))
        saved = record_private_contributor_review(**args)
        self.assertEqual(saved["review"]["outcome"], "VERIFIED")
        self.assertEqual(record_private_contributor_review(**args), saved)
        self.assertTrue(independent_contributor_review_required(self.private_draft))
        with self.assertRaisesRegex(ContributorEvidenceError, "contributor_review_conflict"):
            record_private_contributor_review(**(args | {"outcome": "NEEDS_CORRECTION"}))
        receipt = SyntheticContributorEvidenceReview.objects.get(evidence=row)
        self.assertEqual(receipt.reviewer_id, director.pk)
        if connection.vendor == "postgresql":
            with self.assertRaises(IntegrityError), transaction.atomic():
                SyntheticContributorEvidenceReview.objects.filter(pk=receipt.pk).update(outcome="NEEDS_CORRECTION")
            with self.assertRaises(IntegrityError), transaction.atomic():
                SyntheticContributorEvidenceReview.objects.filter(pk=receipt.pk).delete()
        save_private_contributor_evidence(**(self.args | {"action_id": uuid4(), "expected_revision": 1}))
        with self.assertRaises(Http404):
            read_private_contributor_review(**scope)
        latest = SyntheticContributorEvidence.objects.get(application=self.private_draft, revision=2)
        current = read_private_contributor_review(**(scope | {"evidence_id": latest.pk}))
        self.assertIsNone(current["review"])
        self.assertEqual(list_private_contributor_reviews(**index_scope),
            {"entries": [{"evidence_id": str(latest.pk), "revision": 2, "outcome": None}], "unavailable": False})
        with self.settings(JIREH_SYNTHETIC_CONTRIBUTOR_GRANTS=()):
            self.assertEqual(list_private_contributor_reviews(**index_scope), {"entries": [], "unavailable": True})
        self.assertEqual(SyntheticContributorEvidenceReview.objects.count(), 1)
        director.user_permissions.remove(permission)
        with self.assertRaises(Http404):
            read_private_contributor_review(**(scope | {"evidence_id": latest.pk}))
        review = read_fictional_application_review(**self.private_scope, key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
        self.assertNotIn("7654321", str(review["detailed_profile"]))
        self.assertIn("Independent contributor financial review is required before submission.", review["reasons"])

    @override_settings(ALLOWED_HOSTS=[sessions.RP, "testserver"],
                       JIREH_CUSTOMER_CORE_ACCEPTANCE=True, JIREH_CUSTOMER_DIRECTOR_SESSION_ACCEPTANCE=True,
                       JIREH_DIRECTOR_WEBAUTHN_ACCEPTANCE=True, JIREH_DIRECTOR_WEBAUTHN_RP_ID=sessions.RP,
                       JIREH_CUSTOMER_FAMILY_SESSION_ACCEPTANCE=True,
                       JIREH_OPERATOR_CREDENTIAL_RECOVERY_ENABLED=False,
                       SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True,
                       CSRF_COOKIE_SECURE=True, CSRF_COOKIE_HTTPONLY=True,
                       SECURE_SSL_REDIRECT=True, DEBUG=False,
                       SESSION_ENGINE="django.contrib.sessions.backends.db",
                       TEMPLATES=[{"BACKEND": "django.template.backends.django.DjangoTemplates", "APP_DIRS": True}])
    def test_signed_school_review_requires_separate_permission_and_csrf(self):
        from hashlib import sha256
        from urllib.parse import urlencode

        from cryptography.hazmat.primitives.asymmetric import ec
        from django.contrib.auth.models import Permission
        from fido2.cose import ES256
        from fido2.webauthn import AttestedCredentialData
        from jireh.schools.models import DirectorWebAuthnCredential, SchoolStaffAccess

        save_private_contributor_evidence(**self.args)
        row = SyntheticContributorEvidence.objects.get(application=self.private_draft)
        self.actor, self.school = self.fixture["director_a"], self.fixture["school_a"]
        self.actor.set_password(sessions.PASSWORD)
        self.actor.save(update_fields=["password"])
        staff = SchoolStaffAccess.objects.get(user=self.actor, school=self.school, role="AID_DIRECTOR")
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.digest = sha256(sessions.CREDENTIAL_ID).hexdigest()
        DirectorWebAuthnCredential.objects.create(grant=staff, credential_id_digest=self.digest,
            rp_id=sessions.RP, enrollment_verified_at=timezone.now(), credential_data=bytes(
                AttestedCredentialData.create(bytes(16), sessions.CREDENTIAL_ID, ES256.from_cryptography_key(self.key.public_key()))))
        url = reverse("jireh_customer_contributor_review", args=(self.school.pk, self.private_draft.academic_year_id,
                                                                  self.private_draft.pk, row.pk))
        client = Client(enforce_csrf_checks=True)
        self.assertEqual(self.get(client, url).status_code, 403)
        client.force_login(self.actor)
        self.assertEqual(self.get(client, url).status_code, 403)
        client.logout()
        self.verified(client)
        self.assertEqual(self.get(client, url).status_code, 404)
        permission = Permission.objects.get(content_type__app_label="financial_aid",
            codename="review_private_contributor_evidence")
        self.actor.user_permissions.add(permission)
        response = self.get(client, url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(response.json()["profile"], self.profile)
        page = reverse("jireh_customer_contributor_review_page",
            args=(self.school.pk, self.private_draft.academic_year_id, self.private_draft.pk, row.pk))
        case_url = reverse("jireh_workspace_case",
            args=(self.school.pk, self.private_draft.academic_year_id, self.private_draft.pk))
        listing = self.get(client, case_url)
        self.assertContains(listing, "Open private evidence")
        self.assertNotContains(listing, "76,543.21")
        detail = self.get(client, page)
        self.assertContains(detail, "$76,543.21")
        self.assertContains(detail, "Record private evidence review")
        self.assertIn("no-store", detail.headers["Cache-Control"])
        values = {"action_id": str(uuid4()), "expected_digest": response.json()["evidence_sha256"],
                  "outcome": "NEEDS_CORRECTION", "confirmed": "yes"}
        body = urlencode(values)
        origin = {"secure": True, "HTTP_HOST": sessions.RP, "HTTP_ORIGIN": sessions.ORIGIN}
        self.assertEqual(client.post(url, body, content_type="application/x-www-form-urlencoded", **origin).status_code, 403)
        self.assertEqual(client.post(page, body, content_type="application/x-www-form-urlencoded", **origin).status_code, 403)
        page_saved = client.post(page, body, content_type="application/x-www-form-urlencoded", **origin,
                                 HTTP_X_CSRFTOKEN=response.json()["csrf_token"])
        self.assertRedirects(page_saved, page, fetch_redirect_response=False)
        saved = client.post(url, body, content_type="application/x-www-form-urlencoded", **origin,
                            HTTP_X_CSRFTOKEN=response.json()["csrf_token"])
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.json()["review"]["outcome"], "NEEDS_CORRECTION")
        self.assertTrue(saved.json()["reconciliation_required"])
        self.assertContains(self.get(client, page), "Needs correction")
        self.assertNotContains(self.get(client, page), "Record private evidence review")
        reconciliation_url = reverse("jireh_customer_contributor_reconciliation_page",
            args=(self.school.pk, self.private_draft.academic_year_id, self.private_draft.pk))
        self.assertContains(self.get(client, reconciliation_url), "Every current private disclosure")
        # New independently reviewed evidence, not a reversal of the old receipt.
        save_private_contributor_evidence(**(self.args | {"action_id": uuid4(), "expected_revision": 1,
                                                          "profile": self.profile | {"income": {"wages": 100000}}}))
        latest = SyntheticContributorEvidence.objects.get(application=self.private_draft, revision=2)
        latest_url = reverse("jireh_customer_contributor_review", args=(self.school.pk,
            self.private_draft.academic_year_id, self.private_draft.pk, latest.pk))
        observed = self.get(client, latest_url).json()
        verify_body = urlencode({"action_id": str(uuid4()), "expected_digest": observed["evidence_sha256"],
                                 "outcome": "VERIFIED", "confirmed": "yes"})
        self.assertEqual(client.post(latest_url, verify_body, content_type="application/x-www-form-urlencoded",
            **origin, HTTP_X_CSRFTOKEN=observed["csrf_token"]).status_code, 200)
        from re import search
        comparison_page = self.get(client, reconciliation_url)
        self.assertContains(comparison_page, "Record reconciliation decision")
        self.assertIn("no-store", comparison_page.headers["Cache-Control"])
        html = comparison_page.content.decode("utf-8")
        form = {field: search(r'name="' + field + r'" value="([^"]+)"', html)[1]
                for field in ("action_id", "expected_digest")}
        decision_body = urlencode(form | {"outcome": "INCLUDED", "confirmed": "yes"})
        self.assertEqual(client.post(reconciliation_url, decision_body,
            content_type="application/x-www-form-urlencoded", **origin).status_code, 403)
        self.assertRedirects(client.post(reconciliation_url, decision_body, content_type="application/x-www-form-urlencoded",
            **origin, HTTP_X_CSRFTOKEN=observed["csrf_token"]), reconciliation_url, fetch_redirect_response=False)
        self.assertContains(self.get(client, reconciliation_url), "Current evidence is reconciled")
        self.assertFalse(independent_contributor_review_required(self.private_draft))
        self.assertNotContains(self.get(client, case_url), "$1,000.00")
        self.actor.user_permissions.remove(permission)
        self.assertEqual(self.get(client, reconciliation_url).status_code, 404)
        self.assertTrue(independent_contributor_review_required(self.private_draft))
        self.assertEqual(self.get(client, url).status_code, 404)
        self.assertEqual(self.get(client, page).status_code, 404)
        self.assertNotContains(self.get(client, case_url), "Open private evidence")


@skipUnless(connection.vendor == "postgresql", "Actual restricted PostgreSQL login required")
@override_settings(**_PRIVATE_CONTRIBUTOR_SETTINGS)
class RestrictedPrivateContributorReviewTests(RestrictedPostgresLoginMixin, PrivateContributorStorageFixture,
                                               TransactionTestCase):
    def setUp(self):
        self.setUpTestData()
        super().setUp()

    @contextmanager
    def actual_customer(self):
        from contextlib import ExitStack
        from jireh.runtime.restricted_config import RestrictedRuntimeConfig

        config = RestrictedRuntimeConfig(surface="customer", runtime=None, origin="", rp_id="", other_origin="",
            migration_role=self.migration_role, journal_role=self.journal_role,
            fixture_scopes=settings.JIREH_FINANCIAL_FIXTURE_SCOPES,
            questionnaire_key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)

        connection.close()
        with ExitStack() as stack:
            stack.enter_context(patch.dict(connection.settings_dict, {
                "USER": self.customer_role, "PASSWORD": self.customer_password}))
            stack.enter_context(self.settings(JIREH_RESTRICTED_CONFIG=config))
            for target in ("jireh.runtime.restricted_admission.restricted_profile_requested",
                "jireh.runtime.customer_contributor_sessions.restricted_profile_requested",
                "jireh.runtime.restricted_admission.restricted_profile_available",
                "jireh.runtime.restricted_admission.restricted_profile_configured",
                "jireh.runtime.restricted_transition_client.restricted_profile_configured"):
                stack.enter_context(patch(target, return_value=True))
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT current_user, session_user")
                    self.assertEqual(cursor.fetchone(), (self.customer_role, self.customer_role))
                yield
            finally:
                connection.close()

    def test_customer_login_collects_only_its_manifest_bound_evidence(self):
        from django.db import DatabaseError
        from psycopg.errors import CheckViolation, InsufficientPrivilege
        from jireh.runtime import restricted_transition_client as transitions
        from .contributor_evidence_storage import _bound_context, _collection_scope

        _, binding, _, _ = _bound_context(self.contributor, self.grant)
        scope = _collection_scope(binding, self.grant)
        with self.actual_customer():
            with self.settings(JIREH_SYNTHETIC_CONTRIBUTOR_COLLECTION_ACCEPTANCE=False):
                with self.assertRaises(Http404):
                    read_private_contributor_evidence(**self.access)
            with self.settings(JIREH_SYNTHETIC_CONTRIBUTOR_COLLECTION_ACCEPTANCE=True):
                self.assertEqual(read_private_contributor_evidence(**self.access), {"revision": 0, "profile": None})
                with self.assertRaises(ContributorEvidenceError):
                    save_private_contributor_evidence(**(self.args | {"accuracy_affirmed": False}))
                with transaction.atomic():
                    save_private_contributor_evidence(**self.args)
                    transaction.set_rollback(True)
                self.assertEqual(read_private_contributor_evidence(**self.access), {"revision": 0, "profile": None})
                first = save_private_contributor_evidence(**self.args)
                self.assertEqual(first, {"revision": 1, "profile": self.profile})
                self.assertEqual(save_private_contributor_evidence(**self.args), first)
                self.assertEqual(read_private_contributor_evidence(**self.access), first)
                with self.assertRaisesRegex(ContributorEvidenceError, "contributor_action_conflict"):
                    save_private_contributor_evidence(**(self.args | {"profile": self.profile | {"income": {"wages": 1}}}))
                with self.assertRaisesRegex(ContributorEvidenceError, "contributor_revision_changed"):
                    save_private_contributor_evidence(**(self.args | {"action_id": uuid4()}))
                revised = self.profile | {"income": {"wages": 0}}
                second = save_private_contributor_evidence(**(self.args | {"action_id": uuid4(),
                    "expected_revision": 1, "profile": revised}))
                self.assertEqual(second, {"revision": 2, "profile": revised})
                self.assertEqual(read_private_contributor_evidence(**self.access), second)
                self.assertEqual(save_private_contributor_evidence(**self.args), first)
                for actor in (self.private_scope["user"], self.fixture["director_a"], self.fixture["operator"]):
                    with self.assertRaises(Http404):
                        read_private_contributor_evidence(**(self.access | {"user": actor}))
                for changes in ({"actor_id": self.private_scope["user"].pk}, {"member_id": uuid4()},
                                {"grant_sha256": "0" * 64}, {"questionnaire_revision": 2},
                                {"application_id": uuid4()},
                                {"expires_at": timezone.now() - timedelta(seconds=1)}):
                    with self.assertRaises(DatabaseError) as denied, transaction.atomic():
                        transitions.private_contributor_collect_read(**(scope | changes), action_id=None)
                    self.assertIsInstance(denied.exception.__cause__, CheckViolation)
                with self.settings(JIREH_SYNTHETIC_CONTRIBUTOR_GRANTS=()):
                    with self.assertRaises(Http404):
                        read_private_contributor_evidence(**self.access)
                with self.assertRaises(DatabaseError) as denied, transaction.atomic():
                    SyntheticContributorEvidence.objects.count()
                self.assertIsInstance(denied.exception.__cause__, InsufficientPrivilege)
                self.assertTrue(independent_contributor_review_required(self.private_draft, user=self.private_scope["user"]))
        self.assertEqual(SyntheticContributorEvidence.objects.filter(application=self.private_draft).count(), 2)
        save_fictional_questionnaire(**self.save_household, expected_revision=1)
        with self.settings(JIREH_SYNTHETIC_CONTRIBUTOR_COLLECTION_ACCEPTANCE=True), self.assertRaises(Http404):
            read_private_contributor_evidence(**self.access)

    def test_customer_login_records_exact_reconciliation_and_rejects_raw_mutation(self):
        from django.contrib.auth.models import Permission
        from django.db import DatabaseError
        from psycopg.errors import CheckViolation, InsufficientPrivilege
        from . import contributor_evidence_review as service
        from .models import SyntheticContributorReconciliation
        from jireh.runtime import restricted_transition_client as transitions

        save_private_contributor_evidence(**(self.args | {"profile": self.profile | {"income": {"wages": 100000}}}))
        evidence = SyntheticContributorEvidence.objects.get(application=self.private_draft)
        actor = self.fixture["director_a"]
        actor.user_permissions.add(Permission.objects.get(content_type__app_label="financial_aid",
            codename="review_private_contributor_evidence"))
        case = self.director_scope | {"application_id": self.private_draft.pk}
        scope = case | {"evidence_id": evidence.pk}
        parent = self.private_scope["user"]
        with self.actual_customer():
            observed = service.read_private_contributor_review(**scope)
            service.record_private_contributor_review(**scope, action_id=uuid4(),
                expected_digest=observed["evidence_sha256"], outcome="VERIFIED", confirmed=True)
            comparison = service.read_private_contributor_reconciliation(**case)
            self.assertTrue(comparison["can_include"])
            self.assertTrue(independent_contributor_review_required(self.private_draft, user=parent))
            args = dict(action_id=uuid4(), expected_digest=comparison["basis_sha256"], outcome="INCLUDED", confirmed=True)
            with transaction.atomic():
                service.record_private_contributor_reconciliation(**case, **args)
                self.assertFalse(independent_contributor_review_required(self.private_draft, user=parent))
                transaction.set_rollback(True)
            self.assertTrue(independent_contributor_review_required(self.private_draft, user=parent))
            result = service.record_private_contributor_reconciliation(**case, **args)
            self.assertEqual(result["decision"]["outcome"], "INCLUDED")
            self.assertEqual(service.record_private_contributor_reconciliation(**case, **args), result)
            self.assertFalse(independent_contributor_review_required(self.private_draft, user=parent))
            with self.settings(JIREH_SYNTHETIC_CONTRIBUTOR_GRANTS=()):
                self.assertTrue(independent_contributor_review_required(self.private_draft, user=parent))
            with self.assertRaises(DatabaseError) as denied, transaction.atomic():
                SyntheticContributorReconciliation.objects.count()
            self.assertIsInstance(denied.exception.__cause__, InsufficientPrivilege)
            with self.assertRaises(DatabaseError) as denied, transaction.atomic():
                transitions.private_contributor_reconciliation_current(actor_id=self.fixture["director_b"].pk,
                    application_id=self.private_draft.pk, registry_sha256="0" * 64)
            self.assertIsInstance(denied.exception.__cause__, CheckViolation)
        self.assertEqual(SyntheticContributorReconciliation.objects.filter(application=self.private_draft).count(), 1)
        with self.actual_customer(), self.settings(JIREH_SYNTHETIC_CONTRIBUTOR_COLLECTION_ACCEPTANCE=True):
            save_private_contributor_evidence(**(self.args | {"action_id": uuid4(), "expected_revision": 1}))
            self.assertTrue(independent_contributor_review_required(self.private_draft, user=parent))

    def test_customer_login_discovers_reads_and_records_only_scoped_evidence(self):
        from django.contrib.auth.models import Permission
        from django.db import DatabaseError
        from psycopg.errors import InsufficientPrivilege

        from jireh.schools.models import SchoolStaffAccess
        from .contributor_evidence_review import (list_private_contributor_reviews, read_private_contributor_review,
                                                  record_private_contributor_review)
        from .models import SyntheticContributorEvidenceReview

        save_private_contributor_evidence(**self.args)
        evidence = SyntheticContributorEvidence.objects.get(application=self.private_draft)
        reviewer = self.fixture["director_a"]
        reviewer.user_permissions.add(Permission.objects.get(content_type__app_label="financial_aid",
            codename="review_private_contributor_evidence"))
        index_scope = self.director_scope | {"application_id": self.private_draft.pk}
        scope = index_scope | {"evidence_id": evidence.pk}
        with self.actual_customer():
            initial = read_private_contributor_review(**scope)
            self.assertEqual(initial["profile"], self.profile)
            self.assertEqual(list_private_contributor_reviews(**index_scope), {"entries": [
                {"evidence_id": str(evidence.pk), "revision": 1, "outcome": None}], "unavailable": False})
            self.assertIsNone(initial["review"])
            for actor in (self.private_scope["user"], self.contributor, self.fixture["director_b"], self.fixture["operator"]):
                with self.assertRaises(Http404):
                    read_private_contributor_review(**(scope | {"user": actor}))
            with self.assertRaises(Http404):
                read_private_contributor_review(**(scope | {"evidence_id": uuid4()}))
            action = {"action_id": uuid4(), "expected_digest": initial["evidence_sha256"],
                      "outcome": "VERIFIED", "confirmed": True}
            with self.assertRaisesRegex(ContributorEvidenceError, "contributor_review_changed"):
                record_private_contributor_review(**scope, **(action | {"expected_digest": "0" * 64}))
            with transaction.atomic():
                record_private_contributor_review(**scope, **action)
                transaction.set_rollback(True)
            self.assertIsNone(read_private_contributor_review(**scope)["review"])
            saved = record_private_contributor_review(**scope, **action)
            self.assertEqual(record_private_contributor_review(**scope, **action), saved)
            self.assertEqual(saved["review"]["outcome"], "VERIFIED")
            self.assertTrue(saved["reconciliation_required"])
            self.assertTrue(independent_contributor_review_required(self.private_draft, user=reviewer))
            with self.assertRaisesRegex(ContributorEvidenceError, "contributor_review_conflict"):
                record_private_contributor_review(**scope, **(action | {"outcome": "NEEDS_CORRECTION"}))
            with self.settings(JIREH_SYNTHETIC_CONTRIBUTOR_GRANTS=()):
                with self.assertRaises(Http404):
                    read_private_contributor_review(**scope)
            for model in (SyntheticContributorEvidence, SyntheticContributorEvidenceReview):
                with self.assertRaises(DatabaseError) as denied, transaction.atomic():
                    model.objects.count()
                self.assertIsInstance(denied.exception.__cause__, InsufficientPrivilege)
        receipt = SyntheticContributorEvidenceReview.objects.get(evidence=evidence)
        SchoolStaffAccess.objects.filter(pk=receipt.reviewer_grant_id).update(is_active=False)
        with self.actual_customer(), self.assertRaises(Http404):
            read_private_contributor_review(**scope)
        SchoolStaffAccess.objects.filter(pk=receipt.reviewer_grant_id).update(is_active=True)
        with self.actual_customer():
            self.assertIsNone(read_private_contributor_review(**scope)["review"])
            with self.assertRaisesRegex(ContributorEvidenceError, "contributor_review_conflict"):
                record_private_contributor_review(**scope, **action)
        save_fictional_questionnaire(**self.save_household, expected_revision=1)
        with self.actual_customer(), self.assertRaises(Http404):
            read_private_contributor_review(**scope)


@skipUnless(connection.vendor == "postgresql", "Actual restricted PostgreSQL login required")
@override_settings(**_PRIVATE_CONTRIBUTOR_SETTINGS)
class DurableContributorJournalDenialTests(RestrictedPostgresLoginMixin, PrivateContributorStorageFixture,
                                           TransactionTestCase):
    from jireh.runtime.restricted_transition_contract import DURABLE_CUSTOMER_ROLE_PREFIX
    customer_role_prefix = DURABLE_CUSTOMER_ROLE_PREFIX

    def setUp(self):
        self.setUpTestData()
        super().setUp()

    def test_durable_login_cannot_use_fixture_contributor_grant(self):
        from psycopg.errors import CheckViolation
        from jireh.schools.models import SyntheticFinancialScopeAdmission
        from .contributor_evidence_storage import _bound_context, _collection_scope

        SyntheticFinancialScopeAdmission.objects.create(
            school_id=self.grant.school_id, household_id=self.grant.household_id,
            academic_year_id=self.grant.academic_year_id, evidence_sha256="a" * 64)
        _, binding, _, _ = _bound_context(self.contributor, self.grant)
        scope = _collection_scope(binding, self.grant)
        args = tuple(scope[key] for key in ("actor_id", "application_id", "grant_id", "member_id",
            "questionnaire_revision", "grant_sha256", "policy_sha256", "reporting_year", "balance_date",
            "expires_at"))
        read = "SELECT public.jireh_restricted_private_contributor_collect_read_v1(" + ",".join(["%s"] * 11) + ")"
        append = "SELECT public.jireh_restricted_private_contributor_collect_append_v1(" + ",".join(["%s"] * 14) + ")"
        with self.customer_connection() as customer:
            self.assertEqual(customer.execute("SELECT session_user").fetchone(), (self.customer_role,))
            self.assertEqual(customer.execute(
                "SELECT public.jireh_restricted_private_contributor_hold_v1(%s,%s)",
                (self.private_scope["user"].pk, self.private_draft.pk)).fetchone(), (False,))
        for statement, params in ((read, args + (None,)),
                                  (append, args + (uuid4(), uuid4(), 0, b"x" * 29))):
            with self.assertRaises(CheckViolation) as denied, self.customer_connection() as customer:
                customer.execute(statement, params)
            self.assertEqual(denied.exception.diag.message_primary, "Durable contributor authorization unavailable")
        self.assertFalse(SyntheticContributorEvidence.objects.filter(application=self.private_draft).exists())

    def test_durable_grant_is_immutable_and_requires_reconciliation_before_evidence(self):
        from psycopg.errors import InsufficientPrivilege
        from jireh.runtime.customer_contributor_sessions import _session_binding
        from jireh.schools.models import SyntheticFinancialScopeAdmission
        from .models import SyntheticContributorGrant

        admission = SyntheticFinancialScopeAdmission.objects.create(
            school_id=self.grant.school_id, household_id=self.grant.household_id,
            academic_year_id=self.grant.academic_year_id, evidence_sha256="a" * 64)
        values = dict(id=self.grant.grant_id, scope=admission, application=self.private_draft,
            user_id=self.grant.user_id, member_id=self.grant.member_id,
            questionnaire_revision=self.grant.questionnaire_revision,
            expires_at=self.grant.expires_at, binding_sha256=_session_binding(self.grant)["binding"])
        with self.assertRaises(ValidationError):
            SyntheticContributorGrant.objects.create(**(values | {"binding_sha256": "0" * 64}))
        with self.assertRaises(IntegrityError), transaction.atomic():
            SyntheticContributorGrant.objects.bulk_create([
                SyntheticContributorGrant(**(values | {"binding_sha256": "0" * 64}))])
        grant = SyntheticContributorGrant.objects.create(**values)
        hold = "SELECT public.jireh_restricted_private_contributor_hold_v1(%s,%s)"
        current = "SELECT public.jireh_restricted_private_contributor_reconciliation_current_v1(%s,%s,NULL)"
        params = (self.private_scope["user"].pk, self.private_draft.pk)
        with self.customer_connection() as customer:
            self.assertEqual(customer.execute(hold, params).fetchone(), (True,))
            self.assertEqual(customer.execute(current, params).fetchone(), ({"receipt": None},))
        with self.assertRaises(InsufficientPrivilege), self.customer_connection() as customer:
            customer.execute("UPDATE public.financial_aid_syntheticcontributorgrant "
                             "SET revoked_at=clock_timestamp() WHERE id=%s", (grant.pk,))
        rows = SyntheticContributorGrant.objects.filter(pk=grant.pk)
        with self.assertRaises(IntegrityError), transaction.atomic():
            rows.update(member_id=uuid4())
        rows.update(revoked_at=timezone.now())
        with self.assertRaises(IntegrityError), transaction.atomic():
            rows.update(revoked_at=None)
        with self.assertRaises(IntegrityError), transaction.atomic():
            rows.delete()
        with self.customer_connection() as customer:
            self.assertEqual(customer.execute(hold, params).fetchone(), (True,))
            self.assertEqual(customer.execute(current, params).fetchone(), ({"receipt": None},))

    @contextmanager
    def actual_durable_customer(self):
        from contextlib import ExitStack
        from jireh.runtime.restricted_config import RestrictedRuntimeConfig

        config = RestrictedRuntimeConfig(surface="customer", runtime=None, origin="", rp_id="", other_origin="",
            migration_role=self.migration_role, journal_role=self.journal_role, durable_scope=True,
            fixture_scopes=(), questionnaire_key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
        connection.close()
        with ExitStack() as stack:
            stack.enter_context(patch.dict(connection.settings_dict, {
                "USER": self.customer_role, "PASSWORD": self.customer_password}))
            stack.enter_context(self.settings(JIREH_RESTRICTED_CONFIG=config,
                JIREH_FINANCIAL_FIXTURE_SCOPES=(), JIREH_SYNTHETIC_CONTRIBUTOR_GRANTS=(),
                JIREH_SYNTHETIC_CONTRIBUTOR_ACCEPTANCE=False, JIREH_SYNTHETIC_CONTRIBUTOR_COLLECTION_ACCEPTANCE=False))
            for target in ("jireh.runtime.restricted_admission.restricted_profile_requested",
                "jireh.runtime.customer_contributor_sessions.restricted_profile_requested",
                "jireh.runtime.restricted_admission.restricted_profile_available",
                "jireh.runtime.restricted_admission.restricted_profile_configured",
                "jireh.runtime.restricted_transition_client.restricted_profile_configured"):
                stack.enter_context(patch(target, return_value=True))
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT current_user, session_user")
                    self.assertEqual(cursor.fetchone(), (self.customer_role, self.customer_role))
                yield
            finally:
                connection.close()

    def test_durable_grant_enables_collection_and_exact_reconciliation_then_revocation_holds(self):
        from django.contrib.auth.models import Permission
        from django.db import DatabaseError
        from psycopg.errors import CheckViolation
        from jireh.runtime import restricted_transition_client as transitions
        from jireh.runtime.customer_contributor_sessions import _session_binding
        from jireh.schools.models import SyntheticFinancialScopeAdmission
        from . import contributor_evidence_review as service
        from .contributor_evidence_storage import _bound_context, _collection_scope
        from .models import SyntheticContributorGrant

        admission = SyntheticFinancialScopeAdmission.objects.create(
            school_id=self.grant.school_id, household_id=self.grant.household_id,
            academic_year_id=self.grant.academic_year_id, evidence_sha256="a" * 64)
        receipt = SyntheticContributorGrant.objects.create(id=self.grant.grant_id, scope=admission,
            application=self.private_draft, user_id=self.grant.user_id, member_id=self.grant.member_id,
            questionnaire_revision=self.grant.questionnaire_revision, expires_at=self.grant.expires_at,
            binding_sha256=_session_binding(self.grant)["binding"])
        actor = self.fixture["director_a"]
        actor.user_permissions.add(Permission.objects.get(content_type__app_label="financial_aid",
            codename="review_private_contributor_evidence"))
        case = self.director_scope | {"application_id": self.private_draft.pk}
        parent = self.private_scope["user"]
        _, binding, _, _ = _bound_context(self.contributor, self.grant)
        scope = _collection_scope(binding, self.grant)
        args = self.args | {"profile": self.profile | {"income": {"wages": 100000}}}
        with self.actual_durable_customer():
            self.assertTrue(independent_contributor_review_required(self.private_draft, user=parent))
            self.assertEqual(read_private_contributor_evidence(**self.access), {"revision": 0, "profile": None})
            for changes in ({"grant_id": uuid4()}, {"member_id": uuid4()}, {"grant_sha256": "0" * 64},
                            {"expires_at": self.grant.expires_at + timedelta(minutes=1)}):
                with self.assertRaises(DatabaseError) as denied, transaction.atomic():
                    transitions.private_contributor_collect_read(**(scope | changes), action_id=None)
                self.assertIsInstance(denied.exception.__cause__, CheckViolation)
            with self.assertRaises(Http404):
                read_private_contributor_evidence(**(self.access | {"user": parent}))
            saved = save_private_contributor_evidence(**args)
            self.assertEqual(saved, {"revision": 1, "profile": args["profile"]})
            self.assertEqual(save_private_contributor_evidence(**args), saved)
            entries = service.list_private_contributor_reviews(**case)["entries"]
            self.assertEqual(len(entries), 1)
            from uuid import UUID
            review_scope = case | {"evidence_id": UUID(entries[0]["evidence_id"])}
            observed = service.read_private_contributor_review(**review_scope)
            service.record_private_contributor_review(**review_scope, action_id=uuid4(),
                expected_digest=observed["evidence_sha256"], outcome="VERIFIED", confirmed=True)
            comparison = service.read_private_contributor_reconciliation(**case)
            self.assertTrue(comparison["can_include"])
            service.record_private_contributor_reconciliation(**case, action_id=uuid4(),
                expected_digest=comparison["basis_sha256"], outcome="INCLUDED", confirmed=True)
            self.assertFalse(independent_contributor_review_required(self.private_draft, user=parent))
        receipt.revoked_at = timezone.now()
        receipt.save()
        with self.actual_durable_customer():
            with self.assertRaises(Http404):
                read_private_contributor_evidence(**self.access)
            self.assertTrue(independent_contributor_review_required(self.private_draft, user=parent))
            self.assertIsNone(transitions.private_contributor_reconciliation_current(actor_id=parent.pk,
                application_id=self.private_draft.pk, registry_sha256=None))
