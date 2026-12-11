import os
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from mongoengine import connect, disconnect
from flask import Flask

from app.models.candidature_campaign import CandidatureCampaign
from app.services.candidatures.campaign_service import CandidatureCampaignService, CandidatureCampaignServiceError
from app.services.interviews.referential_service import ReferentialInterviews


def payload(title, formation="all", start="2035-01-10T08:00", end="2035-01-20T18:00", status="published"):
    return {"title": title, "formation": formation, "start_at": start, "end_at": end, "status": status}


@unittest.skipUnless(os.getenv("TEST_LOCAL_MONGO") == "1", "requires local MongoDB")
class CampaignOverlapTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_name = "odc_campaign_overlap_test_" + uuid4().hex
        cls.addClassCleanup(disconnect)
        connection = connect(cls.db_name, host=os.getenv("TEST_INTERVIEW_MONGO_URI", "mongodb://127.0.0.1:27017"),
                             serverSelectionTimeoutMS=3000)
        connection.admin.command("ping")
        cls.addClassCleanup(connection.drop_database, cls.db_name)

    def setUp(self):
        CandidatureCampaign.drop_collection()
        self.service = CandidatureCampaignService()

    def test_two_published_campaigns_cannot_cover_the_same_formation_at_the_same_time(self):
        first = self.service.create(payload("Promo 1"))
        with self.assertRaisesRegex(CandidatureCampaignServiceError, "Promo 1") as raised:
            self.service.create(payload("Promo 2", start="2035-01-15T08:00", end="2035-02-01T18:00"))
        self.assertEqual(409, raised.exception.status_code)
        with self.assertRaises(CandidatureCampaignServiceError):
            self.service.create(payload("Web seulement", formation="dev-web-mobile"))

    def test_drafts_back_to_back_dates_and_other_formations_are_allowed(self):
        self.service.create(payload("Web", formation="dev-web-mobile"))
        self.service.create(payload("Data", formation="dev-data"))
        self.service.create(payload("Brouillon", status="draft"))
        self.service.create(payload("Suivante", formation="dev-web-mobile", start="2035-01-20T18:00", end="2035-02-01T18:00"))
        self.assertEqual(4, CandidatureCampaign.objects.count())

    def test_republishing_or_editing_into_an_overlap_is_refused(self):
        published = self.service.create(payload("Promo 1"))
        draft = self.service.create(payload("Promo 2", status="draft", start="2035-03-01T08:00", end="2035-03-10T08:00"))
        self.service.update(draft["id"], {"status": "published"})
        with self.assertRaisesRegex(CandidatureCampaignServiceError, "Promo 1"):
            self.service.update(draft["id"], {"start_at": "2035-01-18T08:00"})
        archived = self.service.create(payload("Ancienne", status="archived"))
        with self.assertRaisesRegex(CandidatureCampaignServiceError, "Promo 1"):
            self.service.update(archived["id"], {"status": "published"})
        self.service.update(published["id"], {"title": "Promo 1 renommée"})
        self.service.update(published["id"], {"status": "archived"})
        self.service.update(archived["id"], {"status": "published"})

    def test_close_and_reopen_an_existing_campaign_without_changing_its_dates(self):
        now = datetime.utcnow()
        source = CandidatureCampaign(title="A", start_at=now - timedelta(days=1),
                                     end_at=now + timedelta(days=1), status="published").save()
        key = str(source.id)
        CandidatureCampaign.objects(id=source.id).update_one(unset__registrations_closed=1)
        self.assertEqual(key, self.service.assert_open("dev-web-mobile"))
        closed = self.service.change_registrations(key, {"action": "close"})
        self.assertEqual("published", closed["status"])
        self.assertEqual("closed", self.service.get_public_status()["lifecycleStatus"])
        with self.assertRaises(CandidatureCampaignServiceError) as refused:
            self.service.assert_open("dev-web-mobile")
        self.assertEqual(403, refused.exception.status_code)
        self.assertFalse(ReferentialInterviews._read_only(None, source.reload()))
        opened = self.service.change_registrations(key, {"action": "open"})
        self.assertTrue(opened["isOpen"])
        self.assertEqual(closed["endAt"], opened["endAt"])
        self.assertEqual(key, self.service.assert_open("dev-web-mobile"))

    def test_resume_selection_on_current_archive_keeps_intake_closed(self):
        now = datetime.utcnow()
        old = CandidatureCampaign(title="Ancienne", promotion="A", start_at=now - timedelta(days=400),
                                  end_at=now - timedelta(days=365), status="archived").save()
        source = CandidatureCampaign(title="Courante", promotion="B", start_at=now - timedelta(days=1),
                                     end_at=now + timedelta(days=1), status="archived").save()
        available = {row["id"]: row["canResumeSelection"] for row in self.service.list_admin()}
        self.assertTrue(available[str(source.id)])
        self.assertFalse(available[str(old.id)])
        for key, action in [(source.id, "open"), (old.id, "resume_selection")]:
            with self.assertRaises(CandidatureCampaignServiceError):
                self.service.change_registrations(key, {"action": action})
        result = self.service.change_registrations(source.id, {"action": "resume_selection"})
        self.assertFalse(result["isOpen"])
        with self.assertRaises(CandidatureCampaignServiceError):
            self.service.assert_open("dev-web-mobile")
        self.assertFalse(ReferentialInterviews._read_only(None, source.reload()))
        self.assertTrue(ReferentialInterviews._read_only(None, old.reload()))

    def test_reopening_an_expired_campaign_requires_a_future_deadline(self):
        now = datetime.utcnow()
        source = CandidatureCampaign(title="Terminée", start_at=now - timedelta(days=2),
                                     end_at=now - timedelta(days=1), status="published").save()
        with self.assertRaises(CandidatureCampaignServiceError):
            self.service.change_registrations(source.id, {"action": "open"})
        result = self.service.change_registrations(source.id, {"action": "open", "endAt": (now + timedelta(days=1)).isoformat()})
        self.assertTrue(result["isOpen"])

    def test_other_formations_can_still_accept_candidates(self):
        now = datetime.utcnow()
        for code in ("dev-web-mobile", "dev-data"):
            CandidatureCampaign(title=code, formation=code, start_at=now - timedelta(days=1),
                                end_at=now + timedelta(days=1), status="published").save()
        web = CandidatureCampaign.objects(formation="dev-web-mobile").get()
        self.service.change_registrations(web.id, {"action": "close"})
        self.assertTrue(self.service.get_public_status()["isOpen"])
        self.assertTrue(self.service.get_public_status("dev-data")["isOpen"])
        self.assertFalse(self.service.get_public_status("dev-web-mobile")["isOpen"])

    def test_admin_action_blocks_the_public_submission_route(self):
        from app.routes.candidature_routes import candidature_bp, candidature_public_bp
        from tests.test_candidature_service import CandidatureServiceTest

        now = datetime.utcnow()
        source = CandidatureCampaign(title="Promotion", start_at=now - timedelta(days=1),
                                     end_at=now + timedelta(days=1), status="published").save()
        app = Flask(__name__)
        app.register_blueprint(candidature_bp, url_prefix="/api/admin")
        app.register_blueprint(candidature_public_bp, url_prefix="/api/candidature")
        client = app.test_client()
        endpoint = f"/api/admin/candidature-campaigns/{source.id}/registrations"
        self.assertEqual(401, client.patch(endpoint, json={"action": "close"}).status_code)
        admin = SimpleNamespace(is_admin=True, admin_type="super_admin", email="admin@example.org")
        with patch("app.utils.auth_decorators.AuthService.verify_token", return_value=admin):
            response = client.patch(endpoint, headers={"Authorization": "Bearer test"}, json={"action": "close"})
        self.assertEqual(200, response.status_code)
        self.assertFalse(client.get("/api/candidature/status").json["data"]["isOpen"])
        with patch("app.routes.candidature_routes.is_request_rate_limited", return_value=False):
            refused = client.post("/api/candidature/apply", json=CandidatureServiceTest._valid_payload())
        self.assertEqual(403, refused.status_code)
        self.assertEqual("Les candidatures sont fermées.", refused.json["error"])


if __name__ == "__main__":
    unittest.main()
