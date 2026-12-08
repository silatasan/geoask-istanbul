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
        sql, expl, *rest = self.answers.pop(0)  # (sql, açıklama[, oneri[, rota[, baslik[, deger_etiketi]]]])
        inp = {"sql": sql, "explanation": expl}
        if rest and rest[0] is not None:
            inp["oneri"] = rest[0]
        if len(rest) > 1 and rest[1] is not None:
            inp["rota"] = rest[1]
        if len(rest) > 2:
            inp["baslik"] = rest[2]
        if len(rest) > 3:
            inp["deger_etiketi"] = rest[3]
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


KONUM = {"lon": 29.024, "lat": 40.9915}


def test_konum_is_added_to_prompt_after_history():
    client = FakeClient([("SELECT 1 AS x", "ok")])
    SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask(
        "bana en yakın 3 eczane", lambda s: (s, {"row_count": 1}), KAFE_GECMIS, KONUM)
    msg = client.calls[0]["messages"][0]["content"]
    assert "<konum>Kullanıcının konumu: lon 29.02400, lat 40.99150</konum>" in msg
    assert msg.index("</gecmis>") < msg.index("<konum>") < msg.index("<yeni_mesaj>")
    assert msg.endswith("<yeni_mesaj>bana en yakın 3 eczane</yeni_mesaj>")


def test_konum_without_history():
    client = FakeClient([("SELECT 1 AS x", "ok")])
    SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask(
        "yakınımdaki kafeler", lambda s: (s, {"row_count": 1}), None, KONUM)
    msg = client.calls[0]["messages"][0]["content"]
    assert msg.startswith("<konum>") and "<gecmis>" not in msg
    assert msg.endswith("<yeni_mesaj>yakınımdaki kafeler</yeni_mesaj>")


@pytest.mark.parametrize("raw,expected", [(True, True), ("true", True), (False, False), ("false", False),
                                          (None, False), ("evet", False)])
def test_rota_flag_is_parsed(raw, expected):
    client = FakeClient([("SELECT 1 AS x", "ok", None, raw)])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask("q", lambda s: (s, {"row_count": 1}))
    assert out.rota is expected


def test_rota_is_false_without_sql():
    client = FakeClient([("", "Konum kapalı; Konumumu kullan ile aç.", None, True)])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask("bana en yakın eczaneye yol tarifi",
                                                                       lambda s: (s, {}))
    assert out.sql is None and out.rota is False


@pytest.mark.parametrize("raw,expected", [
    ("Kağıthane'deki eczaneler", "Kağıthane'deki eczaneler"),
    ("  Taksim çevresindeki   duraklar ", "Taksim çevresindeki duraklar"),   # boşluklar toparlanır
    (None, None), ("", None),
])
def test_baslik_is_parsed(raw, expected):
    client = FakeClient([("SELECT 1 AS x", "ok", None, None, raw)])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask("q", lambda s: (s, {"row_count": 1}))
    assert out.baslik == expected


def test_long_baslik_is_clipped_to_40():
    uzun = "Kağıthane ilçesindeki tüm nöbetçi ve normal eczanelerin listesi"
    client = FakeClient([("SELECT 1 AS x", "ok", None, None, uzun)])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask("q", lambda s: (s, {"row_count": 1}))
    assert len(out.baslik) == 40 and out.baslik.endswith("…") and uzun.startswith(out.baslik[:-1])


def test_baslik_is_kept_without_sql():
    client = FakeClient([("", "Konum kapalı.", None, None, "Konuma en yakın eczane")])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask("bana en yakın eczane", lambda s: (s, {}))
    assert out.sql is None and out.baslik == "Konuma en yakın eczane"


def test_tool_schema_requires_baslik():
    client = FakeClient([("SELECT 1 AS x", "ok")])
    SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask("q", lambda s: (s, {"row_count": 1}))
    schema = client.calls[0]["tools"][0]["input_schema"]
    assert schema["properties"]["baslik"]["type"] == "string" and "baslik" in schema["required"]


@pytest.mark.parametrize("raw,expected", [
    ("10 bin kişiye eczane", "10 bin kişiye eczane"),
    ("  km² başına   park ", "km² başına park"),
    (None, None), ("", None),
])
def test_deger_etiketi_is_parsed(raw, expected):
    client = FakeClient([("SELECT 1 AS deger", "ok", None, None, "Başlık", raw)])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask("q", lambda s: (s, {"row_count": 1}))
    assert out.deger_etiketi == expected


def test_long_deger_etiketi_is_clipped_to_32():
    uzun = "İlçedeki en yakın devlet hastanesine kuş uçuşu mesafe (metre)"
    client = FakeClient([("SELECT 1 AS deger", "ok", None, None, "Başlık", uzun)])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask("q", lambda s: (s, {"row_count": 1}))
    assert len(out.deger_etiketi) == 32 and out.deger_etiketi.endswith("…")


def test_tool_schema_has_optional_deger_etiketi():
    client = FakeClient([("SELECT 1 AS x", "ok")])
    SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask("q", lambda s: (s, {"row_count": 1}))
    schema = client.calls[0]["tools"][0]["input_schema"]
    assert schema["properties"]["deger_etiketi"]["type"] == "string"
    assert "deger_etiketi" not in schema["required"]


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
