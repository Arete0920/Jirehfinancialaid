"""Disposable fixture-only wage documents and authorized submitted-case comparison.

The registered pack specifies fictional filing-unit membership and amounts.
Exact generated PDFs are stored through the existing encrypted document
lifecycle and admitted only for that case. No parsing of arbitrary PDFs,
real tax records, persistent review approval, provider access, or assessment
authority. The restricted runtime remains closed to this workflow.
"""
from dataclasses import dataclass
from hashlib import sha256
from hmac import compare_digest
from re import fullmatch
from uuid import UUID, uuid5

from django.conf import settings
from django.db import transaction
from django.http import Http404
from django.utils import timezone

from jireh.runtime.customer_financial_policy import financial_scope_allowed
from jireh.runtime.restricted_admission import restricted_profile_requested

from .document_lifecycle import (
    DocumentLifecycleError, SyntheticDocumentPolicy, _authorized_draft,
    _verified_document_content, create_synthetic_document,
)
from .models import FinancialDocument, SyntheticQuestionnaireDraft
from .submitted_aid_policy import PERMISSIONS, canonical
from .tax_wage_reconciliation import (
    ReviewedTaxWage, TaxWageReconciliationError, TaxWageScope, TaxWageSource,
    reconcile_tax_wages,
)


CATEGORY = "FICTIONAL_TAX_WAGE"
_POLICY = SyntheticDocumentPolicy("fictional-tax-wage-v1", (CATEGORY,), ("application/pdf",), 4096)
_MAX_CENTS = 2**63 - 1


@dataclass(frozen=True, slots=True, repr=False)
class FictionalTaxWagePack:
    school_id: UUID
    household_id: UUID
    academic_year_id: UUID
    application_id: UUID
    filing_member_ids: tuple[UUID, ...]
    wages_cents: tuple[int, ...]
    return_line1a_cents: int


@dataclass(frozen=True, slots=True, repr=False)
class _FixtureForm:
    variant: str
    logical_form_id: UUID
    field: str
    member_ids: tuple[UUID, ...]
    amount_cents: int
    amount_format: str
    data: bytes


@dataclass(frozen=True, slots=True, repr=False)
class AdmittedTaxWageForm:
    source: TaxWageSource
    amount_cents: int
    amount_format: str


@dataclass(frozen=True, slots=True, repr=False)
class SubmittedTaxWageCase:
    scope: TaxWageScope
    review_digest: str
    forms: tuple[AdmittedTaxWageForm, ...]


def _deny(code):
    raise TaxWageReconciliationError(code)


def _money(value):
    return type(value) is int and 0 <= value <= _MAX_CENTS


def _uuid(value):
    return type(value) is UUID and value.int != 0


def _configured_pack():
    pack = getattr(settings, "JIREH_SYNTHETIC_TAX_WAGE_PACK", None)
    if (restricted_profile_requested()
            or getattr(settings, "JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE", False) is not True
            or type(pack) is not FictionalTaxWagePack):
        raise Http404()
    if (not all(_uuid(value) for value in (
            pack.school_id, pack.household_id, pack.academic_year_id, pack.application_id))
            or type(pack.filing_member_ids) is not tuple or not 1 <= len(pack.filing_member_ids) <= 2
            or not all(_uuid(value) for value in pack.filing_member_ids)
            or len(set(pack.filing_member_ids)) != len(pack.filing_member_ids)
            or type(pack.wages_cents) is not tuple
            or len(pack.wages_cents) != len(pack.filing_member_ids)
            or not all(_money(value) for value in pack.wages_cents)
            or not _money(pack.return_line1a_cents) or pack.return_line1a_cents % 100
            or not financial_scope_allowed(pack.school_id, pack.household_id, pack.academic_year_id)):
        raise Http404()
    return pack


def _case_pack(app):
    pack = _configured_pack()
    if (pack.school_id, pack.household_id, pack.academic_year_id, pack.application_id) != (
            app.school_id, app.household_id, app.academic_year_id, app.pk):
        raise Http404()
    return pack


def _require_members(app, answers, pack):
    from jireh.runtime.customer_contributor_sessions import independent_contributor_review_required

    members = answers.get("household", {}).get("members", [])
    eligible = {row["member_id"] for row in members if row["role"] in ("ADULT", "CONTRIBUTOR")
                and row["financial_contributor"] is True and row.get("student_link_id") is None}
    if (not {str(value) for value in pack.filing_member_ids} <= eligible
            or independent_contributor_review_required(app)):
        _deny("tax_wage_member_review_required")


