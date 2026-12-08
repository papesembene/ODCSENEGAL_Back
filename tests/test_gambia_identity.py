"""Identity-document support tested with in-memory models and fake repositories only."""

import unittest
from copy import deepcopy
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

from flask import Flask

from app.models.candidature import Candidature
from app.routes.candidature_routes import candidature_public_bp
from app.services.candidatures.identity import identity_values, typed_identity_number
from app.services.candidatures.service import CandidatureService, CandidatureServiceError
from tests import test_candidature_service as fixtures
from tests.test_candidature_service import FakeCampaignService, FakeRepository


class GambiaIdentityTest(unittest.TestCase):
    def setUp(self):
        self.repository = Mock(wraps=FakeRepository())
        self.service = CandidatureService(repository=self.repository, now=lambda: datetime(2026, 6, 25),
                                          campaign_service=FakeCampaignService())
        self.payload = {**fixtures.CandidatureServiceTest._valid_payload(), "id_type": "gambia_national_id",
                        "cni_or_passport_number": "00123456789"}
        self.addCleanup(patch.stopall)
        patch("socket.socket.connect", side_effect=AssertionError("Identity unit tests must never connect to a network")).start()

    def test_gambian_numbers_do_not_inherit_senegalese_lengths_and_keep_leading_zeroes(self):
        for number in ("00123456789", "001234567890", "123456789", "GM2026AB123", "A" * 32):
            with self.subTest(number=number):
                self.assertEqual(number, typed_identity_number("gambia_national_id", number))
        self.assertEqual("GM001234", typed_identity_number("gambia_national_id", " gm001234 "))
        for number in ("", "   ", "A" * 33, "12 3456789", "123-456789", "<script>", "۱۲۳۴۵۶۷۸۹۰۱", 123456789, None):
            with self.subTest(invalid=number), self.assertRaisesRegex(ValueError, "carte nationale gambienne"):
                typed_identity_number("gambia_national_id", number)

    def test_explicit_cni_and_passport_keep_existing_number_lengths(self):
        for number in ("A123456789012", "A1234567890123"):
            self.assertEqual(number, typed_identity_number("cni", number))
        for number in ("AB123456", "AB1234567"):
            self.assertEqual(number, typed_identity_number("passport", number))
        for identity_type, number in (("cni", "123456789"), ("passport", "1234567890"), ("passport", "1234-678")):
            with self.subTest(identity_type=identity_type), self.assertRaises(ValueError):
                typed_identity_number(identity_type, number)

    def test_untyped_legacy_numbers_are_not_inferred_reformatted_or_rejected(self):
        legacy = {"cni_or_passport_number": " historic-Passport ", "nationality": "Gambienne"}
        before = deepcopy(legacy)
        self.assertEqual((None, " historic-Passport "), identity_values(legacy))
        self.assertEqual(before, legacy)
        payload = fixtures.CandidatureServiceTest._valid_payload()
        candidate = self.service.submit(payload)
        self.assertEqual(payload["cni_or_passport_number"], candidate.cni_or_passport_number)
        self.assertFalse(hasattr(candidate, "id_type"))

    def test_typed_submission_stores_document_type_and_canonical_number_without_country_restrictions(self):
        before = deepcopy(self.payload)
        self.payload["cni_or_passport_number"] = " gm001234 "
        candidate = self.service.submit(self.payload)
        self.assertEqual("gambia_national_id", candidate.id_type)
        self.assertEqual("GM001234", candidate.cni_or_passport_number)
        self.assertEqual("Sénégalaise", candidate.nationality, "The chosen document type does not infer citizenship or admission")
        self.assertEqual("dakar", candidate.training_site)
        self.repository.find_by_identity_number.assert_called_once_with("GM001234")
        self.assertEqual("00123456789", before["cni_or_passport_number"])
        self.assertEqual(" gm001234 ", self.payload["cni_or_passport_number"], "Submission does not rewrite the caller's input")

    def test_invalid_types_and_numbers_are_rejected_before_any_repository_lookup(self):
        for identity_type, number in ((None, "00123456789"), ([], "00123456789"), ("unknown", "00123456789"),
                                      ("gambia_national_id", "12 345"), ("cni", "123"), ("passport", "123")):
            with self.subTest(identity_type=identity_type), self.assertRaises(CandidatureServiceError) as error:
                self.service.submit({**self.payload, "id_type": identity_type, "cni_or_passport_number": number})
            self.assertEqual(400, error.exception.status_code)
        self.repository.find_by_email.assert_not_called()
        self.repository.find_by_identity_number.assert_not_called()
        self.repository.create.assert_not_called()
        self.repository.save.assert_not_called()

    def test_existing_document_uniqueness_and_cross_document_identity_checks_still_apply(self):
        self.repository.find_by_identity_number.return_value = True
        with self.assertRaisesRegex(CandidatureServiceError, "numéro CNI/passeport"):
            self.service.submit(self.payload)
        self.repository.create.assert_not_called()
        self.repository.find_by_identity_number.return_value = False
        self.repository.find_by_phone_and_birth_date.return_value = [SimpleNamespace(first_name="Moussa", last_name="Ba")]
        with self.assertRaisesRegex(CandidatureServiceError, "Une seule candidature") as error:
            self.service.submit(self.payload)
        self.assertEqual(409, error.exception.status_code)
        self.repository.save.assert_not_called()

    def test_optional_model_field_serializes_typed_documents_without_changing_legacy_records_or_indexes(self):
        legacy = Candidature(**{**fixtures.CandidatureServiceTest._valid_payload(), "date_of_birth": date(2000, 1, 1)})
        before = legacy.to_mongo().to_dict()
        self.assertNotIn("id_type", legacy.to_dict())
        self.assertEqual(before, legacy.to_mongo().to_dict())
        typed = Candidature(**{**self.payload, "date_of_birth": date(2000, 1, 1)})
        typed.validate()
        self.assertEqual("gambia_national_id", typed.to_dict()["id_type"])
        self.assertEqual("00123456789", typed.to_dict()["cni_or_passport_number"])
        self.assertEqual("00123456789", typed.to_mongo()["cni_or_passport_number"])
        self.assertFalse(any("id_type" in str(index) for index in Candidature._meta["indexes"]))

    def test_uniqueness_endpoint_uses_the_same_gambian_canonical_number_and_keeps_legacy_lookup_unchanged(self):
        app = Flask(__name__)
        app.register_blueprint(candidature_public_bp, url_prefix="/api/candidature")
        with patch("app.routes.candidature_routes.candidature_service", self.service), patch(
            "app.routes.candidature_routes.is_request_rate_limited", return_value=False,
        ):
            response = app.test_client().get("/api/candidature/check-unique", query_string={
                "field": "cni_or_passport_number", "value": "gm001234", "id_type": "gambia_national_id"})
            self.assertEqual(200, response.status_code)
            self.assertFalse(response.json["exists"])
            self.repository.find_by_identity_number.assert_called_with("GM001234")
            response = app.test_client().get("/api/candidature/check-unique", query_string={
                "field": "cni_or_passport_number", "value": "historic-lower-case"})
            self.assertEqual(200, response.status_code)
            self.repository.find_by_identity_number.assert_called_with("historic-lower-case")


if __name__ == "__main__":
    unittest.main()
