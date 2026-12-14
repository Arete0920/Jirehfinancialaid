"""Disposable encrypted questionnaire persistence; no runtime route."""
import json
import os
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from hmac import compare_digest
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404

from jireh.schools.models import HouseholdAccess, HouseholdStudent, School
from .detailed_financial_profile import GROUPS, validate_detailed_profile
from .fictional_school_questions import school_questions_for_draft
from .household_declarations import validate_household_declaration_shape, validate_household_declarations
from .models import AidApplication, SyntheticQuestionnaireDraft, SyntheticQuestionnaireEvent
from .questionnaire_candidate import (
    V1_ENUM_CHOICES, validate_v1_field_catalog, validate_v1_financial_candidate,
)
from .questionnaire_validation import QuestionnaireValidationError
from .services import _require_existing_application, _require_existing_draft

_TEST_SETTINGS = frozenset({
    "jireh.schools.test_settings", "jireh.schools.postgres_test_settings",
})
_MAX_BYTES = 32768
_MAX_REVISION = 2147483647
_SECTIONS = ("income", "assets", "liabilities", "expenses")


@dataclass(frozen=True, repr=False)
class FictionalQuestionnairePolicy:
    reporting_year: int
    min_cents: int
    max_cents: int
    categories: tuple
    member_ids: tuple
    revision_id: str | None = None
    revision_sha256: str | None = None
    balance_date: str | None = None
    detailed_treatment_sha256: str | None = None


@dataclass(frozen=True, repr=False)
class _PolicyBinding:
    fingerprint: str | None
    revision_id: str | None = None
    revision_sha256: str | None = None
    member_ids: tuple | None = None


def _guard(key):
    from jireh.runtime.restricted_admission import restricted_profile_available, restricted_profile_requested

    if restricted_profile_requested():
        if not restricted_profile_available("customer"):
            raise PermissionDenied("Fictional questionnaire storage unavailable.")
        if (type(key) is not bytes or len(key) != 32
                or key != settings.JIREH_RESTRICTED_CONFIG.questionnaire_key):
            raise QuestionnaireValidationError("questionnaire_key_invalid")
        return
    startup = os.environ.get("DJANGO_SETTINGS_MODULE")
    # Django override_settings uses a UserSettingsHolder whose SETTINGS_MODULE
    # is None. Still require a known disposable startup module and explicit opt-in.
    disposable_demo = (
        startup == "jireh.schools.demo_settings"
        and os.environ.get("JIREH_LOCAL_DEMO_ONLY") == "YES-SYNTHETIC-ONLY"
        and settings.ROOT_URLCONF == "jireh.schools.demo_urls"
        and settings.DATABASES["default"]["ENGINE"] == "django.db.backends.sqlite3"
        and str(settings.DATABASES["default"]["NAME"]) == os.environ.get("JIREH_LOCAL_DEMO_DB")
    )
    if (
        (startup not in _TEST_SETTINGS and not disposable_demo)
        or settings.SETTINGS_MODULE not in (None, startup)
        or getattr(settings, "JIREH_SYNTHETIC_QUESTIONNAIRE_STORAGE", False) is not True
    ):
        raise PermissionDenied("Fictional questionnaire storage unavailable.")
    if type(key) is not bytes or len(key) != 32:
        raise QuestionnaireValidationError("questionnaire_key_invalid")


def _locked_draft(user, school_id, household_id, academic_year_id):
    # The school lock matches grant_admin's revocation order.
    draft = _require_existing_draft(
        user=user, school_id=school_id, household_id=household_id,
        academic_year_id=academic_year_id,
    )
    if not School.objects.select_for_update().filter(
        pk=draft.school_id, is_active=True,
    ).exists():
        raise Http404("Draft not found.")
    if not HouseholdAccess.objects.select_for_update().filter(
        household_id=draft.household_id, household__is_active=True,
        household__school_id=draft.school_id, user_id=user.pk,
        user__is_active=True, is_active=True,
    ).exists():
        raise Http404("Draft not found.")
    return _require_existing_draft(
        user=user, school_id=school_id, household_id=household_id,
        academic_year_id=academic_year_id, lock=True,
    )


