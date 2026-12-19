"""Offline checks of privacy-safe VPS metrics, including lost responses."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from hunter.oci import AMD_SHAPE, HuntError, OciClient
from hunter.summary import Summary
from tests.fakes import make_cfg


class TelemetryTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.file = self.directory / "telemetry.json"
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.wall = self.enterContext(patch("hunter.summary.time", return_value=1000))
        self.tick = self.enterContext(patch("hunter.summary.monotonic", return_value=50))
        self.stats = Summary(state_dir=self.directory)

    def cycle(self, status, *lines):
        self.stats.cycle(status, list(lines))
        return json.loads([s for s in self.output.getvalue().splitlines() if s.startswith("{")][-1])

    def test_http_categories_times_and_privacy(self):
        private = "secret-value"
        client = OciClient(make_cfg(), Path("unused"))
        client.summary = self.stats
        for method, path in [("GET", "/20160918/instances/" + private),
                             ("POST", "/20160918/computeCapacityReports"),
                             ("POST", "/20160918/instances"),
                             ("PUT", "/20160918/instances/" + private)]:
            def throttle(*args, **kwargs):
                self.tick.return_value += .125
                raise HTTPError(private, 429, private, {"Retry-After": "300"},
                                io.BytesIO(b'{"message":"secret-value"}'))

            with (patch.object(client, "_sign", return_value=private),
                  patch.object(client.opener, "open", side_effect=throttle)):
                code, _, headers = client.request(method, "example.invalid", path, body={"shape": AMD_SHAPE})
            self.assertEqual((code, headers["Retry-After"]), (429, "300"))
        row = self.cycle(private, "AMD：" + private, "A1 扩容：rate_limited")
        self.assertEqual(set(row["requests"]), {"query", "capacity", "amd_create", "a1_resize"})
        for counts in row["requests"].values():
            self.assertEqual(counts, dict(count=1, http_429=1, no_response=0, elapsed_ms=125))
        self.assertEqual(row["status"], "unknown")
        for name in ("AMD", "A1"):
            self.assertEqual(len(row["targets"][name]["writes"]), 1)
            self.assertEqual(row["targets"][name]["writes"][0]["http"], 429)
        self.assertNotIn(private, self.output.getvalue() + self.file.read_text())
        self.assertEqual(self.cycle("retry")["requests"], {})

    def test_restart_tracks_intervals_idle_and_pending_per_target(self):
        self.stats.observe("POST", "/20160918/instances", 500, {})
        self.wall.return_value += 7
        self.stats.observe("PUT", "/20160918/instances/test", 202, {})
        self.cycle("pending", "AMD：no_capacity", "A1 扩容：pending")
        self.wall.return_value += 93
        self.stats = Summary(state_dir=self.directory)
        self.stats.observe("POST", "/20160918/instances", 500, {})
        row = self.cycle("pending", "AMD：no_capacity", "A1 扩容：pending")
        amd, a1 = row["targets"]["AMD"], row["targets"]["A1"]
        self.assertEqual(amd["writes"][0]["interval_ms"], 100000)
        self.assertEqual(amd["idle_s"], 0)
        self.assertEqual(a1["last_submit_utc"], "1970-01-01T00:16:47.000Z")
        self.assertEqual((a1["idle_s"], a1["pending_s"], a1["writes"]), (93, 93, []))
        self.assertEqual(self.cycle("resized", "A1 扩容：resized")["targets"]["A1"]["pending_s"], 0)

    def test_timeout_is_distinct_from_submission(self):
        client = OciClient(make_cfg(), Path("unused"))
        client.summary = self.stats
        self.wall.return_value += 25
        with (patch.object(client, "_sign", return_value="unused"),
              patch.object(client.opener, "open", side_effect=TimeoutError("private")),
              self.assertRaises(HuntError)):
            client.request("PUT", "example.invalid", "/20160918/instances/private")
        row = self.cycle("pending", "A1 扩容：pending")
        target = row["targets"]["A1"]
        self.assertEqual(row["requests"]["a1_resize"]["no_response"], 1)
        self.assertEqual(target["last_attempt_utc"], "1970-01-01T00:17:05.000Z")
        self.assertIsNone(target["last_submit_utc"])
        self.assertEqual(target["idle_s"], 25)
        self.assertEqual(self.stats.targets["A1"].submissions, 0)
        self.assertNotIn("private", self.output.getvalue() + self.file.read_text())

    def test_check_and_storage_failure_preserve_previous_record(self):
        self.cycle("retry")
        before = self.file.read_bytes()
        self.wall.return_value += 60
        self.stats = Summary(state_dir=self.directory, readonly=True)
        self.stats.observe("POST", "/20160918/computeCapacityReports", 200, {})
        self.assertEqual(self.cycle("dry_run_ok")["mode"], "check")
        self.assertEqual(self.file.read_bytes(), before)
        self.stats = Summary(state_dir=self.directory)
        with patch("hunter.summary.os.replace", side_effect=OSError("private")):
            self.stats.observe("POST", "/20160918/instances", 429, {})
            self.cycle("rate_limited")
        self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual(list(self.directory.iterdir()), [self.file])
        self.assertIn("::warning::", self.output.getvalue())
        self.assertNotIn("private", self.output.getvalue())

    def test_corrupt_telemetry_never_becomes_state_or_log_input(self):
        self.file.write_text('{"since":500,"A1":"private"}')
        self.stats = Summary(state_dir=self.directory)
        row = self.cycle("retry")
        self.assertIsNone(row["targets"]["A1"]["last_submit_utc"])
        self.assertNotIn("private", self.output.getvalue() + self.file.read_text())
