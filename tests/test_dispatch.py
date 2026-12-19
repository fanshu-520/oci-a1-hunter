"""No live GitHub or CLI calls. Test ambiguous replies and writer handoff."""

import io
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import call, patch

from hunter import dispatch


class DispatchTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.summary = directory / "summary"
        self.output = directory / "output"
        self.enterContext(patch.dict(os.environ, {
            "GITHUB_ACTIONS": "true", "GITHUB_REF": "refs/heads/main", "GITHUB_SHA": "new",
            "GITHUB_EVENT_NAME": "workflow_dispatch", "DRY_RUN": "false", "GITHUB_RUN_ID": "10",
            "GITHUB_REPOSITORY": "org/test", "GITHUB_STEP_SUMMARY": str(self.summary),
            "GITHUB_OUTPUT": str(self.output),
        }, clear=True))
        self.stdout = self.enterContext(redirect_stdout(io.StringIO()))
        self.sleep = self.enterContext(patch.object(dispatch.time, "sleep"))
        self.cli = self.enterContext(patch.object(dispatch.subprocess, "run"))
        self.api = self.enterContext(patch.object(dispatch, "github_api", side_effect=self.get))
        self.active = "active"
        self.sha = "new"
        self.runs = []
        self.child = dict(id=11, head_branch="main", head_sha="new", display_title="正式抢机 · main",
                          event="workflow_dispatch", actor={"login": "github-actions[bot]"},
                          created_at="2099-01-01T00:00:00Z", status="queued")
        self.success = subprocess.CompletedProcess([], 0, "https://github.com/org/test/actions/runs/11\n", "")
        self.cli.return_value = self.success

    def get(self, method, path):
        self.assertEqual(method, "GET")
        if path.endswith("/git/ref/heads/main"):
            return 200, {"object": {"sha": self.sha}}
        if path.endswith("/actions/workflows/hunt.yml"):
            return 200, {"state": self.active}
        self.assertIn("/actions/workflows/hunt.yml/runs?", path)
        return (200, {"workflow_runs": self.runs}) if self.runs is not None else (502, {})

    def test_confirmed_id_is_recorded_without_waiting_for_queued_writer(self):
        os.environ["GITHUB_EVENT_NAME"] = "schedule"
        self.assertEqual(dispatch.main(), 0)
        self.assertEqual(self.output.read_text().strip(), "next_run_id=11")
        self.assertIn("待核实实际执行", self.summary.read_text(encoding="utf-8"))
        self.cli.assert_called_once()
        self.assertEqual(self.cli.call_args.args[0][:8], [
            "gh", "workflow", "run", "hunt.yml", "--ref", "main", "-f", "dry_run=false"])
        self.assertEqual(self.api.call_count, 2)
        self.sleep.assert_not_called()

    def test_dry_run_non_main_or_wrong_event_never_dispatches(self):
        for key, value in (("DRY_RUN", "true"), ("GITHUB_REF", "refs/heads/candidate"),
                           ("GITHUB_EVENT_NAME", "push"), ("GITHUB_ACTIONS", "false")):
            with self.subTest(key=key), patch.dict(os.environ, {key: value}):
                self.assertEqual(dispatch.main(), 1)
        self.api.assert_not_called()
        self.cli.assert_not_called()

    def test_retired_and_unverified_writers_never_dispatch(self):
        self.sha = "other"
        self.assertEqual(dispatch.main(), 0)
        self.sha = "new"
        self.active = "disabled_manually"
        self.assertEqual(dispatch.main(), 0)
        self.api.side_effect = None
        self.api.return_value = 500, {}
        self.assertEqual(dispatch.main(), 1)
        self.cli.assert_not_called()

    def test_lost_reply_checks_actor_event_title_inputs_time_version_and_id(self):
        self.cli.side_effect = subprocess.TimeoutExpired("gh", 30)
        self.runs = [dict(self.child, **variation) for variation in [
            {"id": 9}, {"created_at": "2000-01-01T00:00:00Z"}, {"head_sha": "other"},
            {"head_branch": "candidate"}, {"event": "schedule"}, {"actor": {"login": "person"}},
            {"display_title": "Dry run · main"}, {"inputs": {"dry_run": "true"}},
        ]]
        self.runs.append(dict(self.child, id=12, inputs={"dry_run": "false"}))
        self.assertEqual(dispatch.main(), 0)
        self.assertIn("next_run_id=12", self.output.read_text())
        self.cli.assert_called_once()

    def test_timeout_or_empty_success_reply_never_blindly_repeats(self):
        self.cli.side_effect = [subprocess.TimeoutExpired("gh", 30),
                                subprocess.CompletedProcess([], 0, "", ""),
                                subprocess.CompletedProcess([], 1, "", "HTTP 503 private-message")]
        for _ in range(3):
            self.assertEqual(dispatch.main(), 1)
        self.assertNotIn("private-message", self.stdout.getvalue())
        self.assertEqual(self.cli.call_count, 3)

    def test_throttled_dispatch_recovers_or_retries_once_after_revalidation(self):
        reject = subprocess.CompletedProcess([], 1, "", "HTTP 429")
        self.cli.side_effect = [reject, self.success]
        self.assertEqual(dispatch.main(), 0)
        self.assertEqual(self.cli.call_count, 2)
        self.assertIn(call(60), self.sleep.call_args_list)
        self.assertEqual(self.api.call_count, 7)
        self.cli.side_effect = [reject]
        self.runs = [self.child]
        self.assertEqual(dispatch.main(), 0)
        self.assertEqual(self.cli.call_count, 3)

    def test_ambiguous_recovery_blocks_second_attempt(self):
        self.cli.return_value = subprocess.CompletedProcess([], 1, "", "HTTP 429")
        for runs in (None, [dict(self.child, status="completed")], [self.child, dict(self.child, id=12)]):
            self.runs = runs
            self.assertEqual(dispatch.main(), 1)
        self.assertEqual(self.cli.call_count, 3)

    def test_changed_version_during_backoff_retires_the_old_writer(self):
        self.cli.side_effect = OSError()
        self.sleep.side_effect = lambda n: setattr(self, "sha", "other") if n == 60 else None
        self.assertEqual(dispatch.main(), 0)
        self.cli.assert_called_once()
        self.assertFalse(self.output.exists())
