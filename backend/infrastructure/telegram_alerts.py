"""Telegram Bot API adapter using a fixed HTTPS origin and bounded responses."""

import base64
import json
from http.client import HTTPException, HTTPSConnection
from urllib.parse import unquote, urlsplit

MAX_RESPONSE = 1024 * 1024


def proxy_endpoint(proxy_url):
    url = urlsplit(proxy_url)
    port = url.port
    if (
        not proxy_url.isascii()
        or any(char.isspace() for char in proxy_url)
        or url.scheme != "http"
        or not url.hostname
        or not port
        or url.path not in ("", "/")
        or url.query
        or url.fragment
        or (url.username is None) != (url.password is None)
    ):
        raise ValueError(
            "Expected an HTTP CONNECT proxy with an explicit host and port"
        )
    return url, port


class TelegramError(Exception):
    def __init__(self, code, *, retry_after=0, retryable=False):
        super().__init__(code)
        self.code, self.retry_after, self.retryable = code, retry_after, retryable


class TelegramBot:
    def request(self, token, method, values, proxy_url=None):
        # Avoid logging the Bot API URL, which contains the credential.
        if proxy_url:
            proxy, port = proxy_endpoint(proxy_url)
            connection = HTTPSConnection(proxy.hostname, port, timeout=6)
            headers = {}
            if proxy.username is not None:
                credentials = (
                    f"{unquote(proxy.username)}:{unquote(proxy.password)}".encode()
                )
                headers["Proxy-Authorization"] = (
                    "Basic " + base64.b64encode(credentials).decode()
                )
            connection.set_tunnel("api.telegram.org", 443, headers)
        else:
            connection = HTTPSConnection("api.telegram.org", timeout=6)
        try:
            connection.request(
                "POST",
                f"/bot{token}/{method}",
                json.dumps(values),
                {
                    "Content-Type": "application/json",
                },
            )
            response = connection.getresponse()
            status = response.status
            raw = response.read(MAX_RESPONSE + 1)
            if len(raw) > MAX_RESPONSE:
                raise TelegramError("response-too-large", retryable=True)
            value = json.loads(raw)
        except (OSError, HTTPException, ValueError):
            raise TelegramError("telegram-unavailable", retryable=True) from None
        finally:
            connection.close()
        if isinstance(value, dict) and status == 200 and value.get("ok") is True:
            return value.get("result")
        if status == 429:
            parameters = value.get("parameters", {}) if isinstance(value, dict) else {}
            delay = (
                parameters.get("retry_after", 30)
                if isinstance(parameters, dict)
                else 30
            )
            raise TelegramError(
                "rate-limited",
                retry_after=delay if type(delay) is int else 30,
                retryable=True,
            )
        codes = {401: "invalid-token", 403: "chat-forbidden", 409: "polling-conflict"}
        raise TelegramError(
            codes.get(status, "telegram-rejected"), retryable=status >= 500
        )

    def identity(self, token, proxy_url=None):
        return self.request(token, "getMe", {}, proxy_url)

    def updates(self, token, offset, proxy_url=None):
        return self.request(
            token,
            "getUpdates",
            {
                "offset": offset,
                "limit": 20,
                "timeout": 0,
                "allowed_updates": ["message"],
            },
            proxy_url,
        )

    def send(self, token, chat, text, proxy_url=None):
        self.request(
            token,
            "sendMessage",
            {
                "chat_id": chat,
                "text": text,
                "link_preview_options": {"is_disabled": True},
            },
            proxy_url,
        )
