"""Offline checks for lost responses and safe journal reconciliation."""

import os
import unittest
from unittest.mock import call, patch

from hunter import github


class PatchRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, GITHUB_REPOSITORY="owner/repo",
                                    GITHUB_ACTIONS="true", DRY_RUN="false",
                                    GITHUB_SHA="current", GITHUB_REF="refs/heads/main"))
        self.enterContext(patch.object(github, "_versions", {}))
        self.transport = self.enterContext(patch.object(github, "_request", side_effect=self.send))
        self.sleep = self.enterContext(patch.object(github.time, "sleep"))
        self.path = "/repos/owner/repo/issues/5"
        self.issue = dict(id=999, number=5, user={"login": "github-actions[bot]"},
                          state="open", body="pending", title="A1", updated_at="t1")
        self.target = dict(self.issue, body="idle\r\nverified", updated_at="t2")
        self.changes = {"body": "idle\nverified"}
        self.active = "active"
        self.sha = "current"
        self.writes = []
        self.responses = []
        self.gets = []

    def send(self, method, path, body=None):
        if method == "GET":
            if path == self.path:
                return self.gets.pop(0) if self.gets else (200, self.issue.copy())
            if path.endswith("/git/ref/heads/main"):
                return 200, {"object": {"sha": self.sha}}
            if path.endswith("/actions/workflows/hunt.yml"):
                return 200, {"state": self.active}
            self.fail(path)
        self.writes.append((method, path, body))
        return self.responses.pop(0)

    def prime(self):
        github.github_api("GET", self.path)

    def save(self):
        return github.github_api("PATCH", self.path, self.changes)

    def test_normal_path_adds_no_requests(self):
        self.prime()
        self.responses = [(200, self.target)]
        self.assertEqual(self.save(), (200, self.target))
        self.assertEqual(self.transport.call_count, 2)
        self.sleep.assert_not_called()

    def test_patch_applied_but_response_missing(self):
        self.prime()
        self.responses = [(0, {})]
        self.gets = [(200, self.target)]
        self.assertEqual(self.save(), (200, self.target))
        self.assertEqual(len(self.writes), 1)
        self.sleep.assert_not_called()

    def test_create_supplies_confirmed_version_and_patch_can_recover(self):
        self.responses = [(201, self.issue), (502, {}), (200, self.target)]
        github.github_api("POST", "/repos/owner/repo/issues", {"body": "pending"})
        self.assertEqual(self.save(), (200, self.target))
        self.assertEqual(self.writes[1:], [("PATCH", self.path, self.changes)] * 2)
        self.sleep.assert_called_once_with(2)

    def test_transient_read_failure_and_lost_final_response(self):
        self.prime()
        self.responses = [(503, {}), (0, {}), (0, {}), (0, {})]
        self.gets = [(503, {})] + [(200, self.issue)] * 3 + [(200, self.target)]
        self.assertEqual(self.save(), (200, self.target))
        self.assertEqual(len(self.writes), 4)
        self.assertEqual(self.sleep.call_args_list, [call(2), call(5), call(15)])

    def test_retry_limit_and_no_blind_post_or_patch(self):
        self.prime()
        self.responses = [(503, {})] * 6
        self.assertEqual(self.save()[0], 503)
        self.assertEqual(len(self.writes), 4)
        self.assertNotEqual(self.save()[0], 200)
        self.assertEqual(len(self.writes), 5)
        github.github_api("POST", "/repos/owner/repo/issues", self.changes)
        self.assertEqual(len(self.writes), 6)

    def test_changed_closed_or_untrusted_issue_stops_replay(self):
        for change in ({"state": "closed"}, {"body": "new intent"}, {"id": 500},
                       {"number": 4}, {"title": "edited"}, {"updated_at": "t3"},
                       {"user": {"login": "other"}}, {"pull_request": {}},
                       {"state": "closed", **self.changes}):
            with self.subTest(change=change):
                self.prime()
                self.responses = [(0, {})]
                self.gets = [(200, self.issue), (200, dict(self.issue, **change))]
                self.assertNotEqual(self.save()[0], 200)
                self.assertEqual(len(self.writes), 1)
                self.writes.clear()

    def test_no_retry_if_disabled_stale_or_read_only(self):
        for self.sha, self.active, dry in (("old", "active", "false"),
                                            ("current", "disabled_manually", "false"),
                                            ("current", "active", "true")):
            with self.subTest(sha=self.sha, active=self.active, dry=dry):
                self.prime()
                self.responses = [(503, {})]
                with patch.dict(os.environ, DRY_RUN=dry):
                    self.assertNotEqual(self.save()[0], 200)
                self.assertEqual(len(self.writes), 1)
                self.writes.clear()

    def test_permanent_errors_and_rate_limits_are_not_replayed(self):
        for code in (403, 404, 409, 422, 429):
            self.prime()
            self.responses = [(code, {})]
            self.assertEqual(self.save()[0], code)
        self.assertEqual(len(self.writes), 5)
        self.sleep.assert_not_called()
