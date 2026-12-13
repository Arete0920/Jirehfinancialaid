"""Disposable fixture-only wage documents and authorized submitted-case comparison.

The registered pack specifies fictional filing-unit membership and amounts.
Exact generated PDFs are stored through the existing encrypted document
lifecycle and admitted only for that case. No parsing of arbitrary PDFs,
real tax records, provider access, or assessment
authority. Restricted activation remains subject to exact profile admission.
"""
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from hmac import compare_digest, digest as hmac_digest
import json
from os import urandom
from re import fullmatch
from uuid import UUID, uuid5

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.db import transaction
from django.db.models import Max
from django.http import Http404
from django.utils import timezone

from jireh.runtime.customer_financial_policy import (
    durable_scope_mode, financial_school_allowed, financial_scope_allowed, live_durable_scope_records,
)
from jireh.runtime.restricted_admission import restricted_profile_requested

from .document_lifecycle import (
    DocumentLifecycleError, SyntheticDocumentPolicy, _authorized_draft,
    _verified_document_content, create_synthetic_document,
)
from .models import AidApplication, FinancialDocument, SyntheticQuestionnaireDraft, SyntheticTaxPackAdmission
from .submitted_aid_policy import PERMISSIONS, SubmittedAidError, canonical
from .synthetic_tax_income import (
    FILING_EXCEPTION_LABELS, FILING_LABELS, TAX_YEAR, FictionalTaxFilingException,
    FictionalTaxIncomePack, FilingUnitComparison,
    TaxIncomeComparison, amendment_line_comparisons, amendment_return_lines,
    income_line_comparisons, payment_line_comparisons, payment_return_lines, valid_income_pack,
)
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
    amount_cents: int | None
    amount_format: str
    data: bytes
    lines: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True, slots=True, repr=False)
class AdmittedTaxWageForm:
    source: TaxWageSource
    amount_cents: int | None
    amount_format: str
    lines: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True, slots=True, repr=False)
class SubmittedTaxWageCase:
    scope: TaxWageScope
    review_digest: str
    forms: tuple[AdmittedTaxWageForm, ...]
    units: tuple[tuple[str, tuple[UUID, ...]], ...] = ()
    exceptions: tuple[FictionalTaxFilingException, ...] = ()
    reviewer_grant_epoch: datetime | None = None


def _deny(code):
    raise TaxWageReconciliationError(code)


def _money(value):
    return type(value) is int and 0 <= value <= _MAX_CENTS


def _uuid(value):
    return type(value) is UUID and value.int != 0


def tax_wage_runtime_enabled():
    return (durable_scope_mode()
            or getattr(settings, "JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE", False) is True)


def _pack_plain(pack):
    return canonical(json.loads(json.dumps(asdict(pack), default=str, allow_nan=False)))


def _pack_cipher():
    key = getattr(settings, "JIREH_SYNTHETIC_QUESTIONNAIRE_KEY", None)
    if type(key) is not bytes or len(key) != 32:
        raise Http404()
    return AESGCM(hmac_digest(key, b"jireh:durable-fictional-tax-pack:v1", "sha256"))


def _pack_aad(row):
    return canonical(["durable-fictional-tax-pack-v1", str(row.pk), str(row.scope_id),
                      str(row.application_id), row.pack_sha256, row.inventory])


def _pack_inventory(pack):
    forms = _forms(pack)
    inventory = {sha256(form.data).hexdigest(): len(form.data) for form in forms}
    if (not 1 <= len(forms) <= 16 or len(inventory) != len(forms)
            or any(not 1 <= size <= 4096 for size in inventory.values())):
        raise Http404()
    return inventory


