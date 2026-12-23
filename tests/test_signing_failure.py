"""Keep local signing failures distinct from ambiguous OCI write responses."""

import http.client
import io
import os
import subprocess
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import hunt
from hunter import oci, resize
from hunter.local_journal import ISSUES, LocalJournal
from tests import test_resize, test_vps
from tests.fakes import FakeClient, make_cfg


class SigningFailureTest(unittest.TestCase):
    def setUp(self):
        self.client = oci.OciClient(make_cfg(), Path("private-path"))
        self.client.summary = Mock()
        self.open = self.enterContext(patch.object(self.client.opener, "open"))

    def test_only_local_signing_failure_skips_transport_and_attempt_counters(self):
        failures = [
            subprocess.CompletedProcess([], 1, b"partial", b"private-diagnostic"),
            subprocess.CompletedProcess([], 0, b"", b"private-diagnostic"),
            OSError("private-diagnostic"),
            subprocess.TimeoutExpired(["private-command"], 15, stderr=b"private-diagnostic"),
        ]
        for method in ("GET", "POST", "PUT"):
            for failure in failures:
                with self.subTest(method=method, failure=failure):
                    with (patch.object(oci.subprocess, "run", side_effect=[failure]) as sign,
                          self.assertRaises(oci.SigningError) as error):
                        self.client.request(method, "example.invalid", "/test")
                    sign.assert_called_once()
                    self.assertNotIn("private", str(error.exception))
        self.open.assert_not_called()
        self.client.summary.start_request.assert_not_called()
        self.client.summary.observe.assert_not_called()

    def test_network_timeout_after_signing_remains_uncertain_without_replay(self):
        self.open.side_effect = TimeoutError("private-diagnostic")
        with (patch.object(oci.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"ok")),
              self.assertRaises(oci.HuntError) as error):
            self.client.request("POST", "example.invalid", "/test")
        self.assertNotIsInstance(error.exception, oci.SigningError)
        self.assertNotIn("private", str(error.exception))
        self.open.assert_called_once()
        self.client.summary.observe.assert_called_once_with("POST", "/test", None, None, shape="")


class SigningRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.session = test_vps.VPS()
        self.addCleanup(self.session.doCleanups)
        self.session.setUp()

    @staticmethod
    def target(method):
        cloud = test_resize.Cloud()
        cloud.existing_amd = method == "PUT"
        return cloud

    def fault_cycle(self, method, fault):
        self.session.db = self.session.state / f"{method}-{fault}.db"
        LocalJournal.seed(self.session.db, self.session.rows)
        cloud = self.target(method)
        cloud.hourly = hunt.HourlyProfile("test/no-seed")
        simulated = cloud.request
        transport = oci.OciClient(make_cfg(), Path("unused"))

        def sign(_):
            if fault == "network":
                return "unused"
            if fault == "release":
                # The pending record already committed. Only this connection loses write access.
                hunt.LOCAL.journal.db.execute("PRAGMA query_only=ON")
            raise oci.SigningError("signing failed")

        def route(verb, *args, **kwargs):
            return (transport.request if verb == method else simulated)(verb, *args, **kwargs)

        with (patch.object(cloud, "request", side_effect=route),
              patch.object(cloud.hourly, "record") as sample,
              patch.object(transport, "_sign", side_effect=sign) as signer,
              patch.object(transport.opener, "open", side_effect=TimeoutError) as sent):
            self.assertFalse(self.session.mock_cycle(cloud))
        signer.assert_called_once()
        sample.assert_not_called()
        self.assertEqual(sent.call_count, int(fault == "network"))
        self.assertFalse(cloud.launch_bodies or cloud.updates)
        with closing(LocalJournal(self.session.db, readonly=True)) as journal:
            amd = journal.api("GET", ISSUES + "/4")[1]
            a1 = journal.api("GET", ISSUES + "/5")[1]
            return amd["body"], resize.read_record([a1])

    def test_local_failure_recovers_after_restart_without_counting_a_miss(self):
        for method in ("POST", "PUT"):
            with self.subTest(method=method):
                amd, a1 = self.fault_cycle(method, "sign")
                self.assertEqual(hunt.LAST_STATUS, "retry")
                self.assertNotIn(hunt.AMD_MISS, amd)
                self.assertEqual(a1.work, "-")
                if method == "POST":
                    self.assertIn(hunt.idle_marker(oci.AMD_SHAPE), amd)
                    self.assertEqual(a1.state, "idle")
                else:
                    self.assertEqual(a1.state, "rejected")
                    check = self.target(method)
                    self.assertFalse(self.session.mock_cycle(check))
                    self.assertEqual((check.reads, check.updates, check.resize_record.state), (1, [], "idle"))
                resumed = self.target(method)
                resumed.etag = '"new-version"'
                self.assertFalse(self.session.mock_cycle(resumed))
                if method == "POST":
                    self.assertEqual([b["shape"] for b in resumed.launch_bodies], [oci.AMD_SHAPE])
                else:
                    update, = resumed.updates
                    self.assertEqual(update["extra_headers"]["if-match"], resumed.etag)
                    self.assertEqual(update["body"]["shapeConfig"], {"ocpus": 2, "memoryInGBs": 12})

    def test_unverified_release_or_unknown_delivery_still_blocks_replay_after_restart(self):
        for method in ("POST", "PUT"):
            for fault in ("release", "network"):
                with self.subTest(method=method, fault=fault):
                    amd, a1 = self.fault_cycle(method, fault)
                    self.assertEqual(hunt.LAST_STATUS, "retry" if fault == "release" else "pending")
                    if method == "POST":
                        self.assertIn(hunt.hold_marker(oci.AMD_SHAPE), amd)
                    else:
                        self.assertEqual((a1.state, a1.work), ("pending", "unconfirmed"))
                    restarted = self.target(method)
                    self.assertFalse(self.session.mock_cycle(restarted))
                    self.assertFalse(restarted.launch_bodies or restarted.updates)

    def test_historical_launch_does_not_try_a_smaller_tier_after_signing_failure(self):
        # Only the historical Actions simulator supports tiered A1 creation.
        session = test_resize.ResizeTest()
        self.addCleanup(session.doCleanups)
        session.setUp()
        cloud = FakeClient(capacity="AVAILABLE")
        cloud.responses[2] = oci.SigningError("signing failed")
        with (patch.dict(os.environ, {"A1_RESIZE_MODE": "off"}),
              patch.multiple(hunt, HUNT_A1=True, HUNT_AMD=False)):
            session.check("retry", cloud)
        self.assertEqual([b["shapeConfig"]["ocpus"] for b in cloud.launch_bodies], [2])


