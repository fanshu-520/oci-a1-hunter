"""Exercise conditional updates and ambiguous journal or work-request responses offline."""

import http.client
import io
import json
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import hunt
from hunter import oci, resize
from hunter.local_journal import ISSUES, LocalJournal
from tests import test_cooldown, test_resize, test_vps
from tests.fakes import make_cfg
from tests.test_rate_headers import BrokenBody


class ResizeIntegrityTest(unittest.TestCase):
    def setUp(self):
        self.session = test_resize.ResizeTest()
        self.addCleanup(self.session.doCleanups)
        self.session.setUp()
        self.client = self.session.client

    def test_only_a_single_specific_etag_can_authorize_a_put(self):
        for value in ("* ", "\t", 'W/"old"', '"one", "two"', "one,two", '"partial', "a\r\nb", 42):
            with self.subTest(value=value):
                self.client.etag = value
                self.session.check("resize_review")
                self.assertEqual(len(self.client.updates), 0)
                self.assertIsNone(self.client.resize_record)
        self.assertEqual(resize.instance_etag({"ETag": '"one"', "etag": '"two"'}), "")

    def test_keep_opaque_etags_and_remove_only_outer_http_whitespace(self):
        self.client.update = 412, {}, {}
        for value in ('"one,two"', "abc-123/xyz==", '"v1"'):
            with self.subTest(value=value):
                self.client.etag = f" \t{value} \t"
                self.session.check("retry")
                self.assertEqual(self.client.updates[-1]["extra_headers"]["if-match"], value)

    def test_check_ad_and_compartment_again_before_update_and_success(self):
        for cores, memory, expected in ((1, 6, "resize_review"), (2, 12, "pending")):
            detail = test_resize.original(cores, memory)
            for changes in ({"availabilityDomain": "other"}, {"availabilityDomain": None},
                            {"compartmentId": "other"}, {"compartmentId": None}):
                with self.subTest(cores=cores, changes=changes):
                    self.client.extra = [detail | changes]
                    with patch.object(resize, "get_original", return_value=(detail, self.client.etag)):
                        self.session.check(expected)
                    self.assertEqual(len(self.client.updates), 0)
                    self.assertFalse(any("resized-2x12" in i["body"] for i in self.session.issues.values()))

    def test_invalid_ad_cannot_pass_even_when_detail_and_list_agree(self):
        for value in ("  ", 1):
            with self.subTest(ad=value):
                self.client.extra = [dict(test_resize.original(), availabilityDomain=value)]
                self.session.check("resize_review")
                self.assertEqual(len(self.client.updates), 0)

    def test_rejection_readback_must_match_the_original_ad(self):
        self.client.update = 500, {"code": "OutOfHostCapacity"}, {}
        after = dict(test_resize.original(), availabilityDomain="other")
        with patch.object(resize, "get_original", side_effect=[
                (test_resize.original(), self.client.etag), (after, self.client.etag)]):
            self.session.check("pending")
        self.assertEqual(self.client.resize_record.state, "rejected")

    def test_only_pending_records_can_carry_work_information(self):
        key = resize.digest(test_resize.original()["id"])
        for state in ("rejected", "idle", "quota"):
            for work in (resize.digest("work"), "unconfirmed"):
                with self.subTest(state=state, work=work):
                    self.session.issues[3] = self.session.issue(3, f"{resize.MARKER}{key}:{state}:1:{work} -->")
                    self.client.work = [{"id": "work", "status": "SUCCEEDED"}]
                    self.session.check("resize_review")
                    self.assertEqual(len(self.client.updates), 0)

    def test_duplicate_marker_in_write_response_does_not_authorize_a_put(self):
        def duplicate(method, path, payload=None):
            code, issue = self.session.github(method, path, payload)
            if method == "POST" and resize.MARKER in payload["body"]:
                issue = dict(issue, body=issue["body"] * 2)
            return code, issue

        self.session.api.side_effect = duplicate
        self.session.check("retry")
        self.assertEqual(len(self.client.updates), 0)

    def test_ambiguous_work_neither_releases_nor_confirms_the_update(self):
        self.client.update = 200, test_resize.original(), {"opc-work-request-id": "work"}
        self.session.check("pending")
        failed = {"id": "work", "status": "FAILED"}
        succeeded = {"id": "work", "status": "SUCCEEDED"}
        for instance, rows in ((test_resize.original(), [failed, succeeded]),
                               (test_resize.original(2, 12), [succeeded, failed]),
                               (test_resize.original(), [dict(failed, compartmentId="other")]),
                               (test_resize.original(2, 12), [dict(succeeded, compartmentId="other")])):
            fresh = test_resize.Cloud(instance)
            fresh.work = rows
            fresh.errors = [{"code": "OutOfHostCapacity"}]
            self.session.check("pending", fresh)
            self.assertEqual(fresh.resize_record.work, resize.digest("work"))
            self.assertEqual(len(fresh.updates), 0)
        fresh.work = [dict(succeeded, compartmentId=instance["compartmentId"])]
        self.session.check("resized", fresh)

    def test_digest_only_work_never_ignores_explicitly_conflicting_metadata(self):
        self.client.update = 200, test_resize.original(), {"opc-work-request-id": "work"}
        self.session.check("pending")
        pending = self.client.resize_record
        ref = dict(entityType="instance", identifier=test_resize.original()["id"], actionType="UPDATED")
        for fields in (dict(operationType="LAUNCH_INSTANCE"), dict(operationType=None),
                       dict(resourceId="other"), dict(instanceId="other"), dict(resources=[]),
                       dict(resources=[dict(ref, identifier="other")]), dict(resources=[ref, ref]),
                       dict(resources=[dict(ref, actionType="RELATED")])):
            for status, size in (("FAILED", (1, 6)), ("SUCCEEDED", (2, 12))):
                with self.subTest(fields=fields, status=status):
                    fresh = test_resize.Cloud(test_resize.original(*size))
                    fresh.work = [dict(id="work", status=status, **fields)]
                    fresh.errors = [{"code": "OutOfHostCapacity"}]
                    with patch.object(fresh, "list_all", wraps=fresh.list_all) as calls:
                        self.session.check("pending", fresh)
                        self.session.check("pending", fresh)
                    self.assertFalse(any(c.args[1].endswith("/errors") for c in calls.call_args_list))
                    self.assertEqual(fresh.resize_record, pending)
                    self.assertFalse(fresh.updates)
        # The filtered list may legitimately omit the detailed resource array.
        fresh = test_resize.Cloud()
        fresh.work = [dict(id="work", status="FAILED", operationType="UpdateInstance")]
        fresh.errors = [{"code": "OutOfHostCapacity"}]
        self.session.check("no_capacity", fresh)
        self.assertEqual(fresh.resize_record.state, "idle")
        self.assertFalse(fresh.updates)

    def test_signed_work_lookup_checks_every_error_page_before_release(self):
        cfg, instance = make_cfg(), test_resize.original()["id"]
        client = oci.OciClient(cfg, Path("unused"))
        work = "ocid1.coreservicesworkrequest.oc1.ap-singapore-1.example"
        path = "/20160918/workRequests/" + work
        detail = dict(id=work, compartmentId=cfg.compartment_ocid, status="FAILED", operationType="UpdateInstance",
                      resources=[dict(identifier=instance, entityType="instance", actionType="UPDATED")])

        def response(data, headers=None):
            reply = io.BytesIO(json.dumps(data).encode())
            reply.status, reply.headers = 200, headers or {}
            return reply

        miss = dict(code="OutOfHostCapacity", message="Out of host capacity.")
        replies = [response(detail), response([miss], {"opc-next-page": "next"}),
                   response([{"message": miss["message"]}])]
        with (patch.object(client, "_sign", return_value="unused") as sign,
              patch.object(client.opener, "open", side_effect=replies) as send):
            self.assertEqual(resize.work_status(client, cfg, instance, resize.digest(work), work), "FAILED")
        paths = [path, path + "/errors?limit=100", path + "/errors?limit=100&page=next"]
        self.assertEqual([c.args[0].selector for c in send.call_args_list], paths)
        for sent, signed in zip(send.call_args_list, sign.call_args_list, strict=True):
            req = sent.args[0]
            self.assertEqual((req.get_method(), req.host), ("GET", oci.IAAS_HOST))
            self.assertIn(f"(request-target): get {req.selector}\nhost: {req.host}", signed.args[0])

    def test_empty_or_wrong_success_receipt_cannot_close_or_disable(self):
        self.session.check("pending")
        number = self.client.resize_record.number
        self.client.extra = [test_resize.original(2, 12)]
        for receipt in ({}, self.session.issue(55, "wrong marker")):
            def missing_notice(method, path, payload=None):
                if method == "POST" and "resized-2x12:" in payload["body"]:
                    return 201, receipt
                return self.session.github(method, path, payload)

            self.session.api.side_effect = missing_notice
            self.session.check("retry")
            self.assertEqual(self.session.issues[number]["state"], "open")
        self.assertEqual(len(self.client.updates), 1)

    def test_recover_lost_notification_receipt_without_a_second_post(self):
        def lost_receipt(method, path, payload=None):
            code, item = self.session.github(method, path, payload)
            if method == "POST" and "resized-2x12:" in payload["body"]:
                return 201, {}
            return code, item

        self.session.api.side_effect = lost_receipt
        self.client.extra = [test_resize.original(2, 12)]
        self.session.check("resized")
        self.assertEqual(sum("resized-2x12:" in i["body"] for i in self.session.issues.values()), 1)

    def test_close_receipt_must_match_the_resize_record(self):
        self.session.check("pending")
        number = self.client.resize_record.number
        self.client.extra = [test_resize.original(2, 12)]

        def wrong_receipt(method, path, payload=None):
            if method == "PATCH" and payload == {"state": "closed"}:
                return 200, self.session.issue(123, "", "closed")
            return self.session.github(method, path, payload)

        self.session.api.side_effect = wrong_receipt
        self.session.check("retry")
        self.assertEqual(self.session.issues[number]["state"], "open")
        self.session.api.side_effect = self.session.github
        self.session.check("resized")
        self.assertEqual(len(self.client.updates), 1)
        self.assertEqual(sum("resized-2x12:" in i["body"] for i in self.session.issues.values()), 1)

    def test_standby_keeps_single_release_patch_after_successful_readback(self):
        self.client.update = 500, {"code": "OutOfHostCapacity"}, {}
        self.session.check("no_capacity")
        patches = [c.args[2]["body"] for c in self.session.api.call_args_list if c.args[0] == "PATCH"]
        self.assertEqual(len(patches), 1)
        self.assertIn(":idle:", patches[0])


