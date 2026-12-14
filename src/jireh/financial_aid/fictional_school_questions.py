"""Fixed, versioned question fixtures for the disposable family workspace."""

from dataclasses import dataclass
from datetime import date
from re import fullmatch
from uuid import uuid5

from jireh.schools.demo_seed import DEMO_SCHOOL_A_CODE

from .questionnaire_validation import QuestionnaireValidationError, validate_typed_question_answer
from .school_question_versions import (
    FictionalSchoolQuestionCatalog, FictionalSchoolQuestionDefinition, ValidatedSchoolQuestionAnswer,
    incomplete_conditional_questions,
)


_FIXTURES = (
    ("example-checklist", "v1", "boolean", None, "Include the example checklist?"),
    ("example-worksheet", "v1", "enum", ("Worksheet A", "Worksheet B"), "Choose an example worksheet"),
    ("example-worksheet", "v2", "enum", ("Worksheet B", "Worksheet C"), "Choose an example worksheet"),
)


@dataclass(frozen=True, repr=False)
class FictionalSchoolQuestionSet:
    catalog: FictionalSchoolQuestionCatalog
    definitions: tuple[FictionalSchoolQuestionDefinition, ...]
    saved: tuple[ValidatedSchoolQuestionAnswer, ...]
    current: tuple[FictionalSchoolQuestionDefinition, ...]
    catalog_binding: tuple[int, str] | None

    def completion_missing(self):
        return incomplete_conditional_questions(self.current, self.saved)

    def validate(self, rows):
        return _validate_rows(self.catalog, self.definitions, rows)


def _validate_rows(catalog, definitions, rows):
    by_version = {(str(item.definition_id), item.version): item for item in definitions}
    if type(rows) is not list or len(rows) > len(by_version):
        raise QuestionnaireValidationError("school_question_rows_invalid")
    seen = set()
    results = []
    for row in rows:
        if (type(row) is not dict or type(row.get("definition_id")) is not str
                or type(row.get("definition_version")) is not str):
            raise QuestionnaireValidationError("school_question_rows_invalid")
        definition_id = row["definition_id"]
        definition = by_version.get((definition_id, row["definition_version"]))
        if definition is None or definition_id in seen:
            raise QuestionnaireValidationError("school_question_binding_invalid")
        results.append(catalog.validate_answer(
            school_id=definition.school_id, academic_year_id=definition.academic_year_id,
            definition_id=definition.definition_id, definition_version=definition.version, record=row,
        ))
        seen.add(definition_id)
    return tuple(results)


def school_questions_for_draft(draft, saved_rows, *, correction_reanswer=False):
    """Pin existing answers to their historical definitions and use current versions for new answers."""
    definitions = ()
    if (draft.school.code == DEMO_SCHOOL_A_CODE
            and draft.academic_year.name == "2026-27"
            and draft.academic_year.start_date == date(2026, 8, 1)
            and draft.academic_year.end_date == date(2027, 6, 30)):
        definitions = tuple(FictionalSchoolQuestionDefinition(
            school_id=draft.school_id, academic_year_id=draft.academic_year_id,
            definition_id=uuid5(draft.academic_year_id, f"jireh-fixture:{key}"),
            question_key=key, version=version, answer_type=answer_type, enum_options=options,
        ) for key, version, answer_type, options, _ in _FIXTURES)
    from .models import SyntheticSchoolQuestionRevision

    if type(saved_rows) is not list:
        raise QuestionnaireValidationError("school_question_rows_invalid")
    revisions = SyntheticSchoolQuestionRevision.objects.filter(school_id=draft.school_id,
        academic_year_id=draft.academic_year_id).order_by("-revision")
    latest = revisions.first()
    historical = set()
    for row in saved_rows:
        if type(row) is dict and type(row.get("definition_version")) is str:
            match = fullmatch(r"school-r([1-9][0-9]{0,9})", row["definition_version"])
            if match and int(match[1]) <= 2147483647:
                historical.add(int(match[1]))
    if latest:
        historical.discard(latest.revision)
    current = latest.as_definitions() if latest else tuple(
        {definition.definition_id: definition for definition in definitions}.values())
    all_definitions = (*definitions, *(item for revision in revisions.filter(revision__in=historical)
                                       for item in revision.as_definitions()),
                       *(current if latest else ()))
    catalog = FictionalSchoolQuestionCatalog(all_definitions)
    saved = _validate_rows(catalog, all_definitions, saved_rows)
    # Current unanswered questions use the latest published catalog. Existing
    # answers retain their exact version, options and label, even after retirement.
    selected = {definition.definition_id: definition for definition in current}
    selected.update({answer.definition.definition_id: answer.definition for answer in saved})
    if correction_reanswer:
        # An already submitted snapshot cannot save an incomplete draft to
        # clear a now-incompatible answer. Permit an explicit new answer in a
        # correction proposal, only for questions involved in current rules.
        # Never rewrite the original encrypted answer or its historical label.
        involved = {key for item in current if item.required_when is not None
                    for key in (item.question_key, item.required_when.question_key)}
        answers_by_id = {answer.definition.definition_id: answer for answer in saved}
        for item in current:
            previous = answers_by_id.get(item.definition_id)
            if item.question_key not in involved or previous is None:
                continue
            try:
                validate_typed_question_answer(value=previous.value, answer_type=item.answer_type,
                                               enum_options=item.enum_options)
            except QuestionnaireValidationError:
                selected[item.definition_id] = item
    return FictionalSchoolQuestionSet(catalog, tuple(selected.values()), saved, current,
                                      (latest.revision, latest.catalog_sha256) if latest else None)


def fictional_question_label(definition):
    if definition.label is not None:
        return definition.label
    return next(label for key, version, _, _, label in _FIXTURES
                if key == definition.question_key and version == definition.version)