def _encode(answers, catalog, policy, *, draft, previous, allow_roster_change=False,
            correction_reanswer=False):
    if type(policy) is not FictionalQuestionnairePolicy:
        raise QuestionnaireValidationError("questionnaire_policy_invalid")
    if type(answers) is not dict or set(answers) - {*_SECTIONS, "school_questions", "household", "financial_profile"}:
        raise QuestionnaireValidationError("questionnaire_sections_invalid")
    if type(policy.categories) is not tuple or len(policy.categories) != 4:
        raise QuestionnaireValidationError("questionnaire_policy_invalid")
    _validate_policy_reference(policy, draft)
    if policy.detailed_treatment_sha256 is not None:
        # Staged V3 is one detailed basis only, never a second set of money
        # rows alongside legacy data. The independently pinned revision owns
        # the treatment digest; a family cannot select or replace it.
        if (any(answers.get(section) or previous.get(section) for section in _SECTIONS)
                or ("financial_profile" not in answers and "financial_profile" not in previous)):
            raise QuestionnaireValidationError("detailed_profile_required")
    # Empty snapshots also require the frozen development catalog.
    validate_v1_field_catalog(catalog)
    for section, rows in answers.items():
        if section in ("school_questions", "household", "financial_profile"):
            continue
        if type(rows) is not list or len(rows) > 32:
            raise QuestionnaireValidationError("questionnaire_rows_invalid")
        for row in rows:
            validate_v1_financial_candidate(
                catalog=catalog, section=section, record=row,
                approved_categories=policy.categories[_SECTIONS.index(section)],
                min_cents=policy.min_cents, max_cents=policy.max_cents,
                reporting_year=policy.reporting_year,
                authorized_member_ids=policy.member_ids,
            )
            if (policy.balance_date is not None and section in ("assets", "liabilities")
                    and row["as_of_date"] != policy.balance_date):
                raise QuestionnaireValidationError("questionnaire_balance_date_mismatch")
    if "household" in answers or "household" in previous:
        household = answers.get("household", previous.get("household"))
        if type(household) is not dict or set(household) != {"members"}:
            raise QuestionnaireValidationError("household_declarations_invalid")
        links = HouseholdStudent.objects.for_school(draft.school_id).filter(household_id=draft.household_id)
        members = validate_household_declarations(
            household["members"], authorized_member_ids=policy.member_ids,
            authorized_student_link_ids=tuple(str(value) for value in links.values_list("pk", flat=True)),
            previous_rows=previous.get("household", {}).get("members", ()),
            allow_roster_change=allow_roster_change,
        )
        answers = {**answers, "household": {"members": members}}
    if "school_questions" in answers or "school_questions" in previous:
        saved_questions = previous.get("school_questions", [])
        question_rows = answers.get("school_questions", saved_questions)
        school_questions_for_draft(draft, saved_questions, correction_reanswer=correction_reanswer).validate(question_rows)
        answers = {**answers, "school_questions": question_rows}
    if "financial_profile" in answers or "financial_profile" in previous:
        from jireh.runtime.restricted_admission import restricted_profile_requested

        if policy.detailed_treatment_sha256 is not None:
            from jireh.runtime.customer_financial_policy import financial_scope_allowed

            allowed = (getattr(settings, "JIREH_SYNTHETIC_DETAILED_POLICY_ACCEPTANCE", False) is True
                       and financial_scope_allowed(draft.school_id, draft.household_id, draft.academic_year_id))
        else:
            allowed = (not restricted_profile_requested()
                       and getattr(settings, "JIREH_DETAILED_PROFILE_REHEARSAL", False) is True
                       and settings.ROOT_URLCONF in ("jireh.schools.demo_urls", "jireh.schools.customer_workspace_urls")
                       and policy.revision_id is None)
        if not allowed:
            raise QuestionnaireValidationError("detailed_profile_unavailable")
        profile = answers.get("financial_profile", previous.get("financial_profile"))
        profile = validate_detailed_profile(profile, reporting_year=policy.reporting_year)
        if policy.detailed_treatment_sha256 is not None:
            for group, (_, fields, repeated) in GROUPS.items():
                records = profile.get(group, []) if repeated else [profile.get(group, {})]
                if any(not policy.min_cents <= value <= policy.max_cents
                       for record in records for field, value in record.items()
                       if fields[field][0] in ("money", "balance")):
                    raise QuestionnaireValidationError("detailed_profile_policy_amount_invalid")
        answers = {**answers, "financial_profile": profile}
    try:
        payload = json.dumps(
            answers, sort_keys=True, separators=(",", ":"), allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError):
        raise QuestionnaireValidationError("questionnaire_encoding_invalid") from None
    if len(payload) > _MAX_BYTES:
        raise QuestionnaireValidationError("questionnaire_size_invalid")
    return payload


