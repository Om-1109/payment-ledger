"""The README's live-demo section must be filled in before it is published.

It is written with placeholders for the demo merchant's key and id, which
the operator fills in (the key is public by design, but Claude never handles
keys). This fails while any placeholder is left, so an unfilled README can't
pass CI.
"""

import re
import uuid
from pathlib import Path

README = Path(__file__).resolve().parents[2] / "README.md"


def test_no_demo_placeholders_are_left() -> None:
    left = sorted(set(re.findall(r"__DEMO_[A-Z_]+__", README.read_text())))
    assert left == [], f"fill these in README.md before publishing: {left}"


def test_the_demo_key_has_the_api_key_shape() -> None:
    """Catches a pasted key that was cut short or had a space slip in."""
    match = re.search(r'AUTH="Authorization: Bearer (\S+)"', README.read_text())
    assert match is not None
    key = match.group(1)
    if key.startswith("__DEMO_"):
        return  # reported by the test above
    assert re.fullmatch(r"sk_[A-Za-z0-9_-]{43}", key), "the demo key isn't sk_ + 43 characters"


def test_the_demo_merchant_id_is_a_uuid() -> None:
    match = re.search(r"^M=(\S+)$", README.read_text(), re.MULTILINE)
    assert match is not None
    merchant_id = match.group(1)
    if merchant_id.startswith("__DEMO_"):
        return  # reported by the first test
    assert str(uuid.UUID(merchant_id)) == merchant_id  # canonical lowercase form