def decode_durable_tax_pack(row, scope):
    """Authenticate the encrypted typed pack and independently rederive its inventory."""
    from jireh.runtime.config import RuntimeConfigurationError
    from jireh.runtime.restricted_fixtures import MAX_FIXTURE_BYTES, _constant, _object, _tax_pack

    data = row.pack_ciphertext
    if (type(data) not in (bytes, memoryview) or not 28 < len(data) <= MAX_FIXTURE_BYTES + 28
            or type(row.inventory) is not dict
            or any(type(size) is not int for size in row.inventory.values())):
        raise Http404()
    try:
        data = bytes(data)
        plain = _pack_cipher().decrypt(data[:12], data[12:], _pack_aad(row))
        fixture = json.loads(plain, object_pairs_hook=_object, parse_constant=_constant)
        if not compare_digest(sha256(plain).hexdigest(), row.pack_sha256):
            raise Http404()
        pack = _tax_pack({"fixture": fixture, "sha256": row.pack_sha256}, (scope,))
        if (pack.application_id != row.application_id or not compare_digest(_pack_plain(pack), plain)
                or _pack_inventory(pack) != row.inventory):
            raise Http404()
        return pack
    except (InvalidTag, RuntimeConfigurationError, SubmittedAidError, ValueError, TypeError,
            AttributeError, KeyError, UnicodeError):
        raise Http404() from None


def build_durable_tax_pack_admission(*, admission, application, pack):
    """Trusted synthetic setup helper; no route or HTTP write authority."""
    from jireh.runtime.restricted_fixtures import MAX_FIXTURE_BYTES

    scope = (admission.school_id, admission.household_id, admission.academic_year_id)
    if (type(pack) is not FictionalTaxIncomePack or not valid_income_pack(pack)
            or (pack.school_id, pack.household_id, pack.academic_year_id) != scope
            or pack.application_id != application.pk
            or (application.school_id, application.household_id, application.academic_year_id) != scope):
        raise Http404()
    plain = _pack_plain(pack)
    if not 0 < len(plain) <= MAX_FIXTURE_BYTES:
        raise Http404()
    row = SyntheticTaxPackAdmission(scope=admission, application=application,
        pack_sha256=sha256(plain).hexdigest(), inventory=_pack_inventory(pack))
    nonce = urandom(12)
    row.pack_ciphertext = nonce + _pack_cipher().encrypt(nonce, plain, _pack_aad(row))
    return row


def _durable_case_pack(app):
    if not financial_scope_allowed(app.school_id, app.household_id, app.academic_year_id):
        raise Http404()
    row = SyntheticTaxPackAdmission.objects.filter(application_id=app.pk,
        scope_id__in=live_durable_scope_records().values("pk"), revoked_at__isnull=True,
        scope__school_id=app.school_id, scope__household_id=app.household_id,
        scope__academic_year_id=app.academic_year_id).first()
    if row is None:
        raise Http404()
    return decode_durable_tax_pack(row, (app.school_id, app.household_id, app.academic_year_id))


def _configured_pack():
    pack = getattr(settings, "JIREH_SYNTHETIC_TAX_WAGE_PACK", None)
    if (getattr(settings, "JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE", False) is not True
            or type(pack) not in (FictionalTaxWagePack, FictionalTaxIncomePack)):
        raise Http404()
    if restricted_profile_requested():
        from jireh.runtime.restricted_admission import restricted_profile_available

        if not restricted_profile_available("customer"):
            raise Http404()
    if (not all(_uuid(value) for value in (
            pack.school_id, pack.household_id, pack.academic_year_id, pack.application_id))
            or not financial_scope_allowed(pack.school_id, pack.household_id, pack.academic_year_id)):
        raise Http404()
    if type(pack) is FictionalTaxIncomePack:
        if not valid_income_pack(pack):
            raise Http404()
    elif (type(pack.filing_member_ids) is not tuple or not 1 <= len(pack.filing_member_ids) <= 2
            or not all(_uuid(value) for value in pack.filing_member_ids)
            or len(set(pack.filing_member_ids)) != len(pack.filing_member_ids)
            or type(pack.wages_cents) is not tuple
            or len(pack.wages_cents) != len(pack.filing_member_ids)
            or not all(_money(value) for value in pack.wages_cents)
            or not _money(pack.return_line1a_cents) or pack.return_line1a_cents % 100):
        raise Http404()
    return pack


