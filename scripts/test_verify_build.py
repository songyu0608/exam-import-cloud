"""Regression tests use only a synthetic SAM directory and no AWS clients."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

from scripts.verify_build import ENTRY_POINTS, verify


class BuildGate(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        resources = {}
        for name, handler in ENTRY_POINTS.items():
            resources[name] = {"Type": "AWS::Serverless::Function",
                               "Properties": {"CodeUri": name, "Handler": handler}}
            directory = self.root / name
            directory.mkdir()
            for filename in ("handlers.py", "validator.py", "idempotency.py"):
                (directory / filename).touch()
        self.template = self.root / "template.yaml"
        self.template.write_text(yaml.safe_dump({"Resources": resources}))

    def test_wrong_handler(self):
        self.template.write_text(self.template.read_text().replace("handlers.api", "handlers.other"))
        with self.assertRaisesRegex(ValueError, "ApiFunction"):
            verify(self.root)

    def test_missing_module(self):
        (self.root / "WorkerFunction/idempotency.py").unlink()
        with self.assertRaisesRegex(ValueError, "idempotency"):
            verify(self.root)

    def test_importable_but_broken_handler(self):
        (self.root / "ApiFunction/handlers.py").write_text(
            'def api(event, context): raise RuntimeError("synthetic POST failure")\n'
            'def process(event, context): pass\n')
        check = subprocess.run(
            [sys.executable, str(Path(__file__).with_name("verify_build.py")), str(self.root)],
            capture_output=True, text=True)
        self.assertNotEqual(check.returncode, 0)
        self.assertIn("RuntimeError: synthetic POST failure", check.stderr)
