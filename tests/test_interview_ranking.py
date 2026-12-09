import os
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

from bson import ObjectId
from mongoengine import connect, disconnect

from app.models.candidature_campaign import CandidatureCampaign
from app.models.candidature import Candidature
from app.models.interview import InterviewCampaign, InterviewEvaluation
from app.services.interviews.exceptions import InterviewConflictError, InterviewValidationError
from app.services.interviews.questionnaire_service import InterviewQuestionnaireService
from app.services.interviews.query_service import InterviewQueryService
from app.services.interviews.referential_service import InterviewInvitationOutbox, ValidatorScheduleOutbox
from app.services.interviews.ranking_service import InterviewRankingService, select_best


class SelectBestTest(unittest.TestCase):
    ranked = [("a", 90.0), ("b", 80.0), ("c", 70.0), ("d", 70.0), ("e", 70.0), ("f", 60.0)]

    def test_no_draw_when_the_threshold_is_not_shared(self):
        self.assertEqual((["a", "b"], None), select_best(self.ranked, 2, "0" * 16))
        self.assertEqual((["a", "b", "c", "d", "e"], None), select_best(self.ranked, 5, "0" * 16))
        self.assertEqual(([row[0] for row in self.ranked], None), select_best(self.ranked, 50, "0" * 16))

    def test_draw_fills_the_remaining_places_among_tied_candidates_only(self):
        selected, tie = select_best(self.ranked, 3, "1234567890abcdef")
        self.assertEqual(["a", "b"], selected[:2])
        self.assertEqual((70.0, ["c", "d", "e"], 1), (tie["score"], tie["candidates"], tie["places"]))
        self.assertEqual(1, len(tie["selected"]))
        self.assertIn(tie["selected"][0], {"c", "d", "e"})
        self.assertEqual(selected[2:], tie["selected"])

    def test_same_seed_gives_the_same_draw(self):
        self.assertEqual(select_best(self.ranked, 4, "abcdefabcdef0123"), select_best(self.ranked, 4, "abcdefabcdef0123"))
        draws = {tuple(select_best(self.ranked, 3, f"{index:016x}")[1]["selected"]) for index in range(40)}
        self.assertEqual({("c",), ("d",), ("e",)}, draws)