def tax_review_configured_for(school_id, academic_year_id, application_id):
    try:
        if durable_scope_mode():
            app = AidApplication.objects.filter(pk=application_id, school_id=school_id,
                                               academic_year_id=academic_year_id).first()
            if app is None:
                return False
            pack = _durable_case_pack(app)
        else:
            pack = _configured_pack()
    except Http404:
        return False
    return (pack.school_id, pack.academic_year_id, pack.application_id) == (
        school_id, academic_year_id, application_id)


def _case_pack(app):
    pack = _durable_case_pack(app) if durable_scope_mode() else _configured_pack()
    if (pack.school_id, pack.household_id, pack.academic_year_id, pack.application_id) != (
            app.school_id, app.household_id, app.academic_year_id, app.pk):
        raise Http404()
    return pack


def _require_members(app, answers, pack, *, user=None):
    from .submitted_aid import _residence_review_held

    members = answers.get("household", {}).get("members", [])
    eligible = {row["member_id"] for row in members if row["role"] in ("ADULT", "CONTRIBUTOR")
                and row["financial_contributor"] is True and row.get("student_link_id") is None}
    covered = pack.covered_member_ids if type(pack) is FictionalTaxIncomePack else pack.filing_member_ids
    declared = {str(value) for value in covered}
    if (not declared <= eligible or (type(pack) is FictionalTaxIncomePack and declared != eligible)
            or _residence_review_held(app, user=user)):
        _deny("tax_wage_member_review_required")


def _income_forms(pack):
    from .synthetic_document_views import _fictional_pdf

    def make_form(variant, field, members, lines, label, status, amount_format="WHOLE_DOLLARS"):
        # Scope and variant make even equal-dollar documents independently identifiable.
        identity = sha256(canonical([str(pack.school_id), str(pack.household_id),
            str(pack.academic_year_id), str(pack.application_id), pack.tax_year, variant,
            status, [str(member) for member in members], lines])).hexdigest().encode("ascii")
        extra = tuple(f"{line}: USD {Decimal(amount) / 100:.2f}".encode("ascii") for line, amount in lines)
        pdf = _fictional_pdf(f"JIREH FICTIONAL {pack.tax_year} {label}".encode("ascii"),
            extra_lines=(b"NOT A TAX RECORD", FILING_LABELS[status].encode("ascii"),
                         *extra, b"Fixture " + identity[:32], identity[32:]))
        return _FixtureForm(variant, uuid5(pack.application_id, "jireh:tax-income:form:" + variant),
                            field, members, lines[0][1], amount_format, pdf, lines)

    def return_lines(returned, payments):
        lines = (("1a", returned.line1a_cents), ("8", returned.line8_cents),
                 ("9", returned.line9_cents), ("10", returned.line10_cents),
                 ("11a", returned.line11a_cents))
        if payments is not None:
            lines += payment_return_lines(payments)
        return lines

    forms = []
    for index, unit in enumerate(pack.units, 1):
        prefix = f"unit-{index}"
        returned, schedule = unit.return_values, unit.schedule1
        current_lines = return_lines(returned, unit.payment_return)
        if unit.amendment is None:
            current_variant, current_label = "return", "Form 1040"
        else:
            amendment = unit.amendment
            # Preserve the original logical form identity and bytes, but make
            # it historical-only. A corrected return has a distinct identity.
            forms.append(make_form(f"{prefix}-return", "FORM_1040_SUPERSEDED", unit.member_ids,
                return_lines(amendment.original_return, amendment.original_payments),
                "Form 1040", unit.status))
            forms.append(make_form(f"{prefix}-amendment", "FORM_1040X", unit.member_ids,
                amendment_return_lines(amendment), "Form 1040-X bounded review", unit.status))
            current_variant, current_label = "corrected-return", "Form 1040 corrected supporting return"
        specs = (
            (current_variant, "FORM_1040_LINE_1A", current_lines, current_label),
            ("schedule-1", "SCHEDULE_1", (("3", schedule.line3_cents), ("5", schedule.line5_cents),
                ("10", schedule.line10_cents), ("26", schedule.line26_cents)), "Schedule 1"),
            ("schedule-c", "SCHEDULE_C", (("31", unit.schedule_c_net_cents),), "Schedule C"),
            ("schedule-e", "SCHEDULE_E", (("41", unit.schedule_e_pass_through_cents),), "Schedule E"),
        )
        for name, field, lines, label in specs:
            forms.append(make_form(f"{prefix}-{name}", field, unit.member_ids, lines, label, unit.status))
        for member_index, (member, wages) in enumerate(zip(unit.member_ids, unit.w2_box1_cents), 1):
            for employer, wage in enumerate(wages, 1):
                w2_lines = (("Box 1", wage),)
                if unit.w2_box2_cents is not None:
                    w2_lines += (("Box 2", unit.w2_box2_cents[member_index - 1][employer - 1]),)
                forms.append(make_form(f"{prefix}-w2-{member_index}-{employer}", "FORM_W2_BOX_1",
                    (member,), w2_lines, f"W-2 member {member_index} employer {employer}",
                    unit.status, "EXACT_CENTS"))
    # Exception fixtures contain no monetary values. They are scope-bound,
    # synthetic evidence of the review hold, never issued IRS records.
    for index, item in enumerate(pack.exceptions, 1):
        variant = f"filing-exception-{index}"
        identity = sha256(canonical([str(pack.school_id), str(pack.household_id),
            str(pack.academic_year_id), str(pack.application_id), pack.tax_year,
            variant, str(item.member_id), item.kind])).hexdigest().encode("ascii")
        pdf = _fictional_pdf(
            f"JIREH FICTIONAL {pack.tax_year} {FILING_EXCEPTION_LABELS[item.kind]}".encode("ascii"),
            extra_lines=(b"NOT A TAX RECORD", b"Income and filing obligation are not established",
                         b"Fixture " + identity[:32], identity[32:]))
        forms.append(_FixtureForm(variant, uuid5(pack.application_id, "jireh:tax-income:form:" + variant),
                                  item.kind, (item.member_id,), None, "NON_MONETARY", pdf))
    return tuple(forms)