def _aad(draft, revision):
    return (
        f"jireh:fictional-questionnaire:v1:{draft.school_id}:"
        f"{draft.household_id}:{draft.academic_year_id}:{draft.pk}:{revision}"
    ).encode("ascii")


def _validate_policy_reference(policy, draft):
    """Validate optional revision provenance against the exact application scope."""
    reference = (policy.revision_id, policy.revision_sha256, policy.balance_date)
    if all(value is None for value in reference):
        if policy.detailed_treatment_sha256 is not None:
            raise QuestionnaireValidationError("questionnaire_policy_invalid")
        return
    if any(type(value) is not str for value in reference):
        raise QuestionnaireValidationError("questionnaire_policy_invalid")
    resolved = _resolve_policy_reference(policy.revision_id, policy.revision_sha256, draft, policy.member_ids)
    if resolved != policy:
        raise QuestionnaireValidationError("questionnaire_policy_binding_mismatch")


def _resolve_policy_reference(revision_id, digest, draft, member_ids):
    from .submitted_aid import _questionnaire_policy_for_revision

    try:
        identifier = UUID(revision_id)
        if str(identifier) != revision_id:
            raise ValueError()
        policy, _ = _questionnaire_policy_for_revision(
            policy_id=identifier, school_id=draft.school_id,
            year_id=draft.academic_year_id, expected_digest=digest, member_ids=member_ids,
        )
        if any(not set(categories).issubset(V1_ENUM_CHOICES[f"{section}.items[].category"])
               for section, categories in zip(_SECTIONS, policy.categories)):
            raise ValueError()
    except (TypeError, ValueError, Http404):
        raise QuestionnaireValidationError("questionnaire_policy_invalid") from None
    return policy


def _policy_fingerprint(policy):
    if type(policy) is not FictionalQuestionnairePolicy:
        raise QuestionnaireValidationError("questionnaire_policy_invalid")
    try:
        fields = asdict(policy)
        # Preserve fingerprints of the existing unreferenced fixture format.
        for name in ("revision_id", "revision_sha256", "balance_date", "detailed_treatment_sha256"):
            if fields[name] is None:
                del fields[name]
        encoded = json.dumps(fields, sort_keys=True, separators=(",", ":"),
                             allow_nan=False).encode("utf-8")
    except (TypeError, ValueError):
        raise QuestionnaireValidationError("questionnaire_policy_invalid") from None
    return sha256(encoded).hexdigest()


