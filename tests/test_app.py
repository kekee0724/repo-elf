import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["REPO_ELF_DEMO"] = "1"

import app  # noqa: E402


class ScoringTests(unittest.TestCase):
    def test_security_alert_is_urgent(self):
        n = {"reason": "security_alert", "unread": True,
             "subject": {"type": "Issue"}, "updated_at": None}
        self.assertGreaterEqual(app.score_notification(n), app.URGENT_THRESHOLD)

    def test_subscribed_release_is_calm(self):
        n = {"reason": "subscribed", "unread": False,
             "subject": {"type": "Release"}, "updated_at": None}
        self.assertLess(app.score_notification(n), app.URGENT_THRESHOLD)

    def test_review_request_beats_assignment(self):
        item = {"labels": [], "comments": 0, "updated_at": None}
        self.assertGreater(app.score_issue(item, "review"),
                           app.score_issue(item, "assigned"))

    def test_web_url_conversion(self):
        self.assertEqual(
            app._web_url("https://api.github.com/repos/o/r/pulls/7"),
            "https://github.com/o/r/pull/7")


class DemoTests(unittest.TestCase):
    def test_demo_briefing_is_labelled(self):
        b = app.get_briefing(force=True)
        self.assertEqual(b["mode"], "demo")
        self.assertIn("demo data", app.briefing_markdown(b))
        self.assertIn("Demo data", app.page_html(b))


if __name__ == "__main__":
    unittest.main()
