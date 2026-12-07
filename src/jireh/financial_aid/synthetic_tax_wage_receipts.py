"""Encrypted, idempotent fictional tax-review receipts.

A receipt is evidence of an explicitly confirmed comparison, not an IRS
verification or assessment authorization. Current readback rechecks reviewer,
scope, exact policy revision, frozen document bytes and receipt authentication.
Historical records remain immutable. Restricted activation remains independently gated.
"""
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone as utc_timezone
from hmac import compare_digest, digest as hmac_digest
from os import urandom
from re import fullmatch
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.db import IntegrityError, transaction
from django.http import Http404
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .models import SyntheticTaxWageReview
from .submitted_aid import _key, _restricted_client
from .submitted_aid_policy import canonical
from .synthetic_tax_income import TaxIncomeComparison
from .synthetic_tax_wage_documents import _compare_case, _deny, _require_confirmation, _review_case
from .tax_wage_reconciliation import TaxWageComparison, TaxWageScope, TaxWageSource


_SCHEMA = "fictional-tax-wage-receipt-v1"
_MAX_PLAINTEXT = 32768
# Current reported return lines remain separate; no category-to-deduction map.
_GEOGRAPHIC_RETURN_LINES = ("1a", "8", "9", "10", "11a", "22", "23", "24",
                            "25a", "25b", "25c", "25d", "26", "32", "33", "34", "35a", "36", "37")


@dataclass(frozen=True, slots=True, repr=False)
class TaxWageReviewReceipt:
    receipt_id: UUID
    action_id: UUID
    policy_id: UUID
    reviewed_at: datetime
    comparison: TaxWageComparison | TaxIncomeComparison


@dataclass(frozen=True, slots=True, repr=False)
class TaxReviewLineReference:
    """A requested exact line, not a caller-asserted financial amount."""

    logical_form_id: UUID
    document_id: UUID
    document_revision: int
    document_sha256: str
    line: str


@dataclass(frozen=True, slots=True, repr=False)
class TaxReviewLineEvidence:
    source: TaxWageSource
    line: str
    reported_cents: int
    amount_format: str


@dataclass(frozen=True, slots=True, repr=False)
class TaxReviewEvidenceBinding:
    scope: TaxWageScope
    receipt_id: UUID
    policy_id: UUID
    review_digest: str
    lines: tuple[TaxReviewLineEvidence, ...]
    authorizes_assessment: bool = field(default=False, init=False)


@dataclass(frozen=True, slots=True, repr=False)
class GeographicTaxReviewEvidence:
    """Read-only policy context and exact return lines, not approved deductions."""

    binding: TaxReviewEvidenceBinding
    reporting_year: int
    permitted_tax_categories: tuple[str, ...]
    reviewed_at: datetime
    authorizes_deductions: bool = field(default=False, init=False)
    authorizes_assessment: bool = field(default=False, init=False)

    @property
    def reporting_year_matches(self):
        return self.binding.scope.tax_year == self.reporting_year


def _identifier(value):
    if type(value) is not UUID or not value.int:
        _deny("tax_wage_review_identifier_invalid")


def _aad(row):
    return canonical([_SCHEMA, str(row.pk), str(row.action_id), str(row.submission_id),
        str(row.policy_id), row.reviewer_id, str(row.reviewer_grant_id), row.source_version,
        row.tax_year, row.confirmation_digest, row.reviewed_at.astimezone(utc_timezone.utc).isoformat()])


def _cipher():
    # Separate this receipt's key domain from the existing questionnaire AEAD.
    return AESGCM(hmac_digest(_key(), b"jireh:fictional-tax-wage-receipt-key:v1", "sha256"))


def _payload(case, comparison):
    scope = case.scope
    binding = [_SCHEMA, str(scope.school_id), str(scope.household_id),
        str(scope.academic_year_id), str(scope.application_id), str(scope.submission_id),
        scope.source_version, scope.submission_sha256, scope.policy_sha256, scope.tax_year,
        [str(member) for member in scope.filing_member_ids], case.review_digest,
        [[str(form.source.logical_form_id), str(form.source.document_id), form.source.document_revision,
          form.source.document_sha256, form.source.field, [str(member) for member in form.source.member_ids],
          form.amount_cents, form.amount_format] for form in case.forms]]
    if isinstance(comparison, TaxIncomeComparison):
        return canonical([*binding, [[form.lines for form in case.forms], asdict(comparison)]])
    return canonical([*binding, comparison.status, comparison.w2_box1_total_cents,
        comparison.comparable_w2_cents, comparison.return_line1a_cents, comparison.authorizes_assessment])


def _seal(row, case, comparison):
    plain = _payload(case, comparison)
    if not 0 < len(plain) <= _MAX_PLAINTEXT:
        _deny("tax_wage_receipt_integrity_failed")
    nonce = urandom(12)
    return nonce + _cipher().encrypt(nonce, plain, _aad(row))


