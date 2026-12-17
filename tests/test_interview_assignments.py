import os
import unittest
from datetime import datetime
from uuid import uuid4

from bson import ObjectId
from mongoengine import connect, disconnect

from app.models.candidature import Candidature
from app.models.interview import InterviewCampaign, InterviewEvaluation, InterviewSlot
from app.services.interviews import assignments
from app.services.interviews.exceptions import InterviewValidationError


@unittest.skipUnless(os.getenv("TEST_LOCAL_MONGO") == "1", "requires local MongoDB")
class InterviewAssignmentsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_name = "odc_interview_assignments_test_" + uuid4().hex
        cls.addClassCleanup(disconnect)
        connection = connect(cls.db_name, host=os.getenv("TEST_INTERVIEW_MONGO_URI", "mongodb://127.0.0.1:27017"),
                             serverSelectionTimeoutMS=3000)
        connection.admin.command("ping")
        cls.addClassCleanup(connection.drop_database, cls.db_name)

    def setUp(self):
        for model in (Candidature, InterviewCampaign, InterviewEvaluation, InterviewSlot):
            model.drop_collection()
        self.ids = [str(ObjectId()) for _ in range(3)]
        Candidature._get_collection().insert_many([
            {"_id": ObjectId(candidate), "first_name": "Awa", "last_name": f"C{index}", "email": f"c{index}@example.com",
             "cni_or_passport_number": f"CNI{index}", "desired_training": "dev-data"}
            for index, candidate in enumerate(self.ids)
        ])

    def test_legacy_lists_are_read_without_moving_or_cleaning_evaluations(self):
        slot = str(ObjectId())
        workspace = InterviewCampaign(name="Data", formation="dev-data", referential_key="dev-data:x", distribution={
            "revision": 7, "starts_at": "2035-12-01T10:00", "links": [],
            "validators": {"v1": {"slot_id": slot, "teams_url": "https://teams.microsoft.com/l/a", "candidates": self.ids,
                                  "slots": {self.ids[2]: {"at": "2035-12-02T09:00", "minutes": 15}}}},
        }).save()
        # One evaluation already exists (created by the former projection) and keeps its questionnaire.
        InterviewEvaluation(campaign_id=str(workspace.id), candidature_id=self.ids[0], slot_id=slot,
                            questionnaire={"status": "draft"}).save()
        campaign_record = {"_id": workspace.id}
        before = InterviewCampaign._get_collection().find_one(campaign_record)
        evaluation_before = InterviewEvaluation._get_collection().find_one({})
        self.assertEqual(dict.fromkeys(self.ids, "v1"), assignments.assignment_map(str(workspace.id)))
        self.assertEqual({"v1": 3}, assignments.counts(str(workspace.id)))
        times = {candidate: (at, minutes) for at, candidate, minutes in assignments.validator_rows(str(workspace.id), "v1")}
        self.assertEqual((datetime(2035, 12, 2, 9), 15), times[self.ids[2]])
        self.assertEqual((datetime(2035, 12, 1, 10), 10), times[self.ids[1]])
        with self.assertRaises(InterviewValidationError):
            assignments.migrate_workspace(workspace)
        workspace.reload()
        self.assertEqual(before, InterviewCampaign._get_collection().find_one(campaign_record))
        self.assertEqual(7, workspace.distribution["revision"])
        self.assertEqual(evaluation_before, InterviewEvaluation._get_collection().find_one({}))
        self.assertEqual(0, InterviewSlot.objects.count())
        self.assertEqual(1, InterviewEvaluation.objects.count())

    def test_busy_covers_every_workspace_of_the_validator_and_can_exclude_one_candidate(self):
        legacy = InterviewCampaign(name="Old", formation="dev-data", referential_key="dev-data:old", distribution={
            "revision": 1, "validators": {"v1": {"slot_id": str(ObjectId()), "teams_url": "https://teams.microsoft.com/l/b",
                                                 "candidates": [self.ids[0]], "slots": {self.ids[0]: {"at": "2035-12-03T09:00", "minutes": 20}}}},
        }).save()
        current = InterviewCampaign(name="New", formation="dev-data", referential_key="dev-data:new",
                                    candidature_campaign_id="new",
                                    distribution={"revision": 0, "validators": {"v1": {"slot_id": str(ObjectId())}}}).save()
        assignments.assign(current, "v1", current.distribution["validators"]["v1"], [(self.ids[1], datetime(2035, 12, 3, 10), 30)])
        self.assertEqual(
            sorted([(datetime(2035, 12, 3, 9), datetime(2035, 12, 3, 9, 20)), (datetime(2035, 12, 3, 10), datetime(2035, 12, 3, 10, 30))]),
            sorted(assignments.busy("v1")),
        )
        self.assertEqual([self.ids[0]], InterviewCampaign.objects(id=legacy.id).get().distribution["validators"]["v1"]["candidates"])
        self.assertEqual(1, len(assignments.busy("v1", exclude=(str(current.id), self.ids[1]))))
        self.assertEqual([], assignments.busy("v2"))


if __name__ == "__main__":
    unittest.main()
