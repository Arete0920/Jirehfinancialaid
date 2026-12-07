"""Transactional private contributor storage for disposable acceptance only."""
from dataclasses import replace
from datetime import date
from re import fullmatch
from uuid import UUID

from django.conf import settings
from django.db import IntegrityError, transaction
from django.http import Http404
from django.utils import timezone

from jireh.runtime.customer_contributor_sessions import (
    _session_binding, require_contributor_collection_access, require_contributor_fixture_access,
)
from .contributor_financial_evidence import (
    ContributorEvidenceBinding, ContributorEvidenceError,
    open_contributor_evidence, seal_contributor_evidence,
)
from .detailed_financial_profile import GROUPS
from .models import AidApplication, SyntheticContributorEvidence, SyntheticQuestionnaireDraft
from .synthetic_final_submission import _restricted_client
from .synthetic_questionnaire_storage import _decode_snapshot, _resolve_policy_reference

_MAX_REVISION = 2147483647


def _context(user, grant_id, *, allow_restricted=False):
    # The outer transaction retains the school, actor and application locks
    # acquired by the existing independent contributor authorization.
    grant = require_contributor_fixture_access(user, grant_id=grant_id, allow_restricted=allow_restricted)
    return _bound_context(user, grant)


def _bound_context(user, grant):
    app = AidApplication.objects.get(pk=grant.application_id)
    snapshot = SyntheticQuestionnaireDraft.objects.get(application=app, revision=grant.questionnaire_revision)
    key = settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY
    _, pinned = _decode_snapshot(snapshot, app, key)
    policy = _resolve_policy_reference(pinned.revision_id, pinned.revision_sha256, app, pinned.member_ids)
    binding = ContributorEvidenceBinding(grant.grant_id, app.pk, app.school_id, app.household_id,
        app.academic_year_id, grant.member_id, user.pk, snapshot.revision, 1,
        _session_binding(grant)["binding"], pinned.revision_sha256, policy.reporting_year, policy.balance_date)
    return app, binding, key, policy


def _row_fields(binding):
    return dict(application_id=binding.application_id, actor_user_id=binding.actor_user_id,
        grant_id=binding.grant_id, member_id=binding.member_id, questionnaire_revision=binding.questionnaire_revision,
        revision=binding.evidence_revision, grant_sha256=binding.grant_sha256, policy_sha256=binding.policy_sha256,
        reporting_year=binding.reporting_year, balance_date=binding.balance_date)


def _read(row, binding, key):
    exact = replace(binding, evidence_revision=row.revision)
    if any(getattr(row, field) != value for field, value in _row_fields(exact).items()):
        raise Http404()
    return open_contributor_evidence(binding=exact, key=key, ciphertext=bytes(row.ciphertext))


_COLLECTION_FIELDS = frozenset({"id", "application_id", "actor_user_id", "grant_id", "member_id",
    "action_id", "questionnaire_revision", "revision", "grant_sha256", "policy_sha256",
    "reporting_year", "balance_date", "ciphertext_hex"})


def _collection_scope(binding, grant):
    return dict(actor_id=binding.actor_user_id, application_id=binding.application_id,
                grant_id=binding.grant_id, member_id=binding.member_id,
                questionnaire_revision=binding.questionnaire_revision, grant_sha256=binding.grant_sha256,
                policy_sha256=binding.policy_sha256, reporting_year=binding.reporting_year,
                balance_date=binding.balance_date, expires_at=grant.expires_at)


def _decode_collection_row(values, binding, key):
    if values is None:
        return None
    if type(values) is not dict or set(values) != _COLLECTION_FIELDS:
        raise ContributorEvidenceError("contributor_evidence_unavailable")
    data = values.copy()
    try:
        for field in ("id", "application_id", "grant_id", "member_id", "action_id"):
            raw = data[field]
            if type(raw) is not str:
                raise ValueError()
            value = UUID(raw)
            if not value.int or str(value) != raw:
                raise ValueError()
            data[field] = value
        for field in ("actor_user_id", "questionnaire_revision", "revision", "reporting_year"):
            if type(data[field]) is not int or not 0 < data[field] <= _MAX_REVISION:
                raise ValueError()
        for field in ("grant_sha256", "policy_sha256"):
            if type(data[field]) is not str or not fullmatch(r"[0-9a-f]{64}", data[field]):
                raise ValueError()
        if (type(data["balance_date"]) is not str
                or date.fromisoformat(data["balance_date"]).isoformat() != data["balance_date"]):
            raise ValueError()
        encoded = data.pop("ciphertext_hex")
        if (type(encoded) is not str or not 58 <= len(encoded) <= 65592 or len(encoded) % 2
                or not fullmatch(r"[0-9a-f]+", encoded)):
            raise ValueError()
        row = SyntheticContributorEvidence(**data, ciphertext=bytes.fromhex(encoded))
    except (ValueError, TypeError, OverflowError):
        raise ContributorEvidenceError("contributor_evidence_unavailable") from None
    _read(row, binding, key)
    return row


