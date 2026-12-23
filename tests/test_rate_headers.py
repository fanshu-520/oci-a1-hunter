"""Offline response-header tests for OCI retries and uncertain writes."""

import http.client
import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from hunter import oci
from hunter.local_journal import LocalJournal
from hunter.summary import Summary
from tests import test_cooldown
from tests.fakes import make_cfg
from tests.test_dual import waiting_for_amd


class BrokenBody(io.BytesIO):
    def read(self, *args):
        raise http.client.IncompleteRead(b'{"code":"OutOfHostCapacity"}')


class RateHeadersTest(unittest.TestCase):
    def setUp(self):
        self.client = oci.OciClient(make_cfg(), Path("unused"))
        self.client.summary = Summary()
        self.enterContext(patch.object(self.client, "_sign", return_value="unused"))
        self.open = self.enterContext(patch.object(self.client.opener, "open"))
        self.enterContext(patch.object(oci, "RETRY_SECONDS", 120))

    def test_retry_after_whitespace_dates_and_fallback(self):
        with patch.object(oci.time, "time", return_value=1000.5):
            for raw, expected in ((b"4500 \t", 4500), (b"  30", 120), (b"", 120),
                                  (b"unknown", 120), (b"Thu, 01 Jan 1970 01:00:00 GMT ", 2600),
                                  (b"Thu Jan  1 01:00:00 1970", 2600)):
                headers = http.client.parse_headers(io.BytesIO(b"rEtRy-AfTeR: " + raw + b"\r\n\r\n"))
                with self.subTest(raw=raw):
                    with self.assertRaisesRegex(oci.HuntError, "429"):
                        oci.throttled(self.client, dict(headers.items()))
                    self.assertEqual(self.client.retry_after, expected)

    def test_duplicate_and_combined_retry_after_use_longest_delay(self):
        for fields in (b"Retry-After: 7500\r\nRetry-After: 120",
                       b"Retry-After: 120\r\nrEtRy-AfTeR: 7500",
                       b"Retry-After: 300, 7500,\t120"):
            with self.subTest(fields=fields):
                self.client.retry_after = 0
                headers = http.client.parse_headers(io.BytesIO(fields + b"\r\n\r\n"))
                self.open.side_effect = HTTPError("unused", 429, "limited", headers, io.BytesIO(b"{}"))
                with self.assertRaisesRegex(oci.HuntError, "429"):
                    self.client.list_all("example.invalid", "/20160918/instances")
                self.assertEqual(self.client.retry_after, 7500)
        self.assertEqual(self.client.summary.throttles, 3)

    def test_retry_after_survives_json_depth_and_integer_limits(self):
        # Interpreter limits vary. Backoff must apply whether decoding succeeds or raises.
        for case, raw in (("depth", b"[" * 3000 + b"]" * 3000),
                          ("digits", b'{"value":' + b"9" * 5000 + b"}")):
            with self.subTest(case=case):
                self.client.retry_after = 0
                self.open.side_effect = HTTPError("unused", 429, "limited", {"Retry-After": "7500"}, io.BytesIO(raw))
                with self.assertRaisesRegex(oci.HuntError, "429"):
                    self.client.list_all("example.invalid", "/20160918/instances")
                self.assertEqual(self.client.retry_after, 7500)
        self.assertEqual(self.client.summary.throttles, 2)

    def test_truncated_429_pauses_both_targets_without_returning_a_rejection(self):
        for method, path in (("GET", "/20160918/instances"), ("POST", "/20160918/instances"),
                             ("PUT", "/20160918/instances/test")):
            self.client.retry_after = 0
            self.open.side_effect = HTTPError("unused", 429, "private", {"Retry-After": "4500 "}, BrokenBody())
            with self.subTest(method=method):
                with self.assertRaisesRegex(oci.HuntError, "429") as error:
                    self.client.request(method, "example.invalid", path, body={"shape": oci.AMD_SHAPE})
                self.assertNotIn("private", str(error.exception))
                self.assertEqual(self.client.retry_after, 4500)
        self.assertEqual(self.client.summary.throttles, 3)
        for target in self.client.summary.targets.values():
            self.assertEqual((target.throttles, target.capacity), (1, 0))
        self.assertEqual(self.open.call_count, 3)

    def test_truncated_non_throttle_stays_unconfirmed(self):
        for code in (200, 500):
            self.open.side_effect = HTTPError("unused", code, "private", {"Retry-After": "4500"}, BrokenBody())
            with self.subTest(code=code), self.assertRaises(oci.HuntError):
                self.client.request("PUT", "example.invalid", "/20160918/instances/test")
        self.assertEqual(self.client.retry_after, 0)
        self.assertEqual(self.client.summary.targets["A1"].submissions, 0)

    def test_503_honors_only_an_explicit_service_pause_before_reading(self):
        cases = ((b"", 0), (b"Retry-After: broken", 0), (b"Retry-After: 15", 120),
                 (b"Retry-After: 4500 \t", 4500), (b"Retry-After: 15, 86400", 86400),
                 (b"Retry-After: 7500\r\nRetry-After: 300\r\nrEtRy-AfTeR: bad", 7500),
                 (b"Retry-After: Thu, 01 Jan 1970 01:00:00 GMT", 2600))
        for fields, expected in cases:
            with self.subTest(fields=fields), patch.object(oci.time, "time", return_value=1000.5):
                actions = []
                self.client.on_throttle = actions.append
                self.client.retry_after = 0
                headers = http.client.parse_headers(io.BytesIO(fields + b"\r\n\r\n"))
                body = io.BytesIO(b'{"code":"OutOfHostCapacity"}')
                read = body.read
                self.open.side_effect = HTTPError("unused", 503, "private", headers, body)
                with patch.object(body, "read", side_effect=lambda: actions.append("read") or read()):
                    code, data, _ = self.client.request("POST", "example.invalid", "/20160918/instances",
                                                        body={"shape": oci.AMD_SHAPE})
                self.assertEqual((code, data), (503, {"code": "OutOfHostCapacity"}))
                self.assertEqual(actions, [expected, "read"] if expected else ["read"])
                self.assertEqual(self.client.retry_after, expected)
        self.assertEqual(self.client.summary.throttles, 0)
        self.assertEqual(self.client.summary.targets["AMD"].capacity, len(cases))

    def test_503_query_and_work_request_keep_real_status_and_pause(self):
        for method, path in (("GET", "/20160918/instances"), ("PUT", "/20160918/instances/test")):
            with self.subTest(method=method):
                self.client.retry_after = 0
                headers = {"Retry-After": "4500"}
                if method == "PUT":
                    headers["opc-work-request-id"] = "pending"
                self.open.side_effect = HTTPError("unused", 503, "private", headers, BrokenBody())
                with patch.object(self.client.summary, "observe", wraps=self.client.summary.observe) as observe:
                    if method == "GET":
                        with self.assertRaisesRegex(oci.HuntError, "503"):
                            self.client.list_all("example.invalid", path)
                    else:
                        result = self.client.request(method, "example.invalid", path)
                        self.assertEqual(result, (503, None, headers))
                    self.assertEqual(observe.call_args.args[2:4], (503, None))
                self.assertEqual(self.client.retry_after, 4500)
        self.assertEqual(self.client.summary.throttles, 0)
        self.assertEqual(self.client.summary.targets["A1"].capacity, 0)

    def test_work_request_preserved_but_not_counted_as_capacity_rejection(self):
        for method, path, name in (("POST", "/20160918/instances", "AMD"),
                                   ("PUT", "/20160918/instances/test", "A1")):
            for headers, count in (({"OpC-WORk-REQUEST-Id": "pending"}, 0), ({}, 1)):
                self.open.side_effect = HTTPError("unused", 500, "private", headers,
                                                  io.BytesIO(b'{"code":"OutOfHostCapacity"}'))
                response = self.client.request(method, "example.invalid", path, body={"shape": oci.AMD_SHAPE})
                self.assertEqual(response, (500, {"code": "OutOfHostCapacity"}, headers))
                self.assertEqual(self.client.summary.targets[name].capacity, count)

    def check_restart(self, interrupted_method, status=429, body=None):
        session = test_cooldown.CooldownTest()
        self.addCleanup(session.doCleanups)
        session.setUp()
        LocalJournal.seed(session.path, [session.notice])
        cloud = waiting_for_amd()
        request = self.client.request

        def routed(method, *args, **kwargs):
            operation = request if method == interrupted_method else cloud.request
            return operation(method, *args, **kwargs)

        output = io.StringIO()
        self.open.side_effect = HTTPError("unused", status, "private", {"Retry-After": "4500 "},
                                          body if body is not None else BrokenBody())
        with (patch.object(self.client, "list_all", side_effect=cloud.list_all),
              patch.object(self.client, "request", side_effect=routed), redirect_stdout(output)):
            session.cycle(1000, self.client)
        event = next(json.loads(line) for line in output.getvalue().splitlines() if '"oci_cycle"' in line)
        target, source = ("AMD", "amd_create") if interrupted_method == "POST" else ("A1", "a1_resize")
        self.assertEqual(event["targets"][target]["writes"][0]["http"], status)
        self.assertEqual(event["requests"][source]["http_429"], int(status == 429))
        self.assertEqual(event["requests"][source]["no_response"], 0)
        self.assertEqual(event["schedule"]["reason"], "backoff")
        self.assertEqual(event["retry_until_unix"], 5500)
        self.assertEqual(event["backoff"], {"source": source, "http": status})
        self.open.assert_called_once()
        self.assertEqual(session.state(), (5500, 1))
        session.assert_paused(session.cycle(5499), 1)
        recovered = session.cycle(5500)
        self.assertFalse(recovered.updates)
        if interrupted_method == "POST":
            self.assertFalse(recovered.launch_bodies)
        else:
            self.assertEqual(recovered.resize_record.work, "unconfirmed")

    def test_truncated_create_keeps_hold_after_backoff_and_restart(self):
        self.check_restart("POST")

    def test_truncated_resize_keeps_hold_after_backoff_and_restart(self):
        self.check_restart("PUT")

    def test_503_uncertain_create_keeps_hold_after_backoff_and_restart(self):
        self.check_restart("POST", 503, io.BytesIO(b'{"code":"ServiceUnavailable"}'))

    def test_503_truncated_resize_keeps_hold_after_backoff_and_restart(self):
        self.check_restart("PUT", 503)
