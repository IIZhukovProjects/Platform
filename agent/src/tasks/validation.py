"""Validation shared by data task and artifact paths."""

import re

SAFE = re.compile(r"^[a-zA-Z0-9_-]{1,90}$")


def safe(value):
    if not SAFE.fullmatch(value):
        raise ValueError("Invalid data identity")
    return value
