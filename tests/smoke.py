"""Run against real headless browsers. Requires Python 3.10+, Pillow, and websockets >= 15."""

import argparse
import base64
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from urllib.request import build_opener, ProxyHandler

from PIL import Image
from websockets.sync.client import connect

ROOT = Path(__file__).resolve().parents[1]
HTTP = build_opener(ProxyHandler({}))
ADDON = "vanora-browser@vanora.dev"
UUID = "25f21380-d4d7-443f-8065-fc23624add6f"
FIXTURE = """<!doctype html><meta charset=utf-8><title>Shared test page</title>
<style>html{background:#0f5738}body{min-height:2400px}</style>
<label>Search<input id=query aria-label="Search"></label>
<label>Choice<select id=choice aria-label="Choice">
<option value=alpha>Alpha</option><option value=beta selected>Beta</option></select></label>
<input id=locked aria-label="Locked" disabled>
<label>Password<input id=password type=password aria-label="Password" autocomplete="current-password"></label>
<label>Payment<input id=payment aria-label="Payment" autocomplete="cc-number"></label>
<button onclick="document.querySelector('#clicked').textContent='button acknowledged'">Apply</button>
<button onclick="setTimeout(() => document.querySelector('#delayed').textContent='delayed text ready', 1200)">Delay</button>
<p id=clicked></p><p id=key></p><p id=scrolled></p><p id=picked></p><p id=delayed></p>
<script>
document.addEventListener('keydown', e => {
  document.querySelector('#key').textContent = e.key + ' ' + document.querySelector('#query').value;
});
addEventListener('scroll', () => document.querySelector('#scrolled').textContent='scroll acknowledged');
document.querySelector('#choice').addEventListener('change', event => {
  document.querySelector('#picked').textContent = 'picked ' + event.target.value;
});
</script>"""
PRIVATE = "<!doctype html><title>Private test page</title><style>html{background:#e41c17}</style>Private"
REPLACEMENT = "<!doctype html><title>Replacement page</title><button>Replacement</button>"


class Site(BaseHTTPRequestHandler):
    def do_GET(self):
        body = {"/shared": FIXTURE, "/private": PRIVATE, "/replacement": REPLACEMENT}.get(self.path, "")
        self.send_response(200 if body else 404)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *args):
        pass


def until(fn, reason, timeout=15):
    deadline = time.monotonic() + timeout
    while True:
        try:
            value = fn()
            if value:
                return value
        except (OSError, ConnectionError, TimeoutError):
            pass
        if time.monotonic() > deadline:
            raise AssertionError(reason)
        time.sleep(0.1)


@contextmanager
def process(args, log, **kwargs):
    with log.open("wb") as stderr:
        proc = subprocess.Popen(args, stderr=stderr, start_new_session=True, **kwargs)
        try:
            yield proc
        except BaseException:
            print(log.read_text(errors="replace")[-2000:], file=sys.stderr)
            raise
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(5)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Wire:
    def __init__(self, ws):
        self.ws = ws
        self.seq = 0

    def call(self, method, **params):
        self.seq += 1
        self.ws.send(json.dumps({"id": self.seq, "method": method, "params": params}))
        while True:
            msg = json.loads(self.ws.recv(timeout=20))
            if msg.get("id") != self.seq:
                continue
            if "error" in msg:
                raise AssertionError(f"{method}: {msg.get('error')} {msg.get('message', '')}")
            return msg["result"]


class ExtensionLoadUnavailable(Exception):
    """The browser does not expose the CDP unpacked-extension installer."""


def chromium_extra_args():
    """Optional flags for disposable CI runners without user namespaces."""
    return shlex.split(os.environ.get("VANORA_SMOKE_CHROMIUM_ARGS", ""))


def chrome_executable(binary):
    """Avoid branded wrapper scripts, which reset the CDP pipe descriptors."""
    path = Path(binary)
    if not path.is_file():
        return binary
    resolved = path.resolve()
    actual = resolved.parent / "chrome"
    if resolved.name.startswith("google-chrome") and actual.is_file():
        return str(actual)
    return str(resolved)


