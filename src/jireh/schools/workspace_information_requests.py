"""Signed text correspondence for an authenticated submitted case."""

from uuid import uuid4

from django import forms
from django.conf import settings
from django.http import Http404, HttpResponse
from django.shortcuts import redirect
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie
from django.views.decorators.http import require_http_methods

from jireh.financial_aid import information_request_storage as storage
from jireh.financial_aid.information_request_contract import Action, InformationRequestError, Role
from .customer_workspace import _page


_LABELS = {Action.DRAFT: "Draft", Action.PUBLISH: "Published", Action.RESPOND: "Response received",
           Action.RESUME: "Response reviewed"}
_ROUTES = {
    Role.FAMILY: ("jireh_family_information_requests", "jireh_family_information_request"),
    Role.DIRECTOR: ("jireh_director_information_requests", "jireh_director_information_request"),
}


class _CorrespondenceAction(forms.Form):
    action_id = forms.UUIDField()
    request_id = forms.UUIDField()
    action = forms.ChoiceField(choices=[(step.value, label) for step, label in _LABELS.items()])
    expected_revision = forms.IntegerField(min_value=0, max_value=3)
    review_digest = forms.RegexField(r"\A[0-9a-f]{64}\Z", required=False, max_length=64)
    message = forms.CharField(required=False, max_length=4096)
    confirmed = forms.ChoiceField(choices=[("yes", "Confirmed")], required=False)


@ensure_csrf_cookie
@csrf_protect
@require_http_methods(["GET", "HEAD", "POST"])
def workspace_information_requests(request, school_id, academic_year_id, application_id,
                                   request_id=None, household_id=None):
    if getattr(settings, "JIREH_SYNTHETIC_INFORMATION_REQUEST_ACCEPTANCE", False) is not True:
        raise Http404()
    if request.GET:
        return HttpResponse("Query parameters are unavailable.", status=400)
    role = Role.DIRECTOR if household_id is None else Role.FAMILY
    index_route, detail_route = _ROUTES[role]
    route_args = (school_id, academic_year_id, application_id)
    scope = dict(user=request.user, school_id=school_id, academic_year_id=academic_year_id, application_id=application_id)
    if role is Role.FAMILY:
        scope["household_id"] = household_id
        route_args = (school_id, household_id, academic_year_id, application_id)
    context = dict(director=role is Role.DIRECTOR, action_id=uuid4(), index_route=index_route,
                   detail_route=detail_route, school_id=school_id, year_id=academic_year_id,
                   app_id=application_id, household_id=household_id)
    try:
        if request.method == "POST":
            form = _CorrespondenceAction(request.POST)
            if (request.FILES or set(request.POST) - (set(form.fields) | {"csrfmiddlewaretoken"})
                    or any(len(values) != 1 for _, values in request.POST.lists()) or not form.is_valid()):
                return HttpResponse("Check the correspondence form and try again.", status=400)
            v = form.cleaned_data
            action = Action(v["action"])
            if (role is Role.FAMILY) != (action is Action.RESPOND):
                raise Http404()
            if (action is Action.DRAFT and request_id is not None) or (
                    action is not Action.DRAFT and v["request_id"] != request_id):
                raise Http404()
            args = dict(scope, request_id=v["request_id"], action_id=v["action_id"],
                        expected_revision=v["expected_revision"])
            if action is Action.DRAFT:
                storage.draft_information_request(**args, text=v["message"])
            elif action is Action.PUBLISH:
                storage.publish_information_request(**args, expected_digest=v["review_digest"])
            elif action is Action.RESPOND:
                storage.respond_to_information_request(**args, text=v["message"])
            else:
                storage.resume_information_request_review(**args, expected_digest=v["review_digest"],
                                                          confirmed=v["confirmed"] == "yes")
            return redirect(detail_route, *route_args, v["request_id"])
        if request_id is None:
            records = storage.list_information_requests(role=role, **scope)
            context["requests"] = [record | {"status": _LABELS[record["stage"]]} for record in records]
            context["new_request_id"] = uuid4()
        else:
            receipt, message, response = storage.read_information_request(role=role, request_id=request_id, **scope)
            context.update(receipt=receipt, status=_LABELS[receipt.stage], message=message, reply=response)
    except InformationRequestError:
        return HttpResponse("The request could not be updated. Reopen it and review the current evidence.", status=409)
    result = _page(request, "information-requests", **context)
    result["Referrer-Policy"] = "same-origin"
    return result


def family_information_requests(request, school_id, household_id, academic_year_id, **route):
    return workspace_information_requests(request, school_id, academic_year_id, household_id=household_id, **route)
