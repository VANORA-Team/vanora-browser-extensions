#!/usr/bin/env python3
"""A session-local MCP stdio bridge for the Vanora browser extensions."""

import base64
import binascii
import concurrent.futures
import json
import re
import secrets
import struct
import sys
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

ENGINES = ("chromium", "edge", "brave", "opera", "vivaldi", "firefox")
# Every Chromium-family browser exposes the same extension APIs and reports a
# chrome-extension: origin, so a family decides the origin scheme while the
# engine name identifies one browser and its connection slot.
FAMILIES = {engine: "firefox" if engine == "firefox" else "chromium" for engine in ENGINES}
ORIGINS = {"chromium": "chrome-extension://", "firefox": "moz-extension://"}
SERVER_VERSION = "0.1.0"
VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
PAIR_SECONDS = 180
CALL_SECONDS = 30
POLL_SECONDS = 10
MAX_INFLIGHT = 8
MAX_INPUT = 128 * 1024
MAX_RESULT = 256 * 1024
# A pairing may contain 64 tabs, each with a 16 KiB URL and a Unicode title.
MAX_TABS_RESULT = 2 * 1024 * 1024
MAX_PNG = 8 * 1024 * 1024
MAX_REPLY = 4 * ((MAX_PNG + 2) // 3) + 4096

ACTIONS = {
    "tabs": (), "open": ("url",), "navigate": ("tab_id", "url"),
    "close": ("tab_id",), "reload": ("tab_id",), "back": ("tab_id",), "forward": ("tab_id",),
    "wait": ("tab_id", "text"),
    "snapshot": ("tab_id",), "screenshot": ("tab_id",),
    "select": ("tab_id", "element_ref", "value"),
    "click": ("tab_id", "element_ref"), "fill": ("tab_id", "element_ref", "text"),
    "press": ("tab_id", "key"), "scroll": ("tab_id", "delta_x", "delta_y"),
}
OBSERVATIONS = ("tabs", "snapshot", "screenshot", "wait")
FIELDS = {
    "engine": {"type": "string", "enum": list(ENGINES)},
    "tab_id": {"type": "string", "minLength": 1, "maxLength": 128},
    "element_ref": {"type": "string", "minLength": 1, "maxLength": 128},
    "url": {"type": "string", "minLength": 1, "maxLength": 16384},
    "text": {"type": "string", "maxLength": 16384},
    "value": {"type": "string", "maxLength": 4096},
    "key": {"type": "string", "minLength": 1, "maxLength": 64},
    "delta_x": {"type": "integer", "minimum": -100000, "maximum": 100000},
    "delta_y": {"type": "integer", "minimum": -100000, "maximum": 100000},
}


def encode(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


def decode(data):
    def reject_constant(_):
        raise ValueError("Invalid JSON number.")

    return json.loads(data, parse_constant=reject_constant)


def schema(fields, required):
    return {"type": "object", "properties": fields, "required": list(required),
            "additionalProperties": False}


def action_field(action, name):
    spec = dict(FIELDS[name])
    if action == "wait" and name == "text":
        spec["maxLength"] = 4096
    return spec


def tool_list():
    properties = dict(FIELDS, action={"type": "string", "enum": list(ACTIONS)})
    variants = [
        schema({**{name: action_field(action, name) for name in ("engine", *names)},
                "action": {"const": action}}, ("engine", "action", *names))
        for action, names in ACTIONS.items()
    ]
    return [
        {"name": "pair", "description": "Create a one-time code for the user to paste in the chosen browser extension. Return the complete code to the user.",
         "inputSchema": schema({"engine": FIELDS["engine"]}, ["engine"])},
        {"name": "browsers", "description": "List the browsers paired with this session and the engine names to pass to the browser tool.",
         "inputSchema": schema({}, [])},
        {"name": "browser", "description": "Operate the paired browser. Use tab IDs and element references from this session. Inspect the page after unknown delivery before deciding whether to repeat input.",
         "inputSchema": {**schema(properties, ["engine", "action"]), "oneOf": variants}},
    ]


class ToolError(Exception):
    def __init__(self, code, message, delivery="not_sent"):
        super().__init__(message)
        self.details = {"code": code, "message": message, "delivery": delivery}


class HttpError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def invalid_input():
    return ToolError("invalid_request", "Invalid parameters for this browser action.")


def select_engine(params):
    if not isinstance(params, dict) or params.get("engine") not in ENGINES:
        raise invalid_input()
    return params["engine"]


def browser_request(params):
    engine = select_engine(params)
    action = params.get("action")
    if not isinstance(action, str) or action not in ACTIONS:
        raise invalid_input()
    fields = ACTIONS[action]
    if set(params) != {"engine", "action", *fields}:
        raise invalid_input()
    for key in fields:
        value = params[key]
        spec = FIELDS[key]
        if spec["type"] == "string":
            if not isinstance(value, str) or len(value) < spec.get("minLength", 0):
                raise invalid_input()
            try:
                size = len(value.encode("utf-8"))
            except UnicodeEncodeError:
                raise invalid_input() from None
            if size > spec["maxLength"]:
                raise invalid_input()
        elif type(value) is not int or not spec["minimum"] <= value <= spec["maximum"]:
            raise invalid_input()
    if action == "wait" and (not params["text"] or len(params["text"]) > 4096
                             or len(params["text"].encode("utf-8")) > 4096):
        raise invalid_input()
    if "url" in fields:
        url = params["url"]
        try:
            parsed = urlsplit(url)
            if (parsed.scheme not in ("http", "https") or not parsed.hostname
                    or parsed.username is not None or parsed.password is not None
                    or any(ord(c) <= 32 or c == "\\" for c in url)):
                raise invalid_input()
            # Accessing the parsed port checks its syntax and range.
            _ = parsed.port
        except ValueError:
            raise invalid_input() from None
    return engine, {key: value for key, value in params.items() if key != "engine"}


def output_content(action, result):
    if not isinstance(result, dict):
        raise ValueError("Expected a JSON object.")
    if action != "screenshot":
        data = encode(result)
        if len(data) > (MAX_TABS_RESULT if action == "tabs" else MAX_RESULT):
            raise ValueError("Browser result is too large.")
        return [{"type": "text", "text": data}]
    encoded = result.get("data")
    if (result.get("mimeType") != "image/png" or not isinstance(encoded, str)
            or len(encoded) > 4 * ((MAX_PNG + 2) // 3)):
        raise ValueError("Invalid PNG screenshot.")
    try:
        png = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("Invalid PNG screenshot.") from None
    if (len(png) < 33 or len(png) > MAX_PNG
            or png[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"):
        raise ValueError("Invalid PNG screenshot.")
    width, height = struct.unpack(">II", png[16:24])
    if not width or not height or width * height > 32 * 1024 * 1024:
        raise ValueError("Invalid screenshot dimensions.")
    return [{"type": "image", "mimeType": "image/png", "data": encoded}]


@dataclass
class Pending:
    request: dict
    id: str
    dispatched: bool = False
    content: list | None = None
    error: ToolError | None = None
    deadline: float = 0.0

    def uncertain(self):
        return "unknown" if self.dispatched and self.request["action"] not in OBSERVATIONS else "not_sent"


class Connection:
    def __init__(self):
        self.token = secrets.token_hex(32)
        # Requests run concurrently, so replies match on their id and the queue
        # keeps dispatch order stable. One tab at a time is the extension's job.
        self.pending = {}
        self.queue = []


class Bridge:
    def __init__(self, *, pair_seconds=PAIR_SECONDS, call_seconds=CALL_SECONDS,
                 poll_seconds=POLL_SECONDS):
        self.condition = threading.Condition()
        self.codes = {}
        self.connections = {}
        self.closed = False
        self.pair_seconds = pair_seconds
        self.call_seconds = call_seconds
        self.poll_seconds = poll_seconds

    def issue_code(self, engine, port):
        family = FAMILIES.get(engine) if isinstance(engine, str) else None
        if family is None:
            raise ToolError("invalid_request", "Unknown browser engine.")
        with self.condition:
            if self.closed:
                raise ToolError("disconnected", "MCP session ended.")
            code = f"{port}-{secrets.token_hex(16)}"
            # One code per family: any browser in it can redeem the code, and the
            # browser reports its own name when it pairs.
            self.codes[family] = (code, time.monotonic() + self.pair_seconds)
            return code

    def paired(self):
        with self.condition:
            return [{"engine": engine} for engine in self.connections]

    def exchange(self, body, origin):
        engine, code = body.get("engine"), body.get("code")
        family = FAMILIES.get(engine) if isinstance(engine, str) else None
        if (set(body) != {"engine", "code"} or family is None
                or not isinstance(code, str) or not code.isascii()):
            raise HttpError(400, "Invalid pair request.")
        if origin and not origin.startswith(ORIGINS[family]):
            raise HttpError(403, "Extension origin does not match this browser.")
        with self.condition:
            entry = self.codes.get(family)
            if self.closed or not entry or entry[1] <= time.monotonic() or not secrets.compare_digest(entry[0], code):
                raise HttpError(403, "Invalid or expired pairing code.")
            del self.codes[family]
            self._retire(engine)
            connection = Connection()
            self.connections[engine] = connection
            return {"token": connection.token}

    def _retire(self, engine):
        connection = self.connections.pop(engine, None)
        if connection:
            for pending in connection.pending.values():
                if pending.content is None and pending.error is None:
                    pending.error = ToolError("disconnected", "Browser connection closed.", pending.uncertain())
            connection.pending.clear()
            connection.queue.clear()
        self.condition.notify_all()

    def close(self):
        with self.condition:
            self.closed = True
            self.codes.clear()
            for engine in list(self.connections):
                self._retire(engine)
            self.condition.notify_all()

    def authenticate(self, header):
        if not isinstance(header, str) or not re.fullmatch(r"Bearer [0-9a-f]{64}", header):
            raise HttpError(401, "Invalid browser token.")
        with self.condition:
            for engine, connection in self.connections.items():
                if secrets.compare_digest(connection.token, header[7:]):
                    return engine, connection
        raise HttpError(401, "Invalid browser token.")

    def require_current(self, engine, connection):
        if self.closed or self.connections.get(engine) is not connection:
            raise HttpError(401, "Browser connection ended.")

    def poll(self, engine, connection):
        deadline = time.monotonic() + self.poll_seconds
        with self.condition:
            while True:
                self.require_current(engine, connection)
                connection.queue[:] = [id_ for id_ in connection.queue if id_ in connection.pending]
                for id_ in connection.queue:
                    pending = connection.pending[id_]
                    if not pending.dispatched and pending.error is None:
                        pending.dispatched = True
                        return {"id": id_, "request": pending.request}
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {}
                self.condition.wait(remaining)

    def reply(self, engine, connection, body):
        with self.condition:
            self.require_current(engine, connection)
            id_ = body.get("id")
            pending = connection.pending.get(id_) if isinstance(id_, str) else None
            if (not pending or not pending.dispatched
                    or pending.content is not None or pending.error is not None):
                raise HttpError(409, "No matching browser request.")
            try:
                if set(body) == {"id", "error"}:
                    failure = body["error"]
                    if (not isinstance(failure, dict)
                            or not isinstance(failure.get("code"), str)
                            or not re.fullmatch(r"[a-z_]{1,64}", failure["code"])
                            or not isinstance(failure.get("message"), str)
                            or len(failure["message"]) > 2048
                            or failure.get("delivery") not in ("unknown", "delivered", "not_sent")):
                        raise ValueError("Invalid browser error.")
                    pending.error = ToolError(failure["code"], failure["message"], failure["delivery"])
                elif set(body) == {"id", "result"}:
                    pending.content = output_content(pending.request["action"], body["result"])
                else:
                    raise ValueError("Invalid browser reply.")
            except (ValueError, RecursionError) as exc:
                pending.error = ToolError("protocol_error", str(exc), pending.uncertain())
                raise HttpError(400, "Invalid browser reply.") from None
            finally:
                self.condition.notify_all()
            return {}

    def disconnect(self, engine, connection):
        with self.condition:
            self.require_current(engine, connection)
            self._retire(engine)
        return {}

    def execute(self, engine, request, cancelled):
        with self.condition:
            connection = self.connections.get(engine)
            if not connection:
                raise ToolError("not_running", "Pair the browser extension first.")
            if len(connection.pending) >= MAX_INFLIGHT:
                raise ToolError("busy", "Too many operations are already running for this browser.")
            pending = Pending(request, secrets.token_hex(16),
                              deadline=time.monotonic() + self.call_seconds)
            connection.pending[pending.id] = pending
            connection.queue.append(pending.id)
            self.condition.notify_all()
            try:
                while pending.error is None and pending.content is None:
                    remaining = pending.deadline - time.monotonic()
                    if cancelled.is_set() or remaining <= 0:
                        code = "cancelled" if cancelled.is_set() else "timed_out"
                        pending.error = ToolError(code, "Browser operation ended before acknowledgement.", pending.uncertain())
                        break
                    self.condition.wait(remaining)
                if pending.error:
                    if (pending.error.details["delivery"] == "unknown"
                            and self.connections.get(engine) is connection):
                        self._retire(engine)
                    raise pending.error
                return pending.content
            finally:
                connection.pending.pop(pending.id, None)
                if pending.id in connection.queue:
                    connection.queue.remove(pending.id)
                self.condition.notify_all()


class Handler(BaseHTTPRequestHandler):
    # BaseHTTPRequestHandler's default access log would leak untrusted paths to stderr.
    def log_message(self, *args):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(12)

    def respond(self, status, body):
        data = encode(body).encode("ascii")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        try:
            status, body = 200, self.dispatch()
        except HttpError as exc:
            status, body = exc.status, {"error": str(exc)}
        except (ValueError, RecursionError):
            status, body = 400, {"error": "Invalid JSON."}
        try:
            self.respond(status, body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def dispatch(self):
        if self.headers.get_all("Host") != [f"127.0.0.1:{self.server.server_port}"]:
            raise HttpError(403, "Invalid host.")
        origins = self.headers.get_all("Origin", [])
        if origins and (len(origins) != 1 or not re.fullmatch(
                r"(?:chrome|moz)-extension://[a-zA-Z0-9-]{1,128}", origins[0])):
            raise HttpError(403, "Invalid origin.")
        if self.path not in ("/pair", "/poll", "/reply", "/disconnect"):
            raise HttpError(404, "Unknown endpoint.")
        bridge = self.server.bridge
        auth = None
        if self.path != "/pair":
            auth = bridge.authenticate(self.headers.get("Authorization"))
        if self.headers.get_content_type() != "application/json":
            raise HttpError(415, "Expected application/json.")
        lengths = self.headers.get_all("Content-Length", [])
        if (self.headers.get("Transfer-Encoding") is not None or len(lengths) != 1
                or not re.fullmatch(r"[0-9]{1,9}", lengths[0])):
            raise HttpError(400, "Invalid content length.")
        size = int(lengths[0])
        if size > (MAX_REPLY if self.path == "/reply" else 1024):
            raise HttpError(413, "Message is too large.")
        body = decode(self.rfile.read(size))
        if not isinstance(body, dict):
            raise HttpError(400, "Expected a JSON object.")
        if self.path == "/pair":
            return bridge.exchange(body, origins[0] if origins else None)
        if self.path == "/reply":
            return bridge.reply(*auth, body)
        if body:
            raise HttpError(400, "Expected an empty object.")
        return bridge.poll(*auth) if self.path == "/poll" else bridge.disconnect(*auth)


def rpc_error(code, message):
    return {"error": {"code": code, "message": message}}


def route(bridge, port, message, cancelled):
    method = message.get("method")
    params = message.get("params", {})
    if not isinstance(params, dict):
        return rpc_error(-32602, "Expected named parameters.")
    if method == "initialize":
        version = params.get("protocolVersion")
        return {"result": {"protocolVersion": version if version in VERSIONS else VERSIONS[0],
                           "capabilities": {"tools": {}},
                           "serverInfo": {"name": "vanora-browser-extensions", "version": SERVER_VERSION}}}
    if method == "ping":
        return {"result": {}}
    if method == "tools/list":
        return {"result": {"tools": tool_list()}}
    if method != "tools/call":
        return rpc_error(-32601, "Method not found.")
    name, args = params.get("name"), params.get("arguments", {})
    try:
        if name == "pair":
            engine = select_engine(args)
            if set(args) != {"engine"}:
                raise invalid_input()
            content = [{"type": "text", "text": bridge.issue_code(engine, port)}]
        elif name == "browsers":
            if not isinstance(args, dict) or args:
                raise invalid_input()
            content = [{"type": "text", "text": encode({"browsers": bridge.paired()})}]
        elif name == "browser":
            engine, request = browser_request(args)
            content = bridge.execute(engine, request, cancelled)
        else:
            return rpc_error(-32602, "Unknown tool.")
        return {"result": {"content": content}}
    except ToolError as exc:
        return {"result": {"isError": True, "content": [{"type": "text", "text": encode(exc.details)}]}}


def main():
    bridge = Bridge()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.bridge = bridge
    http = threading.Thread(target=server.serve_forever, daemon=True)
    http.start()
    writer = threading.Lock()
    active_lock = threading.Lock()
    active = {}

    def write(id_, response):
        with writer:
            sys.stdout.write(encode({"jsonrpc": "2.0", "id": id_, **response}) + "\n")
            sys.stdout.flush()

    def run(message, cancelled):
        id_ = message["id"]
        try:
            response = route(bridge, server.server_port, message, cancelled)
            write(id_, response)
        finally:
            with active_lock:
                active.pop(id_, None)

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        try:
            while line := sys.stdin.buffer.readline(MAX_INPUT + 1):
                if len(line) > MAX_INPUT:
                    while line and not line.endswith(b"\n"):
                        line = sys.stdin.buffer.readline(MAX_INPUT + 1)
                    write(None, rpc_error(-32600, "Request is too large."))
                    continue
                try:
                    message = decode(line)
                except (ValueError, RecursionError):
                    write(None, rpc_error(-32700, "Parse error."))
                    continue
                if (not isinstance(message, dict) or message.get("jsonrpc") != "2.0"
                        or not isinstance(message.get("method"), str)):
                    write(None, rpc_error(-32600, "Invalid request."))
                    continue
                if "id" not in message:
                    if message["method"] == "notifications/cancelled":
                        params = message.get("params")
                        target = params.get("requestId") if isinstance(params, dict) else None
                        if type(target) in (int, str):
                            with active_lock:
                                event = active.get(target)
                                if event:
                                    with bridge.condition:
                                        event.set()
                                        bridge.condition.notify_all()
                    continue
                id_ = message["id"]
                if type(id_) not in (int, str):
                    write(None, rpc_error(-32600, "Invalid request ID."))
                    continue
                event = threading.Event()
                with active_lock:
                    if id_ in active or len(active) >= 32:
                        write(id_, rpc_error(-32600, "Too many or duplicate active requests."))
                        continue
                    active[id_] = event
                pool.submit(run, message, event)
        finally:
            bridge.close()
            server.shutdown()
            server.server_close()
            http.join()


if __name__ == "__main__":
    main()
