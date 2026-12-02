"""Typed forms for detailed intake in explicitly disposable acceptance scopes."""
from decimal import Decimal

from django import forms
from django.conf import settings
from django.forms import formset_factory

from jireh.runtime.restricted_admission import restricted_profile_requested

from jireh.financial_aid.detailed_financial_profile import (
    GROUPS, MAX_CENTS, MAX_ROWS, OWNER_FIELDS, PRESENCE_FIELDS, PROFILE_VERSION, RENTER_FIELDS,
    validate_detailed_profile,
)
from jireh.financial_aid.questionnaire_validation import QuestionnaireValidationError


def profile_enabled(policy, *, draft=None):
    if restricted_profile_requested():
        return False
    if policy.detailed_treatment_sha256 is not None:
        from jireh.runtime.customer_financial_policy import financial_scope_allowed

        return (draft is not None
                and getattr(settings, "JIREH_SYNTHETIC_DETAILED_POLICY_ACCEPTANCE", False) is True
                and financial_scope_allowed(draft.school_id, draft.household_id, draft.academic_year_id))
    return (getattr(settings, "JIREH_DETAILED_PROFILE_REHEARSAL", False) is True
            and settings.ROOT_URLCONF in ("jireh.schools.demo_urls", "jireh.schools.customer_workspace_urls")
            and policy.revision_id is None)


def _field(spec, year):
    kind, label, *choices = spec
    common = {"label": label, "required": False}
    if kind in ("money", "balance"):
        return forms.DecimalField(max_digits=9, decimal_places=2, min_value=0,
                                  max_value=Decimal(MAX_CENTS) / 100, **common)
    if kind == "percentage":
        return forms.DecimalField(max_digits=5, decimal_places=2, min_value=Decimal("0.01"), max_value=100, **common)
    if kind == "choice":
        return forms.ChoiceField(choices=(("", "Choose an answer"), *((v, v.replace("_", " ").title())
                                      for v in choices[0])), **common)
    if kind == "zip5":
        return forms.RegexField(
            r"^[0-9]{5}\Z", strip=False, max_length=5,
            help_text="Enter the five-digit ZIP for where the household lives. It helps identify local housing costs.",
            widget=forms.TextInput(attrs={"inputmode": "numeric", "autocomplete": "postal-code"}),
            **common,
        )
    if kind == "year":
        return forms.IntegerField(min_value=1900, max_value=year + 1, **common)
    if kind == "date":
        return forms.DateField(input_formats=["%Y-%m-%d"], widget=forms.DateInput(
            format="%Y-%m-%d", attrs={"type": "date"}), **common)
    return forms.CharField(max_length=80, **common)


class DetailForm(forms.Form):
    def __init__(self, *args, specs, year, **kwargs):
        super().__init__(*args, **kwargs)
        self.specs = specs
        for key, spec in specs.items():
            field = _field(spec, year)
            if self.prefix == "profile_housing":
                if key in OWNER_FIELDS:
                    field.widget.attrs["data-profile-tenure"] = "OWN"
                elif key in RENTER_FIELDS:
                    field.widget.attrs["data-profile-tenure"] = "RENT"
            if self.prefix in ("profile_income", "profile_assets") and key == "business":
                field.widget.attrs["data-profile-business-summary"] = "yes"
            if key in ("refinance_year", "refinance_amount"):
                field.widget.attrs["data-profile-conditional"] = "refinanced:YES"
            elif self.prefix.startswith("profile_vehicles-"):
                if key == "market_value":
                    field.widget.attrs["data-profile-conditional"] = "ownership:OWNED,FINANCED"
                elif key == "loan_balance":
                    field.widget.attrs["data-profile-conditional"] = "ownership:FINANCED"
                elif key == "payment_monthly":
                    field.widget.attrs["data-profile-conditional"] = "ownership:FINANCED,LEASED"
            elif self.prefix == "profile_circumstances" and key in ("income_change", "expected_income"):
                field.widget.attrs["data-profile-conditional"] = "income_changed:YES"
            self.fields[key] = field

    def row(self):
        row = {}
        for key, value in self.cleaned_data.items():
            if key == "DELETE" or value is None or value == "":
                continue
            kind = self.specs[key][0]
            row[key] = (int(value * 100) if kind in ("money", "balance", "percentage") else
                        value.isoformat() if kind == "date" else value)
        return row


def _initial(row, specs):
    return {key: (Decimal(value) / 100).quantize(Decimal("0.01")) if specs[key][0] in ("money", "balance", "percentage") else value
            for key, value in row.items()}


class DetailedProfileForms:
    def __init__(self, saved, policy, data=None):
        self.year = policy.reporting_year
        self.detailed_only = policy.detailed_treatment_sha256 is not None
        self.saved = saved.get("financial_profile", {})
        self.groups = []
        self.data = data
        for key, (title, specs, repeat) in GROUPS.items():
            prefix = "profile_" + key
            kwargs = {"specs": specs, "year": self.year}
            if repeat:
                initial = [_initial(row, specs) for row in self.saved.get(key, [])]
                cls = formset_factory(DetailForm, extra=1, can_delete=True, max_num=MAX_ROWS,
                                      validate_max=True, absolute_max=MAX_ROWS)
                formset = cls(data=data, prefix=prefix, initial=initial, form_kwargs=kwargs)
                self.groups.append({"key": key, "title": title, "prefix": prefix, "formset": formset,
                                    "count": len(initial), "presence": PRESENCE_FIELDS.get(key, "")})
            else:
                form = DetailForm(data=data, prefix=prefix, initial=_initial(self.saved.get(key, {}), specs),
                                  **kwargs)
                self.groups.append({"key": key, "title": title, "prefix": prefix, "form": form})

    def field_names(self):
        names = set()
        for group in self.groups:
            if "form" in group:
                names.update(field.html_name for field in group["form"])
            else:
                formset = group["formset"]
                names.update(field.html_name for form in (formset.management_form, *formset.forms) for field in form)
        return names

    def clean(self):
        profile = {"version": PROFILE_VERSION, "reporting_year": self.year}
        valid = True
        for group in self.groups:
            key = group["key"]
            if "form" in group:
                form = group["form"]
                if not form.is_valid() or not all(field.html_name in self.data for field in form):
                    valid = False
                elif form.row():
                    profile[key] = form.row()
                continue
            formset = group["formset"]
            if (not formset.is_valid() or formset.initial_form_count() != group["count"]
                    or formset.total_form_count() < group["count"]):
                valid = False
                continue
            rows = []
            for index, form in enumerate(formset.forms):
                if form.cleaned_data.get("DELETE"):
                    continue
                if not all(field.html_name in self.data for field in form if field.name != "DELETE"):
                    valid = False
                    continue
                row = form.row() if form.cleaned_data else {}
                if row:
                    rows.append(row)
                elif index < group["count"]:
                    valid = False
            if rows:
                profile[key] = rows
        if not valid:
            raise QuestionnaireValidationError("detailed_profile_invalid")
        # A new published-policy draft may save its household section first.
        # The empty profile binds the policy; review still requires completeness.
        if len(profile) == 2 and not self.saved and not self.detailed_only:
            return None
        return validate_detailed_profile(profile, reporting_year=self.year)
