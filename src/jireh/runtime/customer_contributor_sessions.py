"""Independent contributor session boundary for pre-authorized disposable fixtures.

A registered declaration is not an account grant. This acceptance module
exposes scoped admission for fictional evidence; it does not issue
invitations, disclose household evidence, or authorize live use.
"""
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import F
from django.http import Http404, JsonResponse
from django.middleware.csrf import get_token
from django.utils import timezone
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from jireh.financial_aid.models import (
    AidApplication, SyntheticContributorEvidence, SyntheticContributorGrant, SyntheticQuestionnaireDraft,
)
from jireh.financial_aid.questionnaire_validation import QuestionnaireValidationError
from jireh.financial_aid.submitted_aid import SubmittedAidError
from jireh.financial_aid.synthetic_questionnaire_storage import (
    _decode_snapshot, _require_bound_policy, _resolve_policy_reference,
)
from jireh.schools.models import HouseholdAccess, School
from jireh.schools.session_views import authenticate_session, end_session
from .customer_director_sessions import DIRECTOR_SESSION_KEY
from .customer_family_sessions import FAMILY_SESSION_KEY, nonprivileged_family_account
from .customer_financial_policy import (
    durable_scope_mode, financial_profile_available, financial_scope_allowed, live_durable_scope_records,
)
from .customer_onboarding import ONBOARDING_SESSION_KEY
from .restricted_admission import restricted_profile_requested

CONTRIBUTOR_SESSION_KEY = "jireh_customer_contributor_session"


@dataclass(frozen=True, slots=True, repr=False)
class ContributorFixtureGrant:
    grant_id: UUID
    user_id: int
    school_id: UUID
    household_id: UUID
    academic_year_id: UUID
    application_id: UUID
    member_id: UUID
    questionnaire_revision: int
    expires_at: datetime


def _configured_grants():
    grants = getattr(settings, "JIREH_SYNTHETIC_CONTRIBUTOR_GRANTS", ())
    if type(grants) is not tuple or len(grants) > 100:
        raise Http404()
    for grant in grants:
        if (type(grant) is not ContributorFixtureGrant
                or any(type(value) is not UUID or not value.int for value in (
                    grant.grant_id, grant.school_id, grant.household_id, grant.academic_year_id,
                    grant.application_id, grant.member_id))
                or type(grant.user_id) is not int or grant.user_id <= 0
                or type(grant.questionnaire_revision) is not int or grant.questionnaire_revision <= 0
                or type(grant.expires_at) is not datetime or timezone.is_naive(grant.expires_at)):
            raise Http404()
    if (len({grant.grant_id for grant in grants}) != len(grants)
            or len({(grant.application_id, grant.member_id) for grant in grants}) != len(grants)
            or len({(grant.application_id, grant.user_id) for grant in grants}) != len(grants)):
        raise Http404()
    return grants


def contributor_profile_enabled():
    return (financial_profile_available()
            and getattr(settings, "JIREH_SYNTHETIC_DETAILED_POLICY_ACCEPTANCE", False) is True
            and (durable_scope_mode()
                 or getattr(settings, "JIREH_SYNTHETIC_CONTRIBUTOR_ACCEPTANCE", False) is True))


def _durable_grant_rows():
    return SyntheticContributorGrant.objects.filter(
        scope_id__in=live_durable_scope_records().values("pk"),
        application__school_id=F("scope__school_id"),
        application__household_id=F("scope__household_id"),
        application__academic_year_id=F("scope__academic_year_id"),
    )


def _durable_grant(row):
    grant = ContributorFixtureGrant(row.pk, row.user_id, row.application.school_id,
        row.application.household_id, row.application.academic_year_id, row.application_id,
        row.member_id, row.questionnaire_revision, row.expires_at.astimezone(UTC))
    if row.binding_sha256 != _session_binding(grant)["binding"]:
        raise Http404()
    return grant


def _durable_grant_for_actor(user_id, grant_id):
    row = _durable_grant_rows().filter(pk=grant_id, user_id=user_id,
        revoked_at__isnull=True, expires_at__gt=timezone.now()).select_related("application").first()
    if row is None:
        raise Http404()
    return _durable_grant(row)


