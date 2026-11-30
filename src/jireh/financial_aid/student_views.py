"""Test-only family student selection endpoints.

GET lists selected student IDs in the authenticated household's annual draft.
POST adds one pre-linked child to that same draft, idempotently. No read or
write in this module grants household access or changes tuition or payment.
"""

from uuid import UUID

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import Http404, JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST

from .services import remove_student_from_draft, select_student_for_draft, selected_student_ids_for_application
from .questionnaire_validation import QuestionnaireValidationError
from .submission_contract import SubmissionContractError


@never_cache
@ensure_csrf_cookie
@require_GET
def selected_students(request, school_id, household_id, academic_year_id):
    try:
        draft, ids = selected_student_ids_for_application(
            user=request.user,
            school_id=school_id,
            household_id=household_id,
            academic_year_id=academic_year_id,
        )
    except PermissionDenied:
        return JsonResponse({"detail": "Forbidden."}, status=403)
    except Http404:
        return JsonResponse({"detail": "Not found."}, status=404)
    except (SubmissionContractError, QuestionnaireValidationError):
        return JsonResponse({"detail": "Submitted record unavailable."}, status=503)
    return JsonResponse(
        {
            "application_id": str(draft.pk),
            "student_ids": [str(student_id) for student_id in ids],
        }
    )


@never_cache
@csrf_protect
@require_POST
def select_student(request, school_id, household_id, academic_year_id, student_id, after_selection_id=None):
    try:
        selection = select_student_for_draft(
            user=request.user,
            school_id=school_id,
            household_id=household_id,
            academic_year_id=academic_year_id,
            student_id=student_id, after_selection_id=after_selection_id,
        )
    except PermissionDenied:
        return JsonResponse({"detail": "Forbidden."}, status=403)
    except Http404:
        return JsonResponse({"detail": "Not found."}, status=404)
    except ValidationError:
        return JsonResponse({"detail": "Student selection unavailable."}, status=409)
    return JsonResponse(
        {
            "application_id": str(selection.application_id),
            "selection_id": str(selection.pk),
            "student_id": str(selection.household_student.student_id),
        }
    )


@never_cache
@csrf_protect
@require_POST
def select_students(request, school_id, household_id, academic_year_id):
    """Include a checked subset atomically using the existing scoped commands."""
    values = request.POST.getlist("student")
    if (not 1 <= len(values) <= 100 or request.FILES
            or set(request.POST) - {"student", "csrfmiddlewaretoken"}):
        return JsonResponse({"detail": "Choose eligible students."}, status=400)
    commands = []
    seen = set()
    for value in values:
        student, separator, previous = value.partition(":")
        try:
            student_id = UUID(student)
            after_selection_id = UUID(previous) if separator else None
        except ValueError:
            return JsonResponse({"detail": "Invalid student selection."}, status=400)
        if student_id in seen:
            return JsonResponse({"detail": "Duplicate student selection."}, status=400)
        seen.add(student_id)
        commands.append((student_id, after_selection_id))
    try:
        # Roll back every inclusion, audit event and pending-payment invalidation
        # if any command is stale, unauthorized or invalid. The existing service
        # locks the school, grant and draft in the established order.
        with transaction.atomic():
            selections = [select_student_for_draft(
                user=request.user, school_id=school_id, household_id=household_id,
                academic_year_id=academic_year_id, student_id=student_id,
                after_selection_id=after_selection_id,
            ) for student_id, after_selection_id in commands]
    except PermissionDenied:
        return JsonResponse({"detail": "Forbidden."}, status=403)
    except Http404:
        return JsonResponse({"detail": "Not found."}, status=404)
    except ValidationError:
        return JsonResponse({"detail": "Student selection unavailable."}, status=409)
    return JsonResponse({"application_id": str(selections[0].application_id),
                         "student_ids": [str(student_id) for student_id, _ in commands]})


@never_cache
@csrf_protect
@require_POST
def remove_student(request, school_id, household_id, academic_year_id, selection_id):
    try:
        selection = remove_student_from_draft(
            user=request.user, school_id=school_id, household_id=household_id,
            academic_year_id=academic_year_id, selection_id=selection_id,
        )
    except PermissionDenied:
        return JsonResponse({"detail": "Forbidden."}, status=403)
    except Http404:
        return JsonResponse({"detail": "Not found."}, status=404)
    except ValidationError:
        return JsonResponse({"detail": "Student selection unavailable."}, status=409)
    return JsonResponse({"application_id": str(selection.application_id), "selection_id": str(selection.pk),
                         "student_id": str(selection.household_student.student_id), "removed": True})
