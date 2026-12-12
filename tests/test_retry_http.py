"""Use the real local server. Only this test adapter changes a response to 503."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import json
import subprocess
import sys
import time
import unittest

import local

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = (ROOT / "samples/errors.json").read_bytes()


class LostReply(local.Handler):
    def reply(self, status, data, mime="application/json; charset=utf-8"):
        if self.command == "POST" and status in (200, 202):
            if self.server.losses:
                self.server.losses -= 1
                status = 503
                data = {"error": "UPLOAD_UNCERTAIN", "id": data["id"]}
            self.server.attempts.append((self.headers.get("Idempotency-Key"), data["id"], status))
        return super().reply(status, data, mime)


@contextmanager
def demo(losses=1):
    with (patch.object(local, "JOBS", {}), patch.object(local, "REQUESTS", {}),
          ThreadPoolExecutor(2) as pool, patch.object(local, "POOL", pool),
          ThreadingHTTPServer(("127.0.0.1", 0), LostReply) as server):
        server.losses = losses
        server.attempts = []
        server.url = f"http://127.0.0.1:{server.server_port}"
        thread = Thread(target=server.serve_forever, args=(0.05,))
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def request(server, key=None, data=SAMPLE, path="/api/jobs"):
    headers = {"Idempotency-Key": key} if key is not None else {}
    try:
        response = urlopen(Request(server.url + path, data=data, headers=headers), timeout=5)
    except HTTPError as error:
        response = error
    with response:
        return response.status, json.load(response)


class RetryHTTP(unittest.TestCase):
    def test_lost_reply_one_job_one_report(self):
        with demo() as server:
            status, first = request(server, "one")
            self.assertEqual((status, first["error"]), (503, "UPLOAD_UNCERTAIN"))
            status, retry = request(server, "one")
            self.assertIn(status, (200, 202))
            self.assertEqual(first["id"], retry["id"])
            self.assertEqual(len(local.JOBS), 1)
            for _ in range(50):
                code, job = request(server, data=None, path="/api/jobs/" + first["id"])
                if job["state"] == "completed":
                    break
                time.sleep(.02)
            self.assertEqual((code, job["state"]), (200, "completed"))
            self.assertEqual(job["report"]["count"], 4)
            self.assertEqual(len(job["report"]["errors"]), 3)
            self.assertEqual(request(server, "one", b"{}"), (409, {"error": "IDEMPOTENCY_CONFLICT"}))
            self.assertEqual(local.JOBS[first["id"]], job)

    def test_independent_and_legacy_uploads(self):
        with demo(0) as server:
            ids = {request(server, key)[1]["id"] for key in ("one", "two", None, None)}
            self.assertEqual(len(ids), 4)
            self.assertEqual(request(server, "bad key")[0], 400)
            self.assertEqual(len(local.JOBS), 4)

    def test_expired_key_can_start_a_fresh_local_job(self):
        clock = SimpleNamespace(time=lambda: 100)
        with patch.object(local, "time", clock), demo(0) as server:
            old = request(server, "one")[1]["id"]
            clock.time = lambda: 100 + 86399
            self.assertEqual(request(server, "one")[1]["id"], old)
            clock.time = lambda: 100 + 86400
            self.assertNotEqual(request(server, "one")[1]["id"], old)
            self.assertEqual(request(server, data=None, path="/api/jobs/" + old)[0], 404)


def run_ui(server, script):
    with urlopen(server.url + "/", timeout=5) as page:
        if page.read() != (ROOT / "app/index.html").read_bytes():
            raise AssertionError("Local server did not return the expected UI")
    subprocess.run(["node", f"tests/{script}", str(server.server_port)],
                   cwd=ROOT, timeout=20, check=True)


if __name__ == "__main__":
    # Python discovery above needs only the standard library.
    if sys.argv[1:] == ["--resume"]:
        with demo(losses=0) as server:
            run_ui(server, "ui_resume.cjs")
        sys.exit(0)

    with demo() as server:
        if sys.argv[1:] == ["--browser"]:
            print(server.url, flush=True)
            input("サンプルを 1 回送信し、結果が表示されたら Enter を押してください。")
        elif len(sys.argv) == 1:
            run_ui(server, "ui_contract.cjs")
        else:
            raise SystemExit("Usage: python -m tests.test_retry_http [--browser | --resume]")
        if len(server.attempts) != 2:
            raise AssertionError("Expected exactly two POST requests from one submission")
        first, retry = server.attempts
        if not (first[0] and first[:2] == retry[:2] and first[2] == 503
                and retry[2] in (200, 202) and len(local.JOBS) == 1):
            raise AssertionError("Expected one same-key retry and one job")
        result = local.JOBS[first[1]]
        if (result["state"] != "completed" or result["report"]["count"] != 4
                or len(result["report"]["errors"]) != 3):
            raise AssertionError("Expected a completed report for the original sample")
        print("503 -> same key and ID -> one job -> completed with three errors")
