"""CircleCI lookups retry transient failures instead of silently returning nothing."""

from __future__ import annotations

import io
import urllib.error

import pytest

import nightshift.engine.vcs as vcs


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(vcs, "HTTP_RETRY_BACKOFF_SECONDS", (0.0,))


def _opener(monkeypatch, outcomes):
    calls = []

    class _O:
        def open(self, req, timeout=0):
            calls.append(1)
            o = outcomes[min(len(calls) - 1, len(outcomes) - 1)]
            if isinstance(o, BaseException):
                raise o
            return _Resp(o)

    monkeypatch.setattr(vcs, "_SAFE_CIRCLE_OPENER", _O())
    return calls


def test_a_dropped_request_is_retried_and_then_succeeds(monkeypatch):
    calls = _opener(monkeypatch, [TimeoutError("slow"), ConnectionResetError("reset"), b'{"ok": 1}'])
    assert vcs._default_http_json_get("https://circleci.com/x", {}, 5) == {"ok": 1}
    assert len(calls) == 3


def test_a_server_error_is_retried(monkeypatch):
    err = urllib.error.HTTPError("u", 503, "busy", {}, None)
    calls = _opener(monkeypatch, [err, b'{"a": 2}'])
    assert vcs._default_http_json_get("https://circleci.com/x", {}, 5) == {"a": 2}
    assert len(calls) == 2


def test_a_definite_not_found_is_not_retried(monkeypatch):
    err = urllib.error.HTTPError("u", 404, "no", {}, None)
    calls = _opener(monkeypatch, [err])
    assert vcs._default_http_json_get("https://circleci.com/x", {}, 5) is None
    assert len(calls) == 1


def test_it_still_fails_closed_after_the_last_attempt(monkeypatch):
    calls = _opener(monkeypatch, [TimeoutError("slow")])
    assert vcs._default_http_json_get("https://circleci.com/x", {}, 5) is None
    assert len(calls) == vcs.HTTP_RETRY_ATTEMPTS


def test_artifact_bytes_are_retried_too(monkeypatch):
    calls = _opener(monkeypatch, [OSError("reset"), b"PK"])
    assert vcs._default_http_bytes_get("https://circleci.com/x", {}, 5) == b"PK"
    assert len(calls) == 2
