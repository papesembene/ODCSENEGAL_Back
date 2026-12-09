import unittest
from datetime import datetime

from app.repositories.candidature_filters import candidate_filter


class CandidateCampaignFilterTest(unittest.TestCase):
    def test_campaign_filter_selects_one_campaign_or_applications_without_campaign(self):
        self.assertEqual({}, candidate_filter({"campaign": "all"}))
        self.assertEqual({}, candidate_filter({}))
        self.assertEqual({"$and": [{"candidature_campaign_id": "6b081d39bb80294df672de3e"}]},
                         candidate_filter({"campaign": "6b081d39bb80294df672de3e"}))
        legacy = candidate_filter({"campaign": "none"})["$and"][0]["$or"]
        self.assertIn({"candidature_campaign_id": {"$exists": False}}, legacy)

    def test_invalid_campaign_is_rejected(self):
        for value in ("abc", {"$ne": None}, "6b081d39bb80294df672de3e' || '1"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                candidate_filter({"campaign": value})

    def test_current_edition_includes_unlinked_applications_inside_campaign_window(self):
        start = datetime(2026, 11, 9)
        end = datetime(2026, 12, 15, 23)
        query = candidate_filter(
            {"campaign": "edition"},
            edition_campaign_ids=["6b081d39bb80294df672de3e"],
            edition_campaign_windows=[{"campaign_id": "6b081d39bb80294df672de3e",
                                       "start_at": start, "end_at": end, "formation": "all"}],
        )
        scope = query["$and"][0]
        self.assertIn({"candidature_campaign_id": {"$in": ["6b081d39bb80294df672de3e"]}}, scope["$or"])
        self.assertIn({"created_at": {"$gte": start, "$lte": end}}, scope["$or"][1]["$and"][1]["$or"])


if __name__ == "__main__":
    unittest.main()
