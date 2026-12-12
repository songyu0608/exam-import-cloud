import json
from pathlib import Path
from threading import Thread
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from http.server import ThreadingHTTPServer
from app.validator import validate, LIMIT
from local import Handler

ROOT = Path(__file__).resolve().parents[1]

class Core(unittest.TestCase):
    def test_three_errors(self):
        output = validate((ROOT / "samples/errors.json").read_bytes())
        self.assertEqual(output, {"count": 4, "errors": [
            {"item": 2, "code": "DUPLICATE_ID"},
            {"item": 3, "code": "ANSWER_REQUIRED"},
            {"item": 4, "code": "ANSWER_OUT_OF_RANGE"}]})

    def test_rejects_malformed_json(self):
        for payload in [b"[", b"\xff", b'{"a":NaN}']:
            with self.subTest(payload=payload):
                self.assertEqual(validate(payload)["errors"][0]["code"], "INVALID_JSON")

    def test_rejects_oversize(self):
        self.assertEqual(validate(b"a"*(LIMIT+1))["errors"][0]["code"], "FILE_TOO_LARGE")

    def test_accepts_valid_question(self):
        raw = b'{"questions":[{"id":"ok","prompt":"?","choices":["a","b"],"answer":2}]}'
        self.assertEqual(validate(raw), {"count":1, "errors":[]})

    def test_boolean_is_not_an_index(self):
        raw = b'{"questions":[{"id":"ok","prompt":"?","choices":["a","b"],"answer":true}]}'
        self.assertEqual(validate(raw)["errors"][0]["code"], "ANSWER_OUT_OF_RANGE")

class LocalHttp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = Thread(target=cls.server.serve_forever)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.thread.join()
        cls.server.server_close()

    def test_upload_to_report(self):
        with urlopen(self.url + "/", timeout=3) as r:
            self.assertIn(b"LOCAL DEMO", r.read())
        with urlopen(self.url + "/sample.json", timeout=3) as r:
            sample = r.read()
        req = Request(self.url+"/api/jobs", data=sample, method="POST")
        with urlopen(req, timeout=3) as r:
            self.assertEqual(r.status, 202)
            job = json.load(r)
        for _ in range(30):
            with urlopen(self.url+"/api/jobs/"+job["id"], timeout=3) as r:
                outcome = json.load(r)
            if outcome["state"] == "completed":
                break
            time.sleep(.03)
        self.assertEqual(outcome, {"id":job["id"], "state":"completed", "report":validate(sample)})

    def test_unknown_job_is_not_found(self):
        with self.assertRaises(HTTPError) as ctx:
            urlopen(self.url+"/api/jobs/unknown", timeout=3)
        self.assertEqual(ctx.exception.code, 404)

    def test_oversize_upload_rejected(self):
        req = Request(self.url+"/api/jobs", data=b"a"*(LIMIT+1), method="POST")
        with self.assertRaises(HTTPError) as ctx:
            urlopen(req, timeout=3)
        self.assertEqual(ctx.exception.code, 413)
