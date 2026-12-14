"""Pure school-question version contracts for disposable fictional fixtures."""

from dataclasses import dataclass
from hashlib import sha256
import json
import re
from uuid import UUID, uuid5

from .questionnaire_validation import (
    QuestionnaireValidationError,
    validate_typed_question_answer,
    validate_typed_question_definition,
)


_QUESTION_KEY = re.compile(r"[a-z0-9][a-z0-9_-]{0,79}")
_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,159}")


@dataclass(frozen=True, slots=True, repr=False)
class SchoolQuestionCondition:
    """A single exact typed equality against an independent question."""

    question_key: str
    equals: bool | str

    def __post_init__(self):
        if (type(self.question_key) is not str or _QUESTION_KEY.fullmatch(self.question_key) is None
                or type(self.equals) not in (bool, str)):
            raise QuestionnaireValidationError("school_question_condition_invalid")
        if type(self.equals) is str:
            _catalog_text(self.equals, 80)


@dataclass(frozen=True, slots=True, repr=False)
class FictionalSchoolQuestionDefinition:
    """One version of a fictional question. The definition ID spans its versions."""

    school_id: UUID
    academic_year_id: UUID
    definition_id: UUID
    question_key: str
    version: str
    answer_type: str
    enum_options: tuple[str, ...] | None = None
    label: str | None = None
    required_when: SchoolQuestionCondition | None = None

    def __post_init__(self):
        if any(type(value) is not UUID or value.int == 0
               for value in (self.school_id, self.academic_year_id, self.definition_id)):
            raise QuestionnaireValidationError("question_definition_scope_invalid")
        if (type(self.question_key) is not str or _QUESTION_KEY.fullmatch(self.question_key) is None
                or type(self.version) is not str or _VERSION.fullmatch(self.version) is None):
            raise QuestionnaireValidationError("question_definition_identity_invalid")
        validate_typed_question_definition(answer_type=self.answer_type, enum_options=self.enum_options)
        if self.label is not None:
            _catalog_text(self.label, 120)
        if self.required_when is not None and (type(self.required_when) is not SchoolQuestionCondition
                or self.required_when.question_key == self.question_key):
            raise QuestionnaireValidationError("school_question_condition_invalid")


@dataclass(frozen=True, slots=True, repr=False)
class ValidatedSchoolQuestionAnswer:
    definition: FictionalSchoolQuestionDefinition
    value: bool | str


@dataclass(frozen=True, slots=True, repr=False)
class FictionalSchoolQuestionCatalog:
    """Immutable caller-supplied versions, with no implicit current version."""

    definitions: tuple[FictionalSchoolQuestionDefinition, ...]

    def __post_init__(self):
        if type(self.definitions) is not tuple:
            raise QuestionnaireValidationError("question_catalog_invalid")
        bindings_by_id = {}
        ids_by_binding = {}
        versions = set()
        for definition in self.definitions:
            if type(definition) is not FictionalSchoolQuestionDefinition:
                raise QuestionnaireValidationError("question_catalog_invalid")
            definition_id = definition.definition_id
            binding = (definition.school_id, definition.academic_year_id, definition.question_key)
            version = (definition_id, definition.version)
            if (bindings_by_id.setdefault(definition_id, binding) != binding
                    or ids_by_binding.setdefault(binding, definition_id) != definition_id
                    or version in versions):
                raise QuestionnaireValidationError("question_catalog_conflict")
            versions.add(version)
        by_key = {(item.school_id, item.academic_year_id, item.version, item.question_key): item
                  for item in self.definitions}
        for definition in self.definitions:
            condition = definition.required_when
            if condition is None:
                continue
            controller = by_key.get((definition.school_id, definition.academic_year_id,
                                     definition.version, condition.question_key))
            if controller is None or controller.required_when is not None:
                raise QuestionnaireValidationError("school_question_condition_invalid")
            validate_typed_question_answer(value=condition.equals, answer_type=controller.answer_type,
                                           enum_options=controller.enum_options)

    def validate_answer(
        self, *, school_id: UUID, academic_year_id: UUID, definition_id: UUID,
        definition_version: str, record: object,
    ) -> ValidatedSchoolQuestionAnswer:
        """Validate against a version selected by an independently authorized caller."""
        if (any(type(value) is not UUID for value in (school_id, academic_year_id, definition_id))
                or type(definition_version) is not str):
            raise QuestionnaireValidationError("question_version_unavailable")
        definition = next((item for item in self.definitions if (
            item.school_id == school_id and item.academic_year_id == academic_year_id
            and item.definition_id == definition_id and item.version == definition_version
        )), None)
        if definition is None:
            raise QuestionnaireValidationError("question_version_unavailable")
        if type(record) is not dict or set(record) != {"definition_id", "definition_version", "answer"}:
            raise QuestionnaireValidationError("question_answer_record_invalid")
        if (type(record["definition_id"]) is not str or record["definition_id"] != str(definition_id)
                or type(record["definition_version"]) is not str
                or record["definition_version"] != definition_version):
            raise QuestionnaireValidationError("question_answer_binding_invalid")
        value = validate_typed_question_answer(
            value=record["answer"], answer_type=definition.answer_type,
            enum_options=definition.enum_options,
        )
        return ValidatedSchoolQuestionAnswer(definition=definition, value=value)

def _catalog_text(value, maximum):
    if (type(value) is not str or not 1 <= len(value) <= maximum or value != value.strip()
            or any(ord(char) < 32 or 127 <= ord(char) < 160 for char in value)):
        raise QuestionnaireValidationError("school_question_catalog_invalid")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise QuestionnaireValidationError("school_question_catalog_invalid") from None
    return value


