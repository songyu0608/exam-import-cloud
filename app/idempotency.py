"""Shared identity rules for a single operator's POST requests."""
import hashlib
import re

LIFETIME = 86_400
KEY = re.compile(r"[A-Za-z0-9._:-]{1,128}")


def identify(values, raw):
    """Return a private lookup key and a hash of the exact accepted bytes."""
    if not values:
        return None
    if len(values) != 1 or not isinstance(values[0], str) or not KEY.fullmatch(values[0]):
        raise ValueError("INVALID_IDEMPOTENCY_KEY")
    token = hashlib.sha256(values[0].encode("ascii")).hexdigest()
    return "request#" + token, hashlib.sha256(raw).hexdigest()
