import unittest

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


if __name__ == "__main__":
    unittest.main()
