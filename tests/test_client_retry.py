"""Unit tests for chat() retry behaviour (mocked API, no real calls)."""

from types import SimpleNamespace

import httpx
import pytest
from openai import APIConnectionError, APIStatusError, APITimeoutError

from reviewer import client as client_module
from reviewer.client import _is_retryable_error, _retry_wait, chat


def _status_error(status_code, headers=None):
    request = httpx.Request("POST", "https://example.com/v1/chat/completions")
    response = httpx.Response(status_code, headers=headers or {}, request=request)
    return APIStatusError(f"status {status_code}", response=response, body=None)


def _ok_response(text="looks fine"):
    return SimpleNamespace(
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
        choices=[SimpleNamespace(
            message=SimpleNamespace(content=text),
            finish_reason="stop",
        )],
    )


class FakeCompletions:
    """Returns/raises the queued outcomes in order, one per call."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    def create(self, **kwargs):
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture
def run_chat(monkeypatch):
    """Run chat() against a fake client; returns (result_or_error, waits, fake)."""
    waits = []
    monkeypatch.setattr(client_module.time, "sleep", waits.append)

    def _run(outcomes, **chat_kwargs):
        fake = FakeCompletions(outcomes)
        fake_client = SimpleNamespace(chat=SimpleNamespace(completions=fake))
        monkeypatch.setattr(
            client_module, "get_client", lambda provider=None, model=None: (fake_client, "openai", None)
        )
        try:
            result = chat([{"role": "user", "content": "hi"}], model="gpt-5", **chat_kwargs)
        except Exception as e:  # noqa: BLE001 - tests assert on the error
            return e, waits, fake
        return result, waits, fake

    return _run


def test_rate_limit_then_success(run_chat):
    result, waits, fake = run_chat([_status_error(429), _ok_response()])
    assert result[0] == "looks fine"
    assert fake.calls == 2
    assert len(waits) == 1


def test_server_errors_back_off_longer_each_time(run_chat):
    result, waits, fake = run_chat(
        [_status_error(503), _status_error(503), _status_error(500), _ok_response()]
    )
    assert result[0] == "looks fine"
    assert fake.calls == 4
    # Base waits are 2s, 4s, 8s plus jitter of up to half the base wait.
    assert 2 <= waits[0] <= 3
    assert 4 <= waits[1] <= 6
    assert 8 <= waits[2] <= 12


def test_auth_error_fails_immediately(run_chat):
    result, waits, fake = run_chat([_status_error(401), _ok_response()])
    assert isinstance(result, APIStatusError)
    assert result.status_code == 401
    assert fake.calls == 1
    assert waits == []


def test_bad_request_fails_immediately(run_chat):
    result, waits, fake = run_chat([_status_error(400), _ok_response()])
    assert isinstance(result, APIStatusError)
    assert fake.calls == 1
    assert waits == []


def test_retry_after_header_is_respected(run_chat):
    result, waits, fake = run_chat(
        [_status_error(429, headers={"retry-after": "17"}), _ok_response()]
    )
    assert result[0] == "looks fine"
    assert waits == [17.0]


def test_retry_after_is_capped(run_chat):
    result, waits, fake = run_chat(
        [_status_error(429, headers={"retry-after": "600"}), _ok_response()]
    )
    assert result[0] == "looks fine"
    assert waits == [60.0]


def test_gives_up_after_all_retries(run_chat):
    outcomes = [_status_error(429)] * 5
    result, waits, fake = run_chat(outcomes)
    assert isinstance(result, APIStatusError)
    assert fake.calls == 5
    assert len(waits) == 4


def test_timeout_and_connection_errors_are_retryable():
    request = httpx.Request("POST", "https://example.com/v1/chat/completions")
    assert _is_retryable_error(APITimeoutError(request))
    assert _is_retryable_error(APIConnectionError(request=request))
    assert _is_retryable_error(_status_error(429))
    assert _is_retryable_error(_status_error(503))
    assert not _is_retryable_error(_status_error(401))
    assert not _is_retryable_error(_status_error(404))
    assert not _is_retryable_error(ValueError("nope"))


def test_backoff_wait_is_capped():
    wait = _retry_wait(20, _status_error(503))
    assert 60 <= wait <= 90
