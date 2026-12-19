"""Offline replay of hourly tuning, writer handover and long OCI deadlines."""

import unittest
from unittest.mock import patch

import hunt
from hunter.hourly import HourlyProfile, _START
from tests import test_resize
from tests.fakes import make_cfg
from tests.test_dual import waiting_for_amd


class HourlyTest(unittest.TestCase):
    def test_hong_kong_seed_slot_and_expiry(self):
        with patch("time.time", return_value=(_START + 24) * 3600) as clock:
            profile = HourlyProfile("fanshu-520/oci-a1-hunter")
            self.assertEqual(profile.window(), (75, 90))  # yesterday 20 HKT
            self.assertIn("20 时", profile.describe())
            self.assertEqual(HourlyProfile("other/fork").window(), (60, 90))
            clock.return_value += 7 * 3600  # yesterday 03 HKT
            self.assertEqual(profile.window(), (60, 70))
            clock.return_value += 72 * 3600
            self.assertEqual(profile.window(), (60, 90))
            self.assertEqual(profile.marker(), "")

    def test_current_hour_overrides_history_and_reloads_without_extra_requests(self):
        with patch("time.time", return_value=(_START + 24) * 3600):
            profile = HourlyProfile("fanshu-520/oci-a1-hunter")
            for _ in range(8):
                profile.record(False)
            self.assertEqual(profile.window(), (60, 70))
            profile.record(True)
            self.assertEqual(profile.window(), (75, 90))
            for _ in range(2):
                profile.record(True)
            self.assertEqual(profile.window(), (100, 130))
            fresh = HourlyProfile("other/fork")
            fresh.load(profile.marker())
            self.assertEqual(fresh.window(), profile.window())
            fresh.load("<!-- oci-a1-hunter:hours-v1:123:1:2 -->")
            self.assertEqual(fresh.window(), profile.window())

    def test_bad_metadata_cannot_set_custom_delay(self):
        profile = HourlyProfile("")
        for invalid in ("1:1:1,1:1:2", "-1:2:3", "9" * 5000, "pending", "1:99999:0"):
            profile.load(f"<!-- oci-a1-hunter:hours-v1:{invalid} -->")
            self.assertEqual(profile.window(), (60, 90))


class HandoffTest(unittest.TestCase):
    def setUp(self):
        self.session = test_resize.ResizeTest()
        self.addCleanup(self.session.doCleanups)
        self.session.setUp()
        self.enterContext(patch.object(hunt, "RETRY_SECONDS", 120))
        self.enterContext(patch.object(hunt, "load_config", return_value=make_cfg()))
        self.enterContext(patch.object(hunt.time, "sleep"))

    def test_amd_journal_survives_handoff_and_limits_take_priority(self):
        self.enterContext(patch("time.time", return_value=(_START + 24) * 3600))
        client = waiting_for_amd()
        client.update = 500, {"code": "OutOfHostCapacity"}, {}
        client.hourly = HourlyProfile("")
        for _ in range(8):
            self.session.check("no_capacity", client)
        self.assertIn("hours-v1:", self.session.issues[3]["body"])
        fresh = waiting_for_amd()
        fresh.update = client.update
        fresh.hourly = HourlyProfile("")
        self.session.check("no_capacity", fresh)
        self.assertEqual(fresh.hourly.window(), (60, 70))
        cadence = hunt.Cadence(amd_misses=1)
        self.assertIn(cadence.next_wait(fresh, "no_capacity", 600), range(60, 71))
        fresh.responses["amd"] = 429, {}, {"Retry-After": "900"}
        self.session.check("rate_limited", fresh)
        self.assertEqual(cadence.next_wait(fresh, "rate_limited", 600), 900)
        self.assertEqual(cadence.amd_misses, 0)
        self.assertEqual(len(self.session.issues), 3)

    def test_interrupt_during_ordinary_wait_preserves_deadline(self):
        client = waiting_for_amd()
        client.responses["amd"] = 429, {}, {"Retry-After": "900"}
        with (patch.object(hunt, "OciClient", return_value=client),
              patch.object(hunt, "LOOP_MINUTES", 50),
              patch("time.time", return_value=1000),
              patch("time.sleep", side_effect=InterruptedError),
              self.assertRaises(InterruptedError)):
            hunt.main()
        fresh = waiting_for_amd()
        with patch("time.time", return_value=1060):
            self.session.check("rate_limited", fresh)
        self.assertEqual(fresh.retry_after, 840)
        self.assertEqual(fresh.inventory_reads, 0)
        self.assertFalse(fresh.launch_bodies or fresh.updates)

    def test_replacement_and_multiple_historical_identities_block_completion(self):
        for ids in (["replaced"], ["amd", "other"]):
            with self.subTest(ids=ids):
                for i, key in enumerate(ids, 3):
                    self.session.issues[i] = self.session.issue(
                        i, hunt.ready_marker(key) + "\n" + hunt.AMD_READY, "closed")
                fresh = test_resize.Cloud(test_resize.original(4, 24))
                self.session.check("resize_review", fresh)
                self.assertFalse(fresh.updates or fresh.launch_bodies)
                self.assertTrue(all(c.args[0] == "GET" for c in self.session.api.call_args_list))

    def test_stale_runner_exits_without_redispatch_but_lookup_failure_retries(self):
        self.session.ref = "new"
        with patch.object(hunt, "OciClient", return_value=waiting_for_amd()), patch("time.sleep") as sleep:
            self.assertEqual(hunt.main(), 0)
            sleep.assert_not_called()
        self.assertEqual(hunt.LAST_STATUS, "retired")
        self.assertNotIn("retired", hunt.RETRY_STATES)
        self.session.api.side_effect = lambda method, path, *args: (
            (503, {}) if path.endswith("/git/ref/heads/main") else self.session.github(method, path, *args))
        self.session.check("retry", waiting_for_amd())
