"""HTTP spans retain destinations and status codes, excluding URLs and credentials."""

from contextlib import contextmanager

import httpx
from opentelemetry.trace import Status, StatusCode

from agent.src.infrastructure.tracing import propagation, span


@contextmanager
def client_span(request):
    with span(
        request.method,
        attributes={
            "http.request.method": request.method,
            "server.address": request.url.host,
            "server.port": request.url.port
            or (443 if request.url.scheme == "https" else 80),
        },
    ) as current:
        if current.is_recording():
            headers = {}
            propagation.inject(headers)
            request.headers.update(headers)
        yield current


def response_status(current, response):
    status = response.status_code
    current.set_attribute("http.response.status_code", status)
    if status >= 400:
        current.set_status(Status(StatusCode.ERROR))


class Client(httpx.Client):
    def send(self, request, **kwargs):
        with client_span(request) as current:
            response = super().send(request, **kwargs)
            response_status(current, response)
            return response


class AsyncClient(httpx.AsyncClient):
    async def send(self, request, **kwargs):
        with client_span(request) as current:
            response = await super().send(request, **kwargs)
            response_status(current, response)
            return response