def _collection_rows(transitions, grant, binding, key, action_id=None):
    if transitions is None:
        latest = SyntheticContributorEvidence.objects.filter(grant_id=binding.grant_id).order_by("-revision").first()
        prior = SyntheticContributorEvidence.objects.filter(action_id=action_id).first() if action_id else None
        return latest, prior
    values = transitions.private_contributor_collect_read(**_collection_scope(binding, grant), action_id=action_id)
    if type(values) is not dict or set(values) != {"latest", "prior"}:
        raise ContributorEvidenceError("contributor_evidence_unavailable")
    latest, prior = (_decode_collection_row(values[name], binding, key) for name in ("latest", "prior"))
    if ((prior is not None and (latest is None or prior.action_id != action_id or prior.revision > latest.revision
            or (prior.revision == latest.revision and prior.pk != latest.pk)))
            or (latest is not None and latest.action_id == action_id and (prior is None or prior.pk != latest.pk))):
        raise ContributorEvidenceError("contributor_evidence_unavailable")
    return latest, prior


@transaction.atomic
def read_private_contributor_evidence(*, user, grant_id):
    grant = require_contributor_collection_access(user, grant_id=grant_id)
    _, binding, key, _ = _bound_context(user, grant)
    row, _ = _collection_rows(_restricted_client(), grant, binding, key)
    if row is None:
        return {"revision": 0, "profile": None}
    return {"revision": row.revision, "profile": _read(row, binding, key)["profile"]}


@transaction.atomic
def save_private_contributor_evidence(*, user, grant_id, action_id, expected_revision, profile,
                                      use_affirmed, use_version, accuracy_affirmed, accuracy_version,
                                      exclusively_attributable):
    grant = require_contributor_collection_access(user, grant_id=grant_id)
    app, binding, key, policy = _bound_context(user, grant)
    transitions = _restricted_client()
    if (type(action_id) is not UUID or not action_id.int or type(expected_revision) is not int
            or not 0 <= expected_revision < _MAX_REVISION):
        raise ContributorEvidenceError("contributor_action_invalid")
    exact = replace(binding, evidence_revision=expected_revision + 1)
    # Seal validates the typed profile and exact consent even on an action retry.
    ciphertext = seal_contributor_evidence(binding=exact, key=key, profile=profile,
        observed_at=timezone.now(), use_affirmed=use_affirmed, use_version=use_version,
        accuracy_affirmed=accuracy_affirmed, accuracy_version=accuracy_version,
        exclusively_attributable=exclusively_attributable)
    if any(not policy.min_cents <= value <= policy.max_cents
           for group in ("income", "assets", "debts") for field, value in profile.get(group, {}).items()
           if GROUPS[group][1][field][0] in ("money", "balance")):
        raise ContributorEvidenceError("contributor_policy_amount_invalid")
    latest, prior = _collection_rows(transitions, grant, binding, key, action_id)
    if latest is not None:
        _read(latest, binding, key)
    if prior is not None:
        if (prior.application_id != app.pk or prior.grant_id != grant_id or prior.revision != exact.evidence_revision
                or _read(prior, binding, key)["profile"] != profile):
            raise ContributorEvidenceError("contributor_action_conflict")
        return {"revision": prior.revision, "profile": profile}
    if expected_revision != (latest.revision if latest else 0):
        raise ContributorEvidenceError("contributor_revision_changed")
    row = SyntheticContributorEvidence(**_row_fields(exact), action_id=action_id, ciphertext=ciphertext)
    if transitions is None:
        row._append()
    else:
        row.full_clean(validate_unique=False, validate_constraints=False)
        try:
            with transaction.atomic():
                identity = transitions.private_contributor_collect_append(**_collection_scope(binding, grant),
                    action_id=action_id, evidence_id=row.pk, expected_revision=expected_revision, ciphertext=ciphertext)
                latest, saved = _collection_rows(transitions, grant, binding, key, action_id)
                if (identity != row.pk or saved is None or latest is None or latest.pk != row.pk
                        or saved.pk != row.pk or any(getattr(saved, field.attname) != getattr(row, field.attname)
                            for field in row._meta.concrete_fields if field.name not in {"created_at", "updated_at"})
                        or _read(saved, binding, key)["profile"] != profile):
                    raise ContributorEvidenceError("contributor_evidence_unavailable")
        except IntegrityError:
            raise ContributorEvidenceError("contributor_action_conflict") from None
    return {"revision": row.revision, "profile": profile}
