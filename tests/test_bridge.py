"""Exercise the browser bridge state machine, loopback HTTP and MCP stdio."""

import base64
import concurrent.futures
import http.client
import json
import os
from pathlib import Path
import re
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
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=4)
        self.addCleanup(self.pool.shutdown)
        self.addCleanup(self.bridge.close)

    def connect(self, engine="chromium"):
        code = self.bridge.issue_code(engine, 8910)
        token = self.bridge.exchange({"engine": engine, "code": code}, None)["token"]
        return self.bridge.authenticate("Bearer " + token)

    def submit(self, request, engine="chromium", cancel=None):
        return self.pool.submit(self.bridge.execute, engine, request, cancel or threading.Event())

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

    def test_two_engines_and_concurrent_requests(self):
        chrome = self.connect()
        firefox = self.connect("firefox")
        first = self.submit({"action": "open", "url": "https://example.org"})
        second = self.submit({"action": "tabs"}, "firefox")
        third = self.submit({"action": "tabs"})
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

    def test_pair_rejects_non_string_engine(self):
        code = self.bridge.issue_code("chromium", 4567)
        for engine in ([], {}, 1, None):
            with self.subTest(engine=engine), self.assertRaises(server.HttpError) as cm:
                self.bridge.exchange({"engine": engine, "code": code}, None)
            self.assertEqual(cm.exception.status, 400)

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

    def test_invalid_mutating_reply_is_a_terminal_unknown(self):
        connection = self.connect()
        future = self.submit({"action": "close", "tab_id": "1"})
        req = self.bridge.poll(*connection)
        with self.assertRaises(server.HttpError):
            self.bridge.reply(*connection, {"id": req["id"], "result": None})
        self.check_error(future, "protocol_error", "unknown")


class StdioIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.child = subprocess.Popen(
            [sys.executable, str(ROOT / "bridge/server.py")], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8", env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
        )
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
        self.child.stdin.write(json.dumps(request) + "\n")
        self.child.stdin.flush()

    def read(self, id_):
        line = self.child.stdout.readline()
        if not line:
            self.fail("Bridge stopped: " + self.child.stderr.read())
        response = json.loads(line)
        self.assertEqual(response["id"], id_)
        return response["result"]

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
