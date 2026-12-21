import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

from bson import ObjectId

from app.services.interviews import referential_service as interviews
from app.services.interviews.exceptions import InterviewConflictError, InterviewValidationError


MEET = "https://meet.google.com/abc-defg-hij"
TEAMS = "https://teams.microsoft.com/l/meetup-join/example"


class InterviewMeetingLinksTest(unittest.TestCase):
    def test_accepts_teams_and_only_direct_google_meet_links(self):
        self.assertEqual(TEAMS + "?context=abc", interviews._meeting_url(TEAMS + "?context=abc"))
        self.assertEqual(MEET, interviews._meeting_url(MEET + "?authuser=1"))
        for url in ("https://meet.google.com/", "https://meet.google.com/lookup/workspace-name",
                    "http://meet.google.com/abc-defg-hij", "https://example.test/abc-defg-hij"):
            with self.subTest(url=url), self.assertRaises(InterviewValidationError):
                interviews._meeting_url(url)

    def test_named_import_matches_teams_and_meet_links_by_validator_email(self):
        service = interviews.ReferentialInterviews()
        workspace = SimpleNamespace(id="workspace", distribution={
            "revision": 3, "links": [TEAMS],
            "validators": {
                "v1": {"slot_id": str(ObjectId()), "teams_url": "https://teams.live.com/meet/previous"},
            },
        })
        training = {"code": "cyber-security"}
        active = {"v1": {"email": "one@example.test"}, "v2": {"email": "two@example.test"}}
        rows = [{"email": "TWO@example.test", "url": TEAMS}, {"email": "one@example.test", "url": MEET}]
        with (
            patch.object(interviews, "require_training", return_value=training),
            patch.object(service, "_validators", return_value=active),
            patch.object(service, "_workspace", return_value=(workspace, training, None)) as find_workspace,
            patch.object(interviews.assignments, "validator_candidates", return_value=[]),
            patch.object(interviews, "InterviewSlot") as slots,
            patch.object(service, "_save") as save,
        ):
            duplicate = [{**rows[0], "url": MEET + "?authuser=1"}, rows[1]]
            with self.assertRaisesRegex(InterviewValidationError, "en double"):
                service.import_links("cyber-security", {"revision": 3, "links": duplicate})
            find_workspace.assert_not_called()
            self.assertEqual({"assigned": 2}, service.import_links("cyber-security", {"revision": 3, "links": rows}))
        _, revision, saved = save.call_args.args
        self.assertEqual(3, revision)
        self.assertEqual({"v1": MEET, "v2": TEAMS}, {key: item["teams_url"] for key, item in saved["validators"].items()})
        self.assertTrue(all(item["personal_link"] for item in saved["validators"].values()))
        self.assertEqual(workspace.distribution["validators"]["v1"]["slot_id"], saved["validators"]["v1"]["slot_id"])
        self.assertEqual([], saved["links"])
        slots._get_collection.return_value.bulk_write.assert_called_once()

    def test_removing_a_validator_does_not_return_their_personal_link_to_the_pool(self):
        service = interviews.ReferentialInterviews()
        workspace = SimpleNamespace(id="workspace", distribution={
            "revision": 3, "links": [],
            "validators": {"owner": {"teams_url": MEET, "personal_link": True}, "other": {"teams_url": TEAMS}},
        })
        with (
            patch.object(service, "_workspace", return_value=(workspace, {"code": "cyber-security"}, None)),
            patch.object(service, "_validators", return_value={"owner": {}, "other": {}}),
            patch.object(interviews.assignments, "assignment_map", return_value={}),
            patch.object(interviews, "workspace_candidate_ids", return_value=set()),
            patch.object(service, "_save") as save,
        ):
            service.settings("cyber-security", {"revision": 3, "validators": []})
        self.assertEqual([TEAMS], save.call_args.args[2]["links"])

    def test_named_import_cannot_replace_a_link_in_an_existing_invitation(self):
        service = interviews.ReferentialInterviews()
        workspace = SimpleNamespace(id="workspace", distribution={
            "revision": 3, "links": [],
            "validators": {"v1": {"slot_id": str(ObjectId()), "teams_url": TEAMS}},
        })
        with (
            patch.object(interviews.assignments, "validator_candidates", return_value=["candidate"]),
            patch.object(interviews, "EmailJob") as jobs,
            patch.object(service, "_save") as save,
        ):
            jobs.objects.return_value.only.return_value.as_pymongo.return_value = [
                {"payload": {"appointment_link": False}},
            ]
            with self.assertRaisesRegex(InterviewConflictError, "convocations"):
                service._save_personal_links(workspace, 3, {"v1": MEET})
        save.assert_not_called()

    def test_flexible_appointment_invitation_allows_link_replacement_without_rescheduling(self):
        service = interviews.ReferentialInterviews()
        slot_id = str(ObjectId())
        workspace = SimpleNamespace(id="workspace", distribution={
            "revision": 3, "links": [], "availability_enabled": True,
            "validators": {"v1": {"slot_id": slot_id, "teams_url": TEAMS}},
        })
        with (
            patch.object(interviews.assignments, "validator_candidates", return_value=["candidate"]),
            patch.object(interviews, "EmailJob") as jobs,
            patch.object(interviews, "InterviewSlot") as slots,
            patch.object(service, "_save") as save,
        ):
            jobs.objects.return_value.only.return_value.as_pymongo.return_value = [
                {"payload": {"appointment_link": True}},
            ]
            service._save_personal_links(workspace, 3, {"v1": MEET})

        saved_config = save.call_args.args[2]
        self.assertEqual(MEET, saved_config["validators"]["v1"]["teams_url"])
        slots._get_collection.return_value.bulk_write.assert_called_once()

    def test_flexible_mode_does_not_allow_replacement_when_invitation_contains_direct_link(self):
        service = interviews.ReferentialInterviews()
        workspace = SimpleNamespace(id="workspace", distribution={
            "revision": 3, "links": [], "availability_enabled": True,
            "validators": {"v1": {"slot_id": str(ObjectId()), "teams_url": TEAMS}},
        })
        with (
            patch.object(interviews.assignments, "validator_candidates", return_value=["candidate"]),
            patch.object(interviews, "EmailJob") as jobs,
            patch.object(service, "_save") as save,
        ):
            jobs.objects.return_value.only.return_value.as_pymongo.return_value = [
                {"payload": {"appointment_link": False}},
            ]
            with self.assertRaisesRegex(InterviewConflictError, "convocations"):
                service._save_personal_links(workspace, 3, {"v1": MEET})
        save.assert_not_called()

    def test_candidate_and_validator_emails_use_the_google_meet_link(self):
        now = datetime(2035, 12, 7, 9)
        start = now.isoformat(timespec="minutes")
        candidate = SimpleNamespace(id="candidate", first_name="Awa", last_name="Diop", email="candidate@example.test")
        validator = SimpleNamespace(first_name="Lamine", last_name="Sow", email="validator@example.test")
        workspace = SimpleNamespace(formation="cyber-security", candidature_campaign_id="campaign", distribution={
            "validators": {"validator": {"teams_url": MEET}},
        })
        invitation = SimpleNamespace(batch_key="workspace", candidate_id="candidate", payload={
            "email": candidate.email, "teams_url": MEET, "starts_at": start, "formation": "Cybersécurité",
        })
        planning = SimpleNamespace(batch_key="workspace", candidate_id="validator", payload={
            "email": validator.email, "formation": "Cybersécurité",
        })
        with (
            patch.object(interviews, "InterviewCampaign") as campaigns,
            patch.object(interviews, "InterviewEvaluation") as evaluations,
            patch.object(interviews, "User") as users,
            patch.object(interviews, "Candidature") as candidates,
            patch.object(interviews, "current_edition_campaign_ids", return_value={"campaign"}),
            patch.object(interviews, "find_training", return_value={"code": "cyber-security"}),
            patch.object(interviews, "eligible_candidates", return_value=[candidate]),
            patch.object(interviews.ValidatorScheduleOutbox, "_planning", return_value=[(start, candidate.id, 15)]),
        ):
            campaigns.objects.return_value.only.return_value.first.return_value = workspace
            evaluations.objects.return_value.only.return_value.first.return_value = SimpleNamespace(scheduled_at=now)
            users.objects.return_value.only.return_value.first.return_value = validator
            candidates.objects.return_value.only.return_value = [candidate]
            invite_recipients, _, invite_html = interviews.InterviewInvitationOutbox.prepare(invitation, now)
            planning_recipients, _, planning_html = interviews.ValidatorScheduleOutbox.prepare(planning, now)
        self.assertEqual([candidate.email], invite_recipients)
        self.assertEqual([validator.email], planning_recipients)
        self.assertIn(f'href="{MEET}"', invite_html)
        self.assertIn(f'href="{MEET}"', planning_html)


if __name__ == "__main__":
    unittest.main()