def _receipt(row, case, reviewer, grant, policy):
    if ((row.submission_id, row.policy_id, row.reviewer_id, row.reviewer_grant_id,
         row.source_version, row.tax_year, row.confirmation_digest) != (
            case.scope.submission_id, policy.pk, reviewer.pk, grant.pk,
            case.scope.source_version, case.scope.tax_year, case.review_digest)):
        _deny("tax_wage_review_conflict")
    if (type(row.reviewed_at) is not datetime or timezone.is_naive(row.reviewed_at)
            or row.reviewed_at > timezone.now()
            or (case.reviewer_grant_epoch is not None and row.reviewed_at < case.reviewer_grant_epoch)):
        _deny("tax_wage_receipt_integrity_failed")
    data = bytes(row.review_ciphertext)
    if not 28 < len(data) <= _MAX_PLAINTEXT + 28:
        _deny("tax_wage_receipt_integrity_failed")
    comparison = _compare_case(case, reviewer, grant, row.reviewed_at)
    try:
        plain = _cipher().decrypt(data[:12], data[12:], _aad(row))
    except (InvalidTag, ValueError):
        _deny("tax_wage_receipt_integrity_failed")
    if not compare_digest(plain, _payload(case, comparison)):
        _deny("tax_wage_receipt_integrity_failed")
    return TaxWageReviewReceipt(row.pk, row.action_id, policy.pk, row.reviewed_at, comparison)


def _restricted_row(transitions, case, reviewer, policy):
    """Read the fixed, scoped receipt wire format; never query its private table."""
    from jireh.runtime.restricted_transition_client import RestrictedTransitionUnavailable

    wire = transitions.tax_review_read(actor_id=reviewer.pk, submission_id=case.scope.submission_id,
                                       policy_id=policy.pk, confirmation_digest=case.review_digest)
    if wire is None:
        return None
    identifiers = ("id", "action_id", "submission_id", "policy_id", "reviewer_grant_id")
    integers = ("reviewer_id", "source_version", "tax_year")
    timestamps = ("reviewed_at", "created_at", "updated_at")
    expected = set((*identifiers, *integers, *timestamps, "confirmation_digest", "review_ciphertext_hex"))
    try:
        if type(wire) is not dict or set(wire) != expected:
            raise ValueError()
        decoded = {}
        for field in identifiers:
            if type(wire[field]) is not str:
                raise ValueError()
            value = UUID(wire[field])
            if not value.int or str(value) != wire[field]:
                raise ValueError()
            decoded[field] = value
        for field in integers:
            if type(wire[field]) is not int or not 0 < wire[field] < 2**31:
                raise ValueError()
            decoded[field] = wire[field]
        for field in timestamps:
            if type(wire[field]) is not str:
                raise ValueError()
            value = parse_datetime(wire[field])
            if value is None or timezone.is_naive(value):
                raise ValueError()
            decoded[field] = value
        digest, ciphertext = wire["confirmation_digest"], wire["review_ciphertext_hex"]
        if (type(digest) is not str or fullmatch(r"[0-9a-f]{64}", digest) is None
                or type(ciphertext) is not str or not 58 <= len(ciphertext) <= 65592
                or len(ciphertext) % 2 or fullmatch(r"[0-9a-f]+", ciphertext) is None
                or not decoded["reviewed_at"] <= decoded["created_at"] <= decoded["updated_at"]):
            raise ValueError()
        return SyntheticTaxWageReview(**decoded, confirmation_digest=digest,
                                      review_ciphertext=bytes.fromhex(ciphertext))
    except (ValueError, TypeError, OverflowError):
        raise RestrictedTransitionUnavailable("Restricted tax receipt readback mismatch") from None


