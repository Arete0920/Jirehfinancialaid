"""Pure synthetic appeal-intake binding; no authorization or persistence.

A transactional adapter MUST derive the current eligible communicated decision,
active family grant, complete original document digest inventory and ordered
admissions from authenticated records. An admission is a projection of a
verified, scanned document and a substantive-new-facts review under approved
policy, never a client assertion or a content hash alone. This contract supports
new documents only; alternative declarations and deadlines require policy.
The adapter must serialize one active appeal per decision and enforce exact
retry, immutable submission, and independent outcome review. No money is posted.
"""
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from re import fullmatch
from uuid import UUID

from .award_response_contract import Authority, AwardResponseError, DecisionEvidence, Role


class AppealIntakeError(ValueError):
    """Stable error codes without identifiers or private financial content."""


def _fail(code):
    raise AppealIntakeError("appeal_intake_" + code)


def _uuid(value):
    if type(value) is not UUID or not value.int:
        _fail("identifier_invalid")


def _digest(value):
    if type(value) is not str or fullmatch(r"[0-9a-f]{64}", value) is None:
        _fail("digest_invalid")


@dataclass(frozen=True, slots=True, repr=False)
class CommunicatedDecision:
    """Adapter-verified notice for an exact decision, including a zero award."""
    decision: DecisionEvidence
    communication_id: UUID
    notice_sha256: str

    def validate(self):
        if type(self.decision) is not DecisionEvidence:
            _fail("decision_invalid")
        self.decision.validate()
        _uuid(self.communication_id)
        _digest(self.notice_sha256)


@dataclass(frozen=True, slots=True, repr=False)
class DocumentReference:
    document_id: UUID
    version: int
    content_sha256: str

    def validate(self):
        _uuid(self.document_id)
        if type(self.version) is not int or not 1 <= self.version < (1 << 63):
            _fail("document_version_invalid")
        _digest(self.content_sha256)


@dataclass(frozen=True, slots=True, repr=False)
class AdmittedSupplement:
    """Trusted adapter projection of a scoped, substantively new document.

    review_sha256 identifies an authenticated substantive-evidence review.
    authorized_for identifies the current submitting grant, not necessarily
    the original uploader. This type is never an upload or review API.
    """
    appeal_id: UUID
    target: CommunicatedDecision
    authorized_for: Authority
    document: DocumentReference
    review_sha256: str


@dataclass(frozen=True, slots=True, repr=False)
class AppealIntake:
    appeal_id: UUID
    action_id: UUID
    target: CommunicatedDecision
    authority: Authority
    rationale: str
    documents: tuple[DocumentReference, ...]
    confirmed: bool


@dataclass(frozen=True, slots=True, repr=False)
class IntakeBinding:
    """Deterministic candidate binding, NOT an accepted submission receipt."""
    appeal_id: UUID
    action_id: UUID
    intake_sha256: str


def validate_appeal_intake(*, intake, current_target, current_authority, admitted, original_document_digests):
    """Bind explicit confirmation to the exact trusted evidence and scope."""
    if (type(intake) is not AppealIntake or type(intake.target) is not CommunicatedDecision
            or type(intake.authority) is not Authority):
        _fail("request_invalid")
    _uuid(intake.appeal_id)
    _uuid(intake.action_id)
    try:
        intake.target.validate()
        intake.authority.validate()
    except AwardResponseError:
        _fail("authority_or_decision_invalid")
    if type(current_target) is not CommunicatedDecision or intake.target != current_target:
        _fail("communicated_decision_unavailable")
    if (type(current_authority) is not Authority or intake.authority != current_authority
            or intake.authority.role is not Role.FAMILY
            or intake.authority.scope != intake.target.decision.scope
            or intake.authority.actor_id == intake.target.decision.actor_id):
        _fail("family_authority_invalid")
    if intake.confirmed is not True or type(intake.rationale) is not str or not intake.rationale.strip():
        _fail("rationale_and_confirmation_required")
    try:
        rationale_sha256 = sha256(intake.rationale.encode("utf-8")).hexdigest()
    except UnicodeError:
        _fail("rationale_invalid")
    if type(original_document_digests) is not frozenset:
        _fail("original_evidence_unavailable")
    for digest in original_document_digests:
        _digest(digest)
    if (type(intake.documents) is not tuple or not intake.documents
            or type(admitted) is not tuple or len(admitted) != len(intake.documents)):
        _fail("supplemental_evidence_required")
    ids, digests = set(), set()
    for reference, proof in zip(intake.documents, admitted, strict=True):
        if type(reference) is not DocumentReference:
            _fail("document_invalid")
        reference.validate()
        if (type(proof) is not AdmittedSupplement or proof.appeal_id != intake.appeal_id
                or proof.target != intake.target or proof.authorized_for != intake.authority
                or proof.document != reference):
            _fail("supplemental_evidence_not_admitted")
        _digest(proof.review_sha256)
        if (reference.document_id in ids or reference.content_sha256 in digests
                or reference.content_sha256 in original_document_digests):
            _fail("supplemental_evidence_not_new")
        ids.add(reference.document_id)
        digests.add(reference.content_sha256)
    payload = {"schema": "synthetic-appeal-intake-v1", "appeal_id": intake.appeal_id,
               "action_id": intake.action_id, "target": asdict(intake.target),
               "authority": asdict(intake.authority), "rationale_sha256": rationale_sha256,
               "confirmed": True, "documents": [asdict(item.document) | {"review_sha256": item.review_sha256}
                                                  for item in admitted],
               "original_document_digests": sorted(original_document_digests)}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                         default=str, allow_nan=False).encode("utf-8")
    return IntakeBinding(intake.appeal_id, intake.action_id, sha256(encoded).hexdigest())
