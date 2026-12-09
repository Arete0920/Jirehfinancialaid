"""Disposable, exact-fixture file selection and encrypted document readback.

Only generated fictional PDFs can be stored. The restricted customer
profile uses its configured scanner and encrypted store.
"""
from hashlib import sha256
from uuid import UUID, uuid4

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import EmptyPage, Paginator
from django.db import IntegrityError, transaction
from django.http import Http404, HttpResponse, JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST, require_http_methods, require_safe

from jireh.financial_aid.document_lifecycle import (
    DocumentLifecycleError, SyntheticDocumentPolicy, _authorized_draft, _authorized_document_read, create_synthetic_document,
    delete_synthetic_document, read_synthetic_document,
)
from jireh.financial_aid.models import FinancialDocument
from jireh.financial_aid.questionnaire_validation import QuestionnaireValidationError
from jireh.financial_aid.synthetic_document_views import (
    _ALLOWED_FIXTURES, _POLICY, _RESIDENCE_FIXTURE, _backend, _error, PrivateDocumentStorageError,
    create_synthetic_residence_document, synthetic_residence_document_allowed,
)
from jireh.financial_aid.synthetic_tax_wage_documents import (
    restricted_tax_document_samples, upload_restricted_tax_document,
)
from jireh.financial_aid.tax_wage_reconciliation import TaxWageReconciliationError
from .customer_workspace import _page
from jireh.runtime.customer_financial_policy import financial_scope_allowed
from jireh.runtime.restricted_fixtures import (
    SUPPORTING_DOCUMENT_CATEGORY, supporting_document_authorizations, supporting_document_matches,
)

_ALLOWED_URLCONFS = frozenset((
    "jireh.schools.demo_urls", "jireh.schools.customer_workspace_urls",
))


def _scope(request, school_id, household_id, academic_year_id, *, allow_page=False):
    if (
        getattr(settings, "JIREH_SYNTHETIC_DOCUMENTS_ONLY", False) is not True
        or (settings.ROOT_URLCONF not in _ALLOWED_URLCONFS
            and not financial_scope_allowed(school_id, household_id, academic_year_id))
    ):
        raise PermissionDenied("Fictional documents disabled.")
    if request.GET and not allow_page:
        raise ValueError("query_parameters_not_supported")
    return dict(user=request.user, school_id=school_id, household_id=household_id,
                academic_year_id=academic_year_id)


def _pdf(data):
    response = HttpResponse(data, content_type="application/pdf")
    response["Content-Disposition"] = 'attachment; filename="fictional-sample.pdf"'
    response["X-Content-Type-Options"] = "nosniff"
    return response


def _key(request):
    value = request.headers.get("X-Document-Request-Key", "")
    if len(value) != 36:
        raise ValueError("invalid_key")
    parsed = UUID(value)
    if parsed.version != 4 or str(parsed) != value:
        raise ValueError("invalid_key")
    return value


def _supporting_limit(authorizations):
    return max((_POLICY.maximum_bytes, *(size for _, size in authorizations)))


@transaction.atomic
def _save_supporting_document(scope, *, request_key, data):
    """Serialize duplicate-content checks with the existing school/application lock."""
    draft = _authorized_draft(**scope, lock=True)
    admitted = supporting_document_authorizations(draft)
    if not supporting_document_matches(data, admitted):
        raise Http404()
    if FinancialDocument.objects.for_school(draft.school_id).filter(
            application=draft, category=SUPPORTING_DOCUMENT_CATEGORY, sha256=sha256(data).hexdigest(),
    ).exclude(request_key=request_key).exists():
        raise DocumentLifecycleError("document_request_conflict")
    policy = SyntheticDocumentPolicy("fictional-supporting-v1", (SUPPORTING_DOCUMENT_CATEGORY,),
                                     ("application/pdf",), _supporting_limit(admitted))
    return create_synthetic_document(**scope, request_key=request_key, category=SUPPORTING_DOCUMENT_CATEGORY,
                                     data=data, policy=policy, backend=_backend())


def _selected_bytes(request, *, maximum_bytes):
    """Read bounded raw PDF bytes; the caller supplies its trusted policy limit."""
    # Raw PDF bytes avoid multipart parsing, temporary upload files and
    # retention of client-supplied names. Never trust declared MIME alone.
    # The existing scanner and encrypted backend both cap inputs at 20 MiB.
    if type(maximum_bytes) is not int or not 1 <= maximum_bytes <= 20 * 1024 * 1024:
        raise ValueError("invalid_body")
    length = request.META.get("CONTENT_LENGTH", "")
    if request.content_type != "application/pdf":
        raise ValueError("invalid_body")
    if (type(length) is not str or len(length) > len(str(maximum_bytes))
            or not length.isascii() or not length.isdecimal()):
        raise ValueError("invalid_body")
    count = int(length)
    if not 0 < count <= maximum_bytes:
        raise ValueError("invalid_body")
    data = request.read(count + 1)
    if type(data) is not bytes or len(data) != count:
        raise ValueError("invalid_body")
    return data


