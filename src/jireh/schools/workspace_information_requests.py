"""Signed, CSRF-protected pages for submitted-case correspondence."""
from uuid import UUID, uuid4

from django import forms
from django.core import signing
from django.core.exceptions import SuspiciousOperation
from django.http import Http404, HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.csrf import ensure_csrf_cookie, csrf_protect
from django.views.decorators.http import require_http_methods

from jireh.financial_aid import information_request_storage as storage
from jireh.financial_aid.document_lifecycle import DocumentLifecycleError
from jireh.financial_aid.information_request_contract import Action, Delivery, InformationRequestError, Role
from jireh.financial_aid.information_request_delivery import (
    claim_information_request_notice, reconcile_information_request_notice,
)
from jireh.financial_aid.local_encrypted_backend import PrivateDocumentStorageError
from jireh.runtime.customer_portal import _page

from .workspace_documents import _pdf


_SALT = "jireh.workspace.information-request.v1"
# Browser uploads stay within Django's in-memory upload limit. Restricted
# storage additionally checks the exact independently admitted digest/size.
_MAX_UPLOAD = 1024 * 1024


class _CorrespondenceForm(forms.Form):
    intent = forms.CharField(widget=forms.HiddenInput, max_length=1024)


class _DraftForm(_CorrespondenceForm):
    text = forms.CharField(label="Request for the family", strip=False, max_length=4096, widget=forms.Textarea)


class _ResponseForm(_CorrespondenceForm):
    text = forms.CharField(label="Your response", strip=False, required=False, max_length=4096, widget=forms.Textarea)
    document = forms.FileField(label="Supplemental synthetic PDF", required=False)

    def clean_document(self):
        document = self.cleaned_data["document"]
        if document is not None:
            if document.size > _MAX_UPLOAD or document.content_type != "application/pdf":
                raise forms.ValidationError("Choose an admitted synthetic PDF within 1 MiB.")
            return document.read()
        return None


class _ReviewForm(_CorrespondenceForm):
    confirmed = forms.BooleanField(label="I reviewed the exact response and any supplemental document.")


_FORM_CLASSES = {"draft": _DraftForm, "respond": _ResponseForm, "resume": _ReviewForm}


def _route(role, scope, request_id=None, *, document=False):
    name = "jireh_" + role.value.lower() + "_information_request"
    keys = ("school_id", "academic_year_id", "application_id")
    kwargs = {key: scope[key] for key in keys}
    if role is Role.FAMILY:
        kwargs["household_id"] = scope["household_id"]
    if request_id is None:
        name += "s"
    else:
        kwargs["request_id"] = request_id
        if document:
            name += "_document"
    return reverse(name, kwargs=kwargs)


def _binding(request, role, scope):
    return [request.user.pk, request.session.session_key, role.value, str(scope["school_id"]),
            str(scope["academic_year_id"]), str(scope["application_id"]), str(scope.get("household_id"))]


def _token(request, role, scope, operation, receipt=None):
    return signing.dumps(dict(binding=_binding(request, role, scope), operation=operation,
        request_id=str(receipt.request_id if receipt else uuid4()), action_id=str(uuid4()),
        revision=receipt.revision if receipt else 0,
        digest=(receipt.request_digest if operation == "publish" else receipt.response_digest) if receipt else None,
        manifest=receipt.response_manifest_digest if receipt else None), salt=_SALT)


def _forms(request, role, scope, receipt, *, listing):
    if listing:
        operations = ("draft",) if role is Role.DIRECTOR else ()
    elif not receipt.current_source:
        operations = ()
    elif role is Role.FAMILY:
        operations = ("respond",) if receipt.stage is Action.PUBLISH else ()
    elif receipt.stage is Action.DRAFT:
        operations = ("publish",)
    else:
        operations = []
        if receipt.stage is Action.PUBLISH and receipt.delivery in (None, Delivery.FAILED, Delivery.BOUNCED):
            operations.append("notify")
        if receipt.delivery in (Delivery.PENDING, Delivery.AMBIGUOUS, Delivery.SMTP_ACCEPTED):
            operations.append("reconcile")
        if receipt.stage is Action.RESPOND:
            operations.append("resume")
    return {operation: _FORM_CLASSES.get(operation, _CorrespondenceForm)(
        initial={"intent": _token(request, role, scope, operation, receipt)}) for operation in operations}


