"""Transactional private contributor storage for disposable acceptance only."""
from dataclasses import replace
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.http import Http404
from django.utils import timezone

from jireh.runtime.customer_contributor_sessions import (
    _session_binding, require_contributor_fixture_access,
)
from .contributor_financial_evidence import (
    ContributorEvidenceBinding, ContributorEvidenceError,
    open_contributor_evidence, seal_contributor_evidence,
)
from .detailed_financial_profile import GROUPS
from .models import AidApplication, SyntheticContributorEvidence, SyntheticQuestionnaireDraft
from .synthetic_questionnaire_storage import _decode_snapshot, _resolve_policy_reference

_MAX_REVISION = 2147483647


def _context(user, grant_id, *, allow_restricted=False):
    # The outer transaction retains the school, actor and application locks
    # acquired by the existing independent contributor authorization.
    grant = require_contributor_fixture_access(user, grant_id=grant_id, allow_restricted=allow_restricted)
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


@transaction.atomic
def read_private_contributor_evidence(*, user, grant_id):
    _, binding, key, _ = _context(user, grant_id)
    row = SyntheticContributorEvidence.objects.filter(grant_id=grant_id).order_by("-revision").first()
    if row is None:
        return {"revision": 0, "profile": None}
    return {"revision": row.revision, "profile": _read(row, binding, key)["profile"]}


@transaction.atomic
def save_private_contributor_evidence(*, user, grant_id, action_id, expected_revision, profile,
                                      use_affirmed, use_version, accuracy_affirmed, accuracy_version,
                                      exclusively_attributable):
    app, binding, key, policy = _context(user, grant_id)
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
    latest = SyntheticContributorEvidence.objects.filter(grant_id=grant_id).order_by("-revision").first()
    if latest is not None:
        _read(latest, binding, key)
    prior = SyntheticContributorEvidence.objects.filter(action_id=action_id).first()
    if prior is not None:
        if (prior.application_id != app.pk or prior.grant_id != grant_id or prior.revision != exact.evidence_revision
                or _read(prior, binding, key)["profile"] != profile):
            raise ContributorEvidenceError("contributor_action_conflict")
        return {"revision": prior.revision, "profile": profile}
    if expected_revision != (latest.revision if latest else 0):
        raise ContributorEvidenceError("contributor_revision_changed")
    row = SyntheticContributorEvidence(**_row_fields(exact), action_id=action_id, ciphertext=ciphertext)
    row._append()
    return {"revision": row.revision, "profile": profile}
