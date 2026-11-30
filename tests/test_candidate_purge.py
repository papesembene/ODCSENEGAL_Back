import os
import unittest
from uuid import uuid4

from bson import ObjectId
from mongoengine import connect, disconnect

from app.models.bootcamp import BootcampParticipant
from app.models.email_job import EmailJob
from app.models.interview import InterviewCampaign, InterviewEvaluation
from app.services.candidatures.purge import purge_candidate_traces, release_excluded_candidate


@unittest.skipUnless(os.getenv("TEST_LOCAL_MONGO") == "1", "requires local MongoDB")
class CandidatePurgeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_name = "odc_candidate_purge_test_" + uuid4().hex
        cls.addClassCleanup(disconnect)
        connection = connect(cls.db_name, host=os.getenv("TEST_INTERVIEW_MONGO_URI", "mongodb://127.0.0.1:27017"),
                             serverSelectionTimeoutMS=3000)
        connection.admin.command("ping")
        cls.addClassCleanup(connection.drop_database, cls.db_name)

    def test_deleted_candidate_leaves_no_interview_or_bootcamp_trace(self):
        gone, kept = str(ObjectId()), str(ObjectId())
        workspace = InterviewCampaign(
            name="Data", formation="dev-data", referential_key="dev-data:x", candidature_campaign_id=str(ObjectId()),
            distribution={"revision": 4, "validators": {"v1": {"slot_id": str(ObjectId()), "teams_url": "https://teams.microsoft.com/l/x"}}},
            preselection={"status": "draft", "revision": 2, "selected": [gone, kept], "fingerprint": [[gone, 70], [kept, 70]],
                          "tie": {"score": 70, "candidates": [gone, kept], "selected": [gone], "places": 1}},
        ).save()
        for candidate in (gone, kept):
            InterviewEvaluation(campaign_id=str(workspace.id), candidature_id=candidate, validator_id="v1").save()
            BootcampParticipant(bootcamp_id="b1", candidature_campaign_id="c1", formation="dev-data", candidate_id=candidate).save()
        EmailJob(dedup_key="pending", batch_key="b", kind="interview_invitation", candidate_id=gone, status="pending", payload={"email": "x@example.com"}).save()
        EmailJob(dedup_key="sent", batch_key="b", kind="interview_invitation", candidate_id=gone, status="sent").save()

        purge_candidate_traces(gone)

        workspace.reload()
        self.assertEqual(([kept], [kept], [], 3), (workspace.preselection["selected"], workspace.preselection["tie"]["candidates"],
                                                   workspace.preselection["tie"]["selected"], workspace.preselection["revision"]))
        self.assertNotIn("fingerprint", workspace.preselection)
        self.assertEqual([kept], [row.candidature_id for row in InterviewEvaluation.objects(validator_id="v1")])
        self.assertEqual([kept], [row.candidate_id for row in BootcampParticipant.objects])
        self.assertEqual("cancelled", EmailJob.objects(dedup_key="pending").get().status)
        self.assertEqual("sent", EmailJob.objects(dedup_key="sent").get().status)

    def test_excluded_candidate_leaves_planning_but_keeps_started_interviews(self):
        waiting, started = str(ObjectId()), str(ObjectId())
        InterviewEvaluation(campaign_id="w1", candidature_id=waiting, validator_id="v1").save()
        InterviewEvaluation(campaign_id="w1", candidature_id=started, validator_id="v1", questionnaire={"status": "validated"}).save()
        EmailJob(dedup_key="invite", batch_key="w1", kind="interview_invitation", candidate_id=waiting, status="pending", payload={"email": "w@example.com"}).save()

        release_excluded_candidate(waiting)
        release_excluded_candidate(started)

        self.assertEqual([started], [row.candidature_id for row in InterviewEvaluation.objects(campaign_id="w1")])
        self.assertEqual("cancelled", EmailJob.objects(dedup_key="invite").get().status)


if __name__ == "__main__":
    unittest.main()
