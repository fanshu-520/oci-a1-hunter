"""Offline tests for GitHub issue recovery and workflow shutdown."""

import os
import unittest
from unittest.mock import patch

import hunt


class NotificationTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"GITHUB_REPOSITORY": "owner/hunter"}))
        self.api = self.enterContext(patch.object(hunt, "github_api"))
        self.instance = {
            "id": "ocid1.instance.example",
            "lifecycleState": "RUNNING",
            "shapeConfig": {"ocpus": 1, "memoryInGBs": 6},
            "publicIp": "203.0.113.10",
        }

    def notify(self, final=False):
        return hunt.notify_ready(hunt.SHAPE, hunt.DISPLAY_NAME, self.instance, final)

    def test_incomplete_or_unverified_never_notifies(self):
        self.instance["lifecycleState"] = "PROVISIONING"
        self.assertFalse(self.notify())
        self.instance["lifecycleState"] = "RUNNING"
        self.instance.pop("id")
        self.assertFalse(self.notify())
        self.api.assert_not_called()

    def test_lost_response_recovers_closed_issue_and_updates_only_once(self):
        self.api.side_effect = [(200, []), (0, {})]
        self.assertFalse(self.notify())
        get, post = self.api.call_args_list
        self.assertIn("state=all", get.args[1])
        self.assertEqual(post.args[:2], ("POST", "/repos/owner/hunter/issues"))
        payload = post.args[2]
        self.assertIn("RUNNING", payload["body"])
        self.assertIn("1 OCPU / 6 GB", payload["body"])
        self.assertNotIn(self.instance["id"], str(payload))
        self.assertNotIn(self.instance["publicIp"], str(payload))
        self.assertNotIn("已停用", str(payload))

        issue = dict(payload, number=17, state="closed", user={"login": "github-actions[bot]"})
        self.api.reset_mock()
        self.api.side_effect = [(200, [issue]), (200, [issue]), (200, {})]
        self.assertTrue(self.notify())
        self.assertTrue(self.notify(final=True))
        get, get_again, update = self.api.call_args_list
        self.assertEqual(get, get_again)
        self.assertEqual(update.args[:2], ("PATCH", "/repos/owner/hunter/issues/17"))
        issue.update(update.args[2])
        self.assertNotIn("已停用", issue["body"])
        self.api.reset_mock()
        self.api.side_effect = [(200, [issue])]
        self.assertTrue(self.notify(final=True))
        self.assertEqual(self.api.call_args_list, [get])

    def test_forged_marker_or_pull_request_cannot_mask_real_issue(self):
        self.api.side_effect = [(200, []), (201, {})]
        self.assertTrue(self.notify())
        body = self.api.call_args.args[2]["body"]
        forged = {"body": body, "number": 4, "user": {"login": "another-user"}}
        pr = dict(forged, pull_request={}, user={"login": "github-actions[bot]"})
        self.api.side_effect = [(200, [forged, pr]), (201, {})]
        self.assertTrue(self.notify())
        self.assertEqual(self.api.call_args.args[0], "POST")

    def test_partial_listing_prevents_duplicate_post(self):
        self.api.side_effect = [(200, [{}] * 100), (503, {})]
        self.assertFalse(self.notify())
        self.assertIn("page=2", self.api.call_args.args[1])
        self.assertEqual([c.args[0] for c in self.api.call_args_list], ["GET", "GET"])

    def test_disable_requires_confirmed_success(self):
        self.api.side_effect = [(503, {}), (204, {})]
        self.assertFalse(hunt.disable_workflow())
        self.assertTrue(hunt.disable_workflow())
        self.api.assert_called_with("PUT", "/repos/owner/hunter/actions/workflows/hunt.yml/disable")


if __name__ == "__main__":
    unittest.main()
