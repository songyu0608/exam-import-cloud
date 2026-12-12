"""Explicitly local-only app: in-memory jobs, no AWS credentials needed."""
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from uuid import uuid4
import json
import time
from app import idempotency
from app.validator import LIMIT, validate

ROOT = Path(__file__).resolve().parent
JOBS = {}
REQUESTS = {}
LOCK = Lock()
POOL = ThreadPoolExecutor(2)


def purge_expired(now):
    # Called under LOCK. Unkeyed local jobs keep their original lifetime.
    for token, (jid, _, expires) in list(REQUESTS.items()):
        if expires <= now:
            REQUESTS.pop(token)
            JOBS.pop(jid, None)


def run(jid, content):
    try:
        obj = {"id": jid, "state": "completed", "report": validate(content)}
    except Exception:
        obj = {"id": jid, "state": "failed"}
    with LOCK:
        if jid in JOBS:
            JOBS[jid] = obj

class Handler(BaseHTTPRequestHandler):
    def reply(self, status, data, mime="application/json; charset=utf-8"):
        if not isinstance(data, bytes):
            data = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/":
            return self.reply(200, (ROOT / "app/index.html").read_bytes(), "text/html; charset=utf-8")
        if self.path == "/sample.json":
            return self.reply(200, (ROOT / "samples/errors.json").read_bytes())
        if self.path.startswith("/api/jobs/"):
            with LOCK:
                purge_expired(int(time.time()))
                job = JOBS.get(self.path.removeprefix("/api/jobs/"))
            if job:
                return self.reply(200, job)
        return self.reply(404, {"error": "NOT_FOUND"})

    def do_POST(self):
        if self.path != "/api/jobs":
            return self.reply(404, {"error": "NOT_FOUND"})
        try:
            n = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self.reply(411, {"error": "LENGTH_REQUIRED"})
        if not 0 < n <= LIMIT:
            return self.reply(413, {"error": "FILE_SIZE"})
        content = self.rfile.read(n)
        try:
            identity = idempotency.identify(self.headers.get_all("Idempotency-Key"), content)
        except ValueError:
            return self.reply(400, {"error": "INVALID_IDEMPOTENCY_KEY"})
        with LOCK:
            now = int(time.time())
            purge_expired(now)
            if identity:
                token, digest = identity
                if token in REQUESTS:
                    jid, original, _ = REQUESTS[token]
                    if digest != original:
                        return self.reply(409, {"error": "IDEMPOTENCY_CONFLICT"})
                    state = JOBS[jid]["state"]
                    return self.reply(202 if state == "queued" else 200, {"id": jid, "state": state})
            if len(JOBS) >= 256:
                return self.reply(429, {"error": "LOCAL_DEMO_CAPACITY"})
            jid = uuid4().hex
            job = {"id": jid, "state": "queued"}
            JOBS[jid] = job
            if identity:
                REQUESTS[token] = (jid, digest, now + idempotency.LIFETIME)
        POOL.submit(run, jid, content)
        self.reply(202, job)

if __name__ == "__main__":
    print("http://127.0.0.1:8765", flush=True)
    with ThreadingHTTPServer(("127.0.0.1", 8765), Handler) as server:
        server.serve_forever()

