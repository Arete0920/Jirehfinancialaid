"""Staff application inventory, enabled only in disposable test routing.

School identity is verified from an explicit aid-director grant. This is
read-only: no raw family finances, document content, awards or mutations.
The explicit authenticated fixture profile may expose revision-bound assessment metadata.
"""

from uuid import UUID

from django.core.exceptions import PermissionDenied
from django.core.paginator import EmptyPage, Paginator
from django.db import transaction
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from jireh.runtime.customer_financial_policy import profile_application_scope
from jireh.schools.access import require_aid_director_access
from jireh.schools.models import AcademicYear

from .models import AidApplication, AidApplicationStudent
from .questionnaire_validation import QuestionnaireValidationError
from .submission_contract import SubmissionContractError


@never_cache
@require_safe
def staff_application_index(request, school_id, academic_year_id):
    try:
        school = require_aid_director_access(
            request.user, school_id=school_id
        )
    except PermissionDenied:
        return JsonResponse({"detail": "Forbidden."}, status=403)
    except Http404:
        return JsonResponse({"detail": "Not found."}, status=404)

    year = get_object_or_404(
        AcademicYear.objects.for_school(school.pk),
        pk=academic_year_id,
    )
    # Parse only after school/year authorization. Keep each page bounded and
    # use a unique tie-breaker so an unchanged collection has stable ordering.
    if any(len(request.GET.getlist(key)) > 1 for key in ("page", "status", "reference")):
        return JsonResponse({"detail": "Invalid case filter."}, status=400)
    number = request.GET.get("page", "1")
    status = request.GET.get("status", "")
    reference = request.GET.get("reference", "")
    if (not number.isascii() or not number.isdecimal() or len(number) > 9
            or number.startswith("0") or status not in ("", AidApplication.STATUS_DRAFT,
                                                        AidApplication.STATUS_SUBMITTED)):
        return JsonResponse({"detail": "Invalid case filter."}, status=400)
    records = profile_application_scope(AidApplication.objects.for_school(school.pk).filter(academic_year_id=year.pk),
                                        school_id=school.pk, academic_year_id=year.pk)
    if status:
        records = records.filter(status=status)
    if reference:
        try:
            identifier = UUID(reference)
            if reference.lower() != str(identifier):
                raise ValueError()
        except ValueError:
            return JsonResponse({"detail": "Invalid case filter."}, status=400)
        reference = str(identifier)
        records = records.filter(pk=identifier)
    paginator = Paginator(records.order_by("created_at", "pk").values(
        "id", "household_id", "status"), 100)
    try:
        page = paginator.page(int(number))
    except EmptyPage:
        return JsonResponse({"detail": "Not found."}, status=404)
    return JsonResponse(
        {
            "school_id": str(school.pk),
            "academic_year_id": str(year.pk),
            "applications": [
                {
                    "id": str(row["id"]),
                    "household_id": str(row["household_id"]),
                    "status": row["status"],
                }
                for row in page
            ],
            "has_more": page.has_next(),
            "pagination": {
                "page": page.number,
                "pages": paginator.num_pages,
                "total": paginator.count,
                "previous": page.previous_page_number() if page.has_previous() else None,
                "next": page.next_page_number() if page.has_next() else None,
            },
            "status_filter": status,
            "reference_filter": reference,
        }
    )


