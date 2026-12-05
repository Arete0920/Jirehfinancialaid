"""Offline fictional tax-year 2025 W-2/1040 wage comparison only.

IRS 2025 Form 1040 instructions: https://www.irs.gov/instructions/i1040gi
Line 1a generally includes W-2 box 1 for both joint filers, with exceptions.
Whole-dollar reporting rounds the total, not each W-2.

The caller must independently establish authorized scope, exact current frozen
documents, logical form identity (including corrections), a complete inventory,
applicable line treatment, and current reviewer authority. These are trusted
offline inputs, never browser claims. A match proves only arithmetic consistency,
not source authenticity, completeness, IRS verification, gross household income
or an assessment basis. No storage, provider calls, routes or award authority.
"""
from dataclasses import dataclass, field
from datetime import datetime
from re import fullmatch
from uuid import UUID


_MAX_CENTS = 2**63 - 1
_MAX_DOCUMENTS = 64
_RETURN = "FORM_1040_LINE_1A"
_WAGE = "FORM_W2_BOX_1"


class TaxWageReconciliationError(ValueError):
    """Stable errors without financial amounts, identifiers or document contents."""


def _fail(code):
    raise TaxWageReconciliationError(code)


def _uuid(value):
    return type(value) is UUID and value.int != 0


def _positive(value):
    return type(value) is int and 1 <= value <= _MAX_CENTS


def _money(value):
    return type(value) is int and 0 <= value <= _MAX_CENTS


def _digest(value):
    return type(value) is str and fullmatch(r"[0-9a-f]{64}", value) is not None


def _members(value):
    return (type(value) is tuple and len(value) <= 2
            and all(_uuid(item) for item in value) and len(set(value)) == len(value))


def _aware(value):
    return type(value) is datetime and value.tzinfo is not None and value.utcoffset() is not None


@dataclass(frozen=True, slots=True, repr=False)
class TaxWageScope:
    school_id: UUID
    household_id: UUID
    academic_year_id: UUID
    application_id: UUID
    submission_id: UUID
    source_version: int
    submission_sha256: str
    policy_sha256: str
    tax_year: int
    filing_member_ids: tuple[UUID, ...]


@dataclass(frozen=True, slots=True, repr=False)
class TaxWageSource:
    scope: TaxWageScope
    logical_form_id: UUID
    document_id: UUID
    document_revision: int
    document_sha256: str
    field: str
    member_ids: tuple[UUID, ...]


@dataclass(frozen=True, slots=True, repr=False)
class ReviewedTaxWage:
    source: TaxWageSource
    amount_cents: int
    amount_format: str
    reviewer_id: int
    reviewer_grant_id: UUID
    reviewed_at: datetime
    outcome: str


@dataclass(frozen=True, slots=True, repr=False)
class TaxWageComparison:
    scope: TaxWageScope
    status: str
    w2_box1_total_cents: int
    comparable_w2_cents: int
    return_line1a_cents: int
    authorizes_assessment: bool = field(default=False, init=False)


def _validate_scope(scope):
    if (type(scope) is not TaxWageScope
            or not all(_uuid(value) for value in (
                scope.school_id, scope.household_id, scope.academic_year_id,
                scope.application_id, scope.submission_id))
            or not _positive(scope.source_version)
            or not _digest(scope.submission_sha256) or not _digest(scope.policy_sha256)
            or type(scope.tax_year) is not int or scope.tax_year != 2025
            or not _members(scope.filing_member_ids) or not scope.filing_member_ids):
        _fail("tax_wage_scope_invalid")


def _validate_source(source, scope):
    if type(source) is not TaxWageSource:
        _fail("tax_wage_source_invalid")
    _validate_scope(source.scope)
    if (source.scope != scope
            or not _uuid(source.logical_form_id) or not _uuid(source.document_id)
            or not _positive(source.document_revision) or not _digest(source.document_sha256)
            or type(source.field) is not str or source.field not in (_RETURN, _WAGE)
            or not _members(source.member_ids) or not source.member_ids
            or not set(source.member_ids) <= set(scope.filing_member_ids)
            or (source.field == _WAGE and len(source.member_ids) != 1)
            or (source.field == _RETURN and set(source.member_ids) != set(scope.filing_member_ids))):
        _fail("tax_wage_source_invalid")


