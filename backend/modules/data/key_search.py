"""Compile bounded regular expressions for KV namespace browsing."""

import re2


def key_regex(pattern):
    options = re2.Options()
    options.log_errors = False
    options.max_mem = 1024 * 1024
    try:
        return re2.compile(pattern, options=options)
    except (re2.error, UnicodeError):
        raise ValueError("Некорректное или неподдерживаемое выражение RE2") from None