def _decode_snapshot(row, draft, key):
    data = bytes(row.ciphertext)
    if not 28 < len(data) <= _MAX_BYTES + 28:
        raise QuestionnaireValidationError("questionnaire_integrity_failed")
    try:
        plain = AESGCM(key).decrypt(data[:12], data[12:], _aad(draft, row.revision))
        decoded = json.loads(plain)
    except (InvalidTag, ValueError, UnicodeDecodeError):
        raise QuestionnaireValidationError("questionnaire_integrity_failed") from None


    if type(decoded) is not dict:
        raise QuestionnaireValidationError("questionnaire_integrity_failed")
    if "schema" not in decoded:
        if set(decoded) - {*_SECTIONS, "school_questions"}:
            raise QuestionnaireValidationError("questionnaire_integrity_failed")
        return decoded, None
    schema = decoded["schema"]
    profiled = schema == "fictional-questionnaire-policy-v4"
    declared = schema == "fictional-questionnaire-policy-v3" or (profiled and "member_ids" in decoded)
    fields = {"schema", "answers", "policy_sha256"}
    if declared:
        fields.add("member_ids")
    if schema == "fictional-questionnaire-policy-v2" or ((declared or profiled) and "policy_revision" in decoded):
        fields.add("policy_revision")
    fingerprint = decoded.get("policy_sha256")
    unbound = (declared or profiled) and fingerprint is None and "policy_revision" not in decoded
    if (schema not in ("fictional-questionnaire-policy-v1", "fictional-questionnaire-policy-v2",
                       "fictional-questionnaire-policy-v3", "fictional-questionnaire-policy-v4")
            or set(decoded) != fields
            or type(decoded["answers"]) is not dict
            or set(decoded["answers"]) - {*_SECTIONS, "school_questions", *({"household"} if declared else set()),
                                         *({"financial_profile"} if profiled else set())}
            or (not unbound and (type(fingerprint) is not str or len(fingerprint) != 64
                                 or any(c not in "0123456789abcdef" for c in fingerprint)))):
        raise QuestionnaireValidationError("questionnaire_integrity_failed")
    if profiled:
        try:
            validate_detailed_profile(decoded["answers"].get("financial_profile"))
        except QuestionnaireValidationError:
            raise QuestionnaireValidationError("questionnaire_integrity_failed") from None
    binding = _PolicyBinding(fingerprint)
    if declared:
        household = decoded["answers"].get("household")
        if (type(decoded["member_ids"]) is not list or type(household) is not dict
                or set(household) != {"members"}):
            raise QuestionnaireValidationError("questionnaire_integrity_failed")
        try:
            validate_household_declaration_shape(household["members"],
                                                authorized_member_ids=tuple(decoded["member_ids"]))
        except QuestionnaireValidationError:
            raise QuestionnaireValidationError("questionnaire_integrity_failed") from None
        binding = replace(binding, member_ids=tuple(decoded["member_ids"]))
    if "policy_revision" in fields:
        reference = decoded["policy_revision"]
        if (type(reference) is not dict or set(reference) != {"id", "sha256"}
                or type(reference["id"]) is not str or type(reference["sha256"]) is not str
                or len(reference["sha256"]) != 64
                or any(c not in "0123456789abcdef" for c in reference["sha256"])):
            raise QuestionnaireValidationError("questionnaire_integrity_failed")
        try:
            identifier = UUID(reference["id"])
            if not identifier.int or str(identifier) != reference["id"]:
                raise ValueError()
        except ValueError:
            raise QuestionnaireValidationError("questionnaire_integrity_failed") from None
        binding = replace(binding, revision_id=reference["id"], revision_sha256=reference["sha256"])
    return decoded["answers"], binding


def _decrypt(row, draft, key):
    return _decode_snapshot(row, draft, key)[0]


def _require_bound_policy(binding, policy):
    if type(policy) is not FictionalQuestionnairePolicy:
        raise QuestionnaireValidationError("questionnaire_policy_invalid")
    if binding is not None and (
        (binding.fingerprint is not None and not compare_digest(binding.fingerprint, _policy_fingerprint(policy)))
        or (binding.member_ids is not None and binding.member_ids != policy.member_ids)
        or (binding.revision_id is not None
            and (binding.revision_id, binding.revision_sha256) != (policy.revision_id, policy.revision_sha256))
    ):
        raise QuestionnaireValidationError("questionnaire_policy_binding_mismatch")