def contributor_grants_for_case(app):
    if not durable_scope_mode():
        return tuple(item for item in _configured_grants() if item.application_id == app.pk)
    history = SyntheticContributorGrant.objects.filter(application_id=app.pk)
    required = set(history.order_by("member_id").values_list("member_id", flat=True).distinct()[:101])
    if not required:
        return ()
    revision = SyntheticQuestionnaireDraft.objects.filter(application=app).values_list("revision", flat=True).first()
    rows = tuple(_durable_grant_rows().filter(application_id=app.pk, questionnaire_revision=revision,
        revoked_at__isnull=True, expires_at__gt=timezone.now()).select_related("application").order_by("pk")[:101])
    if len(required) > 100 or len(rows) != len(required) or {row.member_id for row in rows} != required:
        raise Http404()
    return tuple(_durable_grant(row) for row in rows)


def _registry(*, allow_restricted=False):
    if (restricted_profile_requested() and not allow_restricted) or not contributor_profile_enabled():
        raise Http404()
    # Durable authorization is resolved by exact actor and application, never
    # by materializing a global contributor registry.
    return () if durable_scope_mode() else _configured_grants()


def _collection_registry():
    """Review-only restricted manifests do not authorize collection."""
    if (restricted_profile_requested() and not durable_scope_mode()
            and getattr(settings, "JIREH_SYNTHETIC_CONTRIBUTOR_COLLECTION_ACCEPTANCE", False) is not True):
        raise Http404()
    return _registry(allow_restricted=True)


def require_contributor_collection_access(user, *, grant_id):
    _collection_registry()
    return require_contributor_fixture_access(user, grant_id=grant_id, allow_restricted=True)


def _session_binding(grant):
    values = (grant.grant_id, grant.user_id, grant.school_id, grant.household_id,
              grant.academic_year_id, grant.application_id, grant.member_id,
              grant.questionnaire_revision, grant.expires_at.isoformat())
    digest = sha256("|".join(map(str, values)).encode("ascii")).hexdigest()
    return {"grant_id": str(grant.grant_id), "binding": digest}


@transaction.atomic
def contributor_reconciliation_status(draft, *, user=None):
    """Return a reason-free hold and opaque review binding, never private data."""
    restricted = restricted_profile_requested()
    if restricted and (not getattr(user, "is_authenticated", False)
            or not financial_scope_allowed(draft.school_id, draft.household_id, draft.academic_year_id)):
        return True, None
    try:
        grants = contributor_grants_for_case(draft)
    except Http404:
        return True, None
    configured = bool(grants)
    if restricted:
        from .restricted_transition_client import private_contributor_hold
        observed = private_contributor_hold(actor_id=user.pk, application_id=draft.pk)
    else:
        observed = SyntheticContributorEvidence.objects.filter(application=draft).exists()
    if not configured and not observed:
        return False, None
    if not configured or not financial_scope_allowed(draft.school_id, draft.household_id, draft.academic_year_id):
        return True, None
    from jireh.financial_aid.contributor_evidence_review import _current_reconciliation_digest
    proof = _current_reconciliation_digest(draft, user=user)
    return proof is None, proof


def independent_contributor_review_required(draft, *, user=None):
    return contributor_reconciliation_status(draft, user=user)[0]


