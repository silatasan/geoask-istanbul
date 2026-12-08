"""Gemini / OpenAI uyumlu backend'i sahte HTTP transport ile test eder."""
import json

import httpx
import pytest

from app.errors import QueryError
from app.llm import LLMProviderError, OpenAICompatBackend, SqlGenerator


def tool_msg(sql, expl, call_id):
    return {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
        {"id": call_id, "type": "function",
         "function": {"name": "submit_query", "arguments": json.dumps({"sql": sql, "explanation": expl})}}]}}]}


def make_backend(responses, seen):
    def handler(request: httpx.Request):
        seen.append(json.loads(request.content))
        status, body = responses.pop(0)
        return httpx.Response(status, json=body)
    # Tekrar deneme kapalı: her sahte yanıt tek bir HTTP isteğine karşılık gelir ve test beklemez.
    return OpenAICompatBackend("sys", "gemini-test", "KEY", "https://x.test/v1beta/openai",
                               "low", transport=httpx.MockTransport(handler), retries_per_model=0)


def test_tool_call_and_self_correction():
    seen = []
    be = make_backend([(200, tool_msg("SELECT bozuk", "ilk", "c1")),
                       (200, tool_msg("SELECT 1 AS x", "tamam", "c2"))], seen)

    def execute(sql):
        if "bozuk" in sql:
            raise QueryError("Binder Error")
        return sql, {"row_count": 1}

    out = SqlGenerator(be).ask("soru", execute)
    assert out.sql == "SELECT 1 AS x" and out.attempts == 2
    assert seen[0]["tool_choice"] == "required" and seen[0]["reasoning_effort"] == "low"
    assert seen[0]["messages"][0]["role"] == "system"
    last = seen[1]["messages"]
    assert last[-1]["role"] == "tool" and last[-1]["tool_call_id"] == "c1" and "Binder" in last[-1]["content"]


def test_json_in_content_fallback():
    seen = []
    body = {"choices": [{"message": {"role": "assistant",
            "content": '```json\n{"sql": "SELECT 2", "explanation": "x"}\n```'}}]}
    be = make_backend([(200, body)], seen)
    out = SqlGenerator(be).ask("q", lambda s: (s, {"row_count": 0}))
    assert out.sql == "SELECT 2"


@pytest.mark.parametrize("status,needle", [(429, "kota"), (401, "anahtar"), (500, "500")])
def test_provider_errors(status, needle):
    be = make_backend([(status, {"error": "x"})], [])
    with pytest.raises(LLMProviderError, match=needle):
        SqlGenerator(be).ask("q", lambda s: (s, {}))