def detailed_submission_enabled(draft, *, allow_restricted=False):
    """Require an admitted fictional scope; other detailed operations retain their own holds."""
    from jireh.runtime.customer_financial_policy import financial_scope_allowed
    from jireh.runtime.restricted_admission import restricted_profile_requested

    return (
        (allow_restricted or not restricted_profile_requested())
        and financial_scope_allowed(draft.school_id, draft.household_id, draft.academic_year_id)
        and all(getattr(settings, flag, False) is True for flag in (
            "JIREH_SYNTHETIC_DETAILED_POLICY_ACCEPTANCE",
            "JIREH_SYNTHETIC_DETAILED_SUBMISSION_ACCEPTANCE",
            "JIREH_SYNTHETIC_FINAL_SUBMISSION_ACCEPTANCE",
            "JIREH_SYNTHETIC_SETTLEMENT_ACCEPTANCE",
        ))
    )


def detailed_submission_basis(draft, answers, binding, selected_link_ids, *,
                              current=False, historical_plan_id=None):
    """Resolve immutable V3 collection rules; never infer financial verification.

    Current review requires the staged policy and plan to remain the active
    revisions. Historical evidence uses the original pinned policy and plan
    without reinterpreting it under a later publication.
    """
    from .assessment_contract import CandidateAssessmentError
    from .detailed_financial_profile import COVERAGE_GROUPS, PRESENCE_FIELDS
    from .detailed_financial_treatment import project_detailed_finances
    from .models import FictionalSchoolPlanRevision
    from .submitted_aid import _policy, _policy_head
    from .submitted_aid_policy import SubmittedAidError, published_detailed_treatment

    if "financial_profile" not in answers:
        return None
    try:
        if (binding is None or binding.revision_id is None or not binding.member_ids
                or any(answers.get(section) for section in _SECTIONS)
                or current and not detailed_submission_enabled(draft, allow_restricted=True)):
            raise QuestionnaireValidationError("detailed_submission_policy_required")
        policy = _resolve_policy_reference(
            binding.revision_id, binding.revision_sha256, draft, binding.member_ids)
        _require_bound_policy(binding, policy)
        if policy.detailed_treatment_sha256 is None:
            raise QuestionnaireValidationError("detailed_submission_policy_required")
        record = _policy(UUID(binding.revision_id), draft.school_id, draft.academic_year_id)
        if current:
            head = _policy_head(draft.school_id, draft.academic_year_id)
            latest_plan = FictionalSchoolPlanRevision.objects.filter(
                school_id=draft.school_id, academic_year_id=draft.academic_year_id,
            ).order_by("-revision").first()
            if (head is None or head.pk != record.pk or latest_plan is None
                    or latest_plan.pk != record.plan_id):
                raise QuestionnaireValidationError("detailed_submission_policy_changed")
        elif historical_plan_id != record.plan_id:
            raise QuestionnaireValidationError("detailed_submission_policy_changed")
        members = validate_household_declaration_shape(
            answers.get("household", {}).get("members"), authorized_member_ids=binding.member_ids)
        links = [row["student_link_id"] for row in members if row["student_link_id"] is not None]
        declared_students = {row["student_link_id"] for row in members if row["role"] == "STUDENT"}
        if (not selected_link_ids or len(set(links)) != len(links)
                or not set(selected_link_ids) <= declared_students
                or not any(row["role"] in ("ADULT", "CONTRIBUTOR") and row["financial_contributor"]
                           for row in members)):
            raise QuestionnaireValidationError("detailed_submission_household_incomplete")
        profile = validate_detailed_profile(answers["financial_profile"], reporting_year=policy.reporting_year)
        circumstances = profile.get("circumstances", {})
        if (not profile.get("housing", {}).get("tenure")
                or any(profile.get(group, {}).get("complete") != "YES" for group in COVERAGE_GROUPS)
                or any(circumstances.get(flag) not in ("YES", "NO")
                       or (circumstances[flag] == "YES" and not profile.get(group))
                       for group, flag in PRESENCE_FIELDS.items())
                or circumstances.get("family_change") == "YES"):
            raise QuestionnaireValidationError("detailed_submission_profile_incomplete")
        for group, (_, fields, repeated) in GROUPS.items():
            records = profile.get(group, []) if repeated else [profile.get(group, {})]
            if any(not policy.min_cents <= value <= policy.max_cents
                   for row in records for field, value in row.items()
                   if fields[field][0] in ("money", "balance")):
                raise QuestionnaireValidationError("detailed_profile_policy_amount_invalid")
        treatment = published_detailed_treatment(
            record.policy_payload, school_id=draft.school_id, academic_year_id=draft.academic_year_id)
        project_detailed_finances(
            profile=profile, policy=treatment, expected_policy_sha256=policy.detailed_treatment_sha256,
            school_id=str(draft.school_id), academic_year_id=str(draft.academic_year_id),
            sources_distinct=circumstances.get("sources_distinct") == "YES",
        )
    except (CandidateAssessmentError, SubmittedAidError, Http404, TypeError, KeyError, AttributeError):
        raise QuestionnaireValidationError("detailed_submission_basis_invalid") from None
    return record


