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
        with self.page.expect_download() as download:
            self.page.get_by_role("link").click()
        download.value.save_as(self.sample)
        self.requests = []
        self.page.on("request", lambda request: self.requests.append(request))
        self.pick_sample()

    def pick_sample(self):
        with self.page.expect_file_chooser() as chooser:
            self.upload.click()
        chooser.value.set_files(self.sample)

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
        expect(self.upload).to_have_value("")
        self.assertEqual(sum(r.method == "POST" for r in self.requests), 1)
        self.pick_sample()
        self.button.click()
        expect(self.status).to_have_text("4問を確認 / エラー 0件")
        keys = [r.headers["idempotency-key"] for r in self.requests if r.method == "POST"]
        self.assertEqual(len(keys), 2)
        self.assertNotEqual(*keys)

    def test_same_path_cancel_resumes_only_the_original_get(self):
        self.page.route("**/api/jobs/*", lambda route: route.abort(), times=1)
        self.button.click()
        expect(self.button).to_have_text("結果の取得を再開")
        initial_get = next(r.url for r in self.requests if r.method == "GET")
        expect(self.status).to_contain_text(initial_get.split("/")[-1])

        # Observe the actual picker event instead of synthesizing a change.
        self.upload.evaluate("""el => {
            el.addEventListener('cancel', () => el.dataset.cancelled = 'yes', {once:true});
        }""")
        self.pick_sample()
        expect(self.upload).to_have_attribute("data-cancelled", "yes")
        expect(self.button).to_have_text("結果の取得を再開")
        self.button.click()
        expect(self.status).to_have_text("4問を確認 / エラー 3件")
        self.assertEqual(sum(r.method == "POST" for r in self.requests), 1)
        gets = [r.url for r in self.requests if r.method == "GET"]
        self.assertGreaterEqual(len(gets), 2)
        self.assertEqual(set(gets), {initial_get})


if __name__ == "__main__":
    unittest.main()