def normalize_question_catalog(payload):
    """Explicit synthetic boolean/enum definitions and bounded conditional requiredness."""
    if type(payload) is not dict or set(payload) != {"questions"}:
        raise QuestionnaireValidationError("school_question_catalog_invalid")
    questions = payload["questions"]
    if type(questions) is not list or len(questions) > 32:
        raise QuestionnaireValidationError("school_question_catalog_invalid")
    seen = set()
    normalized = []
    for row in questions:
        fields = {"question_key", "label", "answer_type", "enum_options"}
        if type(row) is not dict or set(row) not in (fields, fields | {"required_when"}):
            raise QuestionnaireValidationError("school_question_catalog_invalid")
        key = row["question_key"]
        # Version inputs append this suffix to each answer field name.
        # Reserve it across revisions, including keys of retired saved answers.
        if (type(key) is not str or _QUESTION_KEY.fullmatch(key) is None
                or key.endswith("-version") or key in seen):
            raise QuestionnaireValidationError("school_question_catalog_invalid")
        seen.add(key)
        label = _catalog_text(row["label"], 120)
        options = row["enum_options"]
        if options is not None:
            if type(options) is not list or not 1 <= len(options) <= 16:
                raise QuestionnaireValidationError("school_question_catalog_invalid")
            options = [_catalog_text(option, 80) for option in options]
        validate_typed_question_definition(answer_type=row["answer_type"],
            enum_options=tuple(options) if options is not None else None)
        definition = dict(question_key=key, label=label, answer_type=row["answer_type"], enum_options=options)
        if "required_when" in row:
            raw = row["required_when"]
            if type(raw) is not dict or set(raw) != {"question_key", "equals"}:
                raise QuestionnaireValidationError("school_question_condition_invalid")
            condition = SchoolQuestionCondition(**raw)
            definition["required_when"] = {"question_key": condition.question_key, "equals": condition.equals}
        normalized.append(definition)
    by_key = {row["question_key"]: row for row in normalized}
    for row in normalized:
        condition = row.get("required_when")
        if condition is None:
            continue
        controller = by_key.get(condition["question_key"])
        if controller is None or "required_when" in controller:
            raise QuestionnaireValidationError("school_question_condition_invalid")
        options = controller["enum_options"]
        validate_typed_question_answer(value=condition["equals"], answer_type=controller["answer_type"],
                                       enum_options=tuple(options) if options is not None else None)
    result = {"questions": normalized}
    if len(json.dumps(result, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")) > 60000:
        raise QuestionnaireValidationError("school_question_catalog_invalid")
    return result


def school_question_catalog_digest(payload):
    content = normalize_question_catalog(payload)
    return sha256(json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                             allow_nan=False).encode("utf-8")).hexdigest()


def school_question_catalog_definitions(payload, *, school_id, academic_year_id, revision):
    if (type(revision) is not int or not 1 <= revision <= 2147483647
            or any(type(value) is not UUID or value.int == 0 for value in (school_id, academic_year_id))):
        raise QuestionnaireValidationError("school_question_catalog_invalid")
    # Preserve the existing fixture definition UUID namespace for matching keys.
    return tuple(FictionalSchoolQuestionDefinition(school_id=school_id, academic_year_id=academic_year_id,
        definition_id=uuid5(academic_year_id, "jireh-fixture:" + row["question_key"]),
        question_key=row["question_key"], version=f"school-r{revision}", answer_type=row["answer_type"],
        enum_options=tuple(row["enum_options"]) if row["enum_options"] is not None else None,
        label=row["label"], required_when=SchoolQuestionCondition(**row["required_when"])
        if "required_when" in row else None) for row in normalize_question_catalog(payload)["questions"])


def incomplete_conditional_questions(current, saved):
    """Return current question keys needing answers before completion, not draft saving.

    Historical answers remain pinned. Only values still valid under the current
    typed definition can satisfy a current conditional requirement. A missing
    or incompatible controller never silently makes a condition false.
    """
    if not any(item.required_when is not None for item in current):
        return ()
    catalog = FictionalSchoolQuestionCatalog(current)
    if len({(item.school_id, item.academic_year_id, item.version) for item in current}) > 1:
        raise QuestionnaireValidationError("school_question_condition_invalid")
    by_key = {item.question_key: item for item in catalog.definitions}
    by_id = {}
    for answer in saved:
        if type(answer) is not ValidatedSchoolQuestionAnswer:
            raise QuestionnaireValidationError("school_question_condition_invalid")
        definition = answer.definition
        if definition.definition_id in by_id:
            raise QuestionnaireValidationError("school_question_condition_invalid")
        by_id[definition.definition_id] = answer

    def compatible(definition):
        answer = by_id.get(definition.definition_id)
        if (answer is None or answer.definition.school_id != definition.school_id
                or answer.definition.academic_year_id != definition.academic_year_id
                or answer.definition.question_key != definition.question_key):
            return None
        try:
            return validate_typed_question_answer(value=answer.value, answer_type=definition.answer_type,
                                                  enum_options=definition.enum_options)
        except QuestionnaireValidationError:
            return None

    missing = set()
    for definition in current:
        condition = definition.required_when
        if condition is None:
            continue
        controller = by_key[condition.question_key]
        value = compatible(controller)
        if value is None:
            missing.add(controller.question_key)
        elif value == condition.equals and compatible(definition) is None:
            missing.add(definition.question_key)
    return tuple(item.question_key for item in current if item.question_key in missing)