def _forms(pack):
    # Use the established fixed PDF generator. The case-bound pack digest
    # distinguishes different fixture scenarios; no taxpayer identifiers or
    # client-supplied strings are put into the document.
    from .synthetic_document_views import _fictional_pdf

    identity = sha256(canonical([str(pack.school_id), str(pack.household_id),
        str(pack.academic_year_id), str(pack.application_id),
        [str(member) for member in pack.filing_member_ids],
        pack.wages_cents, pack.return_line1a_cents])).hexdigest().encode("ascii")
    specs = [("return", "FORM_1040_LINE_1A", pack.filing_member_ids,
              pack.return_line1a_cents, "WHOLE_DOLLARS", "1040 line 1a")]
    specs += [(f"w2-{index}", "FORM_W2_BOX_1", (member,), amount, "EXACT_CENTS",
               f"W-2 member {index} box 1")
              for index, (member, amount) in enumerate(zip(pack.filing_member_ids, pack.wages_cents), 1)]
    forms = []
    for variant, field, members, amount, amount_format, label in specs:
        pdf = _fictional_pdf(
            f"JIREH FICTIONAL 2025 {label}".encode("ascii"),
            extra_lines=(b"NOT A TAX RECORD", f"USD {amount // 100}.{amount % 100:02d}".encode("ascii"),
                         b"Fixture " + identity[:32], identity[32:]))
        forms.append(_FixtureForm(variant, uuid5(pack.application_id, "jireh:tax-wage:form:" + variant),
                                  field, members, amount, amount_format, pdf))
    return tuple(forms)


def configured_tax_wage_fixture_matches(data):
    """Extend only the existing disposable exact-fixture scanner allowlist."""
    if type(data) is not bytes:
        return False
    try:
        return any(data == form.data for form in _forms(_configured_pack()))
    except Http404:
        return False


def scoped_tax_wage_fixture_matches(app, answers, data):
    """Require the current saved declaration and exact case-owned fixture."""
    try:
        pack = _case_pack(app)
        _require_members(app, answers, pack)
        return type(data) is bytes and any(data == form.data for form in _forms(pack))
    except (Http404, TaxWageReconciliationError):
        return False


@transaction.atomic
def store_fictional_tax_wage_document(*, user, school_id, household_id, academic_year_id, variant):
    """Server-owned fixture setup only; no browser or arbitrary upload route."""
    from .synthetic_document_views import _backend
    from .synthetic_questionnaire_storage import _decode_snapshot, _guard

    scope = dict(user=user, school_id=school_id, household_id=household_id,
                 academic_year_id=academic_year_id)
    app = _authorized_draft(**scope, lock=True)
    pack = _case_pack(app)
    key = getattr(settings, "JIREH_SYNTHETIC_QUESTIONNAIRE_KEY", None)
    _guard(key)
    snapshot = SyntheticQuestionnaireDraft.objects.select_for_update().filter(application=app).first()
    if snapshot is None:
        _deny("tax_wage_member_review_required")
    answers, _ = _decode_snapshot(snapshot, app, key)
    _require_members(app, answers, pack)
    if type(variant) is not str:
        raise Http404()
    form = next((row for row in _forms(pack) if row.variant == variant), None)
    if form is None:
        raise Http404()
    return create_synthetic_document(**scope,
        request_key=str(uuid5(app.pk, "jireh:tax-wage:request:" + variant)),
        category=CATEGORY, data=form.data, policy=_POLICY, backend=_backend())


def _admit_documents(app, state, pack, scope):
    from .synthetic_document_views import PrivateDocumentStorageError, _backend

    forms = _forms(pack)
    expected = {sha256(form.data).hexdigest(): form for form in forms}
    documents = [row for row in state["documents"] if row["category"] == CATEGORY]
    if len(documents) != len(forms):
        _deny("tax_wage_inventory_unresolved")
    admitted = {}
    backend = _backend()
    for document in documents:
        form = expected.get(document["sha256"])
        if form is None or form.logical_form_id in admitted:
            _deny("tax_wage_inventory_unresolved")
        stored = FinancialDocument.objects.select_for_update().filter(
            pk=document["id"], application=app, school_id=app.school_id, household_id=app.household_id,
            state=FinancialDocument.STATE_ACTIVE, category=CATEGORY, version=document["version"],
            sha256=document["sha256"], detected_media_type="application/pdf",
            byte_count=document["byte_count"], object_key=document["object_key"]).first()
        if stored is None or document["detected_media_type"] != "application/pdf":
            _deny("tax_wage_document_integrity_failed")
        try:
            data = _verified_document_content(backend, stored.object_key, stored.byte_count, stored.sha256)
        except (DocumentLifecycleError, PrivateDocumentStorageError, OSError):
            _deny("tax_wage_document_integrity_failed")
        if data != form.data:
            _deny("tax_wage_document_integrity_failed")
        source = TaxWageSource(scope, form.logical_form_id, stored.pk, stored.version,
                               stored.sha256, form.field, form.member_ids)
        admitted[form.logical_form_id] = AdmittedTaxWageForm(source, form.amount_cents, form.amount_format)
    return tuple(admitted[form.logical_form_id] for form in forms)