def pipe_call(proc, id_, method, params=None):
    """Call browser-level CDP over Chrome's null-delimited fd 3/fd 4 pipe."""
    message = {"id": id_, "method": method, "params": params or {}}
    proc.stdin.write(json.dumps(message).encode() + b"\0")
    proc.stdin.flush()
    deadline = time.monotonic() + 20
    while True:
        data = bytearray()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([proc.stdout], [], [], remaining)[0]:
                raise TimeoutError(f"CDP pipe timed out during {method}")
            chunk = proc.stdout.read(1)
            if not chunk:
                raise ConnectionError(f"CDP pipe closed during {method}")
            if chunk == b"\0":
                break
            data.extend(chunk)
        reply = json.loads(data)
        if reply.get("id") != id_:
            continue  # Installation can emit target events before its reply.
        if "error" in reply:
            error = reply["error"]
            text = error.get("message", str(error))
            missing = error.get("code") == -32601 or any(
                phrase in text.lower() for phrase in
                ("method not available", "method not found", "unknown method", "not supported", "unavailable"))
            if method == "Extensions.loadUnpacked" and missing:
                raise ExtensionLoadUnavailable(text)
            raise AssertionError(text)
        return reply.get("result", {})


@contextmanager
def chrome_pipe(binary, folder, profile, log, port):
    # Branded Chrome 137+ ignores --load-extension. Newer versions provide
    # Extensions.loadUnpacked only on the pipe transport with this explicit
    # opt-in. Keep the HTTP port too so the rest of the driver can use /json.
    executable = chrome_executable(binary)
    args = [executable, *chromium_extra_args(), "--headless=new", "--no-first-run", "--disable-default-apps",
            f"--user-data-dir={profile}", "--remote-debugging-pipe",
            f"--remote-debugging-port={port}", "--enable-unsafe-extension-debugging",
            "about:blank"]
    # Chrome reads CDP on fd 3 and writes on fd 4. Map stdin/stdout to those
    # descriptors in the exec'd process, without a wrapper resetting them.
    command = ["bash", "-c", 'exec 3<&0 4>&1; exec "$@"', "bash", *args]
    with process(command, log, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                 bufsize=0) as proc:
        result = pipe_call(proc, 1, "Extensions.loadUnpacked",
                           {"path": str(folder.resolve())})
        if not result.get("id"):
            raise AssertionError(f"CDP extension installation returned no ID: {result}")
        yield result["id"]


@contextmanager
def chrome_legacy(binary, folder, profile, log, port):
    with process([binary, *chromium_extra_args(), "--headless=new", "--no-first-run", "--disable-default-apps",
                  f"--user-data-dir={profile}", f"--load-extension={folder}",
                  f"--disable-extensions-except={folder}", f"--remote-debugging-port={port}",
                  "about:blank"], log, stdout=subprocess.DEVNULL):
        yield


def extension_worker_name(target):
    expression = "(() => { try { return chrome.runtime.getManifest().name; } catch (_) { return ''; } })()"
    with connect(target["webSocketDebuggerUrl"], proxy=None) as ws:
        result = Wire(ws).call("Runtime.evaluate", expression=expression, returnByValue=True)
        return result["result"].get("value", "")


