"""Exercise the browser bridge state machine, loopback HTTP and MCP stdio."""

import base64
import concurrent.futures
import http.client
import json
import os
from pathlib import Path
import re
import select
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bridge"))
import server


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.bridge = server.Bridge(call_seconds=2, poll_seconds=0.05)
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=16)
        self.addCleanup(self.pool.shutdown)
        self.addCleanup(self.bridge.close)

    def connect(self, engine="chromium"):
        code = self.bridge.issue_code(engine, 8910)
        token = self.bridge.exchange({"engine": engine, "code": code}, None)["token"]
        return self.bridge.authenticate("Bearer " + token)

    def submit(self, request, engine="chromium", cancel=None, order=None):
        # Match the stdio loop: record admission and arrival order before the
        # worker starts. Returning before enqueue() would let a test poll an
        # empty queue merely because the worker had not been scheduled yet.
        cancelled = cancel if cancel is not None else threading.Event()
        registration = self.bridge.enqueue(engine, request, order=order, cancelled=cancelled)
        return self.pool.submit(self.bridge.execute, engine, request, cancelled,
                                order=order, registration=registration)

    def check_error(self, future, code, delivery):
        with self.assertRaises(server.ToolError) as cm:
            future.result(timeout=2)
        self.assertEqual(cm.exception.details["code"], code)
        self.assertEqual(cm.exception.details["delivery"], delivery)

    def test_code_expiry_rotation_and_engine_binding(self):
        code = self.bridge.issue_code("chromium", 4567)
        self.assertRegex(code, r"^4567-[0-9a-f]{32}$")
        for engine, origin in [("firefox", None), ("chromium", "moz-extension://abc")]:
            with self.assertRaises(server.HttpError):
                self.bridge.exchange({"engine": engine, "code": code}, origin)
        new_code = self.bridge.issue_code("chromium", 4567)
        with self.assertRaises(server.HttpError):
            self.bridge.exchange({"engine": "chromium", "code": code}, None)
        with patch.object(server.time, "monotonic", return_value=time.monotonic() + 200):
            with self.assertRaises(server.HttpError):
                self.bridge.exchange({"engine": "chromium", "code": new_code}, None)
        token = self.bridge.exchange({"engine": "chromium", "code": new_code}, None)["token"]
        self.assertRegex(token, r"^[0-9a-f]{64}$")
        with self.assertRaises(server.HttpError):
            self.bridge.exchange({"engine": "chromium", "code": new_code}, None)
        for value in (None, "Bearer " + new_code, "Bearer " + "7" * 64):
            with self.assertRaises(server.HttpError):
                self.bridge.authenticate(value)

    def test_pairing_one_chromium_browser_keeps_the_other(self):
        edge = self.bridge.exchange({"engine": "edge", "code": self.bridge.issue_code("chromium", 4567)},
                                    "chrome-extension://abc123")
        chrome = self.bridge.exchange({"engine": "chromium", "code": self.bridge.issue_code("chromium", 4567)},
                                      "chrome-extension://abc123")
        self.assertEqual(self.bridge.authenticate("Bearer " + edge["token"])[0], "edge")
        self.assertEqual(self.bridge.authenticate("Bearer " + chrome["token"])[0], "chromium")
        self.assertEqual([browser["engine"] for browser in self.bridge.paired()], ["edge", "chromium"])

    def test_origin_and_code_must_match_the_engine_family(self):
        code = self.bridge.issue_code("edge", 4567)
        for engine, origin in [("edge", "moz-extension://abc"), ("firefox", "chrome-extension://abc")]:
            with self.assertRaises(server.HttpError):
                self.bridge.exchange({"engine": engine, "code": code}, origin)
        # A Chromium-family code stays redeemable by Chrome after a Firefox attempt.
        self.assertTrue(self.bridge.exchange({"engine": "chromium", "code": code}, None)["token"])

    def test_browsers_tool_lists_paired_engines(self):
        self.connect()
        self.connect("firefox")
        result = server.route(self.bridge, 4567,
                              {"method": "tools/call", "params": {"name": "browsers", "arguments": {}}},
                              threading.Event())
        self.assertEqual(json.loads(result["result"]["content"][0]["text"])["browsers"],
                         [{"engine": "chromium"}, {"engine": "firefox"}])
        for args in (None, [], {"unexpected": True}):
            with self.subTest(args=args):
                result = server.route(self.bridge, 4567,
                                      {"method": "tools/call", "params": {"name": "browsers", "arguments": args}},
                                      threading.Event())
                self.assertTrue(result["result"]["isError"])
                self.assertEqual(json.loads(result["result"]["content"][0]["text"])["code"], "invalid_request")

    def test_action_schema_uses_action_specific_limits(self):
        browser = next(tool for tool in server.tool_list() if tool["name"] == "browser")
        variants = {variant["properties"]["action"]["const"]: variant
                    for variant in browser["inputSchema"]["oneOf"]}
        self.assertEqual(variants["wait"]["properties"]["text"]["maxLength"], 4096)
        self.assertEqual(variants["fill"]["properties"]["text"]["maxLength"], 16384)
        self.assertEqual(variants["click"]["properties"]["element_ref"]["maxLength"], 128)

    def test_inflight_limit_reports_busy(self):
        connection = self.connect()
        cancelled = threading.Event()
        with concurrent.futures.ThreadPoolExecutor(max_workers=server.MAX_INFLIGHT) as pool:
            futures = [pool.submit(self.bridge.execute, "chromium", {"action": "tabs"}, cancelled)
                       for _ in range(server.MAX_INFLIGHT)]
            with self.bridge.condition:
                self.assertTrue(self.bridge.condition.wait_for(
                    lambda: len(connection[1].pending) == server.MAX_INFLIGHT, timeout=2))
            with self.assertRaises(server.ToolError) as cm:
                self.bridge.execute("chromium", {"action": "tabs"}, cancelled)
            self.assertEqual(cm.exception.details["code"], "busy")
            for _ in range(server.MAX_INFLIGHT):
                request = self.bridge.poll(*connection)
                self.bridge.reply(*connection, {"id": request["id"], "result": {"tabs": []}})
            for future in futures:
                self.assertEqual(json.loads(future.result(1)[0]["text"]), {"tabs": []})

    def test_submit_registers_before_worker_starts(self):
        connection = self.connect()
        original_execute = self.bridge.execute
        entered = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def delayed_execute(*args, **kwargs):
            entered.set()
            if not release.wait(2):
                raise AssertionError("timed out waiting to release the worker")
            return original_execute(*args, **kwargs)

        self.bridge.execute = delayed_execute
        future = self.submit({"action": "tabs"})
        self.assertTrue(entered.wait(1), "worker did not start")
        try:
            assigned = self.bridge.poll(*connection)
            self.assertTrue(assigned, "request was not registered before its worker started")
            self.assertEqual(assigned["request"], {"action": "tabs"})
        finally:
            release.set()
        self.bridge.reply(*connection, {"id": assigned["id"], "result": {"tabs": []}})
        self.assertEqual(json.loads(future.result(1)[0]["text"]), {"tabs": []})

    def test_two_engines_and_concurrent_requests(self):
        chrome = self.connect()
        firefox = self.connect("firefox")
        first = self.submit({"action": "open", "url": "https://example.org"}, order=1)
        second = self.submit({"action": "tabs"}, "firefox", order=2)
        third = self.submit({"action": "tabs"}, order=3)
        # submit() registers synchronously just like stdio. Check both engine
        # slots before polling as an additional invariant of this scenario.
        with self.bridge.condition:
            self.assertTrue(self.bridge.condition.wait_for(
                lambda: len(chrome[1].pending) == 2 and len(firefox[1].pending) == 1,
                timeout=1))
        request = self.bridge.poll(*chrome)
        other = self.bridge.poll(*firefox)
        queued = self.bridge.poll(*chrome)
        self.assertEqual(request["request"]["action"], "open")
        self.assertEqual(other["request"], {"action": "tabs"})
        self.assertEqual(queued["request"], {"action": "tabs"})
        self.assertEqual(len({request["id"], queued["id"]}), 2)
        self.assertEqual(self.bridge.poll(*chrome), {})
        # A reply only matches the request it names on the connection that carries it.
        for connection, id_ in [(firefox, request["id"]), (chrome, other["id"])]:
            with self.assertRaises(server.HttpError):
                self.bridge.reply(*connection, {"id": id_, "result": {}})
        self.bridge.reply(*chrome, {"id": queued["id"], "result": {"tabs": []}})
        self.bridge.reply(*chrome, {"id": request["id"], "result": {"tab": {"id": "18"}}})
        self.bridge.reply(*firefox, {"id": other["id"], "result": {"tabs": []}})
        self.assertEqual(json.loads(first.result(1)[0]["text"])["tab"]["id"], "18")
        self.assertEqual(json.loads(third.result(1)[0]["text"]), {"tabs": []})
        self.assertEqual(json.loads(second.result(1)[0]["text"]), {"tabs": []})
        with self.assertRaises(server.HttpError):
            self.bridge.reply(*chrome, {"id": request["id"], "result": {}})

    def test_execution_budget_starts_when_dispatched(self):
        self.bridge.call_seconds = 0.15
        self.bridge.queue_seconds = 1
        connection = self.connect()
        first = self.submit({"action": "snapshot", "tab_id": "1"}, order=1)
        second = self.submit({"action": "snapshot", "tab_id": "1"}, order=2)
        with self.bridge.condition:
            self.assertTrue(self.bridge.condition.wait_for(
                lambda: len(connection[1].pending) == 2, timeout=1))
        assigned = self.bridge.poll(*connection)
        self.assertEqual(assigned["request"]["tab_id"], "1")
        # Let the first observation expire while the second is still queued.
        self.check_error(first, "timed_out", "not_sent")
        before_poll = time.monotonic()
        assigned_second = self.bridge.poll(*connection)
        self.assertNotEqual(assigned_second["id"], assigned["id"])
        pending = connection[1].pending[assigned_second["id"]]
        # The new deadline is based on this poll, not on the earlier enqueue.
        # Comparing with the pre-poll clock avoids a scheduler-delay flake.
        self.assertGreaterEqual(pending.deadline,
                                before_poll + self.bridge.call_seconds - 0.001)
        self.bridge.reply(*connection, {"id": assigned_second["id"],
                                       "result": {"snapshot": {"text": "ok"}}})
        self.assertEqual(json.loads(second.result(1)[0]["text"])["snapshot"]["text"], "ok")

    def test_poll_never_dispatches_an_expired_queue_entry(self):
        connection = self.connect()
        # No worker is started: the poll itself must enforce the queue deadline,
        # rather than relying on execute() winning a scheduling race to clean up.
        registration = self.bridge.enqueue(
            "chromium", {"action": "click", "tab_id": "1", "element_ref": "expired"}, order=1)
        with self.bridge.condition:
            registration[2].queue_deadline = time.monotonic() - 1
            self.bridge.condition.notify_all()
        self.assertEqual(self.bridge.poll(*connection), {})
        self.assertFalse(registration[2].dispatched)
        self.assertEqual(registration[2].error.details["code"], "timed_out")
        self.assertEqual(registration[2].error.details["delivery"], "not_sent")

    def test_arrival_order_and_per_tab_dispatch(self):
        connection = self.connect()
        # Register order 2 before order 1 to prove that pool scheduling does not
        # define the browser operation order.
        later = self.submit({"action": "click", "tab_id": "1", "element_ref": "later"}, order=2)
        with self.bridge.condition:
            self.assertTrue(self.bridge.condition.wait_for(
                lambda: len(connection[1].pending) == 1, timeout=1))
        earlier = self.submit({"action": "click", "tab_id": "1", "element_ref": "earlier"}, order=1)
        other = self.submit({"action": "click", "tab_id": "2", "element_ref": "other"}, order=3)
        with self.bridge.condition:
            self.assertTrue(self.bridge.condition.wait_for(
                lambda: len(connection[1].pending) == 3, timeout=1))
        first = self.bridge.poll(*connection)
        self.assertEqual(first["request"]["element_ref"], "earlier")
        # The second operation on tab 1 is blocked, but tab 2 can proceed.
        second = self.bridge.poll(*connection)
        self.assertEqual(second["request"]["element_ref"], "other")
        self.assertEqual(self.bridge.poll(*connection), {})
        self.bridge.reply(*connection, {"id": first["id"], "result": {"delivery": "delivered"}})
        self.bridge.reply(*connection, {"id": second["id"], "result": {"delivery": "delivered"}})
        third = self.bridge.poll(*connection)
        self.assertEqual(third["request"]["element_ref"], "later")
        self.bridge.reply(*connection, {"id": third["id"], "result": {"delivery": "delivered"}})
        for future in (earlier, later, other):
            self.assertEqual(json.loads(future.result(1)[0]["text"])["delivery"], "delivered")

    def test_wait_follows_prior_write_on_the_same_tab(self):
        connection = self.connect()
        write = self.submit({"action": "click", "tab_id": "1", "element_ref": "button"}, order=1)
        waiting = self.submit({"action": "wait", "tab_id": "1", "text": "after"}, order=2)
        control = self.submit({"action": "tabs"}, order=3)
        with self.bridge.condition:
            self.assertTrue(self.bridge.condition.wait_for(
                lambda: len(connection[1].pending) == 3, timeout=1))
        assigned = self.bridge.poll(*connection)
        self.assertEqual(assigned["request"]["action"], "click")
        # The wait cannot overtake the write, but the independent control can.
        self.assertEqual(self.bridge.poll(*connection)["request"], {"action": "tabs"})
        self.assertEqual(self.bridge.poll(*connection), {})
        self.bridge.reply(*connection, {"id": assigned["id"], "result": {"delivery": "delivered"}})
        assigned_wait = self.bridge.poll(*connection)
        self.assertEqual(assigned_wait["request"]["action"], "wait")
        self.bridge.reply(*connection, {"id": assigned_wait["id"], "result": {"found": True}})
        self.assertEqual(json.loads(write.result(1)[0]["text"])["delivery"], "delivered")
        self.assertTrue(json.loads(waiting.result(1)[0]["text"])["found"])
        self.bridge.disconnect(*connection)
        with self.assertRaises(server.ToolError):
            control.result(1)

    def test_wait_quota_leaves_control_capacity(self):
        connection = self.connect()
        futures = [self.submit({"action": "wait", "tab_id": str(index), "text": "x"}, order=index)
                   for index in range(1, 5)]
        control = self.submit({"action": "tabs"}, order=5)
        with self.bridge.condition:
            self.assertTrue(self.bridge.condition.wait_for(
                lambda: len(connection[1].pending) == 5, timeout=1))
        first = self.bridge.poll(*connection)
        second = self.bridge.poll(*connection)
        self.assertEqual([first["request"]["action"], second["request"]["action"]], ["wait", "wait"])
        third = self.bridge.poll(*connection)
        self.assertEqual(third["request"], {"action": "tabs"})
        self.bridge.disconnect(*connection)
        for future in (*futures, control):
            with self.assertRaises(server.ToolError):
                future.result(1)

    def test_pair_rejects_non_string_engine(self):
        code = self.bridge.issue_code("chromium", 4567)
        for engine in ([], {}, 1, None):
            with self.subTest(engine=engine), self.assertRaises(server.HttpError) as cm:
                self.bridge.exchange({"engine": engine, "code": code}, None)
            self.assertEqual(cm.exception.status, 400)

    def test_cancelled_before_dispatch_is_never_sent(self):
        connection = self.connect()
        cancelled = threading.Event()
        cancelled.set()
        registration = self.bridge.enqueue("chromium", {"action": "close", "tab_id": "1"},
                                           cancelled=cancelled)
        self.assertEqual(self.bridge.poll(*connection), {})
        with self.assertRaises(server.ToolError) as cm:
            self.bridge.execute("chromium", {"action": "close", "tab_id": "1"},
                                cancelled, registration=registration)
        self.assertEqual(cm.exception.details["code"], "cancelled")
        self.assertEqual(cm.exception.details["delivery"], "not_sent")

    def test_registered_cancellation_uses_pending_event(self):
        connection = self.connect()
        pending_event = threading.Event()
        worker_event = threading.Event()
        registration = self.bridge.enqueue("chromium", {"action": "tabs"},
                                           cancelled=pending_event)
        pending_event.set()
        # No poll occurs before execute(): this is the registration-to-worker
        # window in which an earlier implementation could dispatch the request.
        with self.assertRaises(server.ToolError) as cm:
            self.bridge.execute("chromium", {"action": "tabs"}, worker_event,
                                registration=registration)
        self.assertEqual(cm.exception.details["code"], "cancelled")

    def test_registration_error_is_not_retried(self):
        error = server.ToolError("busy", "already full")
        result = server.route(self.bridge, 4567,
                              {"method": "tools/call", "params": {
                                  "name": "browser", "arguments": {
                                      "engine": "chromium", "action": "tabs"}}},
                              threading.Event(), registration=error)
        self.assertTrue(result["result"]["isError"])
        self.assertEqual(json.loads(result["result"]["content"][0]["text"])["code"], "busy")

    def test_unknown_reply_quarantines_connection_before_next_poll(self):
        connection = self.connect()
        original_execute = self.bridge.execute
        entered = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def delayed_execute(*args, **kwargs):
            entered.set()
            if not release.wait(2):
                raise AssertionError("timed out waiting to release the worker")
            return original_execute(*args, **kwargs)

        self.bridge.execute = delayed_execute
        cancel_a = threading.Event()
        first = self.bridge.enqueue(
            "chromium", {"action": "click", "tab_id": "1", "element_ref": "a"},
            order=1, cancelled=cancel_a)
        self.bridge.enqueue(
            "chromium", {"action": "click", "tab_id": "1", "element_ref": "b"}, order=2)
        future = self.pool.submit(delayed_execute, "chromium", first[2].request, cancel_a,
                                  order=1, registration=first)
        self.assertTrue(entered.wait(1), "worker did not start")
        try:
            assigned = self.bridge.poll(*connection)
            self.assertEqual(assigned["id"], first[2].id)
            self.bridge.reply(*connection, {"id": assigned["id"], "error": {
                "code": "target_changed", "message": "uncertain write", "delivery": "unknown"}})
            try:
                extra = self.bridge.poll(*connection)
            except server.HttpError:
                extra = {}
            self.assertEqual(extra, {}, "an unknown reply allowed another write to dispatch")
            self.assertNotIn("chromium", self.bridge.connections)
        finally:
            release.set()
        with self.assertRaises(server.ToolError) as cm:
            future.result(1)
        self.assertEqual(cm.exception.details["delivery"], "unknown")

    def test_wait_quota_does_not_reorder_same_tab_queue(self):
        connection = self.connect()
        cancel_c = threading.Event()
        first = self.bridge.enqueue(
            "chromium", {"action": "wait", "tab_id": "1", "text": "a"}, order=1)
        second = self.bridge.enqueue(
            "chromium", {"action": "wait", "tab_id": "2", "text": "b"}, order=2)
        third = self.bridge.enqueue(
            "chromium", {"action": "wait", "tab_id": "3", "text": "c"},
            order=3, cancelled=cancel_c)
        fourth = self.bridge.enqueue(
            "chromium", {"action": "click", "tab_id": "3", "element_ref": "d"}, order=4)
        self.assertEqual(self.bridge.poll(*connection)["id"], first[2].id)
        self.assertEqual(self.bridge.poll(*connection)["id"], second[2].id)
        # Both wait slots are full. The later click must not overtake the
        # earlier queued wait on its tab, even though that wait is quota-blocked.
        self.assertEqual(self.bridge.poll(*connection), {})
        self.assertFalse(fourth[2].dispatched)
        with self.bridge.condition:
            cancel_c.set()
            self.bridge.condition.notify_all()
        # Once the earlier wait is terminally cancelled, the click may proceed.
        self.assertEqual(self.bridge.poll(*connection)["id"], fourth[2].id)
        self.assertEqual(third[2].error.details["code"], "cancelled")

    def test_repair_interrupts_write_and_invalidates_old_token(self):
        old = self.connect()
        future = self.submit({"action": "press", "tab_id": "9", "key": "Enter"})
        self.assertEqual(self.bridge.poll(*old)["request"]["key"], "Enter")
        new = self.connect()
        self.check_error(future, "disconnected", "unknown")
        self.assertEqual(self.bridge.poll(*new), {})
        with self.assertRaises(server.HttpError):
            self.bridge.authenticate("Bearer " + old[1].token)
        with self.assertRaises(server.HttpError):
            self.bridge.disconnect(*old)
        self.assertEqual(self.bridge.authenticate("Bearer " + new[1].token), new)

    def test_timeout_after_dispatch_revokes_write_without_replay(self):
        self.bridge.call_seconds = 0.12
        self.bridge.queue_seconds = 0.12
        old = self.connect()
        future = self.submit({"action": "click", "tab_id": "2", "element_ref": "d:1"})
        assigned = self.bridge.poll(*old)
        self.check_error(future, "timed_out", "unknown")
        with self.assertRaises(server.HttpError):
            self.bridge.reply(*old, {"id": assigned["id"], "result": {}})
        new = self.connect()
        self.assertEqual(self.bridge.poll(*new), {})
        undelivered = self.submit({"action": "close", "tab_id": "2"})
        self.check_error(undelivered, "timed_out", "not_sent")
        self.assertEqual(self.bridge.poll(*new), {})

    def test_reply_deadline_retires_write_before_late_reply(self):
        connection = self.connect()
        registration = self.bridge.enqueue(
            "chromium", {"action": "click", "tab_id": "2", "element_ref": "deadline"}, order=1)
        assigned = self.bridge.poll(*connection)
        self.assertEqual(assigned["id"], registration[2].id)
        with self.bridge.condition:
            registration[2].deadline = time.monotonic() - 1
            self.bridge.condition.notify_all()
        # No execute worker is running, so this exercises reply()'s own deadline
        # guard and proves that its unknown result retires the connection now.
        with self.assertRaises(server.HttpError) as cm:
            self.bridge.reply(*connection, {"id": assigned["id"], "result": {"delivery": "delivered"}})
        self.assertEqual(cm.exception.status, 409)
        self.assertEqual(registration[2].error.details["code"], "timed_out")
        self.assertEqual(registration[2].error.details["delivery"], "unknown")
        self.assertNotIn("chromium", self.bridge.connections)
        with self.assertRaises(server.HttpError):
            self.bridge.poll(*connection)

    def test_disconnect_wakes_waiting_poll_and_reports_pre_dispatch(self):
        old = self.connect()
        waiting = self.pool.submit(self.bridge.poll, *old)
        self.bridge.disconnect(*old)
        with self.assertRaises(server.HttpError):
            waiting.result(1)
        new = self.connect()
        future = self.submit({"action": "close", "tab_id": "1"})
        with self.bridge.condition:
            self.assertTrue(self.bridge.condition.wait_for(lambda: bool(new[1].pending), timeout=1))
        self.bridge.disconnect(*new)
        self.check_error(future, "disconnected", "not_sent")

    def test_invalid_inputs_and_screenshot(self):
        for args in [
            {"engine": "chrome", "action": "tabs"},
            {"engine": "firefox", "action": "tabs", "extra": "field"},
            {"engine": "firefox", "action": "click", "tab_id": "12"},
            {"engine": "firefox", "action": "press", "tab_id": "", "key": "Enter"},
            {"engine": "firefox", "action": "scroll", "tab_id": "12", "delta_x": True, "delta_y": 0},
            {"engine": "firefox", "action": "scroll", "tab_id": "12", "delta_x": 100001, "delta_y": 0},
            {"engine": "firefox", "action": "fill", "tab_id": "3", "element_ref": "x", "text": "a" * 16385},
            {"engine": "edge", "action": "select", "tab_id": "3", "element_ref": "x"},
            {"engine": "chromium", "action": "click", "tab_id": "3", "element_ref": "x" * 129},
            {"engine": "chromium", "action": "wait", "tab_id": "3", "text": ""},
            {"engine": "chromium", "action": "wait", "tab_id": "3", "text": "a" * 4097},
            {"engine": "chromium", "action": "reload"},
            {"engine": "chromium", "action": "back", "tab_id": "3", "extra": "x"},
            *[{"engine": "firefox", "action": "open", "url": url} for url in
              ("file:///private", "https://user:p@example.net", "https://example.net:99999", "https://x/ a")],
        ]:
            with self.subTest(args=str(args)[:160]), self.assertRaises(server.ToolError):
                server.browser_request(args)
        args = {"engine": "firefox", "action": "fill", "tab_id": "9", "element_ref": "x", "text": ""}
        self.assertNotIn("engine", server.browser_request(args)[1])
        self.assertEqual(server.browser_request({"engine": "edge", "action": "tabs"}),
                         ("edge", {"action": "tabs"}))
        self.assertEqual(server.browser_request(
            {"engine": "vivaldi", "action": "select", "tab_id": "4", "element_ref": "s:1", "value": ""}),
            ("vivaldi", {"action": "select", "tab_id": "4", "element_ref": "s:1", "value": ""}))
        png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jtxkAAAAASUVORK5CYII="
        expected = {"type": "image", "mimeType": "image/png", "data": png}
        self.assertEqual(server.output_content("screenshot", {"mimeType": "image/png", "data": png}), [expected])
        for data in ("%bad", base64.b64encode(b"not a png").decode(), "eA==" * 40):
            with self.assertRaises(ValueError):
                server.output_content("screenshot", {"mimeType": "image/png", "data": data})

    def test_late_reply_after_cancel_leaves_connection_usable(self):
        connection = self.connect()
        cancelled = threading.Event()
        waiting = self.submit({"action": "wait", "tab_id": "1", "text": "late"},
                              cancel=cancelled, order=1)
        assigned = self.bridge.poll(*connection)
        with self.bridge.condition:
            cancelled.set()
            self.bridge.condition.notify_all()
        with self.assertRaises(server.ToolError) as cm:
            waiting.result(1)
        self.assertEqual(cm.exception.details["code"], "cancelled")
        self.assertEqual(cm.exception.details["delivery"], "not_sent")
        with self.assertRaises(server.HttpError) as late:
            self.bridge.reply(*connection, {"id": assigned["id"], "result": {"found": True}})
        self.assertEqual(late.exception.status, 409)
        follow = self.submit({"action": "tabs"}, order=2)
        request = self.bridge.poll(*connection)
        self.assertEqual(request["request"], {"action": "tabs"})
        self.bridge.reply(*connection, {"id": request["id"], "result": {"tabs": []}})
        self.assertEqual(json.loads(follow.result(1)[0]["text"]), {"tabs": []})

    def test_error_and_cancel_delivery(self):
        current = self.connect()
        future = self.submit({"action": "click", "tab_id": "1", "element_ref": "old"})
        req = self.bridge.poll(*current)
        self.bridge.reply(*current, {"id": req["id"], "error": {
            "code": "target_changed", "message": "Take a fresh snapshot.", "delivery": "not_sent"}})
        self.check_error(future, "target_changed", "not_sent")
        cancel = threading.Event()
        future = self.submit({"action": "close", "tab_id": "1"}, cancel=cancel)
        self.bridge.poll(*current)
        with self.bridge.condition:
            cancel.set()
            self.bridge.condition.notify_all()
        self.check_error(future, "cancelled", "unknown")
        self.assertNotIn("chromium", self.bridge.connections)
        with self.assertRaises(server.HttpError):
            self.bridge.poll(*current)

    def test_invalid_mutating_reply_is_a_terminal_unknown(self):
        connection = self.connect()
        future = self.submit({"action": "close", "tab_id": "1"})
        req = self.bridge.poll(*connection)
        with self.assertRaises(server.HttpError):
            self.bridge.reply(*connection, {"id": req["id"], "result": None})
        self.check_error(future, "protocol_error", "unknown")
    def test_invalid_mutating_reply_retires_without_worker(self):
        connection = self.connect()
        registration = self.bridge.enqueue(
            "chromium", {"action": "close", "tab_id": "1"}, order=1)
        assigned = self.bridge.poll(*connection)
        with self.assertRaises(server.HttpError) as cm:
            self.bridge.reply(*connection, {"id": assigned["id"], "result": None})
        self.assertEqual(cm.exception.status, 400)
        self.assertEqual(registration[2].error.details["code"], "protocol_error")
        self.assertEqual(registration[2].error.details["delivery"], "unknown")
        self.assertNotIn("chromium", self.bridge.connections)


class StdioIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.child = subprocess.Popen(
            [sys.executable, str(ROOT / "bridge/server.py")], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
            env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
        )
        # TextIOWrapper.readline() may prefetch several responses. select() on
        # its underlying fd cannot see those user-space bytes, which caused
        # intermittent false timeouts when two replies arrived together.
        self.stdout_buffer = bytearray()
        self.addCleanup(self.cleanup_child)

    def cleanup_child(self):
        self.child.stdin.close()
        try:
            self.child.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.child.kill()
            self.child.wait()
        self.child.stdout.close()
        self.child.stderr.close()

    def send(self, method, id_=None, **params):
        request = {"jsonrpc": "2.0", "method": method, "params": params}
        if id_ is not None:
            request["id"] = id_
        self.child.stdin.write((json.dumps(request) + "\n").encode("utf-8"))
        self.child.stdin.flush()

    def read_line(self, timeout=3):
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            end = self.stdout_buffer.find(b"\n")
            if end >= 0:
                line = bytes(self.stdout_buffer[:end + 1])
                del self.stdout_buffer[:end + 1]
                return line.decode("utf-8")
            if deadline is None:
                chunk = os.read(self.child.stdout.fileno(), 4096)
            else:
                remaining = deadline - time.monotonic()
                ready, _, _ = select.select([self.child.stdout], [], [], max(0, remaining))
                if remaining <= 0 or not ready:
                    self.fail("Timed out waiting for a stdio response")
                chunk = os.read(self.child.stdout.fileno(), 4096)
            if not chunk:
                detail = ""
                if self.child.poll() is not None:
                    detail = self.child.stderr.read().decode("utf-8", errors="replace")
                self.fail("Bridge stopped: " + detail)
            self.stdout_buffer.extend(chunk)

    def read(self, id_):
        response = json.loads(self.read_line())
        self.assertEqual(response["id"], id_)
        return response["result"]

    def read_any(self, timeout=3):
        return json.loads(self.read_line(timeout))

    def post(self, path, body, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            connection.request("POST", path, body=json.dumps(body), headers={
                "Content-Type": "application/json", **(headers or {})})
            resp = connection.getresponse()
            self.assertIsNone(resp.getheader("Access-Control-Allow-Origin"))
            return resp.status, json.loads(resp.read())
        finally:
            connection.close()

    def test_stdio_busy_does_not_starve_control_requests(self):
        self.send("initialize", 1, protocolVersion="2024-11-05")
        self.read(1)
        self.send("tools/call", 2, name="pair", arguments={"engine": "chromium"})
        code = self.read(2)["content"][0]["text"]
        self.port = int(code.split("-")[0])
        status, _ = self.post("/pair", {"engine": [], "code": code})
        self.assertEqual(status, 400)
        status, registration = self.post("/pair", {"engine": "chromium", "code": code},
                                         {"Origin": "chrome-extension://abc"})
        self.assertEqual(status, 200)
        headers = {"Authorization": "Bearer " + registration["token"]}
        # Six ordinary operations plus two control operations fill every
        # dispatch slot. Holding their replies keeps all eight execute workers
        # occupied without relying on a sleep or thread scheduling order.
        for index in range(6):
            self.send("tools/call", 10 + index, name="browser", arguments={
                "engine": "chromium", "action": "snapshot", "tab_id": str(index + 1)})
        for index in range(2):
            self.send("tools/call", 16 + index, name="browser", arguments={
                "engine": "chromium", "action": "tabs"})
        for _ in range(8):
            status, request = self.post("/poll", {}, headers)
            self.assertEqual(status, 200)
            self.assertIn("id", request)
        self.send("tools/call", 18, name="browser", arguments={
            "engine": "chromium", "action": "tabs"})
        self.send("ping", 19)
        responses = {}
        for _ in range(2):
            response = self.read_any()
            responses[response["id"]] = response
        self.assertTrue(responses[18]["result"]["isError"])
        self.assertEqual(json.loads(responses[18]["result"]["content"][0]["text"])["code"], "busy")
        self.assertEqual(responses[19]["result"], {})

    def test_mcp_http_roundtrip_and_eof(self):
        self.send("initialize", 1, protocolVersion="2025-06-18")
        self.assertEqual(self.read(1)["protocolVersion"], "2025-06-18")
        self.send("notifications/initialized")
        self.send("tools/list", 2)
        self.assertEqual([t["name"] for t in self.read(2)["tools"]], ["pair", "browsers", "browser"])
        self.send("tools/call", 3, name="pair", arguments={"engine": "firefox"})
        code = self.read(3)["content"][0]["text"]
        self.port = int(code.split("-")[0])
        body = {"engine": "firefox", "code": code}
        for headers in ({"Origin": "https://example.com"}, {"Host": "rebind.example"},
                        {"Origin": "moz-extension://foo.example/evil"}):
            self.assertEqual(self.post("/pair", body, headers)[0], 403)
        self.assertEqual(self.post("/pair", body, {"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.post("/poll", {})[0], 401)
        status, result = self.post("/pair", body, {"Origin": "moz-extension://ab12-cd34"})
        self.assertEqual(status, 200)
        headers = {"Authorization": "Bearer " + result["token"]}
        self.assertEqual(self.post("/pair", body)[0], 403)
        self.send("tools/call", 4, name="browser", arguments={
            "engine": "firefox", "action": "snapshot", "tab_id": "2"})
        status, request = self.post("/poll", {}, headers)
        self.assertEqual(status, 200)
        self.assertEqual(request["request"], {"action": "snapshot", "tab_id": "2"})
        self.assertEqual(self.post("/reply", {"id": request["id"],
                                              "result": {"snapshot": {"text": "Hello"}}}, headers)[0], 200)
        self.assertEqual(json.loads(self.read(4)["content"][0]["text"])["snapshot"]["text"], "Hello")
        self.send("tools/call", 5, name="browser", arguments={"engine": "firefox", "action": "tabs"})
        self.post("/poll", {}, headers)
        self.send("ping", 6)
        self.assertEqual(self.read(6), {})
        self.send("notifications/cancelled", requestId=5)
        self.assertTrue(self.read(5)["isError"])
        self.send("tools/call", 7, name="browser", arguments={"engine": "firefox", "action": "close", "tab_id": "5"})
        self.post("/poll", {}, headers)
        self.child.stdin.close()
        self.assertEqual(json.loads(self.read(7)["content"][0]["text"])["delivery"], "unknown")
        self.assertEqual(self.child.wait(timeout=2), 0)
        with self.assertRaises(ConnectionError):
            self.post("/poll", {}, headers)


if __name__ == "__main__":
    unittest.main()
