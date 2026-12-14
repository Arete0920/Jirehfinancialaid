"""Authorized snapshot-bound rehearsal review; no submission or legal consent."""
import hashlib
import hmac
import json
from re import fullmatch
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import transaction

from jireh.runtime.customer_financial_policy import durable_scope_mode
from jireh.runtime.restricted_fixtures import (
    SUPPORTING_DOCUMENT_CATEGORY, supporting_document_authorizations, supporting_document_matches,
)

from jireh.schools.models import AcademicYear, HouseholdAccess
from .detailed_financial_profile import detailed_profile_readback, illustrative_document_checklist
from .document_lifecycle import read_synthetic_document
from .fees import quote_application_submission_fee
from .geographic_context import GEOGRAPHIC_CONTEXT, freeze_geographic_context
from .fictional_school_questions import fictional_question_label, school_questions_for_draft
from .household_declarations import household_declaration_rows, household_member_choices
from .models import (
    AidApplicationStudent, FinancialDocument, SyntheticApplicationReview,
    SyntheticQuestionnaireDraft, SYNTHETIC_REVIEW_VERSION,
)
from .synthetic_document_views import RESIDENCE_FIXTURE_CATEGORY, _ALLOWED_FIXTURES, _RESIDENCE_FIXTURE, _backend
from .questionnaire_validation import QuestionnaireValidationError
from .synthetic_questionnaire_storage import _guard, _locked_draft, _decode_snapshot, detailed_submission_basis
from .synthetic_tax_wage_documents import CATEGORY as TAX_WAGE_CATEGORY
from .synthetic_tax_wage_documents import restricted_tax_document_digests, scoped_tax_wage_fixture_matches
from .tax_wage_reconciliation import TaxWageReconciliationError

_SECTIONS = ("income", "assets", "liabilities", "expenses")


class FictionalReviewError(ValueError):
    """Stable, nonsensitive review failure code."""


def _money(cents):
    return f"{Decimal(cents) / 100:,.2f}"


def _financial_sections(answers):
    labels = dict(household_member_choices(answers, ()))
    member_fields = {"income": "contributor_id", "assets": "owner_member_id", "liabilities": "responsible_member_id"}
    return [
        {
            "name": section.title(),
            "rows": [
                {
                    "category": row["category"].replace("_", " ").title(),
                    "amount": _money(row["amount"] if section in ("income", "expenses") else row["balance"]),
                    "period": (row["period_start"] + " to " + row["period_end"]
                               if section in ("income", "expenses") else row["as_of_date"]),
                    "member": labels.get(row.get(member_fields.get(section)), ""),
                }
                for row in answers.get(section, [])
            ],
        }
        for section in _SECTIONS
    ]


