import unittest
from datetime import datetime, timedelta, timezone
from billing import access_status, consume_analysis_credit, ensure_trial, grant_analysis_credit, grant_subscription

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)

class BillingTests(unittest.TestCase):
    def test_trial_starts_once_and_expires_after_three_days(self):
        user = {}
        ensure_trial(user, NOW)
        original_start = user["trial_started_at"]
        ensure_trial(user, NOW + timedelta(days=10))
        self.assertEqual(user["trial_started_at"], original_start)
        self.assertEqual(access_status(user, "palmistry", NOW + timedelta(days=2))["reason"], "trial")
        self.assertFalse(access_status(user, "palmistry", NOW + timedelta(days=3))["allowed"])

    def test_free_features_remain_available_after_trial(self):
        user = {"trial_expires_at": (NOW - timedelta(seconds=1)).isoformat()}
        self.assertTrue(access_status(user, "help", NOW)["allowed"])

    def test_subscription_grants_and_renews_from_existing_expiry(self):
        user = {}
        first_end = grant_subscription(user, "premium_monthly", NOW)
        second_end = grant_subscription(user, "premium_monthly", NOW + timedelta(days=2))
        self.assertEqual(second_end, first_end + timedelta(days=30))
        self.assertEqual(access_status(user, "palmistry", NOW)["reason"], "subscription")

    def test_individual_analysis_credit_is_consumed_once(self):
        user = {}
        grant_analysis_credit(user, "palmistry")
        self.assertTrue(access_status(user, "palmistry", NOW)["allowed"])
        self.assertTrue(consume_analysis_credit(user, "palmistry"))
        self.assertFalse(consume_analysis_credit(user, "palmistry"))
        self.assertFalse(access_status(user, "palmistry", NOW)["allowed"])

if __name__ == "__main__":
    unittest.main()
