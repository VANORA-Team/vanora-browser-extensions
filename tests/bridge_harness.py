"""Observability-only bridge wrapper used by tests/smoke.py.

The production bridge is unchanged. This process adds structured poll/dispatch/
reply events so the real-browser test can synchronize cancellation with work
that the extension actually received.
"""

import json
import os
from pathlib import Path
import sys
import threading

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bridge"))
import server

LOG_PATH = os.environ.get("VANORA_TEST_EVENT_LOG")
write_lock = threading.Lock()


def record(event):
    if not LOG_PATH:
        return
    line = json.dumps(event, separators=(",", ":")) + "\n"
    with write_lock:
        with open(LOG_PATH, "a", encoding="utf-8") as stream:
            stream.write(line)
            stream.flush()


original_poll = server.Bridge.poll
original_reply = server.Bridge.reply


def poll(self, engine, connection):
    record({"type": "poll_start", "engine": engine})
    result = original_poll(self, engine, connection)
    if result:
        record({"type": "dispatch", "engine": engine, "id": result["id"],
                "request": result["request"]})
    return result


def reply(self, engine, connection, body):
    try:
        result = original_reply(self, engine, connection, body)
    except server.HttpError as error:
        record({"type": "reply_error", "engine": engine,
                "id": body.get("id") if isinstance(body, dict) else None,
                "status": error.status})
        raise
    record({"type": "reply_ok", "engine": engine,
            "id": body.get("id") if isinstance(body, dict) else None})
    return result


server.Bridge.poll = poll
server.Bridge.reply = reply


if __name__ == "__main__":
    if not LOG_PATH:
        raise SystemExit("VANORA_TEST_EVENT_LOG is required")
    server.main()
