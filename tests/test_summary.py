"""Offline checks for the per-run, privacy-safe summary."""

import io
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from hunter.oci import AMD_SHAPE, SHAPE, OciClient
from hunter.summary import Summary
from tests.fakes import make_cfg


class SummaryTest(unittest.TestCase):
    def setUp(self):
        self.clock = self.enterContext(patch("hunter.summary.monotonic", return_value=100))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.stats = Summary()

    def test_count_writes_separately_from_prechecks_reads_and_cycles(self):
        self.stats.observe("POST", "/20160918/computeCapacityReports", 500, {"code": "OutOfCapacity"})
        self.stats.observe("GET", "/20160918/instances", 429, {})
        self.stats.observe("POST", "/20160918/instances", 500, {"code": "OutOfHostCapacity"})
        self.stats.observe("PUT", "/20160918/instances/example", 500, {"code": "InternalError"})
        self.stats.cycle("pending", ["AMD：no_capacity", "A1 扩容：pending，等待复查"])
        self.clock.return_value += 120
        self.stats.observe("POST", "/20160918/instances", 429, {})
        self.stats.cycle("rate_limited", ["AMD：OCI 限流（HTTP 429），暂停本次请求", "AMD：missing"])
        report = self.stats.render()
        self.assertIn("检查 2 次", report)
        self.assertIn("共遇到 2 次 429", report)
        self.assertIn("| AMD | 2 | 1 | 1 | 0 | 0 | 0 秒 | rate_limited |", report)
        self.assertIn("| A1 | 1 | 0 | 0 | 1 | 1 | 120 秒 | pending |", report)
        self.assertEqual(self.output.getvalue(), "")

    def test_inventory_fallback_does_not_mask_a_failed_launch(self):
        for detail, expected in (("创建失败：HTTP 403 NotAuthorized", "retry"),
                                 ("retry", "retry"), ("OCI 限流（HTTP 429）", "rate_limited")):
            with self.subTest(detail=detail):
                self.stats.cycle(expected, [f"AMD：{detail}", "AMD：missing", "A1：missing"])
                self.assertEqual(self.stats.targets["AMD"].latest, expected)
                self.assertEqual(self.stats.targets["A1"].latest, "missing")
                self.stats.cycle("no_capacity", ["AMD：no_capacity"])
                self.assertEqual(self.stats.targets["AMD"].latest, "no_capacity")

    def test_throttle_outweighs_secondary_error_only_in_same_cycle(self):
        self.stats.cycle("rate_limited", ["AMD：rate_limited", "AMD：记录更新失败", "AMD：missing"])
        self.assertEqual(self.stats.targets["AMD"].latest, "rate_limited")
        self.stats.cycle("retry", ["AMD：missing"])
        self.assertEqual(self.stats.targets["AMD"].latest, "missing")

    def test_hidden_review_and_record_errors_warn_once_without_echoing_input(self):
        sensitive = "private-value\n::error::unsafe"
        self.stats.observe("PUT", "/20160918/instances/" + sensitive, 500, {"message": sensitive})
        for _ in range(2):
            self.stats.cycle("no_capacity", ["AMD：no_capacity", "A1 扩容：resize_review，" + sensitive])
            self.stats.cycle("retry", ["A1 扩容：无法确认 A1 扩容记录写入结果，" + sensitive])
        self.stats.cycle(sensitive, ["AMD：" + sensitive, sensitive])
        self.assertEqual(self.output.getvalue().count("::warning::"), 2)
        for text in [self.output.getvalue(), self.stats.render()]:
            self.assertNotIn("private-value", text)
            self.assertNotIn("unsafe", text)

    def test_pending_duration_resets_on_resolution(self):
        self.stats.cycle("pending", ["AMD：pending"])
        self.clock.return_value += 590
        self.stats.cycle("no_capacity", ["AMD：no_capacity"])
        self.clock.return_value += 20
        self.stats.cycle("pending", ["AMD：pending"])
        self.assertEqual(self.output.getvalue(), "")
        self.clock.return_value += 600
        for _ in range(2):
            self.stats.cycle("pending", ["AMD：pending"])
        self.assertEqual(self.output.getvalue().count("::warning::"), 1)
        self.assertIn("本轮未提交（1210 秒）", self.stats.render())

    def test_conflict_even_when_aggregate_is_retry(self):
        self.stats.cycle("retry", ["AMD 实例冲突、停机或信息不全，请人工核实，禁止重复创建"])
        self.assertIn("::warning::", self.output.getvalue())
        self.assertIn("conflict", self.stats.render())

    def test_legacy_launch_uses_actual_shape(self):
        summary = Summary(legacy=True)
        summary.observe("POST", "/20160918/instances", 201, {}, shape=SHAPE)
        summary.observe("POST", "/20160918/instances", 429, {}, shape=AMD_SHAPE)
        self.assertIn("| A1 | 1 | 0 | 0 | 1 |", summary.render())
        self.assertIn("| AMD | 1 | 0 | 1 | 0 |", summary.render())

    def test_http_error_is_observed_once_without_changing_the_response(self):
        client = OciClient(make_cfg(), Path("unused"))
        client.summary = self.stats
        error = HTTPError("https://example.invalid", 500, "InternalError", {},
                          io.BytesIO(b'{"code":"InternalError","message":"Out of host capacity"}'))
        with (patch.object(client, "_sign", return_value="unused"),
              patch.object(client.opener, "open", side_effect=error)):
            status, data, _ = client.request("PUT", "example.invalid", "/20160918/instances/test")
        self.assertEqual((status, data["code"]), (500, "InternalError"))
        self.assertIn("| A1 | 1 | 1 | 0 | 0 |", self.stats.render())