@ensure_csrf_cookie
@require_safe
def workspace_documents(request, school_id, household_id, academic_year_id):
    try:
        scope = _scope(request, school_id, household_id, academic_year_id, allow_page=True)
        with transaction.atomic():
            draft, evidence = _authorized_document_read(**scope)
            number = request.GET.get("page", "1")
            if (set(request.GET) - {"page"} or len(request.GET.getlist("page")) > 1
                    or not number.isascii() or not number.isdecimal()
                    or len(number) > 9 or number.startswith("0")):
                raise ValueError("query_parameters_not_supported")
            if evidence is None:
                rows = FinancialDocument.objects.for_school(draft.school_id).filter(
                    application=draft, household_id=draft.household_id,
                    state__in=(FinancialDocument.STATE_ACTIVE, FinancialDocument.STATE_DELETE_PENDING),
                ).order_by("-version", "pk").values("id", "version", "byte_count", "category", "state")
            else:
                rows = [{**document, "state": FinancialDocument.STATE_ACTIVE}
                        for document in sorted(evidence["documents"],
                                               key=lambda document: document["version"], reverse=True)]
            paginator = Paginator(rows, 25)
            try:
                page = paginator.page(int(number))
            except EmptyPage as exc:
                raise Http404() from exc
            documents = list(page)
            navigation = {
                "page": page.number, "pages": paginator.num_pages, "total": paginator.count,
                "previous": page.previous_page_number() if page.has_previous() else None,
                "next": page.next_page_number() if page.has_next() else None,
            }
    except (PermissionDenied, Http404, ValueError) as exc:
        return _error(exc)
    tax_samples = ()
    admitted = ()
    if evidence is None:
        admitted = supporting_document_authorizations(draft)
        try:
            tax_samples = tuple(restricted_tax_document_samples(**scope))
        except (PermissionDenied, Http404, QuestionnaireValidationError, TaxWageReconciliationError):
            pass
    return _page(
        request, "documents", household=draft.household, year=draft.academic_year,
        documents=documents, document_page=navigation,
        submitted=evidence is not None,
        effective_version=evidence["version"] if evidence is not None else None,
        submission_withdrawn=evidence["withdrawn"] if evidence is not None else False,
        residence_sample=synthetic_residence_document_allowed(school_id, household_id, academic_year_id),
        tax_samples=tax_samples,
        document_request_key=str(uuid4()), document_max_bytes=_supporting_limit(admitted),
        supporting_samples=bool(admitted),
    )


@never_cache
@require_GET
def workspace_document_sample(request, school_id, household_id, academic_year_id, variant):
    try:
        scope = _scope(request, school_id, household_id, academic_year_id)
        _authorized_draft(**scope, lock=False)
        if variant == "residence" and synthetic_residence_document_allowed(school_id, household_id, academic_year_id):
            return _pdf(_RESIDENCE_FIXTURE)
        if variant in ("original", "corrected"):
            return _pdf(_ALLOWED_FIXTURES[variant == "corrected"])
        data = restricted_tax_document_samples(**scope).get(variant)
        if data is None:
            raise Http404()
        return _pdf(data)
    except (PermissionDenied, Http404, ValueError) as exc:
        return _error(exc)


@csrf_protect
@require_POST
def workspace_document_upload(request, school_id, household_id, academic_year_id):
    try:
        scope = _scope(request, school_id, household_id, academic_year_id)
        draft = _authorized_draft(**scope, lock=False)
        admitted = supporting_document_authorizations(draft)
    except (PermissionDenied, Http404, ValueError) as exc:
        return _error(exc)
    try:
        key = _key(request)
        data = _selected_bytes(request, maximum_bytes=_supporting_limit(admitted))
    except (ValueError, OSError):
        return JsonResponse({"detail": "Only the exact fictional sample PDFs are accepted."}, status=400)
    try:
        if data == _RESIDENCE_FIXTURE and synthetic_residence_document_allowed(
            school_id, household_id, academic_year_id,
        ):
            row = create_synthetic_residence_document(**scope, request_key=key)
        elif data in _ALLOWED_FIXTURES:
            row = create_synthetic_document(
                **scope, request_key=key, category="FICTIONAL_TAX",
                data=data, policy=_POLICY, backend=_backend(),
            )
        elif supporting_document_matches(data, admitted):
            row = _save_supporting_document(scope, request_key=key, data=data)
        else:
            try:
                row = upload_restricted_tax_document(**scope, request_key=key, data=data)
            except Http404:
                return JsonResponse({"detail": "Only the exact fictional sample PDFs are accepted."}, status=400)
            except TaxWageReconciliationError as exc:
                if str(exc) == "tax_wage_document_unrecognized":
                    return JsonResponse({"detail": "Only the exact fictional sample PDFs are accepted."}, status=400)
                return _error(exc)
    except (PermissionDenied, Http404, ValidationError, IntegrityError, DocumentLifecycleError,
            PrivateDocumentStorageError, QuestionnaireValidationError, OSError) as exc:
        if isinstance(exc, DocumentLifecycleError) and str(exc) == "consent_collection_required":
            return JsonResponse({"detail": "Record fictional collection consent on the annual application before saving documents."}, status=409)
        return _error(exc)
    return JsonResponse({"document_id": str(row.pk), "version": row.version, "demo_only": True})


@require_GET
def workspace_document_read(request, school_id, household_id, academic_year_id, document_id):
    try:
        scope = _scope(request, school_id, household_id, academic_year_id)
        data = read_synthetic_document(**scope, document_id=document_id, backend=_backend())
    except (PermissionDenied, Http404, DocumentLifecycleError,
            PrivateDocumentStorageError, OSError, ValueError) as exc:
        return _error(exc)
    return _pdf(data)


@csrf_protect
@require_http_methods(["DELETE"])
def workspace_document_remove(request, school_id, household_id, academic_year_id, document_id):
    try:
        scope = _scope(request, school_id, household_id, academic_year_id)
        _authorized_draft(**scope, lock=False)
        if request.read(1):
            return JsonResponse({"detail": "No request body accepted."}, status=400)
        delete_synthetic_document(**scope, document_id=document_id, backend=_backend())
    except (PermissionDenied, Http404, DocumentLifecycleError,
            PrivateDocumentStorageError, OSError, ValidationError, ValueError) as exc:
        return _error(exc)
    return JsonResponse({"demo_only": True, "status": "FICTIONAL_DOCUMENT_DELETED"})
