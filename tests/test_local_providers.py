"""Tests for local providers (Ollama, LM Studio), using a fake HTTP server."""

import json
import threading
from argparse import Namespace
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from reviewer import cli, client
from reviewer.client import LOCAL_PROVIDERS, chat, get_client
from reviewer.models import ReviewResult

KEY_VARS = ["OPENROUTER_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
            "GEMINI_API_KEY", "MISTRAL_API_KEY"]
LOCAL = sorted(LOCAL_PROVIDERS)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for var in KEY_VARS + ["OPENAI_BASE_URL", "OLLAMA_BASE_URL", "LMSTUDIO_BASE_URL"]:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(client, "_truncation_warned", False)
    # setenv first so monkeypatch also undoes changes made by cmd_review
    monkeypatch.setenv("REVIEW_PROVIDER", "")


@pytest.fixture
def server():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # /v1/models, used by the reachability check
            self._reply({"object": "list", "data": []})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, body))
            self._reply({
                "id": "x", "object": "chat.completion", "created": 0, "model": body["model"],
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant",
                                         "content": '{"overall_feedback": "ok", "comments": []}'}}],
                "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
            })

        def _reply(self, payload):
            reply = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}/v1", requests
    httpd.shutdown()
    httpd.server_close()


@pytest.mark.parametrize("provider", LOCAL)
def test_default_url_without_api_key(provider):
    client, name, prefix = get_client(provider)
    assert (name, prefix) == (provider, None)
    assert str(client.base_url).rstrip("/") == LOCAL_PROVIDERS[provider][1]


@pytest.mark.parametrize("provider", LOCAL)
def test_chat_uses_local_server_even_with_cloud_keys(provider, server, monkeypatch):
    url, requests = server
    for var in KEY_VARS:
        monkeypatch.setenv(var, "cloud-key")
    monkeypatch.setenv(LOCAL_PROVIDERS[provider][0], url)
    # A vendor-style prefix must neither reroute the request nor be stripped
    _, usage = chat([{"role": "user", "content": "hi"}], model="openai/gpt-oss-20b",
                    provider=provider, reasoning_effort="low", retries=1)
    path, body = requests[0]
    assert path == "/v1/chat/completions"
    assert body["model"] == "openai/gpt-oss-20b"
    assert body["reasoning_effort"] == "low"
    assert usage["prompt_tokens"] == 7


def test_local_providers_are_not_auto_detected(monkeypatch):
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:1/v1")
    with pytest.raises(SystemExit):
        get_client()
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    assert get_client()[1] == "openrouter"


@pytest.mark.parametrize("provider,free", [("ollama", True), ("lmstudio", True), ("openai", False)])
def test_cost_is_zero_only_for_local(provider, free, monkeypatch):
    monkeypatch.setenv("REVIEW_PROVIDER", provider)
    result = ReviewResult(method="zero_shot", paper_slug="p", model="some-model",
                          total_prompt_tokens=1_000_000)
    data = cli._build_paper_json("p", "P", [], "zero_shot", "k", result, False)
    assert (data["methods"]["k"]["cost_usd"] == 0) is free


def _args(paper, out, **overrides):
    values = dict(file=str(paper), method="zero_shot", model="qwen3:8b", provider="ollama",
                  output_dir=str(out), name="paper", reasoning_effort=None, ocr=None,
                  max_pages=None, max_tokens=None)
    return Namespace(**{**values, **overrides})


def test_review_end_to_end(tmp_path, server, monkeypatch):
    url, requests = server
    monkeypatch.setenv("OLLAMA_BASE_URL", url)
    paper = tmp_path / "paper.md"
    paper.write_text("# Title\n\n" + "A short claim about the results. " * 10)
    cli.cmd_review(_args(paper, tmp_path / "out"))
    method = json.loads((tmp_path / "out" / "paper.json").read_text())["methods"]
    (block,) = method.values()
    assert len(requests) == 1
    assert block["cost_usd"] == 0
    assert block["prompt_tokens"] == 7


def test_review_requires_explicit_model(tmp_path, capsys):
    with pytest.raises(SystemExit):
        cli.cmd_review(_args(tmp_path / "x.md", tmp_path, model=cli.BUILTIN_MODEL))
    assert "--model" in capsys.readouterr().err


def test_review_reports_unreachable_server(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:1/v1")
    with pytest.raises(SystemExit):
        cli.cmd_review(_args(tmp_path / "x.md", tmp_path))
    assert "Is it running?" in capsys.readouterr().err


@pytest.mark.parametrize("words,warns", [(5, False), (500, True)])
def test_warns_when_server_truncates_prompt(words, warns, server, monkeypatch, capsys):
    monkeypatch.setenv("OLLAMA_BASE_URL", server[0])  # always reports 7 prompt tokens
    chat([{"role": "user", "content": "word " * words}], model="m", provider="ollama", retries=1)
    assert ("review is incomplete" in capsys.readouterr().err) is warns
