"""Unit tests: LLM provider interface, config, FakeLLM, Ollama provider (stubbed), structured calls."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from aegis.core.errors import ConfigError, LLMError, LLMOutputError, LLMUnavailableError
from aegis.llm.client import LLMProvider, LLMResponse, create_provider, load_llm_config, provider_class
from aegis.llm.providers.fake import FakeLLM
from aegis.llm.providers.ollama import OllamaProvider
from aegis.llm.structured import (
    OutputRejected,
    PromptTemplate,
    call_with_retries,
    extract_json,
)

# ----------------------------------------------------------------------------- config


def test_repo_config_loads_and_defaults_to_ollama():
    cfg = load_llm_config(env={})
    assert cfg.provider == "ollama" and cfg.temperature == 0 and cfg.max_retries == 2
    assert cfg.section("ollama")["model"]
    assert cfg.log_path("planner.jsonl").name == "planner.jsonl"


def test_env_overrides_yaml(tmp_path):
    path = tmp_path / "llm.yaml"
    path.write_text("provider: ollama\nollama:\n  model: llama3.1:8b\n", encoding="utf-8")
    cfg = load_llm_config(path, env={"LLM_PROVIDER": "fake", "OLLAMA_MODEL": "qwen2.5:7b", "LLM_MAX_RETRIES": "4"})
    assert cfg.provider == "fake" and cfg.max_retries == 4
    assert cfg.section("ollama") == {"model": "qwen2.5:7b"}


def test_missing_config_file_uses_defaults(tmp_path):
    cfg = load_llm_config(tmp_path / "nope.yaml", env={})
    assert cfg.provider == "ollama" and cfg.section("ollama") == {}


@pytest.mark.parametrize("content", ["provider: [unclosed", "- just\n- a list\n", "temperature: 9\n"])
def test_bad_config_raises(tmp_path, content):
    path = tmp_path / "llm.yaml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError):
        load_llm_config(path, env={})


def test_log_dir_can_be_disabled(tmp_path):
    path = tmp_path / "llm.yaml"
    path.write_text("log_dir: null\n", encoding="utf-8")
    assert load_llm_config(path, env={}).log_path("x.jsonl") is None


def test_provider_registry():
    assert provider_class("ollama") is OllamaProvider
    assert provider_class("fake") is FakeLLM
    with pytest.raises(ConfigError, match="unknown LLM provider"):
        provider_class("gpt-banana")


@pytest.mark.parametrize("name", ["anthropic", "openai"])
def test_hosted_placeholders_give_a_clear_message(name):
    with pytest.raises(ConfigError, match=r"not implemented yet: add class \w+Provider to aegis/llm/providers/"):
        provider_class(name)


def test_create_provider_from_config(tmp_path):
    path = tmp_path / "llm.yaml"
    path.write_text("provider: ollama\nollama:\n  model: qwen2.5:7b\n  host: http://example:1\n", encoding="utf-8")
    p = create_provider(load_llm_config(path, env={}))
    assert isinstance(p, OllamaProvider) and p.model == "qwen2.5:7b" and p.host == "http://example:1"
    path.write_text("provider: fake\nfake:\n  responses: ['{}']\n", encoding="utf-8")
    fake = create_provider(load_llm_config(path, env={}))
    assert isinstance(fake, FakeLLM) and fake.generate("s", "u").text == "{}"
    path.write_text("ollama:\n  modle: typo\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        create_provider(load_llm_config(path, env={}))


# ----------------------------------------------------------------------------- FakeLLM


def test_fake_llm_replies_in_order_and_records_calls():
    fake = FakeLLM(["first", lambda system, user: f"echo {user}", ValueError("boom")])
    assert isinstance(fake, LLMProvider)
    r1 = fake.generate("sys", "u1", json_schema={"type": "object"}, temperature=0.3)
    assert r1.text == "first" and r1.provider == "fake" and r1.model == "fake-model"
    assert r1.prompt_tokens is not None and r1.total_tokens is not None
    assert fake.generate("sys", "u2").text == "echo u2"
    with pytest.raises(ValueError, match="boom"):
        fake.generate("sys", "u3")
    with pytest.raises(LLMError, match="no scripted response left for call #4"):
        fake.generate("sys", "u4")
    assert [c.user for c in fake.calls] == ["u1", "u2", "u3", "u4"]
    assert fake.calls[0].json_schema == {"type": "object"} and fake.calls[0].temperature == 0.3
    fake.push("later")
    assert fake.remaining == 1


# ----------------------------------------------------------------------------- Ollama provider (no server)


class StubOllamaClient:
    def __init__(self, reply=None, error=None, models=("llama3.1:8b",)):
        self.reply, self.error, self.models, self.requests = reply, error, models, []

    def chat(self, **kwargs):
        self.requests.append(kwargs)
        if self.error:
            raise self.error
        return self.reply

    def list(self):
        if self.error:
            raise self.error
        return SimpleNamespace(models=[SimpleNamespace(model=m) for m in self.models])


def test_ollama_maps_request_and_response():
    reply = SimpleNamespace(
        message=SimpleNamespace(content='{"actions": []}'), model="llama3.1:8b", prompt_eval_count=120, eval_count=30
    )
    client = StubOllamaClient(reply=reply)
    p = OllamaProvider(model="llama3.1:8b", client=client, num_ctx=4096)
    r = p.generate("SYS", "USER", json_schema={"type": "object"}, temperature=0.2)
    assert isinstance(r, LLMResponse)
    assert (r.text, r.model, r.provider, r.prompt_tokens, r.completion_tokens) == (
        '{"actions": []}', "llama3.1:8b", "ollama", 120, 30
    )
    assert r.latency_s >= 0
    req = client.requests[0]
    assert req["messages"] == [{"role": "system", "content": "SYS"}, {"role": "user", "content": "USER"}]
    assert req["format"] == {"type": "object"} and req["options"] == {"temperature": 0.2, "num_ctx": 4096}


def test_ollama_accepts_dict_responses_without_token_counts():
    p = OllamaProvider(client=StubOllamaClient(reply={"message": {"content": "hi"}}))
    r = p.generate("s", "u")
    assert r.text == "hi" and r.prompt_tokens is None and r.total_tokens is None


def test_ollama_errors_are_translated():
    class ResponseError(Exception):
        status_code = 404

    with pytest.raises(LLMUnavailableError, match="ollama pull llama3.1:8b"):
        OllamaProvider(client=StubOllamaClient(error=ResponseError("model not found"))).generate("s", "u")
    with pytest.raises(LLMUnavailableError, match="is `ollama serve` running"):
        OllamaProvider(client=StubOllamaClient(error=ConnectionError("refused"))).generate("s", "u")
    with pytest.raises(LLMError, match="Ollama request failed"):
        OllamaProvider(client=StubOllamaClient(error=RuntimeError("weird"))).generate("s", "u")


def test_ollama_is_available():
    assert OllamaProvider(model="llama3.1:8b", client=StubOllamaClient()).is_available()
    assert OllamaProvider(model="llama3.1", client=StubOllamaClient(models=("llama3.1:latest",))).is_available()
    assert not OllamaProvider(model="qwen2.5:7b", client=StubOllamaClient()).is_available()
    assert not OllamaProvider(client=StubOllamaClient(error=ConnectionError())).is_available()


# ----------------------------------------------------------------------------- JSON extraction + prompts


@pytest.mark.parametrize(
    "text, expected",
    [
        ('{"a": 1}', {"a": 1}),
        ('  \n```json\n{"a": 1}\n```\n', {"a": 1}),
        ('```\n{"a": 1}\n```', {"a": 1}),
        ('Here is the plan:\n{"a": {"b": [1, 2]}}\nGood luck!', {"a": {"b": [1, 2]}}),
        ("[1, 2]", [1, 2]),
    ],
)
def test_extract_json_accepts(text, expected):
    assert extract_json(text) == expected


@pytest.mark.parametrize("text", ["", "   ", "no json here", '{"a": 1,}', '{"a": [1, 2}', "{'a': 1}"])
def test_extract_json_rejects(text):
    with pytest.raises(OutputRejected) as info:
        extract_json(text)
    assert info.value.kind == "json"


def test_prompt_template(tmp_path):
    path = tmp_path / "p.txt"
    path.write_text('=== SYSTEM ===\nYou are $role.\n=== USER ===\nDo {"x": $n} and pay $$5.\n', encoding="utf-8")
    t = PromptTemplate.load(path)
    assert t.render(role="a planner", n="3") == ("You are a planner.", 'Do {"x": 3} and pay $5.')
    with pytest.raises(KeyError):
        t.render(role="x")
    path.write_text("no sections", encoding="utf-8")
    with pytest.raises(ValueError):
        PromptTemplate.load(path)


# ----------------------------------------------------------------------------- retry loop


def _parse_int(text: str) -> int:
    data = extract_json(text)
    if not isinstance(data, dict) or not isinstance(data.get("n"), int):
        raise OutputRejected("schema", "need an integer field n")
    return data["n"]


def test_retry_loop_feeds_back_the_error_and_records_attempts():
    fake = FakeLLM(["nope", '{"n": "x"}', '{"n": 7}'])
    seen = []
    result = call_with_retries(fake, "S", "U", _parse_int, max_retries=2, on_attempt=seen.append)
    assert result.value == 7
    assert [(a.attempt, a.ok, a.error_kind) for a in result.attempts] == [(1, False, "json"), (2, False, "schema"), (3, True, None)]
    assert seen == result.attempts
    assert fake.calls[0].user == "U"
    assert fake.calls[1].user.startswith("U\n\n---\nYour previous answer could not be used")
    assert "Your previous answer was:\nnope" in fake.calls[1].user
    assert "need an integer field n" in fake.calls[2].user and '{"n": "x"}' in fake.calls[2].user
    assert result.attempts[2].raw_text == '{"n": 7}' and result.attempts[1].user_prompt == fake.calls[1].user


def test_retry_loop_gives_up_with_all_attempts():
    fake = FakeLLM(["a", "b", "c", "never used"])
    with pytest.raises(LLMOutputError, match="no valid number after 3 attempts") as info:
        call_with_retries(fake, "S", "U", _parse_int, max_retries=2, what="number")
    assert [a.raw_text for a in info.value.attempts] == ["a", "b", "c"]
    assert fake.remaining == 1


def test_zero_retries_means_one_call():
    with pytest.raises(LLMOutputError) as info:
        call_with_retries(FakeLLM(["bad", '{"n": 1}']), "S", "U", _parse_int, max_retries=0)
    assert len(info.value.attempts) == 1


def test_provider_failures_are_not_retried():
    fake = FakeLLM([LLMUnavailableError("down"), '{"n": 1}'])
    with pytest.raises(LLMUnavailableError):
        call_with_retries(fake, "S", "U", _parse_int)
    assert len(fake.calls) == 1


def test_ollama_is_available_fails_fast_when_nothing_listens():
    import socket
    import time

    with socket.socket() as s:  # grab a free port, then close it so nothing listens there
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    start = time.perf_counter()
    assert OllamaProvider(host=f"http://127.0.0.1:{port}").is_available() is False
    assert time.perf_counter() - start < 5