@contextmanager
def chrome_session(port, folder, extension_id=None):
    endpoint = f"http://127.0.0.1:{port}/json/list"
    manifest_name = json.loads((folder / "manifest.json").read_text())["name"]

    def targets():
        with HTTP.open(endpoint, timeout=2) as response:
            return json.load(response)

    def find_worker():
        for target in targets():
            url = target.get("url", "")
            if target.get("type") != "service_worker" or not url.startswith("chrome-extension://"):
                continue
            if extension_id:
                if not url.startswith(f"chrome-extension://{extension_id}/"):
                    continue
            elif not url.endswith("/background.js"):
                continue
            if not extension_id:
                # Branded builds can have several background.js workers.
                try:
                    if extension_worker_name(target) != manifest_name:
                        continue
                except (AssertionError, ConnectionError, OSError, KeyError):
                    continue
            return target
        return None

    worker = until(find_worker, "Chromium did not start the unpacked extension")
    origin = worker["url"].split("/", 3)[:3]
    popup = "/".join(origin) + "/popup.html"
    page = until(lambda: next((t for t in targets() if t["type"] == "page"
                               and t["url"] == "about:blank"), None),
                 "Chromium did not start a page")
    with connect(page["webSocketDebuggerUrl"], proxy=None) as ws:
        driver = Wire(ws)
        driver.call("Page.navigate", url=popup)

        def evaluate(expression):
            result = driver.call("Runtime.evaluate", expression=expression, awaitPromise=True,
                                 returnByValue=True)
            if "exceptionDetails" in result:
                raise AssertionError(result["exceptionDetails"])
            return result["result"].get("value")

        until(lambda: evaluate("location.href") == popup, "Chromium popup did not load")

        def reopen():
            driver.call("Page.navigate", url=popup)
            until(lambda: evaluate("location.href") == popup, "Chromium popup did not reopen")

        yield evaluate, reopen


@contextmanager
def chrome(binary, folder, profile, log):
    port = free_port()
    try:
        with chrome_pipe(binary, folder, profile, log, port) as extension_id:
            with chrome_session(port, folder, extension_id) as session:
                yield session
    except ExtensionLoadUnavailable:
        # Older Chromium/Chrome for Testing versions may not have the CDP
        # installer; retain the original command-line path for those browsers.
        with chrome_legacy(binary, folder, profile, log, port):
            with chrome_session(port, folder) as session:
                yield session


@contextmanager
def firefox(binary, archive, profile, log):
    profile.mkdir()
    pref = json.dumps(json.dumps({ADDON: UUID}))
    (profile / "user.js").write_text(f'user_pref("extensions.webextensions.uuids", {pref});\n')
    port = free_port()
    with process([binary, "--headless", "--no-remote", "--remote-allow-system-access", "--profile", str(profile),
                  "--remote-debugging-port", str(port)], log, stdout=subprocess.DEVNULL,
                 env={**os.environ, "MOZ_REMOTE_ALLOW_SYSTEM_ACCESS": "1"}):
        def connected():
            return connect(f"ws://127.0.0.1:{port}/session", open_timeout=2, proxy=None)

        with until(connected, "Firefox BiDi did not start") as ws:
            driver = Wire(ws)
            driver.call("session.new", capabilities={})
            installed = driver.call("webExtension.install", extensionData={"type": "archivePath", "path": str(archive)})
            assert installed["extension"] == ADDON, installed
            tab = driver.call("browsingContext.create", type="tab")["context"]
            driver.call("browsingContext.navigate", context=tab, url=f"moz-extension://{UUID}/popup.html",
                        wait="complete")

            def evaluate(expression):
                result = driver.call("script.evaluate", expression=f"(async () => JSON.stringify(await ({expression})))()",
                                     target={"context": tab}, awaitPromise=True)
                if result["type"] != "success":
                    raise AssertionError(result)
                return json.loads(result["result"]["value"])

            def reopen():
                driver.call("browsingContext.navigate", context=tab, url=f"moz-extension://{UUID}/popup.html",
                            wait="complete")
                until(lambda: evaluate("location.pathname") == "/popup.html", "Firefox popup did not reopen")

            yield evaluate, reopen


