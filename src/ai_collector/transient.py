"""Rozpoznawanie błędów przejściowych (przeciążenie, limity, sieć) — takie zadania wracają później same."""
from __future__ import annotations

import sqlite3

import httpx

TRANSIENT_CODES = {408, 425, 429, 500, 502, 503, 504}
_TEXT_MARKERS = (
    "http error 429", "http error 500", "http error 502", "http error 503", "http error 504",
    "too many requests", "rate limit", "rate-limit", "resource_exhausted", "unavailable", "overloaded",
    "timed out", "timeout", "connection reset", "connection refused", "connection aborted",
    "temporary failure in name resolution", "name or service not known", "network is unreachable",
    "remote end closed connection", "database is locked",
)


def _chain(exc: BaseException):
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        yield exc
        exc = exc.__cause__ or exc.__context__


def is_transient(exc: BaseException) -> bool:
    for e in _chain(exc):
        code = getattr(e, "code", None)
        if isinstance(code, int) and code in TRANSIENT_CODES and type(e).__module__.startswith("google"):
            return True
        if isinstance(e, httpx.HTTPStatusError) and e.response.status_code in TRANSIENT_CODES:
            return True
        if isinstance(e, (httpx.TimeoutException, httpx.NetworkError, TimeoutError, ConnectionError)):
            return True
        if isinstance(e, sqlite3.OperationalError) and "locked" in str(e).lower():
            return True
        text = str(e).lower()
        if type(e).__name__ in ("DownloadError", "ExtractorError", "APIError", "ServerError", "ClientError") \
                and any(m in text for m in _TEXT_MARKERS):
            return True
    return False