def _submit(request, role, scope, request_id):
    try:
        token = signing.loads(request.POST["intent"], salt=_SALT, max_age=1800)
        operation = token["operation"]
        token_request = UUID(token["request_id"])
        action_id = UUID(token["action_id"])
        if (token["binding"] != _binding(request, role, scope)
                or (request_id is None and operation != "draft")
                or (request_id is not None and (request_id != token_request or operation == "draft"))
                or (role is Role.FAMILY and operation != "respond")
                or (role is Role.DIRECTOR and operation == "respond")):
            raise ValueError()
    except (KeyError, TypeError, ValueError, signing.BadSignature):
        raise SuspiciousOperation("Invalid correspondence form.") from None
    form = _FORM_CLASSES.get(operation, _CorrespondenceForm)(request.POST, request.FILES)
    if (set(request.POST) - (set(form.fields) | {"csrfmiddlewaretoken"})
            or set(request.FILES) - set(form.fields)
            or any(len(values) != 1 for _, values in (*request.POST.lists(), *request.FILES.lists()))
            or not form.is_valid()):
        return HttpResponse("Check the response and any supplemental PDF, then try again.", status=400)
    fields = dict(scope, request_id=token_request, action_id=action_id, expected_revision=token["revision"])
    digest = token["digest"]
    match operation:
        case "draft":
            storage.draft_information_request(**fields, text=form.cleaned_data["text"])
        case "publish":
            storage.publish_information_request(**fields, expected_digest=digest)
        case "respond":
            text = form.cleaned_data["text"]
            storage.respond_to_information_request(**fields, text=text if text.strip() else None,
                                                   document=form.cleaned_data["document"])
        case "resume":
            storage.resume_information_request_review(**fields, expected_digest=digest,
                expected_manifest_digest=token["manifest"], confirmed=form.cleaned_data["confirmed"])
        case "notify":
            claim_information_request_notice(**fields)
        case "reconcile":
            fields.pop("action_id")
            reconcile_information_request_notice(**fields)
        case _:
            raise SuspiciousOperation("Invalid correspondence action.")
    return redirect(_route(role, scope, token_request))


def _back(role, scope):
    if role is Role.FAMILY:
        return reverse("jireh_workspace_family", kwargs={key: scope[key] for key in (
            "school_id", "household_id", "academic_year_id")})
    return reverse("jireh_workspace_case", kwargs={key: scope[key] for key in (
        "school_id", "academic_year_id", "application_id")})


@ensure_csrf_cookie
@csrf_protect
@require_http_methods(("GET", "HEAD", "POST"))
def workspace_information_requests(request, school_id, academic_year_id, application_id,
                                   household_id=None, request_id=None, *, document=False):
    if not storage.information_requests_available() or request.GET:
        raise Http404()
    role = Role.FAMILY if household_id is not None else Role.DIRECTOR
    scope = dict(user=request.user, school_id=school_id, academic_year_id=academic_year_id)
    if role is Role.FAMILY:
        scope["household_id"] = household_id
    scope["application_id"] = application_id
    try:
        if document:
            if request.method == "POST":
                return HttpResponse(status=405, headers={"Allow": "GET, HEAD"})
            return _pdf(storage.read_information_request_document(role=role, request_id=request_id, **scope))
        if request.method == "POST":
            return _submit(request, role, scope, request_id)
        receipt, message, answer = None, None, None
        entries = []
        if request_id is None:
            entries = [(item, _route(role, scope, item.request_id))
                       for item in storage.list_information_request_receipts(role=role, **scope)]
        else:
            receipt, message, answer = storage.read_information_request(role=role, request_id=request_id, **scope)
        response = _page(request, "information-requests", request_receipt=receipt, request_message=message,
            request_response=answer, request_entries=entries, correspondence_director=role is Role.DIRECTOR,
            correspondence_forms=_forms(request, role, scope, receipt, listing=request_id is None),
            correspondence_list=_route(role, scope), correspondence_back=_back(role, scope),
            correspondence_document=_route(role, scope, request_id, document=True)
                if receipt and receipt.response_manifest_digest else None)
        response["Referrer-Policy"] = "same-origin"
        return response
    except (InformationRequestError, DocumentLifecycleError, PrivateDocumentStorageError):
        if request.method == "POST":
            return HttpResponse("The action could not be saved. Reload correspondence and check its current status.", status=409)
        return HttpResponse("Correspondence is unavailable.", status=503)
