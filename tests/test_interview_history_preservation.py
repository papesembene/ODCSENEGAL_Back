"""History reads use synthetic records and must never convert or rewrite them."""

from copy import deepcopy
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
import ast
import unittest
from unittest.mock import Mock, patch

from bson import BSON, ObjectId

from app.services.interviews import assignments
from app.services.interviews.exceptions import InterviewValidationError
from app.services.interviews.referential_service import LEGACY_CAMPAIGN, ReferentialInterviews


class ReadQuery:
    def __init__(self, rows=()):
        self.rows = list(rows)

    def only(self, *_fields):
        return self

    def order_by(self, *_fields):
        return self

    def filter(self, **_filters):
        return self

    def as_pymongo(self):
        return deepcopy(self.rows)

    def first(self):
        return self.rows[0] if self.rows else None

    def count(self):
        return len(self.rows)

    def distinct(self, _field):
        return []

    def aggregate(self, *_args):
        return []

    def __iter__(self):
        return iter(self.rows)


class InterviewHistoryPreservationTest(unittest.TestCase):
    def setUp(self):
        self.candidates = [str(ObjectId()), str(ObjectId())]
        self.workspace = SimpleNamespace(
            id=ObjectId(), name="Previous interviews", formation="dev-data", referential_key="dev-data",
            candidature_campaign_id=None,
            distribution={"revision": 7, "starts_at": "2025-12-01T10:00", "links": [], "validators": {
                "v1": {"candidates": self.candidates, "slots": {
                    self.candidates[1]: {"at": "2025-12-02T09:00", "minutes": 15},
                }},
            }},
        )
        self.before = BSON.encode(deepcopy(self.workspace.distribution))

    def assert_history_unchanged(self):
        self.assertEqual(self.before, BSON.encode(self.workspace.distribution))

    def test_legacy_maps_counts_and_schedules_remain_readable_without_candidate_or_slot_documents(self):
        with patch.object(assignments, "InterviewCampaign") as campaigns, patch.object(
            assignments, "InterviewEvaluation",
        ) as evaluations, patch.object(assignments, "Candidature") as candidates, patch.object(
            assignments, "InterviewSlot",
        ) as slots:
            campaigns.objects.return_value = ReadQuery([self.workspace])
            evaluations.objects.return_value = ReadQuery()
            candidates.objects.side_effect = AssertionError("Availability must not require candidate documents")
            slots._get_collection.side_effect = AssertionError("A read must not recreate a missing slot")
            key = str(self.workspace.id)
            self.assertEqual(dict.fromkeys(self.candidates, "v1"), assignments.assignment_map(key))
            self.assertEqual({"v1": 2}, assignments.counts(key))
            self.assertEqual(self.candidates, assignments.validator_candidates(key, "v1"))
            self.assertEqual([
                (datetime(2025, 12, 1, 10), self.candidates[0], 10),
                (datetime(2025, 12, 2, 9), self.candidates[1], 15),
            ], assignments.validator_rows(key, "v1"))
            self.assertEqual([
                (datetime(2025, 12, 1, 10), datetime(2025, 12, 1, 10, 10)),
                (datetime(2025, 12, 2, 9), datetime(2025, 12, 2, 9, 15)),
            ], assignments.busy("v1"))
            self.assertEqual(1, len(assignments.busy("v1", exclude=(key, self.candidates[0]))))
            campaigns._get_collection.assert_not_called()
            evaluations._get_collection.assert_not_called()
            candidates.objects.assert_not_called()
            self.assert_history_unchanged()

    def test_modern_evaluation_precedence_does_not_duplicate_a_legacy_booking_or_rewrite_it(self):
        row = {"campaign_id": str(self.workspace.id), "candidature_id": self.candidates[0], "validator_id": "v1",
               "scheduled_at": datetime(2025, 12, 3, 10), "scheduled_minutes": 30,
               "questionnaire": {"status": "validated", "scores": {"global": 16}}, "final_status": "retenu"}
        original = BSON.encode(row)
        with patch.object(assignments, "InterviewCampaign") as campaigns, patch.object(
            assignments, "InterviewEvaluation",
        ) as evaluations:
            campaigns.objects.return_value = ReadQuery([self.workspace])
            evaluations.objects.return_value = ReadQuery([row])
            self.assertEqual({"v1": 2}, assignments.counts(str(self.workspace.id)))
            intervals = assignments.busy("v1")
            self.assertEqual(2, len(intervals))
            self.assertIn((datetime(2025, 12, 3, 10), datetime(2025, 12, 3, 10, 30)), intervals)
            self.assertNotIn((datetime(2025, 12, 1, 10), datetime(2025, 12, 1, 10, 10)), intervals)
            self.assertEqual(original, BSON.encode(row))
            self.assert_history_unchanged()

    def test_a_read_with_missing_or_invalid_legacy_times_does_not_clean_the_source(self):
        self.workspace.distribution["starts_at"] = "unavailable"
        self.workspace.distribution["validators"]["v1"]["slots"][self.candidates[1]] = {"at": "invalid", "minutes": 0}
        self.before = BSON.encode(self.workspace.distribution)
        with patch.object(assignments, "InterviewCampaign") as campaigns, patch.object(assignments, "InterviewEvaluation") as evaluations:
            campaigns.objects.return_value = ReadQuery([self.workspace])
            evaluations.objects.return_value = ReadQuery()
            self.assertEqual(dict.fromkeys(self.candidates, "v1"), assignments.assignment_map(str(self.workspace.id)))
            self.assertEqual([], assignments.busy("v1"))
            self.assert_history_unchanged()

    def test_conversion_and_direct_history_assignment_are_refused_before_any_write(self):
        with patch.object(assignments, "_ensure_slot") as slots, patch.object(assignments, "InterviewCampaign") as campaigns, patch.object(
            assignments, "InterviewEvaluation",
        ) as evaluations:
            with self.assertRaisesRegex(InterviewValidationError, "désactivée"):
                assignments.migrate_workspace(self.workspace)
            with self.assertRaisesRegex(InterviewValidationError, "lecture seule"):
                assignments.assign(self.workspace, "v1", {}, [(self.candidates[0], datetime(2030, 1, 1), 15)])
            with self.assertRaisesRegex(InterviewValidationError, "lecture seule"):
                ReferentialInterviews._save(self.workspace, 7, {"revision": 7, "validators": {}})
            slots.assert_not_called()
            campaigns.objects.assert_not_called()
            evaluations._get_collection.assert_not_called()
            self.assert_history_unchanged()

    def test_a_new_campaign_creates_its_own_workspace_and_never_reuses_legacy_assignments(self):
        source = SimpleNamespace(id=ObjectId(), title="New promotion", status="published",
                                 start_at=datetime(2020, 1, 1), end_at=datetime(2020, 2, 1))
        training = {"code": "dev-data", "title": "Data", "level": "Bac+2"}
        created = SimpleNamespace(id=ObjectId(), distribution={"revision": 0, "validators": {}})
        service = ReferentialInterviews()
        with patch("app.services.interviews.referential_service.require_training", return_value=training), patch.object(
            service, "_sources", return_value=[source],
        ), patch("app.services.interviews.referential_service.InterviewCampaign") as campaigns:
            campaigns.objects.return_value = ReadQuery()
            campaigns.return_value.save.return_value = created
            result, _, selected = service._workspace("dev-data", create=True, campaign_id=str(source.id))
            self.assertIs(created, result)
            self.assertIs(source, selected)
            campaigns.objects.assert_called_once_with(referential_key=f"dev-data:{source.id}")
            self.assertEqual(f"dev-data:{source.id}", campaigns.call_args.kwargs["referential_key"])
            self.assertEqual(str(source.id), campaigns.call_args.kwargs["candidature_campaign_id"])
            self.assertEqual({"revision": 0, "validators": {}}, campaigns.call_args.kwargs["distribution"])
            campaigns.return_value.save.assert_called_once_with(force_insert=True)
            self.assert_history_unchanged()

    def test_selected_campaign_browse_never_falls_back_to_a_bare_legacy_workspace(self):
        source = SimpleNamespace(id=ObjectId(), status="published")
        with patch("app.services.interviews.referential_service.InterviewCampaign") as campaigns:
            campaigns.objects.return_value = ReadQuery()
            self.assertIsNone(ReferentialInterviews._find_workspace("dev-data", source))
            campaigns.objects.assert_called_once_with(referential_key=f"dev-data:{source.id}")
            self.assert_history_unchanged()

    def test_legacy_and_archived_source_writes_are_refused_but_reads_are_allowed(self):
        service = ReferentialInterviews()
        training = {"code": "dev-data", "title": "Data", "level": "Bac+2"}
        source = SimpleNamespace(id=ObjectId(), title="Previous promotion", status="archived")
        with patch("app.services.interviews.referential_service.require_training", return_value=training), patch(
            "app.services.interviews.referential_service.find_training", return_value=training,
        ), patch.object(service, "_sources", return_value=[source]), patch(
            "app.services.interviews.referential_service.InterviewCampaign",
        ) as campaigns:
            campaigns.objects.return_value = ReadQuery([self.workspace])
            workspace, _, selected = service._workspace("dev-data", campaign_id=LEGACY_CAMPAIGN)
            self.assertIs(self.workspace, workspace)
            self.assertIsNone(selected)
            self.assertTrue(service._read_only(workspace, selected))
            with self.assertRaisesRegex(InterviewValidationError, "lecture seule"):
                service._workspace("dev-data", campaign_id=LEGACY_CAMPAIGN, writable=True)
            with self.assertRaisesRegex(InterviewValidationError, "lecture seule"):
                service._workspace("dev-data", campaign_id=str(source.id), writable=True)
            campaigns.return_value.save.assert_not_called()
            self.assert_history_unchanged()

    def test_historical_membership_is_not_filtered_by_todays_age_or_rejection_status(self):
        old_candidate = SimpleNamespace(id=self.candidates[0], date_of_birth=datetime(1970, 1, 1), status="rejected")
        with patch("app.services.interviews.referential_service.Candidature") as candidates, patch(
            "app.services.interviews.referential_service.candidate_filter", return_value={},
        ), patch("app.services.interviews.referential_service.InterviewEvaluationService._is_direct_candidate_eligible") as eligibility:
            candidates.objects.return_value = ReadQuery([old_candidate])
            result = ReferentialInterviews._eligible({"code": "dev-data", "level": "Agé de 18 à 30 ans"}, historical_ids=self.candidates)
            self.assertEqual([old_candidate], result)
            eligibility.assert_not_called()

    def test_browsing_a_historical_group_keeps_assignments_and_exposes_the_legacy_time(self):
        service = ReferentialInterviews()
        training = {"code": "dev-data", "title": "Data", "level": "Agé de 18 à 30 ans"}
        candidate = SimpleNamespace(id=self.candidates[1], first_name="Older", last_name="Candidate",
                                    email="history@example.org", phone="", date_of_birth=datetime(1970, 1, 1), status="rejected")
        with patch.object(service, "_workspace", return_value=(self.workspace, training, None)), patch.object(
            service, "_validators", return_value={"v1": {"id": "v1", "name": "Previous validator"}},
        ), patch.object(service, "_eligible", return_value=[candidate]), patch.object(
            service, "_sources", return_value=[],
        ), patch.object(assignments, "InterviewCampaign") as campaigns, patch.object(
            assignments, "InterviewEvaluation",
        ) as evaluation_reads, patch("app.services.interviews.referential_service.Candidature") as candidate_reads, patch(
            "app.services.interviews.referential_service.InterviewEvaluation",
        ) as evaluation_details, patch("app.services.interviews.referential_service.EmailJob") as jobs, patch(
            "app.services.interviews.referential_service.InterviewQueryService.build_candidate_snapshot", return_value={"first_name": "Older"},
        ), patch("app.services.interviews.referential_service.InterviewInvitationOutbox.summarize", return_value={}), patch(
            "app.services.interviews.referential_service.ValidatorScheduleOutbox.summarize", return_value={},
        ), patch.object(assignments, "migrate_workspace", side_effect=AssertionError("A GET must never migrate history")):
            campaigns.objects.return_value = ReadQuery([self.workspace])
            evaluation_reads.objects.return_value = ReadQuery()
            evaluation_details.objects.return_value = ReadQuery()
            candidate_reads.objects.return_value = ReadQuery()
            jobs.objects.return_value = ReadQuery()
            result = service.get("dev-data", campaign_id=LEGACY_CAMPAIGN)
            self.assertTrue(result["read_only"])
            self.assertEqual(2, result["assigned"])
            self.assertEqual("2025-12-02T09:00", result["candidates"][0]["scheduled_at"])
            self.assertEqual(LEGACY_CAMPAIGN, result["candidature_campaign"]["id"])
            self.assertEqual(LEGACY_CAMPAIGN, result["candidature_campaigns"][0]["id"])
            self.assert_history_unchanged()

    def test_overview_of_legacy_interviews_is_read_only_and_never_migrates(self):
        service = ReferentialInterviews()
        training = {"code": "dev-data", "title": "Data", "status": "published"}
        with patch("app.services.interviews.referential_service.get_catalog", return_value=[training]), patch.object(
            service, "_sources", return_value=[],
        ), patch.object(service, "_eligible", return_value=[]), patch(
            "app.services.interviews.referential_service.InterviewCampaign",
        ) as campaign_reads, patch.object(assignments, "InterviewCampaign") as legacy_reads, patch.object(
            assignments, "InterviewEvaluation",
        ) as assignments_reads, patch("app.services.interviews.referential_service.InterviewEvaluation") as evaluation_reads, patch.object(
            assignments, "migrate_workspace", side_effect=AssertionError("Overview must never migrate history"),
        ):
            campaign_reads.objects.return_value = ReadQuery([self.workspace])
            legacy_reads.objects.return_value = ReadQuery([self.workspace])
            assignments_reads.objects.return_value = ReadQuery()
            evaluation_reads.objects.return_value = ReadQuery()
            rows = service.overview()
            self.assertEqual(1, len(rows))
            self.assertTrue(rows[0]["read_only"])
            self.assertEqual(2, rows[0]["assigned"])
            self.assert_history_unchanged()

    def test_legacy_cli_refuses_before_application_model_or_index_imports(self):
        source = Path(__file__).resolve().parents[1].joinpath("migrate_interview_assignments.py").read_text(encoding="utf-8")
        module = ast.parse(source)
        imports = [node for node in ast.walk(module) if isinstance(node, (ast.Import, ast.ImportFrom))]
        self.assertEqual([], imports, "The refusal entrypoint must not initialise any application or database access")
        scope = {}
        exec(compile(module, "<disabled-history-conversion>", "exec"), scope)
        with patch("builtins.print"):
            self.assertEqual(2, scope["main"]())


if __name__ == "__main__":
    unittest.main()