@transaction.atomic
def record_submitted_tax_wage_review(*, action_id, expected_review_digest, confirmed, **scope):
    """Append one receipt for a current exact confirmation; reject conflicting retries."""
    _identifier(action_id)
    case, reviewer, grant, policy = _review_case(**scope)
    _require_confirmation(case, expected_review_digest, confirmed)
    transitions = _restricted_client()
    if transitions is not None:
        prior = _restricted_row(transitions, case, reviewer, policy)
        if prior is not None:
            if prior.action_id != action_id:
                _deny("tax_wage_review_conflict")
            return _receipt(prior, case, reviewer, grant, policy)
    else:
        prior = SyntheticTaxWageReview.objects.filter(action_id=action_id).first()
        if prior is not None:
            return _receipt(prior, case, reviewer, grant, policy)
        if SyntheticTaxWageReview.objects.filter(confirmation_digest=case.review_digest).exists():
            _deny("tax_wage_review_conflict")
    row = SyntheticTaxWageReview(action_id=action_id, submission_id=case.scope.submission_id,
        policy=policy, reviewer=reviewer, reviewer_grant=grant, source_version=case.scope.source_version,
        tax_year=case.scope.tax_year, confirmation_digest=case.review_digest, reviewed_at=timezone.now())
    comparison = _compare_case(case, reviewer, grant, row.reviewed_at)
    row.review_ciphertext = _seal(row, case, comparison)
    try:
        with transaction.atomic():
            if transitions is None:
                row._append()
            else:
                row.full_clean(validate_unique=False, validate_constraints=False)
                identity = transitions.tax_review_append(review_id=row.pk, action_id=row.action_id,
                    actor_id=reviewer.pk, submission_id=row.submission_id, policy_id=policy.pk,
                    confirmation_digest=row.confirmation_digest, reviewed_at=row.reviewed_at,
                    review_ciphertext=bytes(row.review_ciphertext))
                saved = _restricted_row(transitions, case, reviewer, policy)
                if (identity != row.pk or saved is None or any(
                        getattr(saved, field.attname) != getattr(row, field.attname)
                        for field in row._meta.concrete_fields if field.name not in {"created_at", "updated_at"})):
                    _deny("tax_wage_receipt_integrity_failed")
                # Verify authenticated readback before committing the journal write.
                return _receipt(saved, case, reviewer, grant, policy)
    except IntegrityError:
        if transitions is not None:
            _deny("tax_wage_review_conflict")
        prior = SyntheticTaxWageReview.objects.filter(action_id=action_id).first()
        if prior is not None:
            return _receipt(prior, case, reviewer, grant, policy)
        if SyntheticTaxWageReview.objects.filter(confirmation_digest=case.review_digest).exists():
            _deny("tax_wage_review_conflict")
        raise
    return _receipt(row, case, reviewer, grant, policy)


def _current_case_receipt(receipt_id, **scope):
    _identifier(receipt_id)
    case, reviewer, grant, policy = _review_case(**scope)
    transitions = _restricted_client()
    if transitions is not None:
        row = _restricted_row(transitions, case, reviewer, policy)
    else:
        row = SyntheticTaxWageReview.objects.filter(pk=receipt_id, submission_id=case.scope.submission_id,
            reviewer=reviewer, reviewer_grant=grant, policy=policy,
            source_version=case.scope.source_version, confirmation_digest=case.review_digest).first()
    if row is None or row.pk != receipt_id:
        raise Http404()
    return case, _receipt(row, case, reviewer, grant, policy)


@transaction.atomic
def read_current_tax_wage_review(*, receipt_id, **scope):
    """Read only the original reviewer's still-current receipt; do not promote historical evidence."""
    _, receipt = _current_case_receipt(receipt_id, **scope)
    return receipt


@transaction.atomic
def read_current_tax_review_lines(*, receipt_id, expected_policy_id, references, **scope):
    """Resolve explicit form lines from one current, complete fictional review.

    This is a source-evidence bridge for a later policy-specific financial
    review, not an assessment, tax deduction, or current-income calculation.
    Prior-year tax totals, withholding, credits and refunds stay distinct.
    Re-admit the frozen bytes and authenticate the original review before
    returning any amount; never use values supplied by the caller.
    """
    _identifier(expected_policy_id)
    case, receipt = _current_case_receipt(receipt_id, **scope)
    return _resolve_current_tax_review_lines(case, receipt, expected_policy_id, references)


def _resolve_current_tax_review_lines(case, receipt, expected_policy_id, references):
    if receipt.policy_id != expected_policy_id:
        _deny("tax_review_policy_mismatch")
    comparison = receipt.comparison
    if type(comparison) is not TaxIncomeComparison:
        _deny("tax_review_incomplete")
    if case.exceptions or comparison.status == "HELD":
        _deny("tax_review_filing_exception_held")
    if comparison.status != "MATCH" or any(not line.matches for unit in comparison.filing_units
                                              for line in unit.lines):
        _deny("tax_review_discrepancy")
    returns = tuple(form for form in case.forms if form.source.field == "FORM_1040_LINE_1A")
    # The admitted fixture supplies all payment lines or none. Line 24
    # distinguishes the complete payment-review schema from the older one.
    if not case.units or len(returns) != len(case.units) or any("24" not in dict(form.lines) for form in returns):
        _deny("tax_review_incomplete")
    if type(references) is not tuple or not 1 <= len(references) <= 128:
        _deny("tax_review_line_reference_invalid")
    forms = {form.source.logical_form_id: form for form in case.forms}
    seen = set()
    resolved = []
    for reference in references:
        if type(reference) is not TaxReviewLineReference:
            _deny("tax_review_line_reference_invalid")
        _identifier(reference.logical_form_id)
        _identifier(reference.document_id)
        if (type(reference.document_revision) is not int or reference.document_revision < 1
                or type(reference.document_sha256) is not str
                or fullmatch(r"[0-9a-f]{64}", reference.document_sha256) is None
                or type(reference.line) is not str or not 1 <= len(reference.line) <= 16):
            _deny("tax_review_line_reference_invalid")
        identity = (reference.logical_form_id, reference.line)
        form = forms.get(reference.logical_form_id)
        if (identity in seen or form is None or
                (reference.document_id, reference.document_revision, reference.document_sha256) !=
                (form.source.document_id, form.source.document_revision, form.source.document_sha256)):
            _deny("tax_review_line_reference_invalid")
        if form.source.field in ("FORM_1040_SUPERSEDED", "FORM_1040X"):
            _deny("tax_review_line_historical_or_adjustment")
        values = dict(form.lines)
        if reference.line not in values:
            _deny("tax_review_line_reference_invalid")
        seen.add(identity)
        resolved.append(TaxReviewLineEvidence(form.source, reference.line, values[reference.line], form.amount_format))
    return TaxReviewEvidenceBinding(case.scope, receipt.receipt_id, receipt.policy_id, case.review_digest,
                                    tuple(resolved))