def _review_state(*, user, school_id, household_id, academic_year_id, key):
    if (getattr(settings, "JIREH_SYNTHETIC_APPLICATION_REVIEW", False) is not True
            or getattr(settings, "JIREH_SYNTHETIC_DOCUMENTS_ONLY", False) is not True):
        raise PermissionDenied("Fictional review disabled.")
    _guard(key)
    draft = _locked_draft(user, school_id, household_id, academic_year_id)
    grant = HouseholdAccess.objects.get(household_id=draft.household_id, user=user, is_active=True)
    snapshot = SyntheticQuestionnaireDraft.objects.filter(application=draft).first()
    answers, binding = _decode_snapshot(snapshot, draft, key) if snapshot else ({}, None)
    sections = _financial_sections(answers)
    # Serialize with the catalog publication guard, including direct database writes.
    AcademicYear.objects.select_for_update().get(pk=draft.academic_year_id, school_id=draft.school_id)
    school_questions = school_questions_for_draft(draft, answers.get("school_questions", []))
    catalog_revision = school_questions.catalog_binding[0] if school_questions.catalog_binding else 0
    history = list(AidApplicationStudent.objects.for_school(draft.school_id).filter(
        application=draft, household_student__household_id=draft.household_id,
    ).select_related("household_student__student").order_by("pk"))
    selections = [row for row in history if row.removed_at is None]
    children = [selection.household_student.student for selection in selections]
    docs = list(FinancialDocument.objects.for_school(draft.school_id).filter(
        application=draft, household_id=draft.household_id,
    ).order_by("version"))
    active = [row for row in docs if row.state == FinancialDocument.STATE_ACTIVE]
    pending = any(row.state == FinancialDocument.STATE_DELETE_PENDING for row in docs)
    # A saved metadata row is not proof that encrypted content is retrievable.
    scope = dict(user=user, school_id=school_id, household_id=household_id,
                 academic_year_id=academic_year_id)
    fixtures = {"FICTIONAL_TAX": _ALLOWED_FIXTURES, RESIDENCE_FIXTURE_CATEGORY: (_RESIDENCE_FIXTURE,)}
    supporting = (supporting_document_authorizations(draft)
                  if any(row.category == SUPPORTING_DOCUMENT_CATEGORY for row in active) else ())
    for row in active:
        data = read_synthetic_document(**scope, document_id=row.pk, backend=_backend())
        if row.category == TAX_WAGE_CATEGORY:
            valid = scoped_tax_wage_fixture_matches(draft, answers, data, user=user)
        elif row.category == SUPPORTING_DOCUMENT_CATEGORY:
            valid = supporting_document_matches(data, supporting)
        else:
            valid = data in fixtures.get(row.category, ())
        if not valid:
            raise FictionalReviewError("review_document_unverified")
    reasons = []
    if school_questions.completion_missing():
        reasons.append("Complete the applicable school questions. If an earlier saved answer no longer matches the current question, clear it, save, and reload before continuing.")
    from jireh.runtime.customer_contributor_sessions import contributor_reconciliation_status

    contributor_hold, reconciliation = contributor_reconciliation_status(draft, user=user)
    if contributor_hold:
        reasons.append("Independent contributor financial review is required before submission.")
    detailed_policy = None
    if "financial_profile" in answers:
        try:
            detailed_policy = detailed_submission_basis(
                draft, answers, binding, [str(row.household_student_id) for row in selections],
                current=True)
        except QuestionnaireValidationError:
            reasons.append("The detailed financial profile is incomplete, or its staged financial policy is unavailable. Complete the household declarations, applicable sections and policy review before continuing.")
    if not children:
        reasons.append("Select at least one child for this rehearsal.")
    if "financial_profile" not in answers and any(not section["rows"] for section in sections):
        reasons.append("Save at least one fictional row in each of the four financial sections.")
    try:
        expected_tax = restricted_tax_document_digests(draft)
    except TaxWageReconciliationError:
        expected_tax = None
        reasons.append("The registered fictional tax pack is unavailable.")
    if expected_tax is not None:
        if sorted(row.sha256 for row in active if row.category == TAX_WAGE_CATEGORY) != expected_tax:
            reasons.append("Save every fictional tax PDF listed for this application.")
    elif not any(row.category == "FICTIONAL_TAX" for row in active):
        reasons.append("Save a fictional tax sample PDF." if active else "Save at least one fictional supporting PDF.")
    if pending:
        reasons.append("Resolve pending document removal before confirming.")
    # Digest covers only metadata, not income or document contents. Include
    # revision identity, selection records, document history and grant epoch.
    identity = [
        SYNTHETIC_REVIEW_VERSION, str(draft.pk), str(user.pk), str(grant.pk),
        grant.updated_at.isoformat(),
        [str(snapshot.pk), snapshot.revision] if snapshot else None,
        [str(row.pk) for row in selections],
        [[str(row.pk), row.version, row.state] for row in docs],
    ]
    if school_questions.catalog_binding is not None:
        identity.append(["school-question-catalog-v1", *school_questions.catalog_binding])
    if durable_scope_mode() and expected_tax is not None:
        identity.append(["durable-tax-inventory-v1", expected_tax])
    # A return to an earlier roster must not resurrect a confirmed review.
    removals = [[str(row.pk), row.removed_at.isoformat()] for row in history if row.removed_at is not None]
    if removals:
        identity.append(removals)
    if detailed_policy is not None:
        identity.append(["detailed-policy-v3", str(detailed_policy.pk), detailed_policy.policy_sha256,
                         str(detailed_policy.plan_id)])
    geographic = {"children": [{"selection_id": str(row.pk)} for row in selections]}
    if detailed_policy is not None:
        freeze_geographic_context(geographic, answers=answers, policy=detailed_policy,
                                  questionnaire_revision=snapshot.revision, source_version=1)
        if GEOGRAPHIC_CONTEXT in geographic:
            identity.append(geographic[GEOGRAPHIC_CONTEXT])
    if reconciliation is not None:
        identity.append(["private-contributor-reconciliation-v1", reconciliation])
    digest = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode("utf-8")).hexdigest()
    confirmation = None
    if snapshot and not reasons:
        confirmation = SyntheticApplicationReview.objects.filter(
            questionnaire=snapshot, actor_user=user, state_digest=digest,
            school_question_revision=catalog_revision,
        ).first()
    fee = quote_application_submission_fee(
        application_id=draft.pk, school_id=draft.school_id,
        household_id=draft.household_id, academic_year_id=draft.academic_year_id,
    )
    return {
        "draft": draft, "snapshot": snapshot, "digest": digest,
        "revision": snapshot.revision if snapshot else 0,
        "school_question_revision": catalog_revision,
        "children": children, "sections": sections, "documents": active,
        "detailed_profile": detailed_profile_readback(answers["financial_profile"]) if "financial_profile" in answers else [],
        "detailed_profile_present": "financial_profile" in answers,
        "detailed_policy": detailed_policy,
        GEOGRAPHIC_CONTEXT: geographic.get(GEOGRAPHIC_CONTEXT),
        "detailed_document_checklist": illustrative_document_checklist(answers["financial_profile"]) if "financial_profile" in answers else [],
        "household_members": household_declaration_rows(answers),
        "school_questions": [
            {"label": fictional_question_label(answer.definition), "version": answer.definition.version,
             "value": ("Yes" if answer.value else "No") if type(answer.value) is bool else answer.value}
            for answer in school_questions.saved
        ],
        "reasons": reasons, "confirmation": confirmation,
        "fee": _money(fee.amount_cents),
        "version": SYNTHETIC_REVIEW_VERSION,
    }


@transaction.atomic
def read_fictional_application_review(**scope):
    return _review_state(**scope)


@transaction.atomic
def confirm_fictional_application_review(*, expected_digest, reviewed, **scope):
    state = _review_state(**scope)
    if (
        type(expected_digest) is not str
        or fullmatch(r"[0-9a-f]{64}", expected_digest) is None
        or not hmac.compare_digest(state["digest"], expected_digest)
    ):
        raise FictionalReviewError("review_state_changed")
    if state["reasons"]:
        raise FictionalReviewError("review_incomplete")
    if reviewed is not True:
        raise FictionalReviewError("review_confirmation_required")
    record, _ = SyntheticApplicationReview.objects.get_or_create(
        questionnaire=state["snapshot"], actor_user=scope["user"],
        state_digest=state["digest"],
        defaults={"questionnaire_revision": state["revision"],
                  "school_question_revision": state["school_question_revision"],
                  "disclosure_version": state["version"]},
    )
    if record.school_question_revision != state["school_question_revision"]:
        raise FictionalReviewError("review_state_changed")
    return record