class WorkResponseTest(unittest.TestCase):
    """Route the actual PUT transport through a fake HTTP response, then reopen SQLite."""

    def setUp(self):
        self.session = test_cooldown.CooldownTest()
        self.addCleanup(self.session.doCleanups)
        self.session.setUp()

    def replay(self, case, status, ids, *, truncated, valid):
        session = self.session
        session.path = session.path.with_name(f"{case}.db")
        LocalJournal.seed(session.path, [session.notice])
        client = oci.OciClient(make_cfg(), Path("unused"))
        cloud = test_resize.Cloud()
        put = client.request

        def routed(method, *args, **kwargs):
            return (put if method == "PUT" else cloud.request)(method, *args, **kwargs)

        headers = http.client.HTTPMessage()
        for value in ids:
            headers.add_header("Opc-Work-Request-Id", value)
        if status == 429:
            headers.add_header("Retry-After", "720")
            headers.add_header("Retry-After", "60")
        # The partial bytes in BrokenBody resemble a definitive capacity rejection.
        body = BrokenBody() if truncated else io.BytesIO(b'{"code":"OutOfHostCapacity"}')
        log = io.StringIO()
        with (patch.object(client, "_sign", return_value="unused"), patch.object(client.opener, "open") as send,
              patch.object(client, "list_all", side_effect=cloud.list_all),
              patch.object(client, "request", side_effect=routed), redirect_stdout(log)):
            if status >= 400:
                send.side_effect = HTTPError("unused", status, "error", headers, body)
            else:
                body.status, body.headers = status, headers
                send.return_value = body
            session.cycle(1000, client)
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0].get_method(), "PUT")
        self.assertEqual(client.summary.targets["A1"].capacity, 0)
        self.assertNotIn("CAPACITY_EXHAUSTED", log.getvalue())
        self.assertNotIn("private-work", log.getvalue())
        record = client.resize_record
        self.assertEqual(record.state, "pending")
        self.assertEqual(record.work, resize.digest("private-work") if valid else "unconfirmed")
        path = f"{ISSUES}/{record.number}"
        with closing(LocalJournal(session.path, readonly=True)) as journal:
            item = journal.api("GET", path)[1]
            self.assertEqual(resize.read_record([item]), record)
            self.assertNotIn("private-work", item["body"])
        if status == 429:
            self.assertEqual(session.state(), (1720, 1))
            session.assert_paused(session.cycle(1719), 1)
        fresh = session.cycle(1720, test_resize.Cloud())
        self.assertEqual(hunt.LAST_STATUS, "pending")
        self.assertEqual(fresh.resize_record, record)
        self.assertFalse(fresh.updates or fresh.launch_bodies)
        ready = test_resize.Cloud(test_resize.original(2, 12))
        ready.work = [{"id": "private-work", "status": "IN_PROGRESS"}]
        session.cycle(1800, ready)
        self.assertEqual(hunt.LAST_STATUS, "pending" if valid else "resize_review")
        self.assertEqual(ready.resize_record, record)
        ready.work[0]["status"] = "SUCCEEDED"
        if valid:
            ready.work[0]["resources"] = [dict(entityType="instance", identifier=test_resize.original()["id"],
                                               actionType="DELETED")]
            session.cycle(1850, ready)
            self.assertEqual(ready.resize_record, record)
            self.assertEqual(hunt.LAST_STATUS, "pending")
            del ready.work[0]["resources"]
        session.cycle(1900, ready)
        self.assertFalse(ready.updates or ready.launch_bodies)
        self.assertEqual(hunt.LAST_STATUS, "resized" if valid else "resize_review")
        with closing(LocalJournal(session.path, readonly=True)) as journal:
            self.assertEqual(journal.completed, valid)
            self.assertEqual(journal.api("GET", path)[1]["state"], "closed" if valid else "open")

    def test_complete_work_header_survives_whitespace_and_truncated_body(self):
        for status, truncated in ((500, False), (200, True), (500, True), (429, True)):
            with self.subTest(status=status, truncated=truncated):
                self.replay(f"{status}-{truncated}", status, [" \tprivate-work\t "], truncated=truncated, valid=True)

    def test_empty_or_duplicate_work_header_cannot_release_or_finish_after_restart(self):
        cases = [(200, [""]), (500, [" \t "]), (500, ["private-work", "other"]),
                 (500, ["private-work, other"]), (429, ["private-work", "private-work"])]
        for case, (status, ids) in enumerate(cases):
            with self.subTest(status=status, case=case):
                self.replay(case, status, ids, truncated=False, valid=False)


class WorkReadRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.session = test_cooldown.CooldownTest()
        self.addCleanup(self.session.doCleanups)
        self.session.setUp()
        LocalJournal.seed(self.session.path, [self.session.notice])
        first = test_resize.Cloud()
        first.update = 202, {}, {"opc-work-request-id": "private-work"}
        self.record = self.session.cycle(1000, first).resize_record
        self.assertEqual(len(first.updates), 1)

    def interrupted(self, now, failure, expected, *, errors=False, target=False):
        client = oci.OciClient(make_cfg(), Path("unused"))
        cloud = test_resize.Cloud(test_resize.original(2, 12) if target else None)
        cloud.work = [{"id": "private-work", "status": "FAILED"}]
        request, listing = client.request, client.list_all
        endpoint = "/20160918/workRequests/private-work" + ("/errors" if errors else "")

        def routed(method, host, path, **kwargs):
            return (request if path == endpoint else cloud.request)(method, host, path, **kwargs)

        def lists(host, path, query=None):
            return (listing if path == endpoint else cloud.list_all)(host, path, query)

        log = io.StringIO()
        with (patch.object(client, "_sign", return_value="unused"),
              patch.object(client.opener, "open", side_effect=failure) as send,
              patch.object(client, "list_all", side_effect=lists),
              patch.object(client, "request", side_effect=routed), redirect_stdout(log)):
            self.session.cycle(now, client)
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0].get_method(), "GET")
        self.assertEqual(hunt.LAST_STATUS, expected)
        self.assertEqual(client.resize_record, self.record)
        self.assertFalse(cloud.updates or cloud.launch_bodies)
        self.assertNotIn("private-work", log.getvalue())
        if expected == "pending":
            report = next(json.loads(line) for line in log.getvalue().splitlines() if line.startswith("{"))
            self.assertEqual(report["schedule"]["wait_s"], 120)

    def test_temporary_reads_then_verified_success_without_resubmitting(self):
        self.interrupted(1120, HTTPError("unused", 503, "", {}, io.BytesIO(b"{}")), "pending")
        self.interrupted(1240, URLError(ConnectionResetError()), "pending")
        self.interrupted(1360, http.client.IncompleteRead(b"partial"), "pending")
        self.interrupted(1480, TimeoutError(), "pending", target=True)
        ready = test_resize.Cloud(test_resize.original(2, 12))
        ready.work = [{"id": "private-work", "status": "SUCCEEDED"}]
        self.session.cycle(1600, ready)
        self.assertEqual(hunt.LAST_STATUS, "resized")
        self.assertFalse(ready.updates or ready.launch_bodies)

    def test_error_lookup_holds_until_verified_capacity_rejection(self):
        for now, body in ((1120, io.BytesIO(b"{}")), (1240, BrokenBody())):
            self.interrupted(now, HTTPError("unused", 503, "", {}, body), "pending", errors=True)
        failed = test_resize.Cloud()
        failed.work = [{"id": "private-work", "status": "FAILED"}]
        failed.errors = [{"code": "OutOfHostCapacity"}]
        self.session.cycle(1360, failed)
        self.assertEqual(hunt.LAST_STATUS, "no_capacity")
        self.assertEqual(failed.resize_record.state, "idle")
        self.assertFalse(failed.updates or failed.launch_bodies)

    def test_permission_and_review_age_still_stop_short_rechecks(self):
        self.interrupted(1120, HTTPError("unused", 403, "", {}, BrokenBody()), "resize_review")
        self.interrupted(1240, URLError(OSError()), "resize_review")
        self.interrupted(3999, TimeoutError(), "pending")
        self.interrupted(4000, TimeoutError(), "resize_review")

    def test_service_pause_still_survives_restart(self):
        self.interrupted(1120, HTTPError("unused", 503, "", {"Retry-After": "720"}, BrokenBody()), "rate_limited")
        self.assertEqual(self.session.state(), (1840, 1))
        self.session.assert_paused(self.session.cycle(1839), 1)

    def test_503_without_a_current_service_pause_rechecks_both_reads(self):
        now = 1000
        for value in ("0", "Thu, 01 Jan 1970 00:01:00 GMT", "invalid"):
            for errors in (False, True):
                with self.subTest(value=value, errors=errors):
                    now += 120
                    failure = HTTPError("unused", 503, "", {"Retry-After": value}, io.BytesIO(b"{}"))
                    self.interrupted(now, failure, "pending", errors=errors)
                    self.assertEqual(self.session.state(), (0, 0))

    def test_503_duplicate_headers_keep_longest_service_pause_on_both_reads(self):
        now = 1120
        for count, errors in enumerate((False, True), 1):
            headers = http.client.HTTPMessage()
            for value in ("720", "invalid", "60", "0"):
                headers.add_header("Retry-After", value)
            failure = HTTPError("unused", 503, "", headers, io.BytesIO(b"{}"))
            self.interrupted(now, failure, "rate_limited", errors=errors)
            now += 720
            self.assertEqual(self.session.state(), (now, count))
            self.session.assert_paused(self.session.cycle(now - 1), 1)


