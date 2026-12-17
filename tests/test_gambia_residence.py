"""Country-aware residence validation with fake repositories only; no live candidates or emails."""

import unittest
from copy import deepcopy
from datetime import datetime
from unittest.mock import Mock, patch

from flask import Flask

from app.routes.training_routes import training_bp
from app.services.candidatures.residence import (
    GAMBIA_RESIDENCE_LOCATIONS,
    RESIDENCE_LOCATIONS,
    canonical_residence,
    site_country_code,
)
from app.services.candidatures.service import CandidatureService, CandidatureServiceError
from app.services.trainings.schema import TrainingCatalogError
from app.services.trainings.sites import DEFAULT_SITES, TrainingSiteService, merge_sites, public_site, validate_site
from tests import test_candidature_service as candidate_fixtures
from tests.test_candidature_service import FakeCampaignService, FakeRepository
from tests.test_training_catalog import MemoryTrainings


class GambiaResidenceTest(unittest.TestCase):
    def test_existing_senegal_values_remain_stable_and_gambia_uses_eight_lgas(self):
        self.assertEqual(15, len(RESIDENCE_LOCATIONS))
        self.assertEqual("Tambacounda", canonical_residence("tamba"))
        self.assertEqual(("Banjul", "Kanifing", "Brikama", "Mansakonko", "Kerewan", "Kuntaur", "Janjanbureh", "Basse"), GAMBIA_RESIDENCE_LOCATIONS)
        self.assertEqual("Mansakonko", canonical_residence("Mansa Konko", "GM"))
        self.assertEqual("Janjanbureh", canonical_residence("Janjangbureh", "GM"))
        self.assertIsNone(canonical_residence("Banjul", "SN"))
        self.assertIsNone(canonical_residence("Dakar", "GM"))

    def test_legacy_site_country_is_read_without_rewriting_the_repository(self):
        legacy = {"code": "gambie", "name": "Gambie", "description": "", "status": "active", "aliases": ["Gambie"], "displayOrder": 100}
        original = deepcopy(legacy)
        merged = merge_sites([legacy])
        self.assertEqual("GM", next(site for site in merged if site["code"] == "gambie")["countryCode"])
        self.assertEqual("GM", public_site(legacy)["countryCode"])
        self.assertEqual(legacy, original)
        self.assertEqual("SN", site_country_code(DEFAULT_SITES[0]))
        self.assertEqual("GM", site_country_code({"code": "banjul-campus", "name": "Banjul", "countryCode": "GM"}))

    def test_country_metadata_is_validated_and_works_for_named_gambian_campuses(self):
        sites = TrainingSiteService(MemoryTrainings())
        self.assertEqual("GM", sites.create({"name": "Banjul campus", "countryCode": "GM"})["countryCode"])
        self.assertEqual("GM", validate_site({"name": "ODC Gambie"})["countryCode"])
        for invalid in (None, "gm", "FR", [], {}):
            with self.subTest(country=invalid), self.assertRaises(TrainingCatalogError):
                validate_site({"name": "Invalid", "countryCode": invalid})

    def test_gambian_candidates_can_submit_their_real_residence_and_phone(self):
        training = {**candidate_fixtures.CandidatureServiceTest._training("referent-digital", "Agé de 18 à 30 ans"), "siteIds": ["gambie"]}
        site = {"code": "gambie", "name": "Gambie", "status": "active"}
        for residence in GAMBIA_RESIDENCE_LOCATIONS:
            repository = FakeRepository()
            service = CandidatureService(repository=repository, now=lambda: datetime(2026, 6, 25), campaign_service=FakeCampaignService())
            payload = {**candidate_fixtures.CandidatureServiceTest._valid_payload(), "desired_training": "referent-digital", "training_site": "gambie",
                       "region_of_residence": residence, "phone": "+220 870123456", "nationality": "Gambienne"}
            with self.subTest(residence=residence), patch("app.services.candidatures.service.require_site", return_value=site), patch(
                "app.services.trainings.catalog.get_catalog", return_value=[training],
            ):
                candidate = service.submit(payload)
                self.assertEqual(residence, candidate.region_of_residence)
                self.assertEqual("gambie", candidate.training_site)
                self.assertEqual("+220870123456", candidate.phone)

    def test_the_client_cannot_submit_a_residence_from_another_site_country(self):
        for site_code, residence, spoofed_country in (("gambie", "Dakar", "SN"), ("dakar", "Banjul", "GM")):
            repository = Mock(wraps=FakeRepository())
            service = CandidatureService(repository=repository, campaign_service=FakeCampaignService())
            training = {**candidate_fixtures.CandidatureServiceTest._training("referent-digital", ""), "siteIds": [site_code]}
            site = {"code": site_code, "name": site_code, "status": "active"}
            payload = {**candidate_fixtures.CandidatureServiceTest._valid_payload(), "desired_training": "referent-digital", "training_site": site_code,
                       "region_of_residence": residence, "countryCode": spoofed_country}
            with self.subTest(site=site_code), patch("app.services.candidatures.service.require_site", return_value=site), patch(
                "app.services.trainings.catalog.get_catalog", return_value=[training],
            ), self.assertRaisesRegex(CandidatureServiceError, "pays du site"):
                service.submit(payload)
            repository.create.assert_not_called()
            repository.save.assert_not_called()
            repository.find_by_email.assert_not_called()

    def test_public_catalog_keeps_legacy_list_and_exposes_country_specific_choices(self):
        app = Flask(__name__)
        app.register_blueprint(training_bp, url_prefix="/api")
        with patch("app.routes.training_routes.get_catalog", return_value=[]), patch(
            "app.routes.training_routes.get_sites", return_value=[{"code": "gambie", "name": "Gambie", "status": "active"}],
        ):
            response = app.test_client().get("/api/trainings")
        self.assertEqual(200, response.status_code)
        self.assertEqual(list(RESIDENCE_LOCATIONS), response.json["residenceLocations"])
        self.assertEqual(list(GAMBIA_RESIDENCE_LOCATIONS), response.json["residenceLocationsByCountry"]["GM"])
        self.assertEqual("GM", response.json["trainingSites"][0]["countryCode"])


if __name__ == "__main__":
    unittest.main()
