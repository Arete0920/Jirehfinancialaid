"""Explicit household declarations; member identity is supplied by trusted evidence."""
from uuid import UUID

from .questionnaire_candidate import V1_ENUM_CHOICES, _scoped_member
from .questionnaire_validation import QuestionnaireValidationError

EMPLOYMENT_CHOICES = ("FULL_TIME", "PART_TIME", "SELF_EMPLOYED", "NOT_EMPLOYED", "RETIRED", "OTHER")
DEPENDENT_AGE_BANDS = ("UNDER_6", "AGE_6_11", "AGE_12_17", "AGE_18_AND_OVER")
OPTIONAL_MEMBER_FIELDS = ("employment", "dependent_age_band")

_REQUIRED = frozenset(("member_id", "role", "relationship", "resides_in_household", "financial_contributor"))


def _invalid():
    raise QuestionnaireValidationError("household_declarations_invalid")


def _identifier(value):
    if type(value) is not str:
        _invalid()
    try:
        identifier = UUID(value)
    except ValueError:
        _invalid()
    if not identifier.int or str(identifier) != value:
        _invalid()
    return value


def validate_household_declaration_shape(rows, *, authorized_member_ids):
    """Validate saved shape without resolving mutable live student relationships."""
    if (type(authorized_member_ids) is not tuple or not 1 <= len(authorized_member_ids) <= 32
            or type(rows) is not list or len(rows) != len(authorized_member_ids)):
        _invalid()
    # This validates canonical, nonzero, unique IDs as well as their trusted scope.
    _scoped_member(authorized_member_ids[0], authorized_member_ids)
    normalized = []
    for row, member_id in zip(rows, authorized_member_ids):
        if (type(row) is not dict or not _REQUIRED.issubset(row)
                or set(row) - (_REQUIRED | {"student_link_id", *OPTIONAL_MEMBER_FIELDS})
                or row["member_id"] != member_id):
            _invalid()
        for field in ("role", "relationship"):
            if (type(row[field]) is not str
                    or row[field] not in V1_ENUM_CHOICES[f"household.members[].{field}"]):
                _invalid()
        if any(type(row[field]) is not bool for field in ("resides_in_household", "financial_contributor")):
            _invalid()
        if ("employment" in row and (row["role"] != "ADULT" or row["employment"] not in EMPLOYMENT_CHOICES)
                or "dependent_age_band" in row and (row["role"] not in ("STUDENT", "DEPENDENT")
                                                   or row["dependent_age_band"] not in DEPENDENT_AGE_BANDS)):
            _invalid()
        link = row.get("student_link_id")
        if link is not None:
            _identifier(link)
        normalized.append({**row, "student_link_id": link})
    return normalized


def validate_household_declarations(rows, *, authorized_member_ids,
                                    authorized_student_link_ids, previous_rows=(), allow_roster_change=False):
    """New links need current scope; unchanged links retain their saved meaning."""
    normalized = validate_household_declaration_shape(rows, authorized_member_ids=authorized_member_ids)
    if allow_roster_change:
        links = [row["student_link_id"] for row in normalized if row["student_link_id"] is not None]
        if len(links) != len(set(links)):
            _invalid()
    if (previous_rows and not allow_roster_change
            and tuple(row["member_id"] for row in previous_rows) != authorized_member_ids):
        raise QuestionnaireValidationError("questionnaire_policy_binding_mismatch")
    current_links = frozenset(authorized_student_link_ids)
    previous_links = {row["member_id"]: row.get("student_link_id") for row in previous_rows}
    for row in normalized:
        link = row["student_link_id"]
        if (link is not None and link not in current_links
                and link != previous_links.get(row["member_id"])):
            raise QuestionnaireValidationError("household_student_link_scope_denied")
    return normalized


def household_member_choices(answers, fallback):
    """Saved declarations label existing identities; flags never change authority."""
    rows = answers.get("household", {}).get("members", [])
    if not rows:
        return tuple(fallback)
    return tuple((row["member_id"], f"Household member {index} ({row['role'].title()})")
                 for index, row in enumerate(rows, 1))


def household_declaration_rows(answers):
    """Display immutable answers without looking up current names or relationships."""
    labels = dict(household_member_choices(answers, ()))
    return [{"member_id": row["member_id"], "label": labels[row["member_id"]],
             "role": row["role"].replace("_", " ").title(),
             "relationship": row["relationship"].replace("_", " ").title(),
             "resides_in_household": "Yes" if row["resides_in_household"] else "No",
             "financial_contributor": "Yes" if row["financial_contributor"] else "No",
             "student_link_id": row.get("student_link_id") or ""}
            for row in answers.get("household", {}).get("members", [])]