@never_cache
@require_safe
@transaction.atomic
def staff_application_detail(request, school_id, academic_year_id, application_id):
    """Authorized read-only case detail for disposable test routing only.

    This excludes household identity, raw financial answers, document content
    and awards. The separately gated fixture profile adds read-only assessment
    evidence. The URL is untrusted school scope.
    """
    from jireh.runtime.customer_financial_policy import financial_profile_available

    financial = financial_profile_available()
    try:
        school = require_aid_director_access(request.user, school_id=school_id)
        if financial:
            from jireh.schools.grant_admin import _lock_authorized_school

            school = _lock_authorized_school(actor=request.user, school_id=school.pk)
    except PermissionDenied:
        return JsonResponse({"detail": "Forbidden."}, status=403)
    except Http404:
        return JsonResponse({"detail": "Not found."}, status=404)

    application = (
        profile_application_scope(AidApplication.objects.for_school(school.pk),
                                  school_id=school.pk, academic_year_id=academic_year_id)
        .filter(
            pk=application_id,
            academic_year_id=academic_year_id,
            status__in=(AidApplication.STATUS_DRAFT, AidApplication.STATUS_SUBMITTED),
        )
        .first()
    )
    if application is None:
        return JsonResponse({"detail": "Not found."}, status=404)

    submission_receipt = None
    if application.status == AidApplication.STATUS_SUBMITTED:
        from .synthetic_amendments import read_effective_director_submission
        from .synthetic_final_submission import receipt_metadata

        try:
            effective = read_effective_director_submission(
                user=request.user, school_id=school.pk, academic_year_id=academic_year_id,
                application_id=application.pk,
            )
            selected_ids = sorted(child["student_id"] for child in effective["children"])
            submission_receipt = receipt_metadata(effective["original_submission"])
        except (SubmissionContractError, QuestionnaireValidationError):
            return JsonResponse({"detail": "Submitted record unavailable."}, status=503)
    else:
        selected_ids = list(
            AidApplicationStudent.objects.for_school(school.pk).active()
            .filter(application_id=application.pk)
            .order_by("household_student__student_id")
            .values_list("household_student__student_id", flat=True)
        )
    case = {
        "school_id": str(school.pk),
        "academic_year_id": str(application.academic_year_id),
        "application_id": str(application.pk),
        "status": application.status,
        "selected_student_count": len(selected_ids),
        "selected_student_ids": [str(student_id) for student_id in selected_ids],
    }
    if submission_receipt is not None:
        case["submission_receipt"] = submission_receipt
        case["effective_version"] = effective["version"]
        case["withdrawn"] = effective["withdrawn"]
    if financial:
        from jireh.runtime.customer_assessment import read_authenticated_case_assessment

        try:
            evidence = read_authenticated_case_assessment(request, school.pk, academic_year_id, application.pk)
        except (SubmissionContractError, QuestionnaireValidationError):
            return JsonResponse({"detail": "Submitted record unavailable."}, status=503)
        if evidence is not None:
            case["financial_evidence"] = evidence
    return JsonResponse(case)


@never_cache
@require_safe
def staff_draft_workload(request, school_id, academic_year_id):
    """Synthetic-only, read-only counts for a grant-authorized school director.

    Never report draft counts as submitted applications or real awards.
    This view is routed only through disposable school test settings.
    """
    from .workload import WorkloadIntegrityError, summarize_draft_workload

    try:
        school = require_aid_director_access(request.user, school_id=school_id)
    except PermissionDenied:
        return JsonResponse({"detail": "Forbidden."}, status=403)
    except Http404:
        return JsonResponse({"detail": "Not found."}, status=404)

    year = get_object_or_404(
        AcademicYear.objects.for_school(school.pk), pk=academic_year_id
    )
    applications = profile_application_scope(AidApplication.objects.for_school(school.pk)
        .filter(academic_year_id=year.pk, status=AidApplication.STATUS_DRAFT),
        school_id=school.pk, academic_year_id=year.pk)
    application_rows = list(applications.values("id", "school_id", "academic_year_id", "household_id", "status"))
    selection_rows = list(
        AidApplicationStudent.objects.for_school(school.pk).active()
        .filter(application_id__in=applications.values("pk"))
        .values(
            "application_id", "application__school_id",
            "application__academic_year_id", "application__household_id",
            "household_student__household_id", "household_student__student_id",
        )
    )
    try:
        facts = summarize_draft_workload(
            school_id=school.pk,
            academic_year_id=year.pk,
            applications=application_rows,
            selections=selection_rows,
        )
    except WorkloadIntegrityError:
        return JsonResponse({"detail": "Workload unavailable."}, status=503)

    return JsonResponse({
        "school_id": str(school.pk),
        "academic_year_id": str(year.pk),
        **facts,
    })