def reconcile_tax_wages(*, scope, expected_sources, reviews, inventory_complete,
                        ordinary_line1a_applicable, reviewed_no_w2_member_ids,
                        current_reviewers, earliest_review_at, at):
    """Compare one single or joint filing unit without double-counting its wages.

    The independent caller supplies current, one-form-per-document evidence and
    explicit review of any member with no W-2. Non-filers, unresolved amendments,
    exceptional W-2 treatment, missing amounts, and unsupported years must stay
    outside this bounded comparison. A member without a W-2 is not necessarily
    a member without income.
    """
    _validate_scope(scope)
    if inventory_complete is not True or ordinary_line1a_applicable is not True:
        _fail("tax_wage_inventory_unresolved")
    if (not _members(reviewed_no_w2_member_ids)
            or not set(reviewed_no_w2_member_ids) <= set(scope.filing_member_ids)):
        _fail("tax_wage_inventory_unresolved")
    if (type(expected_sources) is not tuple or not 1 <= len(expected_sources) <= _MAX_DOCUMENTS
            or type(reviews) is not tuple or len(reviews) != len(expected_sources)):
        _fail("tax_wage_inventory_unresolved")
    if not _aware(earliest_review_at) or not _aware(at) or earliest_review_at > at:
        _fail("tax_wage_review_time_invalid")
    if (type(current_reviewers) is not tuple or not 1 <= len(current_reviewers) <= _MAX_DOCUMENTS
            or any(type(row) is not tuple or len(row) != 2
                   or not _positive(row[0]) or not _uuid(row[1]) for row in current_reviewers)
            or len(set(current_reviewers)) != len(current_reviewers)):
        _fail("tax_wage_reviewer_invalid")

    expected = {}
    documents, digests, wage_members = set(), set(), set()
    returns = 0
    for source in expected_sources:
        _validate_source(source, scope)
        if (source.logical_form_id in expected or source.document_id in documents
                or source.document_sha256 in digests):
            _fail("tax_wage_duplicate_source")
        expected[source.logical_form_id] = source
        documents.add(source.document_id)
        digests.add(source.document_sha256)
        if source.field == _RETURN:
            returns += 1
        else:
            wage_members.update(source.member_ids)
    no_w2 = set(reviewed_no_w2_member_ids)
    if returns != 1 or wage_members & no_w2 or wage_members | no_w2 != set(scope.filing_member_ids):
        _fail("tax_wage_inventory_unresolved")

    seen = set()
    wages = 0
    return_review = None
    for review in reviews:
        if type(review) is not ReviewedTaxWage:
            _fail("tax_wage_review_invalid")
        _validate_source(review.source, scope)
        identity = review.source.logical_form_id
        if identity in seen or expected.get(identity) != review.source:
            _fail("tax_wage_review_source_mismatch")
        seen.add(identity)
        if (type(review.outcome) is not str or review.outcome != "DOCUMENT_REVIEWED"
                or not _money(review.amount_cents)
                or not _positive(review.reviewer_id) or not _uuid(review.reviewer_grant_id)
                or (review.reviewer_id, review.reviewer_grant_id) not in current_reviewers
                or not _aware(review.reviewed_at) or not earliest_review_at <= review.reviewed_at <= at):
            _fail("tax_wage_review_invalid")
        if type(review.amount_format) is not str or review.amount_format not in ("EXACT_CENTS", "WHOLE_DOLLARS"):
            _fail("tax_wage_amount_format_invalid")
        if review.source.field == _WAGE:
            if review.amount_format != "EXACT_CENTS":
                _fail("tax_wage_amount_format_invalid")
            wages += review.amount_cents
            if not _money(wages):
                _fail("tax_wage_amount_overflow")
        else:
            if review.amount_format == "WHOLE_DOLLARS" and review.amount_cents % 100:
                _fail("tax_wage_amount_format_invalid")
            return_review = review

    comparable = wages if return_review.amount_format == "EXACT_CENTS" else ((wages + 50) // 100) * 100
    if not _money(comparable):
        _fail("tax_wage_amount_overflow")
    return TaxWageComparison(scope, "MATCH" if comparable == return_review.amount_cents else "DISCREPANCY",
                             wages, comparable, return_review.amount_cents)
