"""Bilingual display preserves scoring and does not expose answer keys; no database is used."""

import unittest
from copy import deepcopy
from unittest.mock import patch

from flask import Flask

from app.models.test import Test as OnlineTest
from app.routes.test_routes import test_bp
from app.services.tests.test_management_service import TestManagementService, TestServiceError
from app.services.tests.test_scoring import calculate_test_score
from app.services.tests.translations import public_display_translations
from app.services.interviews.questionnaire import validate_bank, generate_questions, grade_answers
from app.services.interviews.questionnaire_service import InterviewQuestionnaireService


class TestDisplayTranslationsTest(unittest.TestCase):
    def test_english_questions_keep_the_french_source_and_scoring_indices(self):
        original = {"question": "Combien font deux et deux ?", "type": "qcm_simple", "options": ["Trois", "Quatre"],
                    "correctAnswer": 1, "score": 5, "translations": {"en": {"question": "What is two plus two?", "options": ["Three", "Four"]}}}
        source = deepcopy(original)
        questions = TestManagementService._build_questions([original])
        self.assertEqual(source, original)
        self.assertEqual(source["question"], questions[0].question)
        self.assertEqual(source["options"], questions[0].options)
        self.assertEqual(source["translations"], questions[0].translations)
        self.assertEqual(100, calculate_test_score(questions, {"0": 1}))
        self.assertEqual(0, calculate_test_score(questions, {"0": 0}))
        legacy = {key: value for key, value in source.items() if key != "translations"}
        self.assertEqual({}, TestManagementService._build_questions([legacy])[0].translations)

    def test_incomplete_or_answer_bearing_translation_is_rejected(self):
        source = {"question": "Question", "type": "qcm_simple", "options": ["A", "B"], "correctAnswer": 1, "score": 5}
        for invalid in [
            {"en": {"question": "English", "options": ["Only one"]}},
            {"en": {"question": "English"}},
            {"en": {"question": "English", "options": ["Same", "same"]}},
            {"en": {"question": "English", "options": ["A", "B"], "correctAnswer": 1}},
            {"en": {"question": {"correctAnswer": 1}, "options": ["A", "B"]}},
            {"de": {"question": "Deutsch"}},
        ]:
            with self.subTest(invalid=invalid), self.assertRaises(TestServiceError):
                TestManagementService._build_questions([{**source, "translations": invalid}])

    def test_candidate_content_has_english_display_but_no_nested_answer_keys(self):
        questions = TestManagementService._build_questions([{
            "question": "Deux plus deux", "type": "qcm_simple", "options": ["Trois", "Quatre"], "correctAnswer": 1,
            "translations": {"en": {"question": "Two plus two", "options": ["Three", "Four"]}},
        }])
        model = OnlineTest(title="Français", referentiel="dev-web-mobile", duration=5, scheduledDate="2030-01-01",
                           scheduledTime="12:00", passingScore=70, totalQuestions=1, questions=questions,
                           translations={"en": {"title": "English", "description": "Instructions"}})
        app = Flask(__name__)
        app.register_blueprint(test_bp, url_prefix="/api")
        with patch("app.routes.test_routes.test_access_service.content_access"), patch(
            "app.routes.test_routes.test_management_service.get_test", return_value=model,
        ):
            response = app.test_client().post("/api/tests/synthetic/content", json={"email": "test@example.org", "phone": "+220870123456"})
        self.assertEqual(200, response.status_code)
        data = response.json["data"]
        self.assertEqual("English", data["translations"]["en"]["title"])
        self.assertEqual("Two plus two", data["questions"][0]["translations"]["en"]["question"])
        self.assertNotIn("correctAnswer", response.get_data(as_text=True))
        self.assertNotIn("correctAnswers", response.get_data(as_text=True))
        safe = public_display_translations({"en": {"question": "English", "options": [{"correctAnswer": 1}], "correctAnswer": 1}}, question=True)
        self.assertEqual({"en": {"question": "English"}}, safe)

    def test_interview_bank_english_is_kept_in_an_independent_snapshot_without_changing_scores(self):
        rows = [
            {"section": "technique", "profile": "avec", "topic": "Calcul", "prompt": "Deux plus deux ?",
             "options": ["Trois", "Quatre", "Cinq", ""], "correct": "B", "points": 5,
             "translations": {"en": {"prompt": "Two plus two?", "topic": "Arithmetic", "options": ["Three", "Four", "Five", ""]}}},
            {"section": "motivation", "profile": "tous", "topic": "Projet", "prompt": "Votre projet ?", "options": [], "correct": "", "points": 5},
            {"section": "social", "profile": "tous", "topic": "Disponibilité", "prompt": "Vos disponibilités ?", "options": [], "correct": "", "points": 5},
        ]
        bank, errors = validate_bank(rows)
        self.assertEqual([], errors)
        config = {section: {"count": 1, "weight": weight} for section, weight in (("technique", 50), ("motivation", 30), ("social", 20))}
        snapshot = generate_questions(bank, "avec", config)
        answers = {question["id"]: "B" if question["options"] else {"points": 5, "comment": "OK"} for question in snapshot}
        without_translations = [{key: value for key, value in question.items() if key != "translations"} for question in snapshot]
        self.assertEqual(grade_answers(without_translations, answers, complete=True), grade_answers(snapshot, answers, complete=True))
        bank[0]["translations"]["en"]["options"][0] = "Edited later"
        self.assertEqual("Three", snapshot[0]["translations"]["en"]["options"][0])

    def test_interview_display_excludes_answers_nested_in_translation_metadata(self):
        question = {"id": "1", "options": ["Un", "Deux"], "correct": "B", "translations": {
            "en": {"prompt": "Choose", "options": ["One", "Two"], "correct": "B"},
        }}
        result = InterviewQuestionnaireService._serialize({"questions": [question]})
        self.assertNotIn("correct", str(result))
        self.assertEqual("Choose", result["questions"][0]["translations"]["en"]["prompt"])


if __name__ == "__main__":
    unittest.main()
