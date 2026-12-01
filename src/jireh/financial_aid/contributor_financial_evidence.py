"""Private fictional contributor evidence; no storage, access or assessment authority.

The calling service must obtain this binding from revalidated server-side
admission and a pinned school policy, never from a submitted form. Shared or
unattributed amounts remain for separate school review; nothing is aggregated.
"""
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
import json
from os import urandom
from re import fullmatch
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .detailed_financial_profile import validate_detailed_profile
from .questionnaire_validation import QuestionnaireValidationError
from .submission_contract import (
    ACCURACY_SHA256, ACCURACY_VERSION, USE_CONSENT_SHA256, USE_CONSENT_VERSION,
)

_SCHEMA = "synthetic-private-contributor-evidence-v1"
_MAX_PLAINTEXT = 32768


class ContributorEvidenceError(ValueError):
    """Stable errors without applicant answers or identities."""


@dataclass(frozen=True, slots=True, repr=False)
class ContributorEvidenceBinding:
    grant_id: UUID
    application_id: UUID
    school_id: UUID
    household_id: UUID
    academic_year_id: UUID
    member_id: UUID
    actor_user_id: int
    questionnaire_revision: int
    evidence_revision: int
    grant_sha256: str
    policy_sha256: str
    reporting_year: int
    balance_date: str


def _invalid():
    raise ContributorEvidenceError("contributor_evidence_invalid")


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def _aad(binding, key):
    if type(binding) is not ContributorEvidenceBinding or type(key) is not bytes or len(key) != 32:
        _invalid()
    values = asdict(binding)
    for name in ("grant_id", "application_id", "school_id", "household_id", "academic_year_id", "member_id"):
        value = values[name]
        if type(value) is not UUID or value.int == 0:
            _invalid()
        values[name] = str(value)
    for name in ("actor_user_id", "questionnaire_revision", "evidence_revision"):
        if type(values[name]) is not int or values[name] < 1:
            _invalid()
    for name in ("grant_sha256", "policy_sha256"):
        if type(values[name]) is not str or not fullmatch(r"[0-9a-f]{64}", values[name]):
            _invalid()
    if type(binding.reporting_year) is not int or not 1900 <= binding.reporting_year <= 9998:
        _invalid()
    try:
        if type(binding.balance_date) is not str or date.fromisoformat(binding.balance_date).isoformat() != binding.balance_date:
            _invalid()
    except ValueError:
        _invalid()
    return _canonical([_SCHEMA, values])


def _validate_profile(profile, binding):
    if type(profile) is not dict or set(profile) - {"version", "reporting_year", "income", "assets", "debts"}:
        _invalid()
    try:
        validate_detailed_profile(profile, reporting_year=binding.reporting_year)
    except QuestionnaireValidationError:
        _invalid()
    for group in ("assets", "debts"):
        if "balance_date" in profile.get(group, {}) and profile[group]["balance_date"] != binding.balance_date:
            _invalid()


def _timestamp(value):
    if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
        _invalid()
    return value.astimezone(timezone.utc).isoformat()


def seal_contributor_evidence(*, binding, key, profile, observed_at, use_affirmed, use_version,
                              accuracy_affirmed, accuracy_version, exclusively_attributable):
    """Encrypt a private, version-bound fictional disclosure with fresh affirmations.

    The attestation asserts attribution; it is not proof that an amount is
    unique, verified, complete, or eligible for aggregation.
    """
    aad = _aad(binding, key)
    _validate_profile(profile, binding)
    if (use_affirmed is not True or accuracy_affirmed is not True or exclusively_attributable is not True
            or use_version != USE_CONSENT_VERSION or accuracy_version != ACCURACY_VERSION):
        raise ContributorEvidenceError("contributor_affirmation_required")
    plain = _canonical({"schema": _SCHEMA, "profile": profile, "observed_at": _timestamp(observed_at),
                        "use_version": USE_CONSENT_VERSION, "use_sha256": USE_CONSENT_SHA256,
                        "accuracy_version": ACCURACY_VERSION, "accuracy_sha256": ACCURACY_SHA256,
                        "exclusively_attributable": True})
    if len(plain) > _MAX_PLAINTEXT:
        _invalid()
    nonce = urandom(12)
    return nonce + AESGCM(key).encrypt(nonce, plain, aad)


def open_contributor_evidence(*, binding, key, ciphertext):
    """Decode only after the caller independently authorizes this exact binding."""
    aad = _aad(binding, key)
    if type(ciphertext) is not bytes or not 28 < len(ciphertext) <= _MAX_PLAINTEXT + 28:
        _invalid()
    try:
        plain = AESGCM(key).decrypt(ciphertext[:12], ciphertext[12:], aad)
        payload = json.loads(plain)
        if (type(payload) is not dict or set(payload) != {"schema", "profile", "observed_at", "use_version",
                "use_sha256", "accuracy_version", "accuracy_sha256", "exclusively_attributable"}
                or _canonical(payload) != plain or payload["schema"] != _SCHEMA
                or payload["use_version"] != USE_CONSENT_VERSION or payload["use_sha256"] != USE_CONSENT_SHA256
                or payload["accuracy_version"] != ACCURACY_VERSION or payload["accuracy_sha256"] != ACCURACY_SHA256
                or payload["exclusively_attributable"] is not True
                or _timestamp(datetime.fromisoformat(payload["observed_at"])) != payload["observed_at"]):
            _invalid()
    except (InvalidTag, ValueError, TypeError, OverflowError, RecursionError):
        _invalid()
    _validate_profile(payload["profile"], binding)
    return payload
