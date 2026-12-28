"""Optional Chromium regressions. Start python local.py before running this module."""
import json
import os
from pathlib import Path
import tempfile
import unittest

from playwright.sync_api import expect, sync_playwright


class FileSelection(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.sample = Path(directory) / "sample.json"
        playwright = self.enterContext(sync_playwright())
        browser = playwright.chromium.launch(executable_path=os.getenv("CHROMIUM_EXECUTABLE"))
        self.addCleanup(browser.close)
        self.page = browser.new_page(accept_downloads=True)
        self.page.goto("http://127.0.0.1:8765/")
        self.upload = self.page.locator("#upload")
        self.button = self.page.locator("button")
        self.status = self.page.locator("#status")
        self.report = self.page.locator("#report-link")
        expect(self.report).to_be_hidden()
        with self.page.expect_download() as download:
            self.page.get_by_role("link", name="エラー入りサンプルをダウンロード").click()
        download.value.save_as(self.sample)
        self.downloads = []
        self.page.on("download", lambda file: self.downloads.append(file))
        self.requests = []
        self.page.on("request", lambda request: self.requests.append(request))
        self.pick_sample()

    def pick_sample(self):
        with self.page.expect_file_chooser() as chooser:
            self.upload.click()
        chooser.value.set_files(self.sample)

    def reselect_same_path(self):
        # Observe the actual picker event instead of synthesizing a change.
        self.upload.evaluate("""el => {
            el.addEventListener('cancel', () => el.dataset.cancelled = 'yes', {once:true});
        }""")
        self.pick_sample()
        expect(self.upload).to_have_attribute("data-cancelled", "yes")

    def download_report(self):
        requests = len(self.requests)
        with self.page.expect_download() as download:
            self.page.get_by_role("link", name="検証結果をダウンロード（JSON）").click()
        self.assertEqual(download.value.suggested_filename, "validation-report.json")
        report = json.loads(download.value.path().read_text(encoding="utf-8"))
        self.assertEqual(len(self.requests), requests)
        return report

    def test_download_excludes_extra_fields_and_resets_on_file_change(self):
        # Simulate extra fields from a future API. No response values outside
        # the allowlist should reach the download, even a supplied field path.
        def enrich_result(route):
            response = route.fetch()
            job = response.json()
            if job["state"] == "completed":
                job["report"]["token"] = "synthetic-token"
                job["report"]["errors"][0].update(path="synthetic-path", prompt="synthetic-text")
            route.fulfill(response=response, json=job)

        self.page.route("**/api/jobs/*", enrich_result)
        self.button.click()
        expect(self.status).to_have_text("4問を確認 / エラー 3件")
        self.assertEqual(self.downloads, [])
        self.assertEqual(self.download_report(), {"count": 4, "errors": [
            {"item": 2, "code": "DUPLICATE_ID", "path": "$.questions[1].id"},
            {"item": 3, "code": "ANSWER_REQUIRED", "path": "$.questions[2].answer"},
            {"item": 4, "code": "ANSWER_OUT_OF_RANGE", "path": "$.questions[3].answer"},
        ]})
        self.upload.set_input_files({
            "name": "synthetic.json", "mimeType": "application/json", "buffer": b"[",
        })
        expect(self.report).to_be_hidden()
        self.assertIsNone(self.report.get_attribute("href"))
        self.page.unroute("**/api/jobs/*", enrich_result)
        self.button.click()
        expect(self.status).to_have_text("0問を確認 / エラー 1件")
        self.assertEqual(self.download_report(), {"count": 0, "errors": [
            {"item": 0, "code": "INVALID_JSON", "path": "$"},
        ]})

    def test_download_includes_every_field_at_the_question_limit(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        row = {"id": "invalid id", "prompt": " ", "choices": ["synthetic"], "answer": 0}
        self.upload.set_input_files({
            "name": "synthetic.json", "mimeType": "application/json",
            "buffer": json.dumps({"questions": [row] * 200}).encode(),
        })
        self.button.click()
        expect(self.status).to_have_text("200問を確認 / エラー 800件")
        expect(self.report).to_be_in_viewport()
        fields = [("INVALID_ID", "id"), ("PROMPT_REQUIRED", "prompt"),
                  ("INVALID_CHOICES", "choices"), ("ANSWER_OUT_OF_RANGE", "answer")]
        self.assertEqual(self.download_report(), {"count": 200, "errors": [
            {"item": i + 1, "code": code, "path": f"$.questions[{i}].{field}"}
            for i in range(200) for code, field in fields
        ]})

    def test_overwrite_requires_a_fresh_selection(self):
        self.button.click()
        expect(self.status).to_have_text("4問を確認 / エラー 3件")
        data = json.loads(self.sample.read_text(encoding="utf-8"))
        rows = data["questions"]
        rows[1]["id"] = "demo-2"
        rows[2]["answer"] = rows[3]["answer"] = 1
        self.sample.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

        self.button.click()
        expect(self.status).to_contain_text("選び直して")
        expect(self.report).to_be_hidden()
        self.assertIsNone(self.report.get_attribute("href"))
        expect(self.upload).to_have_value("")
        self.assertEqual(sum(r.method == "POST" for r in self.requests), 1)
        self.pick_sample()
        self.button.click()
        expect(self.status).to_have_text("4問を確認 / エラー 0件")
        self.assertEqual(self.download_report(), {"count": 4, "errors": []})
        keys = [r.headers["idempotency-key"] for r in self.requests if r.method == "POST"]
        self.assertEqual(len(keys), 2)
        self.assertNotEqual(*keys)

    def test_same_path_cancel_clears_completed_report(self):
        self.sample.write_text('{"questions":[{}]}', encoding="utf-8")
        self.pick_sample()
        self.button.click()
        expect(self.status).to_have_text("1問を確認 / エラー 4件")
        expect(self.report).to_be_visible()
        expect(self.page.locator("#results li")).to_have_count(4)

        rows = [{"id": key, "prompt": "?", "choices": ["a", "b"], "answer": 1}
                for key in ("synthetic-a", "synthetic-b")]
        self.sample.write_text(json.dumps({"questions": rows}), encoding="utf-8")
        self.reselect_same_path()
        expect(self.report).to_be_hidden()
        self.assertIsNone(self.report.get_attribute("href"))
        expect(self.page.locator("#results li")).to_have_count(0)
        expect(self.status).to_have_text("")
        expect(self.button).to_have_text("チェックする")
        self.assertEqual(sum(r.method == "POST" for r in self.requests), 1)

        self.button.click()
        expect(self.status).to_have_text("2問を確認 / エラー 0件")
        self.assertEqual(self.downloads, [])
        self.assertEqual(self.download_report(), {"count": 2, "errors": []})

    def test_same_path_cancel_resumes_only_the_original_get(self):
        self.page.route("**/api/jobs/*", lambda route: route.abort(), times=1)
        self.button.click()
        expect(self.button).to_have_text("結果の取得を再開")
        expect(self.report).to_be_hidden()
        initial_get = next(r.url for r in self.requests if r.method == "GET")
        expect(self.status).to_contain_text(initial_get.split("/")[-1])

        self.reselect_same_path()
        expect(self.button).to_have_text("結果の取得を再開")
        self.button.click()
        expect(self.status).to_have_text("4問を確認 / エラー 3件")
        self.assertEqual(len(self.download_report()["errors"]), 3)
        self.assertEqual(sum(r.method == "POST" for r in self.requests), 1)
        gets = [r.url for r in self.requests if r.method == "GET"]
        self.assertGreaterEqual(len(gets), 2)
        self.assertEqual(set(gets), {initial_get})


if __name__ == "__main__":
    unittest.main()
