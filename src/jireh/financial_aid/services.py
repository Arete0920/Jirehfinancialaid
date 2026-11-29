"""Authorized, idempotent household draft creation and retrieval."""

from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404
from django.utils import timezone

from jireh.schools.access import require_household_access
from jireh.schools.models import AcademicYear, HouseholdAccess, HouseholdStudent, School

from .models import AidApplication, AidApplicationStudent, AidAuditEvent, SyntheticAidSubmission, SyntheticPendingPayment


@transaction.atomic
def get_or_create_annual_draft(
    *, user, school_id, household_id, academic_year_id
):
    """Return one DRAFT per household/year, without charging or submitting.

    The caller must hold an explicit active grant to this household. Two
    authorized members of one household share the same annual draft; members
    of separate households sharing a student do not share application access.
    """
    household = require_household_access(
        user, school_id=school_id, household_id=household_id
    )
    year = AcademicYear.objects.for_school(school_id).get(pk=academic_year_id)

    application, _created = AidApplication.objects.get_or_create(
        school=household.school,
        academic_year=year,
        household=household,
        defaults={
            "created_by": user,
            "status": AidApplication.STATUS_DRAFT,
        },
    )
    if application.status != AidApplication.STATUS_DRAFT:
        raise ValidationError("Only an existing draft may be resumed.")
    if _created:
        AidAuditEvent.objects.create(
            school=household.school,
            application=application,
            actor_user=user,
            action=AidAuditEvent.ACTION_DRAFT_CREATED,
        )
    return application


def _require_existing_draft(*, user, school_id, household_id, academic_year_id, lock=False):
    """Authorize household before checking whether a draft or year exists."""
    household = require_household_access(
        user, school_id=school_id, household_id=household_id
    )
    if not AcademicYear.objects.for_school(household.school_id).filter(
        pk=academic_year_id
    ).exists():
        raise Http404("Draft not found.")

    query = AidApplication.objects.for_school(household.school_id).filter(
        household_id=household.pk,
        academic_year_id=academic_year_id,
        status=AidApplication.STATUS_DRAFT,
    )
    if lock:
        query = query.select_for_update()
    draft = query.first()
    if draft is None:
        raise Http404("Draft not found.")
    return draft


def selected_student_ids_for_draft(
    *, user, school_id, household_id, academic_year_id
):
    """Return student UUIDs for this authorized existing draft only."""
    draft = _require_existing_draft(
        user=user, school_id=school_id, household_id=household_id,
        academic_year_id=academic_year_id,
    )
    student_ids = (
        AidApplicationStudent.objects.for_school(draft.school_id).active()
        .filter(
            application_id=draft.pk,
            household_student__household_id=draft.household_id,
        )
        .order_by("household_student__student_id")
        .values_list("household_student__student_id", flat=True)
    )
    return draft, list(student_ids)


def _require_existing_application(*, user, school_id, household_id, academic_year_id):
    """Authorize a current household grant before reading draft or submitted history."""
    household = require_household_access(user, school_id=school_id, household_id=household_id)
    application = AidApplication.objects.for_school(household.school_id).filter(
        household_id=household.pk, academic_year_id=academic_year_id,
        academic_year__school_id=household.school_id,
        status__in=(AidApplication.STATUS_DRAFT, AidApplication.STATUS_SUBMITTED),
    ).first()
    if application is None:
        raise Http404("Application not found.")
    return application


