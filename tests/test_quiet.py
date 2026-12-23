"""Check GitHub writes across multiple AMD and A1 attempts without network I/O."""

import unittest

import hunt
from hunter import resize
from tests import test_resize
from tests.test_dual import waiting_for_amd


ISSUES = "/repos/owner/hunter/issues"
NO_CAPACITY = 500, {"code": "OutOfHostCapacity"}, {}
THROTTLED = 429, {}, {"Retry-After": "300"}


class QuietRecordsTest(unittest.TestCase):
    def setUp(self):
        self.session = test_resize.ResizeTest()
        self.addCleanup(self.session.doCleanups)
        self.session.setUp()
        self.client = waiting_for_amd()
        self.client.update = NO_CAPACITY
        self.session.check("no_capacity", self.client)
        self.issues = self.session.issues
        self.assertIn(hunt.idle_marker(hunt.AMD_SHAPE), self.issues[3]["body"])
        self.assertIn(":idle:", self.issues[4]["body"])
        self.titles = {n: self.issues[n]["title"] for n in (3, 4)}

    def assert_quiet(self):
        posts = []
        for call in self.session.api.call_args_list:
            if call.args[0] == "GET":
                continue
            method, path, payload = call.args
            if method == "POST":
                self.assertEqual(path, ISSUES)
                posts.append(payload["title"])
            else:
                self.assertEqual(method, "PATCH")
                self.assertIn(path, (f"{ISSUES}/3", f"{ISSUES}/4"))
                self.assertEqual(set(payload), {"body"})
        self.assertEqual(posts, [self.titles[3], self.titles[4]])
        for number, title in self.titles.items():
            self.assertEqual(self.issues[number]["title"], title)
            self.assertEqual(self.issues[number]["state"], "open")

    def test_capacity_retries_and_both_throttles_update_only_record_bodies(self):
        for _ in range(3):
            self.session.check("no_capacity", self.client)
        self.assertEqual(len(self.client.launch_bodies), 4)
        self.assertEqual(len(self.client.updates), 4)

        self.client.responses["amd"] = THROTTLED
        self.session.check("rate_limited", self.client)
        self.assertEqual(self.client.retry_after, 300)
        self.assertIn(hunt.idle_marker(hunt.AMD_SHAPE), self.issues[3]["body"])
        self.assertEqual(len(self.client.updates), 4)

        self.client.responses["amd"] = NO_CAPACITY
        self.client.update = THROTTLED
        self.session.check("rate_limited", self.client)
        self.assertEqual(self.client.retry_after, 300)
        self.assertIn(":rejected:", self.issues[4]["body"])
        self.assertEqual(len(self.client.updates), 5)

        # After the backoff a new runner must recheck the rejected PUT first.
        fresh = waiting_for_amd()
        self.session.check("retry", fresh)
        self.assertEqual(fresh.reads, 1)
        self.assertFalse(fresh.updates)
        self.assertIn(":idle:", self.issues[4]["body"])
        fresh.update = 412, {}, {}
        self.session.check("retry", fresh)
        self.assertEqual(len(fresh.updates), 1)
        self.assert_quiet()

    def test_closed_resize_patch_response_prevents_put(self):
        def closed_on_save(method, path, payload=None):
            if method == "PATCH" and path == f"{ISSUES}/4":
                return 200, {**self.issues[4], **payload, "state": "closed"}
            return self.session.github(method, path, payload)

        self.session.api.side_effect = closed_on_save
        fresh = waiting_for_amd()
        self.session.check("retry", fresh)
        self.assertFalse(fresh.updates)

    def test_acceptance_stays_quiet_then_running_closes_and_notifies_once_per_target(self):
        self.client.update = 202, {}, {}
        self.session.check("pending", self.client)
        del self.client.responses["amd"]
        self.session.check("pending", self.client)
        self.assertIn(hunt.hold_marker(hunt.AMD_SHAPE), self.issues[3]["body"])
        self.assertIn(":pending:", self.issues[4]["body"])
        self.assert_quiet()

        self.session.api.reset_mock()
        self.client.existing_amd = True
        self.client.extra = [test_resize.original(2, 12, state="UPDATING")]
        self.session.check("pending", self.client)
        self.assertIn(hunt.AMD_READY, self.issues[5]["body"])
        self.assertEqual(self.issues[3]["state"], "closed")
        self.assertEqual(self.issues[4]["state"], "open")
        self.assertNotIn(6, self.issues)

        self.client.extra = [test_resize.original(2, 12)]
        self.session.fail_payload = "disable"
        self.session.check("retry", self.client)
        self.assertIn(resize.success_marker(self.client.extra[0]["id"]), self.issues[6]["body"])
        self.assertEqual(self.issues[4]["state"], "closed")
        self.session.fail_payload = ""
        self.session.check("resized", self.client)
        self.assertTrue(self.session.disabled)
        writes = [c.args for c in self.session.api.call_args_list if c.args[0] in ("POST", "PATCH")]
        self.assertEqual([path for method, path, _ in writes if method == "POST"], [ISSUES, ISSUES])
        self.assertEqual([(path, data) for method, path, data in writes if method == "PATCH"],
                         [(f"{ISSUES}/3", {"state": "closed"}), (f"{ISSUES}/4", {"state": "closed"})])
