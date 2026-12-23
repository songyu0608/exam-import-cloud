"""Run smoke tests against SAM output, never against a source-tree import."""
import subprocess
import sys
from pathlib import Path

SMOKE = """
from pathlib import Path
from botocore.session import get_session
import handlers
import validator
assert callable(handlers.api) and callable(handlers.process)
assert Path(handlers.__file__).resolve().parent == Path.cwd()
assert Path(validator.__file__).resolve().parent == Path.cwd()
# Runtime SDK must support the conditional write used by the retry-safe design.
model = get_session().get_service_model('s3').operation_model('PutObject')
assert 'IfNoneMatch' in model.input_shape.members
report = validator.validate(Path(SAMPLE).read_bytes())
assert report == {
    'count': 4,
    'errors': [
        {'item': 2, 'code': 'DUPLICATE_ID'},
        {'item': 3, 'code': 'ANSWER_REQUIRED'},
        {'item': 4, 'code': 'ANSWER_OUT_OF_RANGE'},
    ],
}, report
print('Packaged handler import, SDK shape and sample validation passed')
"""


def verify(root, sample):
    root = root.resolve()
    sample = sample.resolve()
    if not (root / "template.yaml").is_file():
        raise ValueError("Missing SAM-generated template")
    for name in ("ApiFunction", "WorkerFunction"):
        directory = root / name
        required = ("handlers.py", "validator.py", "idempotency.py")
        if not all((directory / file).is_file() for file in required):
            raise ValueError(f"Missing packaged handler or module in {name}")
        subprocess.run([sys.executable, "-c", f"SAMPLE = {str(sample)!r}\n{SMOKE}"],
                       cwd=directory, check=True)


if __name__ == "__main__":
    verify(Path(sys.argv[1]), Path(sys.argv[2]))