@transaction.atomic
def read_current_geographic_tax_evidence(*, receipt_id, expected_policy_id, **scope):
    """Bind complete reviewed return evidence to the admitted geographic policy.

    Enumerate the current return lines server-side for every filing unit.
    Preserve separate filers, source period, and explicit zero amounts. A
    reporting-year mismatch is visible, never silently annualized or converted.
    No treatment of reported tax, withholding, credits, refunds or income is
    selected here; the existing assessment hold remains in force.
    """
    return _read_current_geographic_tax_evidence(receipt_id=receipt_id,
        expected_policy_id=expected_policy_id, pending_audit_decision=None, **scope)


def _read_current_geographic_tax_evidence(*, receipt_id, expected_policy_id, pending_audit_decision, **scope):
    """Internal reader; only the atomic decision validator may supply its pending row."""
    from .submitted_aid import _case, _effective, _geographic_policy_admission, _policy, _require_audits
    from .submitted_aid_policy import GEOGRAPHIC_POLICY_SCHEMA
    from .submitted_geographic_policy import published_geographic_basis

    _identifier(expected_policy_id)
    case, receipt = _current_case_receipt(receipt_id, **scope)
    if receipt.policy_id != expected_policy_id:
        _deny("tax_review_policy_mismatch")
    bound = case.scope
    policy = _policy(expected_policy_id, bound.school_id, bound.academic_year_id)
    if policy.policy_payload["schema"] != GEOGRAPHIC_POLICY_SCHEMA:
        _deny("tax_review_geographic_policy_required")
    if not compare_digest(policy.policy_sha256, bound.policy_sha256):
        _deny("tax_review_policy_mismatch")
    _, original = _case(bound.school_id, bound.academic_year_id, bound.application_id)
    if original.pk != bound.submission_id:
        _deny("tax_wage_source_changed")
    _require_audits(bound.school_id, bound.academic_year_id, except_decision=pending_audit_decision)
    key = _key()
    state = _effective(original, key)
    if state["withdrawn"] or state["version"] != bound.source_version:
        _deny("tax_wage_source_changed")
    _geographic_policy_admission(original, state, policy, key, timezone.now(), user=scope["user"])
    terms, _, _ = published_geographic_basis(policy.policy_payload["geographic"],
        school_id=bound.school_id, academic_year_id=bound.academic_year_id)
    references = tuple(
        TaxReviewLineReference(form.source.logical_form_id, form.source.document_id,
                               form.source.document_revision, form.source.document_sha256, line)
        for form in case.forms if form.source.field == "FORM_1040_LINE_1A"
        for line in _GEOGRAPHIC_RETURN_LINES
    )
    binding = _resolve_current_tax_review_lines(case, receipt, expected_policy_id, references)
    return GeographicTaxReviewEvidence(binding, policy.policy_payload["financial"]["reporting_year"],
                                       tuple(sorted(category.value for category in terms.tax_categories)),
                                       receipt.reviewed_at)


@transaction.atomic
def read_submitted_tax_review_panel(**scope):
    """Read current evidence and the actor's exact receipt in the same transaction."""
    case, reviewer, grant, policy = _review_case(**scope)
    transitions = _restricted_client()
    if transitions is not None:
        row = _restricted_row(transitions, case, reviewer, policy)
    else:
        row = SyntheticTaxWageReview.objects.filter(confirmation_digest=case.review_digest,
            submission_id=case.scope.submission_id, reviewer=reviewer, reviewer_grant=grant,
            policy=policy, source_version=case.scope.source_version).first()
    receipt = _receipt(row, case, reviewer, grant, policy) if row is not None else None
    return case, receipt
