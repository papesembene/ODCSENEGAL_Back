"""No database: optional editorial copy cannot rename or change business fields."""

import unittest
from copy import deepcopy

from app.services.portal_content_service import PortalContentService, PortalContentServiceError
from app.services.trainings.schema import validate_training, TrainingCatalogError


class EditorialTranslationsTest(unittest.TestCase):
    def test_portal_english_copy_is_optional_and_keeps_french_content_and_links(self):
        source = {"type": "news", "title": "Actualité", "linkUrl": "/odc/candidatures", "translations": {
            "en": {"title": "News", "summary": "Summary", "body": "Article", "category": "News", "linkLabel": "Apply"}}}
        original = deepcopy(source)
        result = PortalContentService._normalize_payload(source)
        self.assertEqual(source, original)
        self.assertEqual("Actualité", result["title"])
        self.assertEqual("/odc/candidatures", result["link_url"])
        self.assertEqual("Apply", result["translations"]["en"]["linkLabel"])
        for english in [{"linkUrl": "https://other.example"}, {"priority": 1000}, {"title": {"bad": 1}}]:
            with self.subTest(english=english), self.assertRaises(PortalContentServiceError):
                PortalContentService._normalize_payload({"translations": {"en": english}})

    def test_training_translation_cannot_alter_admission_rules_or_identifiers(self):
        source = {"title": "Formation", "level": "BTS / Agé de 18 à 30 ans", "durationMonths": 6,
                  "status": "draft", "siteIds": ["dakar"], "translations": {"en": {
                      "title": "Course", "description": "Description", "skills": ["Objective"], "careers": "Careers"}}}
        original = deepcopy(source)
        result = validate_training(source)
        self.assertEqual(original, source)
        self.assertEqual(original["level"], result["level"])
        self.assertEqual(["dakar"], result["siteIds"])
        self.assertEqual(["Objective"], result["translations"]["en"]["skills"])
        for english in [{"code": "renamed"}, {"level": "No minimum"}, {"skills": [{"bad": 1}]}]:
            with self.subTest(english=english), self.assertRaises(TrainingCatalogError):
                validate_training({**source, "translations": {"en": english}})
