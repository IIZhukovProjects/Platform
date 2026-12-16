"""Bounded line capture; redact workload values before a receipt leaves the host."""

import base64
import re
import subprocess
import threading
from urllib.parse import quote, quote_plus

LIMIT = 65536
ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|$))")
CREDENTIAL = re.compile(
    r"(?i)(authorization|cookie|password|token|secret|api[_-]?key)(\s*[:=]\s*| +)[^\n]+"
)
URL = re.compile(r"([a-z][a-z0-9+.-]*://)[^/\s@]+@", re.I)


def sanitize(text, secrets):
    text = ANSI.sub("", text)
    values = set()
    for secret in secrets:
        if not secret:
            continue
        for value in (secret, *secret.splitlines()):
            if value:
                values.update(
                    (
                        value,
                        quote(value, safe=""),
                        quote_plus(value),
                        base64.b64encode(value.encode()).decode(),
                        base64.urlsafe_b64encode(value.encode()).decode(),
                    )
                )
    if values:
        pattern = re.compile(
            "|".join(
                re.escape(value) for value in sorted(values, key=len, reverse=True)
            )
        )
        text = pattern.sub(lambda match: "[REDACTED]", text)
    text = URL.sub(r"\1[REDACTED]@", text)
    text = CREDENTIAL.sub(r"\1=[REDACTED]", text)
    return "".join(c for c in text if c in "\n\t" or ord(c) >= 32)


def capture(name, secrets):
    """Drain Docker output even after the receipt budget has been exhausted."""
    process = subprocess.Popen(
        ["docker", "logs", "--tail", "200", name],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    lines, size, partial = [], 0, bytearray()
    truncated = False
    count = 0
    dropping = private = False

    def drain():
        nonlocal size, partial, truncated, dropping, private, count
        while chunk := process.stdout.read(8192):
            for part in chunk.splitlines(keepends=True):
                complete = part.endswith(b"\n")
                if len(partial) + len(part) > LIMIT:
                    truncated = dropping = True
                    partial.clear()
                if not dropping:
                    partial.extend(part)
                if complete:
                    count += 1
                    if count >= 200:
                        truncated = True
                    if not dropping:
                        text = ANSI.sub("", partial.decode("utf-8", errors="replace"))
                        if "BEGIN " in text and "PRIVATE KEY" in text:
                            private = True
                        safe = (
                            "[REDACTED PRIVATE KEY]\n"
                            if private
                            else sanitize(text, secrets)
                        )
                        if "END " in text and "PRIVATE KEY" in text:
                            private = False
                        length = len(safe.encode())
                        if size + length <= LIMIT:
                            lines.append(safe)
                            size += length
                        else:
                            truncated = True
                    partial.clear()
                    dropping = False
        # A final unterminated line could contain a truncated credential.
        if partial:
            truncated = True

    failed = False

    def guarded_drain():
        nonlocal failed
        try:
            drain()
        except Exception:
            failed = True

    reader = threading.Thread(target=guarded_drain, daemon=True)
    reader.start()
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
        truncated = True
    reader.join(timeout=5)
    process.stdout.close()
    if failed or reader.is_alive() or process.returncode:
        return dict(
            available=False,
            text="",
            truncated=True,
            redacted=True,
            unavailableReason="capture_failed",
        )
    return dict(available=True, text="".join(lines), truncated=truncated, redacted=True)