def _policy_for_snapshot(row, draft, key, fixture_policy):
    """Recover exact provenance; the caller must authorize scope and members."""
    _, binding = _decode_snapshot(row, draft, key)
    policy = fixture_policy
    if binding is not None and binding.member_ids is not None:
        policy = replace(policy, member_ids=binding.member_ids)
    if binding is not None and binding.revision_id is not None:
        policy = _resolve_policy_reference(
            binding.revision_id, binding.revision_sha256, draft, policy.member_ids)
    _require_bound_policy(binding, policy)
    return policy


def _policy_for_draft(draft, key, fixture_policy):
    """Resolve under the caller's school lock; only new snapshots use publication head."""
    _guard(key)
    row = SyntheticQuestionnaireDraft.objects.filter(application=draft).first()
    if row is not None:
        return _policy_for_snapshot(row, draft, key, fixture_policy)
    from .submitted_aid import _policy_head

    published = _policy_head(draft.school_id, draft.academic_year_id)
    if published is None:
        return fixture_policy
    return _resolve_policy_reference(str(published.pk), published.policy_sha256, draft, fixture_policy.member_ids)


@transaction.atomic
def save_fictional_questionnaire(
    *, user, school_id, household_id, academic_year_id, answers,
    expected_revision, catalog, policy, key, allow_detailed_roster_change=False,
):
    """Replace a synthetic snapshot atomically; stale writes never overwrite it."""
    _guard(key)
    draft = _locked_draft(user, school_id, household_id, academic_year_id)
    from .submission_contract import SubmissionContractError
    from .synthetic_consent import require_collection_for_intake

    try:
        require_collection_for_intake(draft, user)
    except SubmissionContractError as exc:
        raise QuestionnaireValidationError(str(exc)) from None
    if type(expected_revision) is not int or not 0 <= expected_revision < _MAX_REVISION:
        raise QuestionnaireValidationError("questionnaire_revision_invalid")
    row = SyntheticQuestionnaireDraft.objects.filter(application=draft).first()
    current = row.revision if row else 0
    if current != expected_revision:
        raise QuestionnaireValidationError("questionnaire_revision_conflict")
    previous, binding = _decode_snapshot(row, draft, key) if row is not None else ({}, None)
    _require_bound_policy(binding, policy)
    if row is None:
        from .submitted_aid import _policy_head
        from .submitted_aid_policy import DETAILED_POLICY_SCHEMAS

        head = _policy_head(draft.school_id, draft.academic_year_id)
        if head is not None and head.policy_payload.get("schema") in DETAILED_POLICY_SCHEMAS:
            required = _resolve_policy_reference(str(head.pk), head.policy_sha256, draft, policy.member_ids)
            if required != policy:
                raise QuestionnaireValidationError("questionnaire_policy_binding_mismatch")
        elif policy.detailed_treatment_sha256 is not None:
            raise QuestionnaireValidationError("questionnaire_policy_binding_mismatch")
    elif policy.detailed_treatment_sha256 is not None and (
            binding is None or binding.revision_id != policy.revision_id):
        raise QuestionnaireValidationError("questionnaire_policy_binding_mismatch")
    if allow_detailed_roster_change:
        # This is a declaration-only transition on the existing authorized
        # draft, not a change to identity grants or the school policy. Verify
        # the old encrypted binding above, then pin the new roster atomically.
        if (policy.detailed_treatment_sha256 is None or type(answers) is not dict
                or any(answers.get(section) or previous.get(section) for section in _SECTIONS)):
            raise QuestionnaireValidationError("questionnaire_policy_binding_mismatch")
        household = answers.get("household")
        if type(household) is not dict or set(household) != {"members"}:
            raise QuestionnaireValidationError("household_declarations_invalid")
        members = household["members"]
        if type(members) is not list or any(type(member) is not dict for member in members):
            raise QuestionnaireValidationError("household_declarations_invalid")
        member_ids = tuple(member.get("member_id") for member in members)
        validate_household_declaration_shape(members, authorized_member_ids=member_ids)
        policy = replace(policy, member_ids=member_ids)
    payload = _encode(answers, catalog, policy, draft=draft, previous=previous,
                      allow_roster_change=allow_detailed_roster_change)
    # Never retroactively assign a policy to legacy answers. New snapshots
    # authenticate their exact validation rules inside the existing AEAD scope.
    normalized = json.loads(payload)
    if row is None or binding is not None or {"household", "financial_profile"} & normalized.keys():
        bound = row is None or (binding is not None and binding.fingerprint is not None)
        envelope = {"schema": "fictional-questionnaire-policy-v1", "answers": normalized,
                    "policy_sha256": _policy_fingerprint(policy) if bound else None}
        if ((row is None and policy.revision_id is not None)
                or (binding is not None and binding.revision_id is not None)):
            envelope.update(schema="fictional-questionnaire-policy-v2", policy_revision={
                "id": policy.revision_id, "sha256": policy.revision_sha256})
        if "household" in normalized:
            envelope.update(schema="fictional-questionnaire-policy-v3", member_ids=list(policy.member_ids))
        if "financial_profile" in normalized:
            envelope["schema"] = "fictional-questionnaire-policy-v4"
        payload = json.dumps(
            envelope,
            sort_keys=True, separators=(",", ":"), allow_nan=False,
        ).encode("utf-8")
        if len(payload) > _MAX_BYTES:
            raise QuestionnaireValidationError("questionnaire_size_invalid")
    revision = current + 1
    nonce = os.urandom(12)
    ciphertext = nonce + AESGCM(key).encrypt(nonce, payload, _aad(draft, revision))
    if row is None:
        row = SyntheticQuestionnaireDraft.objects.create(
            application=draft, revision=revision, ciphertext=ciphertext,
        )
    else:
        row.revision = revision
        row.ciphertext = ciphertext
        row.save(update_fields=["revision", "ciphertext", "updated_at"])
    SyntheticQuestionnaireEvent.objects.create(
        questionnaire=row, actor_user=user, revision=revision,
    )
    return revision


@transaction.atomic
def read_fictional_questionnaire(
    *, user, school_id, household_id, academic_year_id, key,
):
    """Return current draft answers or the authorized immutable submitted answers."""
    _guard(key)
    scope = dict(user=user, school_id=school_id, household_id=household_id, academic_year_id=academic_year_id)
    application = _require_existing_application(**scope)
    if application.status == AidApplication.STATUS_SUBMITTED:
        from .synthetic_amendments import read_effective_family_submission

        effective = read_effective_family_submission(**scope, key=key)
        return effective["original_submission"].questionnaire_revision, effective["answers"]
    draft = _locked_draft(user, school_id, household_id, academic_year_id)
    row = SyntheticQuestionnaireDraft.objects.filter(application=draft).first()
    if row is None:
        return 0, {}
    return row.revision, _decrypt(row, draft, key)
