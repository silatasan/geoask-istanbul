"""LLM self-correction döngüsünü gerçek API çağırmadan test eder."""
from types import SimpleNamespace

import pytest

from app.errors import QueryError
from app.llm import AnthropicBackend, AskFailed, SqlGenerator


class FakeClient:
    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kw):
        self.calls.append(kw)
        sql, expl = self.answers.pop(0)
        block = SimpleNamespace(type="tool_use", id=f"t{len(self.calls)}",
                                input={"sql": sql, "explanation": expl})
        return SimpleNamespace(content=[block])


def test_retries_after_error_then_succeeds():
    client = FakeClient([("SELECT bozuk", "ilk"), ("SELECT 1 AS x", "düzeltilmiş")])

    def execute(sql):
        if "bozuk" in sql:
            raise QueryError("Binder Error: column bozuk not found")
        return sql, {"row_count": 1}

    gen = SqlGenerator(AnthropicBackend("sys", "m", client=client), max_attempts=3)
    out = gen.ask("soru", execute)
    assert out.attempts == 2 and out.sql == "SELECT 1 AS x"
    last_msgs = client.calls[1]["messages"]
    assert last_msgs[-1]["content"][0]["type"] == "tool_result"
    assert "Binder Error" in last_msgs[-1]["content"][0]["content"]


def test_unanswerable_returns_no_sql():
    client = FakeClient([("", "Bu veriyle trafik sorulamaz.")])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask("trafik?", lambda s: (s, {}))
    assert out.sql is None and "trafik" in out.explanation


def test_gives_up_after_max_attempts():
    client = FakeClient([("SELECT a", ""), ("SELECT b", ""), ("SELECT c", "")])

    def execute(sql):
        raise QueryError("hata")

    with pytest.raises(AskFailed) as e:
        SqlGenerator(AnthropicBackend("sys", "m", client=client), max_attempts=3).ask("q", execute)
    assert e.value.last_sql == "SELECT c" and len(e.value.errors) == 3
