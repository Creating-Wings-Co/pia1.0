"""Saved chats keep public help lines but still hide personal numbers."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database import _mask_pii_in_text


@pytest.mark.parametrize("number", [
    "1-800-799-7233", "800-799-7233", "(800) 799-7233", "+1 800 799 7233",
    "1.800.799.7233", "1-800-656-4673", "1-888-373-7888", "1-800-388-2227",
])
def test_help_lines_are_kept(number):
    text = f"Call 911, 988 or **{number}** (or text START to 88788)."
    assert _mask_pii_in_text(text) == text


def test_personal_details_are_still_hidden():
    text = "Mine is 212-555-0100, not 1-800-799-7233. a@b.com 123-45-6789 4111 1111 1111 1111"
    assert _mask_pii_in_text(text) == (
        "Mine is [redacted], not 1-800-799-7233. [redacted] [redacted] [redacted]"
    )


@pytest.mark.parametrize("number", ["800-555-0100", "212-799-7233", "1-800-799-7234"])
def test_similar_numbers_are_not_treated_as_help_lines(number):
    assert _mask_pii_in_text(f"Call {number}.") == "Call [redacted]."