class Mcp:
    def __init__(self, proc):
        self.proc = proc
        self.seq = 0
        self.replies = {}

    def send(self, method, params):
        self.seq += 1
        request = {"jsonrpc": "2.0", "id": self.seq, "method": method, "params": params}
        self.proc.stdin.write(json.dumps(request) + "\n")
        self.proc.stdin.flush()
        return self.seq

    def result(self, id_):
        while id_ not in self.replies:
            line = self.proc.stdout.readline()
            if not line:
                raise AssertionError(f"Bridge closed before answering {id_}")
            reply = json.loads(line)
            self.replies[reply.get("id")] = reply
        reply = self.replies.pop(id_)
        assert "error" not in reply, reply
        return reply["result"]

    def call(self, method, params, notify=False):
        if notify:
            self.seq += 1
            request = {"jsonrpc": "2.0", "method": method, "params": params}
            self.proc.stdin.write(json.dumps(request) + "\n")
            self.proc.stdin.flush()
            return None
        return self.result(self.send(method, params))

    def cancel(self, id_):
        request = {"jsonrpc": "2.0", "method": "notifications/cancelled",
                   "params": {"requestId": id_}}
        self.proc.stdin.write(json.dumps(request) + "\n")
        self.proc.stdin.flush()

    def tool(self, name, **arguments):
        return self.call("tools/call", {"name": name, "arguments": arguments})


def text_result(response):
    return "\n".join(item["text"] for item in response["content"] if item["type"] == "text")


