"""Only confirmed capacity responses may re-enable a write."""

import io
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock

from hunter import oci
from tests.fakes import make_cfg


class CapacityClassificationTest(unittest.TestCase):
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
