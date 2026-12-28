"""Tests for provider selection and request shape in the API client."""

from types import SimpleNamespace

import pytest

from reviewer import cli, client


@pytest.fixture
def calls(monkeypatch):
    """Clear provider settings and record API calls as (client settings, request)."""
    monkeypatch.setenv("REVIEW_PROVIDER", "")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    for env_var, _, _ in client.PROVIDERS.values():
        monkeypatch.delenv(env_var, raising=False)

    recorded = []

    class FakeOpenAI:
        def __init__(self, **settings):
            self.settings = settings
            self.chat = SimpleNamespace(completions=self)

        def create(self, **request):
            recorded.append((self.settings, request))
            choice = SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="ok"))
            return SimpleNamespace(
                choices=[choice], usage=SimpleNamespace(prompt_tokens=3, completion_tokens=1)
            )

    monkeypatch.setattr(client, "OpenAI", FakeOpenAI)
    return recorded


def _chat(**kwargs):
    return client.chat([{"role": "user", "content": "hi"}], **kwargs)


@pytest.mark.parametrize("explicit", [True, False])
def test_trustedrouter_request(calls, monkeypatch, explicit):
    monkeypatch.setenv("TRUSTEDROUTER_API_KEY", "sk-tr-test")

    text, usage = _chat(provider="trustedrouter" if explicit else None)

    assert text == "ok"
    assert usage["prompt_tokens"] == 3
    ((settings, request),) = calls
    assert settings == {
        "api_key": "sk-tr-test",
        "base_url": "https://api.trustedrouter.com/v1",
        "default_headers": {"X-Title": "OpenAIReview"},
    }
    # The vendor prefix is part of the model ID and stays.
    assert request["model"] == "anthropic/claude-opus-5.5"


@pytest.mark.parametrize("model", [
    "anthropic/claude-opus-5.5", "anthropic/claude-opus-4.6", "openai/gpt-6.2-astra",
])
def test_trustedrouter_reasoning_is_an_effort_level(calls, monkeypatch, model):
    monkeypatch.setenv("TRUSTEDROUTER_API_KEY", "sk-tr-test")

    _chat(model=model, reasoning_effort="high")

    ((_, request),) = calls
    assert request["reasoning_effort"] == "high"
    assert "extra_body" not in request
    assert ("temperature" in request) == (not model.startswith("anthropic/"))


def test_trustedrouter_is_used_before_a_mistral_ocr_key(calls, monkeypatch):
    monkeypatch.setenv("TRUSTEDROUTER_API_KEY", "sk-tr-test")
    monkeypatch.setenv("MISTRAL_API_KEY", "mistral-test")

    _chat()

    assert calls[0][0]["base_url"] == "https://api.trustedrouter.com/v1"


def test_openrouter_requests_do_not_change(calls, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-test")
    monkeypatch.setenv("TRUSTEDROUTER_API_KEY", "sk-tr-test")

    _chat()
    _chat(provider="openrouter")

    assert len(calls) == 2
    for settings, _ in calls:
        assert settings["api_key"] == "or-test"
        assert settings["base_url"] == "https://openrouter.ai/api/v1"
        assert not settings.get("default_headers")


def test_cli_offers_every_provider(monkeypatch):
    chosen = []
    monkeypatch.setattr(cli, "cmd_review", lambda args: chosen.append(args.provider))

    for provider in client.PROVIDERS:
        monkeypatch.setattr("sys.argv", ["openaireview", "review", "p.md", "--provider", provider])
        cli.main()

    assert chosen == list(client.PROVIDERS)