def selected_student_ids_for_application(**scope):
    application = _require_existing_application(**scope)
    if application.status == AidApplication.STATUS_DRAFT:
        return selected_student_ids_for_draft(**scope)
    from django.conf import settings
    from uuid import UUID
    from .synthetic_final_submission import read_fictional_final_submission, snapshot_evidence

    snapshot = read_fictional_final_submission(**scope)
    evidence = snapshot_evidence(snapshot, settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
    return application, sorted(UUID(child["student_id"]) for child in evidence["children"])


def _locked_selection_draft(*, user, school_id, household_id, academic_year_id):
    # Serialize against grant revocation and other saved-evidence mutations.
    scope = dict(user=user, school_id=school_id, household_id=household_id,
                 academic_year_id=academic_year_id)
    draft = _require_existing_draft(**scope)
    if not School.objects.select_for_update().filter(pk=draft.school_id, is_active=True).exists():
        raise Http404("Draft not found.")
    if not HouseholdAccess.objects.select_for_update().filter(
        household_id=draft.household_id, household__is_active=True,
        user_id=user.pk, user__is_active=True, is_active=True,
    ).exists():
        raise Http404("Draft not found.")
    draft = _require_existing_draft(**scope, lock=True)
    if SyntheticAidSubmission.objects.filter(application_id=draft.pk).exists():
        raise ValidationError("Synthetic presentation receipt freezes child selection.")
    return draft


def _invalidate_selection_payment(draft):
    when = timezone.now()
    SyntheticPendingPayment.objects.filter(application=draft, invalidated_at__isnull=True).update(
        invalidated_at=when, updated_at=when,
    )


@transaction.atomic
def select_student_for_draft(
    *, user, school_id, household_id, academic_year_id, student_id, after_selection_id=None,
):
    """Include a linked child, or reselect against the exact removed generation.

    A stale first inclusion or stale re-selection cannot undo a later removal.
    Each successful new inclusion has its own immutable historical identity.
    """
    draft = _locked_selection_draft(user=user, school_id=school_id, household_id=household_id,
                                    academic_year_id=academic_year_id)
    link = HouseholdStudent.objects.for_school(draft.school_id).filter(
        household_id=draft.household_id, student_id=student_id,
    ).first()
    if link is None:
        raise Http404("Student not linked to this household.")
    history = AidApplicationStudent.objects.filter(application=draft, household_student=link)
    latest = history.order_by("-generation").first()
    if latest is None:
        if after_selection_id is not None:
            raise ValidationError("Child selection changed.")
        generation = 1
    elif latest.removed_at is None:
        if after_selection_id is not None and not history.filter(
            pk=after_selection_id, generation=latest.generation - 1, removed_at__isnull=False,
        ).exists():
            raise ValidationError("Child selection changed.")
        return latest
    else:
        if latest.pk != after_selection_id:
            raise ValidationError("Child selection changed.")
        generation = latest.generation + 1
    selection = AidApplicationStudent.objects.create(
        application=draft, household_student=link, generation=generation,
    )
    AidAuditEvent.objects.create(school=draft.school, application=draft, student_selection=selection,
                                 actor_user=user, action=AidAuditEvent.ACTION_STUDENT_SELECTED)
    _invalidate_selection_payment(draft)
    return selection


@transaction.atomic
def remove_student_from_draft(*, user, school_id, household_id, academic_year_id, selection_id):
    """Remove exactly one inclusion episode; retries never remove a later one."""
    draft = _locked_selection_draft(user=user, school_id=school_id, household_id=household_id,
                                    academic_year_id=academic_year_id)
    selection = AidApplicationStudent.objects.for_school(draft.school_id).filter(
        application=draft, pk=selection_id, household_student__household_id=draft.household_id,
    ).first()
    if selection is None:
        raise Http404("Student selection not found.")
    if selection.removed_at is None:
        selection.removed_at = timezone.now()
        selection.removed_by = user
        selection.save(update_fields=["removed_at", "removed_by", "updated_at"])
        _invalidate_selection_payment(draft)
    return selection


def child_selection_commands(*, user, school_id, household_id, academic_year_id):
    """Authorized readback of current action identifiers; never financial answers."""
    scope = dict(user=user, school_id=school_id, household_id=household_id, academic_year_id=academic_year_id)
    draft = _require_existing_application(**scope)
    if draft.status == AidApplication.STATUS_SUBMITTED:
        application, selected = selected_student_ids_for_application(**scope)
        return application, {str(student_id): {"selected": True} for student_id in selected}, True
    frozen = SyntheticAidSubmission.objects.filter(application_id=draft.pk).exists()
    rows = AidApplicationStudent.objects.for_school(draft.school_id).filter(
        application=draft, household_student__household_id=draft.household_id,
    ).order_by("generation").values_list("household_student__student_id", "pk", "removed_at")
    commands = {}
    for student_id, selection_id, removed_at in rows:
        entry = {"selected": removed_at is None}
        if not frozen:
            entry["selection_id" if removed_at is None else "removed_selection_id"] = selection_id
        commands[str(student_id)] = entry
    return draft, commands, frozen
