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
        sql, expl, *rest = self.answers.pop(0)  # (sql, açıklama[, oneri])
        inp = {"sql": sql, "explanation": expl}
        if rest:
            inp["oneri"] = rest[0]
        block = SimpleNamespace(type="tool_use", id=f"t{len(self.calls)}", input=inp)
        return SimpleNamespace(content=[block])


KAFE_GECMIS = [{
    "soru": "bana kadıköydeki en popüler kafeleri göster",
    "aciklama": "Veride popülerlik bilgisi yok; Kadıköy'deki kafeleri listeleyebilirim.",
    "sql": None, "satir_sayisi": None, "oneri": "Kadıköy'deki kafeleri listele",
}]


def test_history_reaches_anthropic_and_oneri_is_returned():
    client = FakeClient([("SELECT 1 AS x", "Kadıköy'deki kafeler.", "Moda'daki kafeleri göster")])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask(
        "olur", lambda s: (s, {"row_count": 1}), KAFE_GECMIS)
    msg = client.calls[0]["messages"][0]["content"]
    assert msg.startswith("<gecmis>") and msg.endswith("<yeni_mesaj>olur</yeni_mesaj>")
    assert "bana kadıköydeki en popüler kafeleri göster" in msg
    assert "Öneri: Kadıköy'deki kafeleri listele" in msg
    assert out.oneri == "Moda'daki kafeleri göster"


def test_without_history_question_is_sent_as_is():
    client = FakeClient([("SELECT 1 AS x", "ok")])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask("Kadıköy'deki eczaneler",
                                                                       lambda s: (s, {"row_count": 1}))
    assert client.calls[0]["messages"][0]["content"] == "Kadıköy'deki eczaneler"
    assert out.oneri is None


def test_history_is_limited_to_last_4_turns_and_clipped():
    history = [{"soru": f"soru {i}", "sql": "SELECT " + "x" * 3000} for i in range(6)]
    client = FakeClient([("SELECT 1 AS x", "ok")])
    SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask("aynısını Şişli için yap",
                                                                 lambda s: (s, {}), history)
    msg = client.calls[0]["messages"][0]["content"]
    assert "soru 0" not in msg and "soru 1" not in msg and "soru 5" in msg
    assert msg.count("] Soru:") == 4
    assert all(len(line) <= len("    SQL: ") + 1500 for line in msg.splitlines())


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