def exercise(engine, port, evaluate, reopen, mcp, idle, event_log):
    api = "globalThis.browser ?? globalThis.chrome"
    public = f"http://127.0.0.1:{port}/shared"
    private = f"http://127.0.0.1:{port}/private"
    replacement = f"http://127.0.0.1:{port}/replacement"

    def extension(source):
        return evaluate(f"(async () => {{const api = {api}; {source}}})()")

    # The harness log is shared by sequential engines; ignore earlier sessions.
    try:
        event_offset = event_log.stat().st_size
    except FileNotFoundError:
        event_offset = 0

    def read_events():
        try:
            with event_log.open("rb") as stream:
                stream.seek(event_offset)
                lines = stream.read().decode("utf-8").splitlines()
        except FileNotFoundError:
            return []
        entries = []
        for line in lines:
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                # A concurrent append may expose only the final partial line.
                pass
        return entries

    def create(url):
        return extension(f"return (await api.tabs.create({{url:{json.dumps(url)}}})).id")

    hidden = create(private)
    shared = create(public)
    until(lambda: extension(f"const tab = await api.tabs.get({shared}); return tab.url === {json.dumps(public)} && tab.status") == "complete",
          "Shared tab did not load")
    pairing = mcp.tool("pair", engine=engine)
    assert not pairing.get("isError"), pairing
    code = re.search(r"\b[1-9][0-9]{0,4}-[a-fA-F0-9]{32}\b", text_result(pairing)).group()
    # The popup page has been open since before these tabs existed, so reopen it
    # the way a user opens the toolbar popup for the tab that is now active.
    reopen()
    until(lambda: extension("return document.getElementById('tab').textContent !== ''")
          and not extension("return document.getElementById('share').disabled"),
          "Popup did not select the shared tab")
    extension(f"document.getElementById('code').value = {json.dumps(code)};"
              "document.querySelector('form').requestSubmit(); return true")
    def connected():
        error = extension("return document.getElementById('message').textContent")
        assert not error, error
        return extension("return !document.getElementById('online').hidden")
    until(connected, "Popup did not pair the selected tab")

    def action(name, *, error=False, **params):
        result = mcp.tool("browser", engine=engine, action=name, **params)
        if error:
            assert result.get("isError"), f"{name} unexpectedly succeeded"
            return text_result(result)
        assert not result.get("isError"), (name, text_result(result))
        if name == "screenshot":
            return next(item for item in result["content"] if item["type"] == "image")
        return json.loads(text_result(result))

    listing = action("tabs")
    tabs = listing["tabs"]
    assert [t["url"] for t in tabs] == [public], tabs
    tab = tabs[0]["id"]
    denied = json.loads(action("snapshot", tab_id=str(hidden), error=True))
    assert denied["code"] == "permission_denied", denied

    def snapshot():
        return action("snapshot", tab_id=tab)["snapshot"]

    extension(f"await api.scripting.executeScript({{target: {{tabId:{shared}}}, func: () => {{"
              "document.querySelector('#password').value = 'password-secret';"
              "document.querySelector('#payment').value = '4111111111111111';"
              "}}); return true")
    observed = snapshot()
    assert "password-secret" not in json.dumps(observed), "Snapshot leaked a password"
    assert "4111111111111111" not in json.dumps(observed), "Snapshot leaked a payment value"
    sensitive = {el["name"]: el for el in observed["elements"] if el["name"] in ("Password", "Payment")}
    assert sensitive["Password"].get("redacted") is True, sensitive
    assert sensitive["Payment"].get("redacted") is True, sensitive
    assert all("value" not in element for element in sensitive.values()), sensitive
    elements = {el["name"]: el["reference"] for el in observed["elements"]}
    action("fill", tab_id=tab, element_ref=elements["Search"], text="test phrase")
    action("press", tab_id=tab, key="Enter")
    until(lambda: "Enter test phrase" in snapshot()["text"], "Fill or press did not reach the page")
    button = next(el["reference"] for el in snapshot()["elements"] if el["name"] == "Apply")
    action("click", tab_id=tab, element_ref=button)
    until(lambda: "button acknowledged" in snapshot()["text"], "Click did not reach the page")
    action("scroll", tab_id=tab, delta_x=0, delta_y=360)
    until(lambda: "scroll acknowledged" in snapshot()["text"], "Scroll did not reach the page")
    observed = {element["name"]: element for element in snapshot()["elements"]}
    assert observed["Locked"]["disabled"], "Snapshot did not report a disabled control"
    assert observed["Search"]["value"] == "test phrase", observed["Search"]
    action("select", tab_id=tab, element_ref=observed["Choice"]["reference"], value="alpha")
    until(lambda: "picked alpha" in snapshot()["text"], "Select did not reach the page")
    assert next(element for element in snapshot()["elements"] if element["name"] == "Choice")["value"] == "alpha"
    delay = next(element["reference"] for element in snapshot()["elements"] if element["name"] == "Delay")
    action("click", tab_id=tab, element_ref=delay)
    assert action("wait", tab_id=tab, text="delayed text ready")["found"] is True
    # Cancelling an observation removes its pending request at the bridge. The
    # observability wrapper lets us wait until the extension has dispatched the
    # wait and entered its next poll, then prove that its late reply got a 409.
    cancelled = mcp.send("tools/call", {"name": "browser", "arguments": {
        "engine": engine, "action": "wait", "tab_id": tab, "text": "late arrival"}})

    def dispatched_and_followed():
        entries = read_events()
        for index, event in enumerate(entries):
            request = event.get("request", {})
            if (event.get("type") == "dispatch" and event.get("engine") == engine
                    and isinstance(request, dict) and request.get("action") == "wait"
                    and request.get("text") == "late arrival"
                    and any(later.get("type") == "poll_start" and later.get("engine") == engine
                            for later in entries[index + 1:])):
                return event["id"]
        return None

    cancelled_command = until(dispatched_and_followed,
                              "Cancelled wait was not dispatched to the extension")
    mcp.cancel(cancelled)
    cancelled_result = mcp.result(cancelled)
    assert cancelled_result.get("isError"), cancelled_result
    assert json.loads(text_result(cancelled_result))["code"] == "cancelled"
    extension(f"await api.scripting.executeScript({{target: {{tabId:{shared}}}, func: () => {{"
              "document.querySelector('#delayed').textContent = 'late arrival';"
              "}}); return true")

    def late_reply_rejected():
        return any(event.get("type") == "reply_error" and event.get("engine") == engine
                   and event.get("id") == cancelled_command and event.get("status") == 409
                   for event in read_events())

    until(late_reply_rejected, "Late wait reply did not receive a 409")
    assert action("tabs")["tabs"], "A late 409 reply disconnected the browser"
    extension(f"await api.tabs.update({hidden}, {{active:true}}); return true")
    shot = action("screenshot", tab_id=tab)
    assert shot["mimeType"] == "image/png", shot["mimeType"]
    pixels = base64.b64decode(shot["data"], validate=True)
    assert pixels[:8] == b"\x89PNG\r\n\x1a\n" and all(struct.unpack(">II", pixels[16:24]))
    with Image.open(io.BytesIO(pixels)) as image:
        color = image.convert("RGB").getpixel((image.width // 2, image.height // 2))
    assert color == (15, 87, 56), f"Expected shared tab's green background, got {color}"
    assert extension(f"return (await api.tabs.get({hidden})).active"), "Screenshot changed active tab"
    replaced = next(el["reference"] for el in snapshot()["elements"] if el["name"] == "Apply")
    extension(f"await api.scripting.executeScript({{target: {{tabId:{shared}}}, func: () => {{"
              "const b = document.querySelector('button'); b.replaceWith(b.cloneNode(true));"
              "}}); return true")
    assert json.loads(action("click", tab_id=tab, element_ref=replaced, error=True))["code"] == "target_changed"
    stale = next(el["reference"] for el in snapshot()["elements"] if el["name"] == "Apply")
    action("navigate", tab_id=tab, url=replacement)
    until(lambda: "Replacement" in snapshot()["text"], "Navigation did not finish")
    stale_error = json.loads(action("click", tab_id=tab, element_ref=stale, error=True))
    assert stale_error["code"] == "target_changed", stale_error
    action("back", tab_id=tab)
    until(lambda: "Shared test page" in snapshot()["tab"]["title"], "Back did not return to the previous page")
    action("forward", tab_id=tab)
    until(lambda: "Replacement" in snapshot()["text"], "Forward did not reach the next page")
    action("reload", tab_id=tab)
    until(lambda: "Replacement" in snapshot()["text"], "Reload did not finish")
    opened = action("open", url=public)["tab"]["id"]
    assert opened != tab
    # Long waits have a separate dispatch quota. A control request must not
    # wait for all four waits, and the queued waits still get their own budget.
    wait_requests = [mcp.send("tools/call", {"name": "browser", "arguments": {
        "engine": engine, "action": "wait", "tab_id": target, "text": "release waits"}})
        for target in (tab, opened, tab, opened)]
    control_request = mcp.send("tools/call", {"name": "browser", "arguments": {
        "engine": engine, "action": "tabs"}})
    started = time.monotonic()
    control_result = mcp.result(control_request)
    assert not control_result.get("isError"), text_result(control_result)
    assert time.monotonic() - started < 5, "tabs was starved by long waits"
    for target in (shared, opened):
        extension(f"await api.scripting.executeScript({{target: {{tabId:{target}}}, func: () => {{"
                  "const p = document.createElement('p'); p.textContent = 'release waits';"
                  "document.body.appendChild(p);"
                  "}}); return true")
    for request_id in wait_requests:
        result = mcp.result(request_id)
        assert not result.get("isError"), text_result(result)
        assert json.loads(text_result(result))["found"] is True

    # Two same-window background captures are serialized by the extension and
    # must restore the tab the user had active, not whichever capture finished last.
    extension(f"await api.tabs.update({hidden}, {{active:true}}); return true")
    captures = [mcp.send("tools/call", {"name": "browser", "arguments": {
        "engine": engine, "action": "screenshot", "tab_id": target}}) for target in (tab, opened)]
    for request_id in captures:
        result = mcp.result(request_id)
        assert not result.get("isError"), text_result(result)
        assert any(item["type"] == "image" for item in result["content"])
    assert extension(f"return (await api.tabs.get({hidden})).active"), "Parallel captures changed active tab"
    # Two requests for different tabs are in flight at once; replies carry ids.
    left = mcp.send("tools/call", {"name": "browser", "arguments": {
        "engine": engine, "action": "snapshot", "tab_id": tab}})
    right = mcp.send("tools/call", {"name": "browser", "arguments": {
        "engine": engine, "action": "snapshot", "tab_id": opened}})
    first, second = mcp.result(left), mcp.result(right)
    assert json.loads(text_result(first))["snapshot"]["tab"]["id"] == tab
    assert json.loads(text_result(second))["snapshot"]["tab"]["id"] == opened
    # Navigation and close still work after a shared tab leaves HTTP(S).
    extension(f"await api.tabs.update({opened}, {{url:'about:blank'}}); return true")
    until(lambda: extension(f"return (await api.tabs.get({opened})).url") == "about:blank",
          "Tab did not leave HTTP")
    action("navigate", tab_id=opened, url=public)
    extension(f"await api.tabs.update({opened}, {{url:'about:blank'}}); return true")
    until(lambda: extension(f"return (await api.tabs.get({opened})).url") == "about:blank",
          "Tab did not leave HTTP again")
    action("close", tab_id=opened)
    assert [t["id"] for t in action("tabs")["tabs"]] == [tab]
    if idle:
        time.sleep(idle)
        assert [t["id"] for t in action("tabs")["tabs"]] == [tab], "Idle browser disconnected"
    extension("document.getElementById('disconnect').click(); return true")
    until(lambda: extension("return document.getElementById('online').hidden"), "Popup did not disconnect")
    def retired():
        # The popup reports the disconnect before the bridge retires the token,
        # so a call racing it may still answer with disconnected.
        code = json.loads(action("tabs", error=True))["code"]
        assert code in ("not_running", "disconnected"), code
        return code == "not_running"

    until(retired, "Bridge still answered after the popup disconnected")
    print(f"{engine}: popup pairing and disconnect, 15 actions, tab isolation, stale references, "
          f"parallel snapshots/captures, late replies, {idle}s idle: OK", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("engines", nargs="*", default=["chromium", "firefox"])
    parser.add_argument("--idle", type=int, default=35, help="idle seconds before final probe")
    parser.add_argument("--chromium-binary", metavar="PATH", help="Chromium executable (defaults to PATH)")
    parser.add_argument("--firefox-binary", metavar="PATH", help="Firefox executable (defaults to PATH)")
    args = parser.parse_args()
    subprocess.run([sys.executable, ROOT / "build.py"], check=True)
    with tempfile.TemporaryDirectory(prefix="vanora-ext-smoke-") as tmp:
        work = Path(tmp)
        with ThreadingHTTPServer(("127.0.0.1", 0), Site) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                event_log = work / "events.log"
                with process([sys.executable, ROOT / "tests/bridge_harness.py"], work / "bridge.log",
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                             env={**os.environ, "VANORA_TEST_EVENT_LOG": str(event_log)}) as proc:
                    mcp = Mcp(proc)
                    mcp.call("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                            "clientInfo": {"name": "extension-smoke", "version": "1"}})
                    mcp.call("notifications/initialized", {}, notify=True)
                    for engine in args.engines:
                        driver = {"chromium": chrome, "firefox": firefox}[engine]
                        binary = (args.chromium_binary if engine == "chromium" else
                                  args.firefox_binary if engine == "firefox" else None) or shutil.which(engine)
                        if not binary:
                            raise SystemExit(f"Install {engine} before running this test")
                        package = ROOT / "dist" / ("vanora-firefox.xpi" if engine == "firefox" else engine)
                        with driver(binary, package, work / engine, work / f"{engine}.log") as (evaluate, reopen):
                            exercise(engine, server.server_port, evaluate, reopen, mcp, args.idle, event_log)
            finally:
                server.shutdown()


if __name__ == "__main__":
    main()