def _forms(pack):
    if type(pack) is FictionalTaxIncomePack:
        return _income_forms(pack)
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


def require_durable_tax_document(app, category, data):
    """Require live admission and exact bytes at shared document entry points."""
    if category == CATEGORY and durable_scope_mode():
        if not any(data == form.data for form in _forms(_case_pack(app))):
            raise Http404("Tax document authorization not found.")


def configured_tax_wage_fixture_matches(data):
    """Extend only the existing disposable exact-fixture scanner allowlist."""
    if type(data) is not bytes:
        return False
    try:
        return any(data == form.data for form in _forms(_configured_pack()))
    except Http404:
        return False


def scoped_tax_wage_fixture_matches(app, answers, data, *, user=None):
    """Require the current saved declaration and exact case-owned fixture."""
    try:
        pack = _case_pack(app)
        _require_members(app, answers, pack, user=user)
        return type(data) is bytes and any(data == form.data for form in _forms(pack))
    except (Http404, TaxWageReconciliationError):
        return False


def restricted_tax_document_digests(app):
    """Identify the complete form inventory required for the configured draft."""
    if not restricted_profile_requested():
        return None
    try:
        pack = _case_pack(app)
    except Http404:
        if durable_scope_mode() and (
                SyntheticTaxPackAdmission.objects.filter(application_id=app.pk).exists()
                or FinancialDocument.objects.filter(application=app, category=CATEGORY,
                    state=FinancialDocument.STATE_ACTIVE).exists()):
            _deny("tax_wage_pack_unavailable")
        return None
    return sorted(sha256(form.data).hexdigest() for form in _forms(pack))