class DurableRejectionTest(unittest.TestCase):
    """Reopen an actual temporary SQLite journal with a fresh client after each failure."""

    def setUp(self):
        self.session = test_vps.VPS()
        self.addCleanup(self.session.doCleanups)
        self.session.setUp()
        LocalJournal.seed(self.session.db, self.session.rows)
        self.client = test_resize.Cloud()
        self.client.update = 500, {"code": "OutOfHostCapacity"}, {}

    def persisted(self):
        with closing(LocalJournal(self.session.db, readonly=True)) as db:
            return resize.read_record([db.api("GET", ISSUES + "/5")[1]])

    def test_interrupt_during_readback_then_recheck_before_a_new_put(self):
        for response in (self.client.update, (412, {"code": "NoEtagMatch"}, {})):
            with self.subTest(status=response[0]):
                first = test_resize.Cloud()
                first.update = response
                with patch.object(resize, "get_original", side_effect=[
                        (test_resize.original(), first.etag), SystemExit("interrupt")]):
                    with self.assertRaises(SystemExit):
                        self.session.mock_cycle(first)
                self.assertEqual(len(first.updates), 1)
                self.assertEqual(self.persisted().state, "rejected")
                fresh = test_resize.Cloud()
                self.assertFalse(self.session.mock_cycle(fresh))
                self.assertEqual(hunt.LAST_STATUS, "retry")
                self.assertEqual((fresh.reads, len(fresh.updates)), (1, 0))
                self.assertEqual(self.persisted().state, "idle")
        fresh.etag = '"after-restart"'
        self.assertFalse(self.session.mock_cycle(fresh))
        self.assertEqual(len(fresh.updates), 1)
        self.assertEqual(fresh.updates[0]["extra_headers"]["if-match"], fresh.etag)

    def test_failed_readback_writes_the_rejection_only_once(self):
        writes = []
        save = resize.Journal.save

        def traced(journal, instance_id, state, *args, **kwargs):
            writes.append(state)
            return save(journal, instance_id, state, *args, **kwargs)

        with patch.object(resize.Journal, "save", traced), patch.object(resize, "get_original", side_effect=[
                (test_resize.original(), self.client.etag), resize.HuntError("readback failed")]):
            self.assertFalse(self.session.mock_cycle(self.client))
        self.assertEqual(writes, ["pending", "rejected"])
        self.assertEqual(self.persisted().state, "rejected")

    def test_unverified_rejection_write_keeps_the_unconfirmed_hold(self):
        api = LocalJournal.api

        def reject_save(db, method, path, body=None):
            if method == "PATCH" and ":rejected:" in body.get("body", ""):
                return 503, {}
            return api(db, method, path, body)

        with patch.object(LocalJournal, "api", reject_save):
            self.assertFalse(self.session.mock_cycle(self.client))
        self.assertEqual((self.client.reads, len(self.client.updates)), (1, 1))
        self.assertEqual(self.persisted().work, "unconfirmed")
        fresh = test_resize.Cloud()
        self.assertFalse(self.session.mock_cycle(fresh))
        self.assertEqual(len(fresh.updates), 0)
        self.assertEqual(self.persisted().work, "unconfirmed")

    def test_unconfirmed_idle_write_recovers_by_read_only_recheck(self):
        api = LocalJournal.api

        def fail_release(db, method, path, body=None):
            if method == "PATCH" and ":idle:" in body.get("body", ""):
                return 503, {}
            return api(db, method, path, body)

        with patch.object(LocalJournal, "api", fail_release):
            self.assertFalse(self.session.mock_cycle(self.client))
        self.assertEqual((self.client.reads, len(self.client.updates)), (2, 1))
        self.assertEqual(self.persisted().state, "rejected")
        fresh = test_resize.Cloud()
        self.assertFalse(self.session.mock_cycle(fresh))
        self.assertEqual((fresh.reads, len(fresh.updates)), (1, 0))
        self.assertEqual(self.persisted().state, "idle")

    def test_quota_takes_priority_over_an_http_412_rejection(self):
        self.client.update = 412, {"code": "QuotaExceeded"}, {}
        self.assertFalse(self.session.mock_cycle(self.client))
        self.assertEqual(self.persisted().state, "quota")
        fresh = test_resize.Cloud()
        self.assertFalse(self.session.mock_cycle(fresh))
        self.assertEqual(len(fresh.updates), 0)
        self.assertEqual(self.persisted().state, "quota")

    def test_unknown_server_error_never_becomes_a_rejection_after_restart(self):
        self.client.update = 500, {"code": "InternalError"}, {}
        self.assertFalse(self.session.mock_cycle(self.client))
        self.assertEqual(self.persisted().work, "unconfirmed")
        fresh = test_resize.Cloud()
        self.assertFalse(self.session.mock_cycle(fresh))
        self.assertEqual(len(fresh.updates), 0)
        self.assertEqual(self.persisted().state, "pending")

    def test_work_id_overrides_miss_in_both_journal_and_dashboard_log(self):
        self.client.update = 500, {"code": "OutOfHostCapacity"}, {"opc-work-request-id": "private-work"}
        log = io.StringIO()
        with redirect_stdout(log):
            self.assertFalse(self.session.mock_cycle(self.client))
        self.assertIn("A1 直接扩容：HTTP 500", log.getvalue())
        self.assertNotIn("CAPACITY_EXHAUSTED", log.getvalue())
        self.assertNotIn("private-work", log.getvalue())
        self.assertEqual(self.persisted().work, resize.digest("private-work"))
        self.assertEqual(self.persisted().state, "pending")
        fresh = test_resize.Cloud()
        self.assertFalse(self.session.mock_cycle(fresh))
        self.assertEqual(len(fresh.updates), 0)