class DuplicateHeaderTest(unittest.TestCase):
    def setUp(self):
        self.client = oci.OciClient(make_cfg(), Path("unused"))
        self.client.summary = Mock()
        self.enterContext(patch.object(self.client, "_sign", return_value="unused"))
        self.open = self.enterContext(patch.object(self.client.opener, "open"))

    def respond(self, status, fields, body=b"{}"):
        headers = http.client.parse_headers(io.BytesIO(fields + b"\r\n\r\n"))
        if status >= 400:
            self.open.side_effect = HTTPError("unused", status, "private", headers, io.BytesIO(body))
        else:
            self.open.side_effect = None
            response = io.BytesIO(body)
            response.status = status
            response.headers = headers
            self.open.return_value = response

    def test_duplicate_etag_cannot_supply_an_if_match_even_with_identical_spelling(self):
        for second in (b'ETag: "two"', b'eTAg: "two"', b'ETag: "one"'):
            with self.subTest(second=second):
                self.respond(200, b'ETag: "one"\r\nX-Keep: yes\r\n' + second)
                result = self.client.request("GET", "example.invalid", "/test")
                self.assertEqual(result, (200, {}, {"X-Keep": "yes"}))
        self.respond(200, b'ETag: "one,two"\r\nOpc-Work-Request-Id: one')
        _, _, headers = self.client.request("GET", "example.invalid", "/test")
        self.assertEqual(headers, {"ETag": '"one,two"', "Opc-Work-Request-Id": "one"})

    def test_malformed_header_cannot_conceal_a_work_request(self):
        for status in (500, 429):
            with self.subTest(status=status):
                self.respond(status, b"Retry-After: 700\r\nX-Broken : yes\r\nopc-work-request-id: pending",
                             b'{"code":"OutOfHostCapacity"}')
                with self.assertRaises(oci.HuntError):
                    self.client.request("PUT", "example.invalid", "/20160918/instances/test")
                self.assertEqual(self.client.retry_after, 700 if status == 429 else 0)
                self.assertIsNone(self.client.summary.observe.call_args.args[3])

    def test_duplicate_work_id_keeps_ambiguous_writes_pending_and_honors_backoff(self):
        self.enterContext(patch.object(oci, "RETRY_SECONDS", 120))
        for method in ("POST", "PUT"):
            for status in (202, 500, 429):
                for second in (b"opc-work-request-id: private-2", b"Opc-Work-Request-Id: private-1"):
                    with self.subTest(method=method, status=status, second=second):
                        self.client.retry_after = 0
                        self.open.reset_mock()
                        self.client.summary.reset_mock()
                        self.respond(status, b"opc-work-request-id: private-1\r\n" + second
                                     + b"\r\nRetry-After: 721", b'{"code":"OutOfHostCapacity"}')
                        with self.assertRaises(oci.HuntError) as error:
                            self.client.request(method, "example.invalid", "/test")
                        self.assertNotIsInstance(error.exception, oci.SigningError)
                        self.assertNotIn("private", str(error.exception))
                        self.assertEqual(self.client.retry_after, 721 if status == 429 else 0)
                        self.open.assert_called_once()
                        self.client.summary.observe.assert_called_once_with(method, "/test", status, None, shape="")
