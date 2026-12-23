"""Only confirmed capacity responses may re-enable a write."""

import io
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock

from hunter import oci
from hunter.summary import Summary
from tests import test_resize
from tests.fakes import make_cfg


def shortage(shape, code="InternalError"):
    return {"code": code, "message": f"Out of host capacity for shape {shape} in availability domain AD-1."}


class CapacityClassificationTest(unittest.TestCase):
    def test_named_shape_must_match_for_classification_logging_and_counts(self):
        stats = Summary()
        for name, method, suffix, shape, other in (
                ("A1", "PUT", "/original", oci.SHAPE, oci.AMD_SHAPE),
                ("AMD", "POST", "", oci.AMD_SHAPE, oci.SHAPE)):
            for named, matches in ((other, False), (shape.lower(), True)):
                with self.subTest(name=name, named=named):
                    data = shortage(named, "OutOfHostCapacity")
                    for status in (None, 400, 409, 500, 503):
                        self.assertEqual(oci.is_capacity_error(status, data, shape=shape), matches)
                    label = oci.describe_error(500, data, shape=shape)
                    self.assertEqual("CAPACITY_EXHAUSTED" in label, matches)
                    self.assertNotIn("AD-1", label)
                    stats.observe(method, "/20160918/instances" + suffix, 500, data, shape=shape)
                    self.assertEqual(stats.targets[name].capacity, int(matches))
            self.assertEqual(stats.targets[name].submissions, 2)

    def test_explicit_capacity_and_expected_message_formats(self):
        for data in ({"code": "OutOfHostCapacity"}, {"code": "OutOfCapacity"},
                     {"message": "Out of host capacity."},
                     {"code": "InternalError", "message": "OUT OF CAPACITY"},
                     {"code": "InternalError", "message":
                      "Out of host capacity for shape VM.Standard.E2.1.Micro in availability domain AD-1."}):
            with self.subTest(data=data):
                self.assertTrue(oci.is_capacity_error(500, data))
                self.assertTrue(oci.is_capacity_error(None, data))
                self.assertIn("CAPACITY_EXHAUSTED", oci.describe_error(500, data))
                self.assertNotIn("AD-1", oci.describe_error(500, data))
                self.assertFalse(oci.is_capacity_error(429, data))

    def test_malformed_or_contradictory_responses_never_authorize_replay(self):
        for data in (oci.parse_json(b"Out of host capacity"),
                     oci.parse_json(b"<h1>Out of capacity</h1>"),
                     oci.parse_json(b'{"message":"Out of host capacity","detail":"\xff"}'),
                     oci.parse_json(b'"Out of host capacity"'),
                     {"message": "not out of host capacity"},
                     {"message": "Out of capacity but request may have been accepted"},
                     {"message": ["Out of host capacity"]}, {"code": "InternalError"},
                     *({"code": code, "message": "Out of capacity"}
                       for code in ("QuotaExceeded", "LimitExceeded", "NotAuthorized", "Unknown", [], None))):
            with self.subTest(data=data):
                for status in (None, 409, 500, 503):
                    self.assertFalse(oci.is_capacity_error(status, data))
                self.assertNotIn("CAPACITY_EXHAUSTED", oci.describe_error(500, data))

    def test_transport_observes_parsed_error_once(self):
        client = oci.OciClient(make_cfg(), Path("unused"))
        client.summary = Mock()
        client._sign = Mock(return_value="unused")
        client.opener.open = Mock(side_effect=urllib.error.HTTPError(
            "https://example.invalid/", 500, "failed", {},
            io.BytesIO(b'{"code":"InternalError","message":"Out of host capacity"}'),
        ))
        path = "/20160918/instances"
        status, data, _ = client.request("POST", oci.IAAS_HOST, path, body={"shape": oci.SHAPE})
        self.assertEqual(status, 500)
        self.assertTrue(oci.is_capacity_error(status, data))
        client.summary.observe.assert_called_once_with("POST", path, status, data, shape=oci.SHAPE)


class ShapeReplayTest(unittest.TestCase):
    def setUp(self):
        self.session = test_resize.ResizeTest()
        self.addCleanup(self.session.doCleanups)
        self.session.setUp()
        self.client = self.session.client

    def test_resize_put_keeps_hold_if_rejection_names_amd(self):
        self.client.update = 500, shortage(oci.SHAPE), {}
        self.session.check("no_capacity")
        self.assertEqual(self.client.resize_record.state, "idle")
        self.client.update = 500, shortage(oci.AMD_SHAPE), {}
        self.session.check("pending")
        self.assertEqual(len(self.client.updates), 2)
        fresh = test_resize.Cloud()
        self.session.check("pending", fresh)
        self.assertEqual(fresh.resize_record.work, "unconfirmed")
        self.assertEqual(len(fresh.updates), 0)

    def test_failed_work_needs_only_matching_capacity_errors_before_release(self):
        self.client.update = 200, {}, {"opc-work-request-id": "work"}
        self.session.check("pending")
        fresh = test_resize.Cloud()
        fresh.work = [{"id": "work", "status": "FAILED"}]
        fresh.errors = [shortage(oci.SHAPE), shortage(oci.AMD_SHAPE)]
        self.session.check("resize_review", fresh)
        self.assertEqual(fresh.resize_record.state, "pending")
        fresh.errors = [shortage(oci.SHAPE)]
        self.session.check("no_capacity", fresh)
        self.assertEqual(fresh.resize_record.state, "idle")
        self.assertEqual(len(fresh.updates), 0)

    def test_amd_post_keeps_hold_if_even_a_400_rejection_names_a1(self):
        self.client.existing_amd = False
        self.client.responses["amd"] = 500, shortage(oci.AMD_SHAPE), {}
        self.client.update = 500, shortage(oci.SHAPE), {}
        self.session.check("no_capacity")
        self.assertNotIn(oci.AMD_SHAPE, self.client.holds)
        self.client.responses["amd"] = 400, shortage(oci.SHAPE, "OutOfCapacity"), {}
        self.session.check("pending")
        self.assertEqual((len(self.client.launch_bodies), len(self.client.updates)), (2, 1))
        fresh = test_resize.Cloud()
        fresh.existing_amd = False
        self.session.check("pending", fresh)
        self.assertIn(oci.AMD_SHAPE, fresh.holds)
        self.assertEqual((len(fresh.launch_bodies), len(fresh.updates)), (0, 0))