@unittest.skipUnless(os.getenv("TEST_LOCAL_MONGO") == "1", "requires local MongoDB")
class InterviewRankingIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_name = "odc_interview_ranking_test_" + uuid4().hex
        cls.addClassCleanup(disconnect)
        connection = connect(cls.db_name, host=os.getenv("TEST_INTERVIEW_MONGO_URI", "mongodb://127.0.0.1:27017"),
                             serverSelectionTimeoutMS=3000)
        connection.admin.command("ping")
        cls.addClassCleanup(connection.drop_database, cls.db_name)

    def setUp(self):
        for model in (Candidature, CandidatureCampaign, InterviewCampaign, InterviewEvaluation):
            model.drop_collection()
        now = datetime.utcnow()
        self.source = CandidatureCampaign(title="Promo", formation="all", status="published",
                                          start_at=now - timedelta(days=10), end_at=now - timedelta(days=1)).save()
        self.workspace = InterviewCampaign(
            name="Data", formation="dev-data", referential_key=f"dev-data:{self.source.id}",
            candidature_campaign_id=str(self.source.id), status="active", distribution={"revision": 0, "validators": {}},
        ).save()
        self.admin = SimpleNamespace(id=ObjectId(), first_name="Awa", last_name="Admin", email="admin@example.com",
                                     admin_type="super_admin", profile_data={})
        self.service = InterviewRankingService()
        self.ids = {}
        for name, score, status in (("Ba", 82.5, "validated"), ("Cisse", 70, "validated"), ("Diop", 70, "validated"),
                                    ("Fall", 70, "validated"), ("Gaye", 55.25, "validated"), ("Ka", None, "draft"),
                                    ("Ly", None, "absent")):
            candidate = str(ObjectId())
            self.ids[name] = candidate
            Candidature._get_collection().insert_one({
                "_id": ObjectId(candidate), "status": "pending", "desired_training": "dev-data",
                "email": f"{name.lower()}@example.com",
                "cni_or_passport_number": f"ID-{name.lower()}",
                "date_of_birth": datetime(2000, 1, 1), "created_at": now - timedelta(days=2),
                "candidature_campaign_id": str(self.source.id), "training_site": "dakar",
            })
            InterviewEvaluation(
                campaign_id=str(self.workspace.id), candidature_id=candidate,
                candidate_snapshot={"first_name": "Awa", "last_name": name, "email": f"{name}@example.com"},
                questionnaire={"status": status, "comment": f"Avis {name}", "revision": 3,
                               **({"scores": {"technique": 40, "motivation": 20, "social": 10, "global": score}} if score else {})},
                interview_progress_status="passe" if status == "validated" else "planifie",
            ).save()

    def test_ranking_lists_only_validated_interviews_with_shared_ranks(self):
        ranking = self.service.get("dev-data")
        self.assertEqual((5, 1, 1), (ranking["evaluated"], ranking["pending"], ranking["absent"]))
        self.assertEqual([("Ba", 1), ("Cisse", 2), ("Diop", 2), ("Fall", 2), ("Gaye", 5)],
                         [(row["last_name"], row["rank"]) for row in ranking["rows"]])
        self.assertEqual("Avis Ba", ranking["rows"][0]["comment"])
        self.assertIsNone(ranking["rows"][0]["preselection"])

    def test_candidates_excluded_from_the_process_are_not_ranked(self):
        from app.models.candidature import Candidature

        Candidature.objects(id=self.ids["Ba"]).update_one(set__status="rejected")
        ranking = self.service.get("dev-data")
        self.assertNotIn(self.ids["Ba"], {row["candidate_id"] for row in ranking["rows"]})
        self.assertEqual([("Cisse", 1), ("Diop", 1), ("Fall", 1), ("Gaye", 4)], [(row["last_name"], row["rank"]) for row in ranking["rows"]])

    def test_existing_assignment_does_not_expose_or_invite_another_site(self):
        other = self.ids["Ba"]
        validator = str(ObjectId())
        workspace_id = str(self.workspace.id)
        Candidature.objects(id=other).update_one(set__training_site="thies", set__region_of_residence="Dakar")
        evaluation = InterviewEvaluation.objects(candidature_id=other).get()
        evaluation.update(set__validator_id=validator, set__scheduled_at=datetime.utcnow())
        rows = self.service.get("dev-data")["rows"]
        self.assertNotIn(other, [row["candidate_id"] for row in rows])
        query = InterviewQueryService().build_evaluation_query({"campaignId": workspace_id})
        self.assertNotIn(other, query.distinct("candidature_id"))
        detail = self.service.referentials.get("dev-data")
        self.assertEqual(0, detail["assigned"])
        self.assertEqual([], ValidatorScheduleOutbox._planning(self.workspace, validator))
        self.assertIsNone(InterviewInvitationOutbox.prepare(
            SimpleNamespace(batch_key=workspace_id, candidate_id=other), datetime.utcnow(),
        ))
        self.assertEqual(validator, evaluation.reload().validator_id)

    def test_tie_draw_is_persisted_replaceable_and_validated(self):
        ranking = self.service.preselect("dev-data", {"count": 2, "revision": 0}, self.admin)
        selection = ranking["preselection"]
        tied = [self.ids[name] for name in ("Cisse", "Diop", "Fall")]
        self.assertEqual((sorted(tied), 1, 70.0), (selection["tie"]["candidates"], selection["tie"]["places"], selection["tie"]["score"]))
        drawn = selection["tie"]["selected"][0]
        self.assertEqual([self.ids["Ba"], drawn], selection["selected"])
        self.assertEqual(selection, self.service.get("dev-data")["preselection"])
        statuses = {row["candidate_id"]: row["preselection"] for row in ranking["rows"]}
        self.assertEqual(("selected", "tie_selected", "not_selected"), (statuses[self.ids["Ba"]], statuses[drawn], statuses[self.ids["Gaye"]]))
        self.assertEqual(2, sum(statuses[candidate] == "tie_not_selected" for candidate in tied))

        other = next(candidate for candidate in tied if candidate != drawn)
        with self.assertRaises(InterviewValidationError):
            self.service.replace("dev-data", {"remove": self.ids["Ba"], "add": other, "revision": 1}, self.admin)
        with self.assertRaises(InterviewConflictError):
            self.service.replace("dev-data", {"remove": drawn, "add": other, "revision": 0}, self.admin)
        replaced = self.service.replace("dev-data", {"remove": drawn, "add": other, "revision": 1}, self.admin)["preselection"]
        self.assertEqual([self.ids["Ba"], other], replaced["selected"])
        self.assertEqual(["draw", "replace"], [event["action"] for event in replaced["history"]])
        self.assertEqual("Awa Admin", replaced["history"][-1]["by"]["name"])

        validated = self.service.validate("dev-data", {"confirmed": True, "revision": 2}, self.admin)["preselection"]
        self.assertEqual("validated", validated["status"])
        with self.assertRaises(InterviewConflictError):
            self.service.preselect("dev-data", {"count": 3, "revision": 3}, self.admin)
        with self.assertRaisesRegex(InterviewConflictError, "présélection"):
            InterviewQuestionnaireService().save(
                str(InterviewEvaluation.objects(candidature_id=self.ids["Ba"]).get().id),
                {"action": "reopen", "revision": 3}, self.admin,
            )

    def test_validation_is_refused_when_interviews_changed_since_the_draw(self):
        self.service.preselect("dev-data", {"count": 1, "revision": 0}, self.admin)
        InterviewEvaluation.objects(candidature_id=self.ids["Ka"]).update_one(
            set__questionnaire={"status": "validated", "revision": 4, "scores": {"global": 99}},
        )
        self.assertTrue(self.service.get("dev-data")["stale"])
        with self.assertRaises(InterviewConflictError):
            self.service.validate("dev-data", {"confirmed": True, "revision": 1}, self.admin)
        refreshed = self.service.preselect("dev-data", {"count": 1, "revision": 1}, self.admin)
        self.assertEqual([self.ids["Ka"]], refreshed["preselection"]["selected"])
        self.assertFalse(refreshed["stale"])


    def test_late_interview_is_flagged_and_preselection_can_be_reopened(self):
        from datetime import date
        from app.models.bootcamp import Bootcamp, BootcampParticipant

        Bootcamp.drop_collection()
        BootcampParticipant.drop_collection()
        self.service.preselect("dev-data", {"count": 1, "revision": 0}, self.admin)
        self.service.validate("dev-data", {"confirmed": True, "revision": 1}, self.admin)
        draft = Bootcamp(title="B1", formation="dev-data", candidature_campaign_id=str(self.source.id),
                         interview_campaign_id=str(self.workspace.id), start_date=date(2035, 1, 1), end_date=date(2035, 1, 5)).save()
        BootcampParticipant(bootcamp_id=str(draft.id), candidature_campaign_id=str(self.source.id), formation="dev-data",
                            candidate_id=self.ids["Ba"]).save()
        # Ka's interview is validated after the pre-selection, with the best score.
        InterviewEvaluation.objects(candidature_id=self.ids["Ka"]).update_one(
            set__questionnaire={"status": "validated", "revision": 4, "scores": {"global": 99}},
        )
        ranking = self.service.get("dev-data")
        self.assertTrue(ranking["changed_since_validation"])
        self.assertEqual([self.ids["Ka"]], ranking["late"])
        self.assertEqual("late", next(row["preselection"] for row in ranking["rows"] if row["candidate_id"] == self.ids["Ka"]))

        launched = Bootcamp(title="Lancé", formation="dev-data", candidature_campaign_id=str(self.source.id), status="launched",
                            interview_campaign_id=str(self.workspace.id), start_date=date(2035, 1, 1), end_date=date(2035, 1, 5)).save()
        with self.assertRaisesRegex(InterviewConflictError, "Lancé"):
            self.service.reopen("dev-data", {"confirmed": True, "revision": 2}, self.admin)
        launched.delete()
        reopened = self.service.reopen("dev-data", {"confirmed": True, "revision": 2}, self.admin)
        self.assertEqual(("draft", True), (reopened["preselection"]["status"], reopened["stale"]))
        self.service.preselect("dev-data", {"count": 1, "revision": 3}, self.admin)
        final = self.service.validate("dev-data", {"confirmed": True, "revision": 4}, self.admin)
        self.assertEqual(([self.ids["Ka"]], []), (final["preselection"]["selected"], final["late"]))
        self.assertEqual(["select", "validate", "reopen", "select", "validate"], [event["action"] for event in final["preselection"]["history"]])
        self.assertEqual(0, BootcampParticipant.objects(candidate_id=self.ids["Ba"]).count())

if __name__ == "__main__":
    unittest.main()
