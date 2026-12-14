"""Bounded conditional school-question contract; no deployment or live policy."""
from dataclasses import replace
import unittest
from uuid import uuid4

from .questionnaire_validation import QuestionnaireValidationError
from .school_question_versions import (
    FictionalSchoolQuestionCatalog, SchoolQuestionCondition, ValidatedSchoolQuestionAnswer,
    incomplete_conditional_questions, normalize_question_catalog, school_question_catalog_definitions,
    school_question_catalog_digest,
)


class ConditionalSchoolQuestionTests(unittest.TestCase):
    def setUp(self):
        self.school, self.year = uuid4(), uuid4()
        self.root = dict(question_key="check", label="Check?", answer_type="boolean", enum_options=None)
        self.target = dict(question_key="worksheet", label="Worksheet?", answer_type="enum", enum_options=["A", "B"])
        self.condition = {"question_key": "check", "equals": False}
        self.payload = {"questions": [self.root, self.target | {"required_when": self.condition}]}
        self.current = self.definitions(self.payload)
        self.controller, self.dependent = self.current

    def definitions(self, payload, revision=1):
        return school_question_catalog_definitions(payload, school_id=self.school, academic_year_id=self.year,
                                                   revision=revision)

    def answer(self, definition, value):
        catalog = FictionalSchoolQuestionCatalog(self.current)
        return catalog.validate_answer(school_id=self.school, academic_year_id=self.year,
            definition_id=definition.definition_id, definition_version=definition.version,
            record={"definition_id": str(definition.definition_id), "definition_version": definition.version,
                    "answer": value})

    def missing(self, *saved):
        return incomplete_conditional_questions(self.current, saved)

    def test_legacy_catalog_digest_and_definition_ids_unchanged(self):
        legacy = {"questions": [self.root, self.target]}
        self.assertEqual(normalize_question_catalog(legacy), legacy)
        self.assertEqual(school_question_catalog_digest(legacy),
                         "d40016e962f580e70e0a9159e10763cbe7c580670fa3cb2d2322a36d3e4b838e")
        old = self.definitions(legacy)
        self.assertEqual([q.definition_id for q in old], [q.definition_id for q in self.current])
        self.assertNotEqual(school_question_catalog_digest(self.payload), school_question_catalog_digest(legacy))
        self.assertEqual(incomplete_conditional_questions(old, ()), ())

    def test_missing_controller_and_explicit_false_are_distinct(self):
        self.assertEqual(self.missing(), ("check",))
        self.assertEqual(self.missing(self.answer(self.controller, True)), ())
        false = self.answer(self.controller, False)
        self.assertIs(false.value, False)
        self.assertEqual(self.missing(false), ("worksheet",))
        self.assertEqual(self.missing(false, self.answer(self.dependent, "A")), ())
        self.assertEqual(self.missing(self.answer(self.dependent, "A")), ("check",))

    def test_enum_condition_uses_exact_listed_choice(self):
        enum = self.target | {"question_key": "choice"}
        conditional = self.root | {"required_when": {"question_key": "choice", "equals": "A"}}
        self.current = self.definitions({"questions": [conditional, enum]})
        dependent, controller = self.current
        self.assertEqual(self.missing(self.answer(controller, "B")), ())
        self.assertEqual(self.missing(self.answer(controller, "A")), ("check",))
        self.assertEqual(self.missing(self.answer(controller, "A"), self.answer(dependent, False)), ())

    def test_reject_unknown_self_chained_cyclic_and_untyped_conditions(self):
        for condition in (None, [], {"question_key": "missing", "equals": True},
                          {"question_key": "worksheet", "equals": "A"},
                          {"question_key": "check", "equals": 0},
                          {"question_key": "check", "equals": "false"},
                          {"question_key": "check", "equals": False, "expression": "unsafe"},
                          {"question_key": "check"}):
            with self.subTest(condition=condition), self.assertRaises(QuestionnaireValidationError):
                normalize_question_catalog({"questions": [self.root, self.target | {"required_when": condition}]})
        root = self.root | {"required_when": {"question_key": "worksheet", "equals": "A"}}
        with self.assertRaises(QuestionnaireValidationError):
            normalize_question_catalog({"questions": [root, self.target | {"required_when": self.condition}]})
        independent = self.root | {"question_key": "other"}
        chained = self.root | {"required_when": {"question_key": "other", "equals": True}}
        with self.assertRaises(QuestionnaireValidationError):
            normalize_question_catalog({"questions": [independent, chained, self.target | {"required_when": self.condition}]})
        with self.assertRaises(QuestionnaireValidationError):
            normalize_question_catalog({"questions": [self.target, self.root | {
                "required_when": {"question_key": "worksheet", "equals": "not-listed"}}]})

    def test_exact_version_scope_cannot_resolve_foreign_controller(self):
        for changes in ({"version": "school-r2"}, {"school_id": uuid4()}, {"academic_year_id": uuid4()}):
            with self.subTest(changes=changes), self.assertRaises(QuestionnaireValidationError):
                FictionalSchoolQuestionCatalog((replace(self.controller, **changes), self.dependent))
        foreign = replace(self.controller, school_id=uuid4())
        self.assertEqual(self.missing(ValidatedSchoolQuestionAnswer(foreign, False)), ("check",))

    def test_historical_compatible_values_preserve_history_incompatible_values_hold(self):
        old_controller, old_target = self.current
        answers = (self.answer(old_controller, False), self.answer(old_target, "A"))
        changed = {"questions": [self.root, self.target | {"label": "New label?", "enum_options": ["A", "C"],
                                                            "required_when": self.condition}]}
        self.current = self.definitions(changed, revision=2)
        self.assertEqual(self.missing(*answers), ())
        self.assertEqual(answers[1].definition.label, "Worksheet?")
        self.current = self.definitions({"questions": [self.root, self.target | {"enum_options": ["B", "C"],
                                                            "required_when": self.condition}]}, revision=3)
        self.assertEqual(self.missing(*answers), ("worksheet",))
        root = self.root | {"answer_type": "enum", "enum_options": ["Y", "N"]}
        self.current = self.definitions({"questions": [root, self.target | {
            "required_when": {"question_key": "check", "equals": "N"}}]}, revision=4)
        self.assertEqual(self.missing(*answers), ("check",))

    def test_definition_objects_reject_mutable_and_self_referential_conditions(self):
        for invalid in ({"question_key": "check", "equals": False}, SchoolQuestionCondition("worksheet", "A")):
            with self.assertRaises(QuestionnaireValidationError):
                replace(self.dependent, required_when=invalid)