def _draft_forms(scope):
    """Resolve exact fixture forms under the same locks as questionnaire edits."""
    from .synthetic_questionnaire_storage import _decode_snapshot, _guard

    app = _authorized_draft(**scope, lock=True)
    pack = _case_pack(app)
    key = getattr(settings, "JIREH_SYNTHETIC_QUESTIONNAIRE_KEY", None)
    _guard(key)
    snapshot = SyntheticQuestionnaireDraft.objects.select_for_update().filter(application=app).first()
    if snapshot is None:
        _deny("tax_wage_member_review_required")
    answers, _ = _decode_snapshot(snapshot, app, key)
    _require_members(app, answers, pack, user=scope["user"])
    return app, _forms(pack)


@transaction.atomic
def restricted_tax_document_samples(**scope):
    """Return only fictional forms for the authenticated current draft."""
    from jireh.runtime.customer_family_sessions import nonprivileged_family_account

    if not restricted_profile_requested():
        raise Http404()
    _, forms = _draft_forms(scope)
    if not nonprivileged_family_account(scope["user"]):
        raise Http404()
    return {form.variant: form.data for form in forms}


@transaction.atomic
def upload_restricted_tax_document(*, request_key, data, **scope):
    """Admit exact case-owned bytes using the existing encrypted lifecycle."""
    from .synthetic_document_views import _backend

    if not restricted_profile_requested():
        raise Http404()
    app, forms = _draft_forms(scope)
    if type(data) is not bytes or not any(data == form.data for form in forms):
        _deny("tax_wage_document_unrecognized")
    if FinancialDocument.objects.filter(
        application=app, category=CATEGORY, state=FinancialDocument.STATE_ACTIVE,
        sha256=sha256(data).hexdigest(),
    ).exclude(request_key=request_key).exists():
        _deny("tax_wage_document_already_active")
    return create_synthetic_document(**scope, request_key=request_key, category=CATEGORY,
        data=data, policy=_POLICY, backend=_backend())


@transaction.atomic
def store_fictional_tax_wage_document(*, user, school_id, household_id, academic_year_id, variant):
    """Store one server-owned fixture for disposable rehearsal setup."""
    from .synthetic_document_views import _backend

    scope = dict(user=user, school_id=school_id, household_id=household_id,
                 academic_year_id=academic_year_id)
    app, forms = _draft_forms(scope)
    if type(variant) is not str:
        raise Http404()
    form = next((row for row in forms if row.variant == variant), None)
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
        admitted[form.logical_form_id] = AdmittedTaxWageForm(source, form.amount_cents, form.amount_format, form.lines)
    return tuple(admitted[form.logical_form_id] for form in forms)


