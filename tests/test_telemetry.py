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

    def test_schedule_only_appears_in_the_next_cycle_log(self):
        original = self.cycle("retry")
        self.assertNotIn("schedule", original)
        before = self.file.read_bytes()
        for wait, floor, reason in ((42, 40, "adaptive"), (127, 120, "standard"), (76, 70, "pressure"),
                                    (7500, 120, "backoff"), (3, 40, "resume"), (3600, 0, "review")):
            with self.subTest(reason=reason):
                self.stats.schedule(wait, floor, reason)
                row = self.cycle("retry")
                self.assertEqual(row.pop("schedule"), dict(wait_s=wait, floor_s=floor, reason=reason))
                self.assertEqual(row.keys(), original.keys())
                self.assertNotIn("schedule", self.cycle("retry"))
        self.assertEqual(self.file.read_bytes(), before)
        self.assertNotIn("adaptive", self.stats.render())

    def test_invalid_schedule_is_discarded_without_logging_values_or_stale_data(self):
        private = "secret-value"
        for args in ((private, 10, "adaptive"), (10, private, "standard"), (10, 10, private),
                     (10, 10, [private]), (-1, 10, "backoff"), (10, -1, "review"),
                     (True, 0, "resume"), (42, False, "adaptive"), (1.5, 0, "standard"),
                     (10**40, 0, "standard"), (3600, 10**40, "review")):
            with self.subTest(args=args):
                self.stats.schedule(120, 60, "standard")
                self.stats.schedule(*args)
                self.assertNotIn("schedule", self.cycle("retry"))
        self.assertNotIn(private, self.output.getvalue() + self.file.read_text())

    def test_failed_telemetry_does_not_carry_the_schedule_forward(self):
        self.stats.schedule(300, 120, "backoff")
        with patch("hunter.summary.os.replace", side_effect=OSError):
            self.assertEqual(self.cycle("rate_limited")["schedule"]["wait_s"], 300)
        self.assertNotIn("schedule", self.cycle("retry"))

    def test_first_query_and_later_pressure_keep_only_times_and_fixed_categories(self):
        before = self.cycle("retry")
        self.assertIsNone(before["first_request_unix"])
        self.wall.return_value = 1100.125125
        self.stats.start_request()
        self.wall.return_value += .5
        self.stats.observe("GET", "/private", 200, {})
        self.stats.observe("POST", "/20160918/instances", 503, {}, shape=AMD_SHAPE)
        self.stats.observe("GET", "/private", 429, {"message": "private"})
        self.stats.schedule(120, 0, "backoff")
        self.stats.checked_until = 1100.125250
        self.stats.retry_until = 1220.625125
        row = self.cycle("rate_limited")
        self.assertEqual(row["first_request_unix"], 1100.125125)
        self.assertLess(row["first_request_unix"], row["checked_until_unix"])
        self.assertEqual(row["backoff"], {"source": "query", "http": 429})
        self.assertNotIn("private", self.output.getvalue() + self.file.read_text())
        clean = self.cycle("retry")
        self.assertIsNone(clean["first_request_unix"])
        self.assertEqual(clean.keys(), before.keys())
        self.assertFalse({"checked_until_unix", "retry_until_unix", "first_request_unix", "backoff"}
                         & json.loads(self.file.read_text()).keys())

    def test_invalid_deadlines_are_never_log_input(self):
        for bad in ("private", [], True, -1, float("inf"), float("nan"), 10**50):
            self.stats.checked_until = self.stats.retry_until = bad
            row = self.cycle("retry")
            self.assertNotIn("checked_until_unix", row)
            self.assertNotIn("retry_until_unix", row)
        self.assertNotIn("private", self.output.getvalue())

    def test_pause_survives_oversized_schedule_and_diagnostics_failure(self):
        self.stats.observe("GET", "/private", 503, {})
        self.stats.schedule(10**10, 0, "backoff")
        self.stats.retry_until = 1000 + 10**10
        with patch("hunter.summary.os.replace", side_effect=OSError):
            row = self.cycle("rate_limited")
        self.assertNotIn("schedule", row)
        self.assertEqual(row["backoff"], {"http": 503, "source": "query"})
        self.assertEqual(row["retry_until_unix"], 1000 + 10**10)
        self.stats.observe("GET", "/private", 503, {})
        self.assertNotIn("backoff", self.cycle("retry"))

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