@transaction.atomic
def require_contributor_fixture_access(user, *, grant_id, allow_restricted=False):
    """Authorize one pre-registered identity and exact encrypted draft revision.

    Return only the trusted grant, not the decrypted household or any amount.
    Removing a registry entry, expiration, revision change or role change
    denies the next action; no declaration or shared student can grant access.
    """
    if not getattr(user, "is_authenticated", False):
        raise PermissionDenied()
    grants = _registry(allow_restricted=allow_restricted)
    grant = (_durable_grant_for_actor(user.pk, grant_id) if durable_scope_mode()
             else next((row for row in grants if row.grant_id == grant_id and row.user_id == user.pk), None))
    if (grant is None or grant.expires_at <= timezone.now()
            or not financial_scope_allowed(grant.school_id, grant.household_id, grant.academic_year_id)):
        raise Http404()
    if not School.objects.select_for_update().filter(pk=grant.school_id, is_active=True).exists():
        raise Http404()
    if durable_scope_mode() and _durable_grant_for_actor(user.pk, grant_id) != grant:
        raise Http404()
    current = get_user_model().objects.select_for_update().filter(pk=grant.user_id, is_active=True).first()
    if (current is None or not nonprivileged_family_account(current)
            or HouseholdAccess.objects.filter(user=current, household_id=grant.household_id,
                                              is_active=True).exists()):
        raise Http404()
    app = AidApplication.objects.select_for_update(of=("self",)).filter(
        pk=grant.application_id, school_id=grant.school_id,
        household_id=grant.household_id, academic_year_id=grant.academic_year_id,
        household__school_id=grant.school_id, household__is_active=True,
        academic_year__school_id=grant.school_id, status=AidApplication.STATUS_DRAFT,
    ).first()
    if app is None:
        raise Http404()
    snapshot = SyntheticQuestionnaireDraft.objects.filter(
        application=app, revision=grant.questionnaire_revision).first()
    if snapshot is None:
        raise Http404()
    try:
        answers, binding = _decode_snapshot(snapshot, app, settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
        if (binding is None or binding.revision_id is None or not binding.member_ids
                or "financial_profile" not in answers):
            raise Http404()
        policy = _resolve_policy_reference(binding.revision_id, binding.revision_sha256, app, binding.member_ids)
        _require_bound_policy(binding, policy)
        if policy.detailed_treatment_sha256 is None:
            raise Http404()
        member = next((row for row in answers["household"]["members"]
                       if row["member_id"] == str(grant.member_id)), None)
        if (member is None or member["role"] not in ("ADULT", "CONTRIBUTOR")
                or member["financial_contributor"] is not True or member["student_link_id"] is not None):
            raise Http404()
    except (QuestionnaireValidationError, SubmittedAidError, KeyError):
        raise Http404() from None
    return grant


def _eligible(user, grant_id):
    try:
        require_contributor_collection_access(user, grant_id=grant_id)
    except (Http404, PermissionDenied):
        return False
    return True


@csrf_protect
@require_http_methods(["GET", "POST"])
@transaction.atomic
def contributor_login(request, grant_id):
    grants = _collection_registry()
    if request.GET:
        raise Http404()
    if request.method == "GET":
        # Do not disclose whether a particular opaque grant ID exists.
        return JsonResponse({"csrf_token": get_token(request)})
    response = authenticate_session(request, eligible=lambda user: _eligible(user, grant_id),
                                    family_session_key=CONTRIBUTOR_SESSION_KEY)
    if response.status_code == 200:
        grant = (require_contributor_collection_access(request.user, grant_id=grant_id) if durable_scope_mode()
                 else next(row for row in grants if row.grant_id == grant_id))
        request.session[CONTRIBUTOR_SESSION_KEY] = _session_binding(grant)
    return response


def require_contributor_session(request, grant_id):
    """Revalidate the exact signed-in contributor scope on every private action."""
    marker = request.session.get(CONTRIBUTOR_SESSION_KEY)
    if (not request.user.is_authenticated or type(marker) is not dict
            or marker.get("grant_id") != str(grant_id)
            or any(key in request.session for key in (FAMILY_SESSION_KEY, DIRECTOR_SESSION_KEY,
                                                      ONBOARDING_SESSION_KEY))):
        raise PermissionDenied()
    if request.GET:
        raise Http404()
    grant = require_contributor_collection_access(request.user, grant_id=grant_id)
    if marker != _session_binding(grant):
        raise Http404()
    return grant


@require_safe
def contributor_status(request, grant_id):
    require_contributor_session(request, grant_id)
    return JsonResponse({"authorized": True})


@csrf_protect
@require_POST
def contributor_logout(request, grant_id):
    """Permit sign-out even when the underlying grant has expired or been revoked."""
    marker = request.session.get(CONTRIBUTOR_SESSION_KEY)
    if (not request.user.is_authenticated or type(marker) is not dict
            or marker.get("grant_id") != str(grant_id)):
        raise PermissionDenied()
    # CSRF middleware may already have parsed a form's input stream.
    # Do not access request.body after that read. Only an empty form or
    # the conventional single CSRF field is accepted; no grant is read
    # from the body. Reject non-form payloads and file uploads.
    fields = request.POST
    if (request.GET or request.FILES
            or set(fields) - {"csrfmiddlewaretoken"}
            or len(fields.getlist("csrfmiddlewaretoken")) > 1
            or (request.content_type not in ("multipart/form-data", "application/x-www-form-urlencoded")
                and request.META.get("CONTENT_LENGTH", "") not in ("", "0"))):
        return JsonResponse({"detail": "Invalid sign-out request."}, status=400)
    return end_session(request)