def _review_case(*, user, school_id, academic_year_id, application_id, source_version):
    from .submitted_aid import (
        _actor, _case, _effective, _enabled, _key, _not_family, _policy, _policy_head,
        _residence_review_held,
    )

    if restricted_profile_requested():
        raise Http404()
    _enabled()
    _, reviewer, grant = _actor(user, school_id, PERMISSIONS["assess"])
    app, original = _case(school_id, academic_year_id, application_id)
    _not_family(reviewer, original)
    pack = _case_pack(app)
    state = _effective(original, _key())
    # Corrections and withdrawals require a distinct tax evidence review;
    # never reuse the old comparison for a successor source.
    if type(source_version) is not int or source_version != 1 or state["version"] != 1 or state["withdrawn"]:
        _deny("tax_wage_source_changed")
    if _residence_review_held(app):
        _deny("tax_wage_member_review_required")
    _require_members(app, state["answers"], pack)
    head = _policy_head(school_id, academic_year_id)
    if head is None or head.plan_id != original.plan_id:
        _deny("tax_wage_policy_required")
    policy = _policy(head.pk, school_id, academic_year_id)
    # Tax year is the fixed fixture period, not the questionnaire's reporting
    # year. No current-income or policy-eligibility inference is made here.
    source_sha = sha256(canonical([original.review_digest,
        sha256(bytes(original.questionnaire_ciphertext)).hexdigest(),
        sha256(bytes(original.evidence_ciphertext)).hexdigest()])).hexdigest()
    scope = TaxWageScope(school_id, app.household_id, academic_year_id, app.pk, original.pk,
                         source_version, source_sha, policy.policy_sha256, 2025, pack.filing_member_ids)
    forms = _admit_documents(app, state, pack, scope)
    digest = sha256(canonical(["fictional-tax-wage-case-v1", str(original.pk), source_version,
        source_sha, str(policy.pk), policy.revision, policy.policy_sha256,
        reviewer.pk, str(grant.pk), grant.updated_at.isoformat(),
        [[str(form.source.logical_form_id), str(form.source.document_id), form.source.document_revision,
          form.source.document_sha256, form.source.field, [str(member) for member in form.source.member_ids],
          form.amount_cents, form.amount_format] for form in forms]])).hexdigest()
    return SubmittedTaxWageCase(scope, digest, forms), reviewer, grant, policy


@transaction.atomic
def read_submitted_tax_wage_case(**scope):
    """Return a school-reviewer-only projection, without object keys or file bytes."""
    case, _, _, _ = _review_case(**scope)
    return case


def _require_confirmation(case, expected_review_digest, confirmed):
    if (confirmed is not True or type(expected_review_digest) is not str
            or fullmatch(r"[0-9a-f]{64}", expected_review_digest) is None
            or not compare_digest(expected_review_digest, case.review_digest)):
        _deny("tax_wage_review_changed")


def _compare_case(case, reviewer, grant, at):
    reviews = tuple(ReviewedTaxWage(form.source, form.amount_cents, form.amount_format,
                                   reviewer.pk, grant.pk, at, "DOCUMENT_REVIEWED") for form in case.forms)
    return reconcile_tax_wages(scope=case.scope, expected_sources=tuple(form.source for form in case.forms),
        reviews=reviews, inventory_complete=True, ordinary_line1a_applicable=True,
        reviewed_no_w2_member_ids=(), current_reviewers=((reviewer.pk, grant.pk),),
        earliest_review_at=at, at=at)

@transaction.atomic
def compare_submitted_tax_wages(*, expected_review_digest, confirmed, **scope):
    """Explicitly confirm and compare the exact current case, without writing an approval."""
    case, reviewer, grant, _ = _review_case(**scope)
    _require_confirmation(case, expected_review_digest, confirmed)
    return _compare_case(case, reviewer, grant, timezone.now())