def _review_case(*, user, school_id, academic_year_id, application_id, source_version):
    from .submitted_aid import (
        _actor, _case, _effective, _enabled, _key, _not_family, _policy, _policy_head,
    )

    if durable_scope_mode():
        if not financial_school_allowed(school_id, academic_year_id):
            raise Http404()
    else:
        _configured_pack()
    _enabled()
    _, reviewer, grant = _actor(user, school_id, PERMISSIONS["assess"])
    app, original = _case(school_id, academic_year_id, application_id)
    _not_family(reviewer, original)
    pack = _case_pack(app)
    if type(pack) is FictionalTaxIncomePack and any(unit.amendment_pending for unit in pack.units):
        _deny("tax_amendment_review_required")
    state = _effective(original, _key())
    # Only the current approved source may be reviewed. None is reserved for
    # server-selected current-version routes, never a browser-supplied version.
    if source_version is None:
        source_version = state["version"]
    if (type(source_version) is not int or source_version < 1
            or source_version != state["version"] or state["withdrawn"]):
        _deny("tax_wage_source_changed")
    proposal, decision = state["source_proposal"], state["decision"]
    if source_version == 1:
        if proposal is not None or decision is not None:
            _deny("tax_wage_source_changed")
    elif (proposal is None or decision is None or decision.applied_version != source_version
            or decision.submission_id != original.pk or decision.outcome != "APPROVED"
            or decision.request.purpose != "CORRECTION_REQUEST"
            or decision.request.submission_id != original.pk
            or decision.request.withdrawn_at is not None
            or decision.request.proposal_id != proposal.pk
            or proposal.submission_id != original.pk or proposal.base_version != source_version - 1
            or decision.request.base_version != proposal.base_version
            or not compare_digest(decision.request.review_digest, proposal.review_digest)
            or decision.request.actor_user_id == reviewer.pk):
        _deny("tax_wage_source_changed")
    _require_members(app, state["answers"], pack, user=reviewer)
    head = _policy_head(school_id, academic_year_id)
    if head is None or head.plan_id != original.plan_id:
        _deny("tax_wage_policy_required")
    policy = _policy(head.pk, school_id, academic_year_id)
    # Tax year is the fixed fixture period, not the questionnaire's reporting
    # year. No current-income or policy-eligibility inference is made here.
    if source_version == 1:
        # Preserve the existing original-source receipt identity byte-for-byte.
        source_sha = sha256(canonical([original.review_digest,
            sha256(bytes(original.questionnaire_ciphertext)).hexdigest(),
            sha256(bytes(original.evidence_ciphertext)).hexdigest()])).hexdigest()
    else:
        source_sha = sha256(canonical(["fictional-tax-wage-corrected-source-v1",
            str(original.pk), source_version, str(decision.pk), str(proposal.pk), proposal.review_digest,
            sha256(bytes(proposal.answers_ciphertext)).hexdigest(),
            sha256(bytes(proposal.evidence_ciphertext)).hexdigest()])).hexdigest()
    scope = TaxWageScope(school_id, app.household_id, academic_year_id, app.pk, original.pk,
                         source_version, source_sha, policy.policy_sha256, TAX_YEAR, pack.filing_member_ids)
    forms = _admit_documents(app, state, pack, scope)
    # The immutable staff transition journal also covers status-only updates
    # which leave the grant's updated_at unchanged. School/authority locks
    # acquired above serialize this read with grant revocation.
    from jireh.schools.models import GrantTransitionEvent

    latest = GrantTransitionEvent.objects.filter(school_id=school_id,
        grant_kind=GrantTransitionEvent.KIND_STAFF, grant_id=grant.pk).aggregate(
            latest=Max("created_at"))["latest"]
    grant_epoch = max(grant.updated_at, latest) if latest is not None else grant.updated_at
    digest = sha256(canonical(["fictional-tax-wage-case-v1", str(original.pk), source_version,
        source_sha, str(policy.pk), policy.revision, policy.policy_sha256,
        reviewer.pk, str(grant.pk), grant_epoch.isoformat(),
        [[str(form.source.logical_form_id), str(form.source.document_id), form.source.document_revision,
          form.source.document_sha256, form.source.field, [str(member) for member in form.source.member_ids],
          form.amount_cents, form.amount_format] for form in forms]])).hexdigest()
    units, exceptions = (), ()
    if type(pack) is FictionalTaxIncomePack:
        units = tuple((unit.status, unit.member_ids) for unit in pack.units)
        exceptions = pack.exceptions
        digest = sha256(canonical(["fictional-tax-income-case-v1", TAX_YEAR, digest,
            [[status, [str(member) for member in members]] for status, members in units]])).hexdigest()
        if exceptions:
            digest = sha256(canonical(["fictional-tax-filing-exception-v1", digest,
                [[str(item.member_id), item.kind] for item in exceptions]])).hexdigest()
    if durable_scope_mode():
        digest = sha256(canonical(["durable-tax-pack-v1", digest, sha256(_pack_plain(pack)).hexdigest()])).hexdigest()
    return SubmittedTaxWageCase(scope, digest, forms, units, exceptions, grant_epoch), reviewer, grant, policy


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


def _compare_wages(scope, forms, reviewer, grant, at):
    sources = tuple(replace(form.source, scope=scope) for form in forms)
    reviews = tuple(ReviewedTaxWage(source, form.amount_cents, form.amount_format,
                                   reviewer.pk, grant.pk, at, "DOCUMENT_REVIEWED")
                    for source, form in zip(sources, forms))
    wage_members = {source.member_ids[0] for source in sources if source.field == "FORM_W2_BOX_1"}
    return reconcile_tax_wages(scope=scope, expected_sources=sources,
        reviews=reviews, inventory_complete=True, ordinary_line1a_applicable=True,
        reviewed_no_w2_member_ids=tuple(member for member in scope.filing_member_ids if member not in wage_members),
        current_reviewers=((reviewer.pk, grant.pk),), earliest_review_at=at, at=at)


def _compare_case(case, reviewer, grant, at):
    if case.exceptions:
        # No tax-return or wage comparison is asserted for a held household.
        # A missing source is not a zero amount, including in mixed filer cases.
        return TaxIncomeComparison("HELD", ())
    if not case.units:
        return _compare_wages(case.scope, case.forms, reviewer, grant, at)

    results = []
    for status, members in case.units:
        member_set = set(members)
        forms = tuple(form for form in case.forms if set(form.source.member_ids) <= member_set)
        wage_forms = tuple(form for form in forms if form.source.field in ("FORM_W2_BOX_1", "FORM_1040_LINE_1A"))
        wages = _compare_wages(replace(case.scope, filing_member_ids=members), wage_forms, reviewer, grant, at)
        lines = {form.source.field: dict(form.lines) for form in forms if form.source.field != "FORM_W2_BOX_1"}
        returned = lines["FORM_1040_LINE_1A"]
        comparisons = income_line_comparisons(wages, returned,
            lines["SCHEDULE_1"], lines["SCHEDULE_C"]["31"], lines["SCHEDULE_E"]["41"])
        if "24" in returned:
            withheld = sum(dict(form.lines)["Box 2"] for form in wage_forms
                           if form.source.field == "FORM_W2_BOX_1")
            comparisons += payment_line_comparisons(withheld, returned)
        if "FORM_1040X" in lines:
            comparisons += amendment_line_comparisons(
                lines["FORM_1040_SUPERSEDED"], lines["FORM_1040X"], returned)
        results.append(FilingUnitComparison(status, wages.w2_box1_total_cents, comparisons))
    matched = all(line.matches for unit in results for line in unit.lines)
    return TaxIncomeComparison("MATCH" if matched else "DISCREPANCY", tuple(results))


@transaction.atomic
def read_submitted_tax_document(*, document_id, **scope):
    case, _, _, _ = _review_case(**scope)
    admitted = next((form.source for form in case.forms if form.source.document_id == document_id), None)
    if admitted is None:
        raise Http404()
    # Re-read only the exact scoped document authenticated by _review_case.
    # Durable admissions deliberately have no startup fixture pack.
    from .synthetic_document_views import PrivateDocumentStorageError, _backend

    stored = FinancialDocument.objects.select_for_update().filter(
        pk=admitted.document_id, application_id=case.scope.application_id,
        school_id=case.scope.school_id, household_id=case.scope.household_id,
        state=FinancialDocument.STATE_ACTIVE, category=CATEGORY,
        version=admitted.document_revision, sha256=admitted.document_sha256,
        detected_media_type="application/pdf").first()
    if stored is None:
        _deny("tax_wage_document_integrity_failed")
    try:
        return _verified_document_content(_backend(), stored.object_key, stored.byte_count, stored.sha256)
    except (DocumentLifecycleError, PrivateDocumentStorageError, OSError):
        _deny("tax_wage_document_integrity_failed")


@transaction.atomic
def compare_submitted_tax_wages(*, expected_review_digest, confirmed, **scope):
    """Explicitly confirm and compare the exact current case, without writing an approval."""
    case, reviewer, grant, _ = _review_case(**scope)
    _require_confirmation(case, expected_review_digest, confirmed)
    return _compare_case(case, reviewer, grant, timezone.now())
