"""LLM self-correction döngüsünü gerçek API çağırmadan test eder."""
from types import SimpleNamespace

import pytest

from app.errors import QueryError
from app.llm import AnthropicBackend, AskFailed, SqlGenerator, place_names, uses_place_reference


class FakeClient:
    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kw):
        self.calls.append(kw)
        # (sql, açıklama[, oneri[, rota[, baslik[, deger_etiketi]]]][, {ek alanlar}])
        sql, expl, *rest = self.answers.pop(0)
        ek = rest.pop() if rest and isinstance(rest[-1], dict) else {}
        inp = {"sql": sql, "explanation": expl, **ek}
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
    client = FakeClient([("", "Bunun için konumuna ihtiyacım var.", None, True)])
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


YER_SQL = ("SELECT p.ad, p.geom FROM poi p WHERE p.kategori = 'eczane' AND EXISTS (SELECT 1 FROM yerler y "
           "WHERE y.ad_norm = norm('Kadıköy İskelesi') AND ST_DWithin(p.geom_m, y.geom_m, 500))")
ISKELE_SQL = ("SELECT p.ad, p.geom FROM poi p WHERE p.kategori = 'eczane' AND EXISTS (SELECT 1 FROM poi r "
              "WHERE r.kategori = 'iskele' AND r.ad_norm IN (norm('Kadıköy'), norm('Kadıköy İskelesi')) "
              "AND ST_DWithin(p.geom_m, r.geom_m, 500))")


def _rows(n_by_sql):
    return lambda sql: (sql, {"row_count": n_by_sql(sql)})


def test_uses_place_reference():
    assert uses_place_reference(YER_SQL) and uses_place_reference(ISKELE_SQL)
    assert uses_place_reference("SELECT * FROM mahalle_karnesi k WHERE k.ad_norm = norm('Caferağa')")
    assert not uses_place_reference("SELECT * FROM poi p WHERE p.ilce_norm = norm('Kadıköy')")
    assert not uses_place_reference("SELECT * FROM poi p WHERE p.mahalle_norm = norm('Moda')")


def test_empty_place_result_is_fed_back_once_and_alternative_wins():
    client = FakeClient([(YER_SQL, "yerler"), (ISKELE_SQL, "iskele")])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client), max_attempts=3).ask(
        "kadıköy iskeledeki eczaneler", _rows(lambda s: 0 if "yerler" in s else 7))
    assert out.sql == ISKELE_SQL and out.result["row_count"] == 7 and out.attempts == 2
    feedback = client.calls[1]["messages"][-1]["content"][0]
    assert feedback["type"] == "tool_result" and feedback["is_error"] is False
    assert feedback["content"].startswith("Sorgu 0 satır döndü; referans yer bulunamamış olabilir.")


def test_place_not_found_without_similar_names_drops_oneri():
    # benzer gerçek ad yok: modelin uydurduğu öneri gösterilmez
    client = FakeClient([(YER_SQL, "ilk"), ("", "'Atlantis Meydanı' veride bulunamadı.", "Pendik'teki eczaneler")])
    asked = []
    gen = SqlGenerator(AnthropicBackend("sys", "m", client=client), max_attempts=3,
                       similar=lambda names: asked.append(names) or [])
    out = gen.ask("Atlantis meydanındaki eczaneler", _rows(lambda s: 0))
    assert out.sql is None and "'Atlantis Meydanı' veride bulunamadı" in out.explanation
    assert out.oneri is None and out.attempts == 2
    assert asked == [["Kadıköy İskelesi"]]
    feedback = client.calls[1]["messages"][-1]["content"][0]["content"]
    assert "No similar name in the data" in feedback and "leave oneri empty" in feedback


BENZER = [{"ad": "Taksim Meydanı", "tur": "yer", "ilce": "Beyoğlu", "benzerlik": 0.986},
          {"ad": "Taksim", "tur": "metro_istasyonu", "ilce": "Beyoğlu", "benzerlik": 0.892}]


def test_similar_names_are_fed_back_and_oneri_kept():
    expl = "'Taksim Meydnı' bulunamadı. Bunlardan birini mi demek istediniz: Taksim Meydanı, Taksim (metro)?"
    client = FakeClient([(YER_SQL.replace("Kadıköy İskelesi", "Taksim Meydnı"), "ilk"),
                         ("", expl, "Taksim Meydanı'ndaki eczaneler")])
    gen = SqlGenerator(AnthropicBackend("sys", "m", client=client), max_attempts=3, similar=lambda names: BENZER)
    out = gen.ask("Taksim meydnındaki eczaneler", _rows(lambda s: 0))
    assert out.sql is None and out.explanation == expl and out.oneri == "Taksim Meydanı'ndaki eczaneler"
    feedback = client.calls[1]["messages"][-1]["content"][0]["content"]
    assert "Searched names: 'Taksim Meydnı'" in feedback
    assert "1. Taksim Meydanı (yer, Beyoğlu) – 0.99" in feedback
    assert "2. Taksim (metro istasyonu, Beyoğlu) – 0.89" in feedback
    assert "Bunlardan birini mi demek istediniz" in feedback


def test_missing_claim_without_query_and_no_similar_name_returns_at_once():
    client = FakeClient([("", "'Atlantis Meydanı' veride bulunamadı.", "Pendik'teki eczaneler")])
    asked = []
    gen = SqlGenerator(AnthropicBackend("sys", "m", client=client), max_attempts=3,
                       similar=lambda names: asked.append(names) or [])
    out = gen.ask("Atlantis meydanındaki eczaneler", _rows(lambda s: 0))
    assert len(client.calls) == 1 and asked == [["Atlantis Meydanı"]]
    assert out.sql is None and out.oneri is None and out.attempts == 1


def test_missing_claim_without_query_gets_similar_names():
    expl = "'Taksim Meydnı' bulunamadı. Bunlardan birini mi demek istediniz: Taksim Meydanı, Taksim (metro)?"
    client = FakeClient([("", "'Taksim Meydnı' veride bulunamadı.", None),
                         ("", expl, "Taksim Meydanı'ndaki eczaneler")])
    gen = SqlGenerator(AnthropicBackend("sys", "m", client=client), max_attempts=3, similar=lambda names: BENZER)
    out = gen.ask("Taksim meydnındaki eczaneler", _rows(lambda s: 0))
    assert len(client.calls) == 2 and out.attempts == 2
    assert out.explanation == expl and out.oneri == "Taksim Meydanı'ndaki eczaneler"
    assert "1. Taksim Meydanı (yer, Beyoğlu)" in client.calls[1]["messages"][-1]["content"][0]["content"]


def test_unanswerable_without_place_claim_keeps_oneri():
    client = FakeClient([("", "Bu veriyle trafik sorulamaz.", "Kadıköy'deki eczaneler")])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client), similar=lambda n: []).ask("trafik?", _rows(lambda s: 0))
    assert out.oneri == "Kadıköy'deki eczaneler" and len(client.calls) == 1


def test_similar_lookup_failure_does_not_break_answer():
    def boom(names):
        raise RuntimeError("db kapalı")

    client = FakeClient([(YER_SQL, "ilk"), ("", "'Kadıköy İskelesi' veride bulunamadı.", "x")])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client), max_attempts=3, similar=boom).ask(
        "q", _rows(lambda s: 0))
    assert out.sql is None and out.oneri is None


@pytest.mark.parametrize("sql,expected", [
    (YER_SQL, ["Kadıköy İskelesi"]),
    ("SELECT 1 FROM poi r WHERE r.kategori = 'iskele' AND r.ad_norm IN (norm('Kadıköy'), norm('Kadıköy İskelesi'))",
     ["Kadıköy", "Kadıköy İskelesi"]),
    ("SELECT 1 FROM mahalleler m WHERE m.ad_norm LIKE '%' || norm('cafer') || '%' AND m.ilce_norm = norm('Kadıköy')",
     ["cafer"]),
    ("SELECT 1 FROM poi p WHERE p.ilce_norm = norm('Kadıköy') AND p.mahalle_norm = norm('Moda')", []),
    ("SELECT 1 FROM yerler y WHERE y.ad_norm = norm('O''Hara Meydanı')", ["O'Hara Meydanı"]),
])
def test_place_names(sql, expected):
    assert place_names(sql) == expected


def test_similar_places_on_real_db():
    from pathlib import Path
    db_path = Path(__file__).resolve().parents[1] / "data" / "istanbul.duckdb"
    if not db_path.exists():
        pytest.skip("data/istanbul.duckdb yok")
    from app.db import Database
    from app.llm import SIMILAR_MIN
    db = Database(str(db_path))
    try:
        assert db.similar_places(["Atlantis Meydanı"], min_sim=SIMILAR_MIN) == []
        top = db.similar_places(["Taksim Meydnı"], min_sim=SIMILAR_MIN)
        assert top[0]["ad"] == "Taksim Meydanı" and top[0]["tur"] == "yer" and len(top) <= 3
        assert all(c["benzerlik"] >= SIMILAR_MIN for c in top)
    finally:
        db.con.close()


def test_empty_feedback_happens_only_once():
    client = FakeClient([(YER_SQL, "ilk"), (ISKELE_SQL, "ikinci, yine boş")])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client), max_attempts=3).ask("q", _rows(lambda s: 0))
    assert len(client.calls) == 2 and out.sql == ISKELE_SQL and out.result["row_count"] == 0


def test_empty_result_without_place_reference_is_not_retried():
    sql = "SELECT p.ad, p.geom FROM poi p WHERE p.kategori = 'itfaiye' AND p.ilce_norm = norm('Adalar')"
    client = FakeClient([(sql, "Adalar'da itfaiye yok.")])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask("q", _rows(lambda s: 0))
    assert len(client.calls) == 1 and out.result["row_count"] == 0


def test_empty_feedback_counts_toward_max_attempts():
    # 1. hata, 2. boş (yer) → geri besleme son denemeyi kullanır; 3. de hata verirse boş sonuç döner
    client = FakeClient([("SELECT bozuk", ""), (YER_SQL, "boş"), ("SELECT bozuk2", "")])

    def execute(sql):
        if "bozuk" in sql:
            raise QueryError("hata")
        return sql, {"row_count": 0}

    out = SqlGenerator(AnthropicBackend("sys", "m", client=client), max_attempts=3).ask("q", execute)
    assert len(client.calls) == 3 and out.sql == YER_SQL and out.attempts == 3


def test_empty_on_last_attempt_is_returned_without_feedback():
    client = FakeClient([("SELECT bozuk", ""), (YER_SQL, "boş")])

    def execute(sql):
        if "bozuk" in sql:
            raise QueryError("hata")
        return sql, {"row_count": 0}

    out = SqlGenerator(AnthropicBackend("sys", "m", client=client), max_attempts=2).ask("q", execute)
    assert len(client.calls) == 2 and out.sql == YER_SQL


def test_openai_compat_feedback_is_a_tool_message():
    from app.llm import OpenAICompatBackend
    b = OpenAICompatBackend("sys", "m", "k", "http://x")
    state = []
    b.add_feedback(state, ({"role": "assistant", "content": None}, "c1"), "Sorgu 0 satır döndü")
    assert state[-1] == {"role": "tool", "tool_call_id": "c1", "content": "Sorgu 0 satır döndü"}
    b.add_feedback(state, ({"role": "assistant", "content": "{}"}, None), "metin")
    assert state[-1] == {"role": "user", "content": "metin"}


def test_prompt_requires_poi_kategori_in_every_poi_example():
    import re
    from app.llm import SYSTEM_TEMPLATE
    assert "MUST include its category: SELECT p.kategori" in SYSTEM_TEMPLATE
    examples = SYSTEM_TEMPLATE.split("EXAMPLES", 1)[1]
    # sonucu poi'den gelen her örnek sorgu (FROM poi <alias> dış sorguda) <alias>.kategori seçer
    checked = 0
    for m in re.finditer(r"SELECT ((?:(?!FROM|SELECT).)*?)\bFROM poi (\w+)", examples, re.S):
        select, alias = m.group(1), m.group(2)
        if not re.search(rf"\b{alias}\.geom\b", select):   # EXISTS (SELECT 1 ...) / sayı döndüren alt sorgu: sonuç satırı değil
            continue
        checked += 1
        assert f"{alias}.kategori" in select, select
    assert checked >= 6


def test_prompt_place_lookup_rules():
    from app.llm import SYSTEM_TEMPLATE, build_system_prompt
    assert "only when the question names ONE specific place" in SYSTEM_TEMPLATE
    assert "Do not look such a place up by name in SQL" in SYSTEM_TEMPLATE
    # ulaşım sözcüğü → kategori listesi yok (kategori sorularına karışıyordu: "tramvay" → tramvay + füniküler)
    place = SYSTEM_TEMPLATE.split("PLACE LOOKUP", 1)[1].split("SPARSE REFERENCE DATA", 1)[0]
    assert "funikuler" not in place and "tramvay_duragi" not in place
    prompt = build_system_prompt("")
    assert "referans_yer = {ad, tur, ilce}" in prompt  # format() kaçışları doğru
    examples = prompt.split("EXAMPLES", 1)[1]
    # örneklerde referans yer adla aranmaz
    assert "y.ad_norm" not in examples and "r.ad_norm" not in examples


def test_prompt_has_no_ratings_rule_without_eval_questions():
    from pathlib import Path

    import yaml

    from app.llm import SYSTEM_TEMPLATE
    assert "NO ratings, reviews, stars, likes, popularity" in SYSTEM_TEMPLATE
    assert "describe NEIGHBOURHOODS (mahalleler) only" in SYSTEM_TEMPLATE
    # genel kural: eval'in cevaplanamaz soruları ve kontrol setinin hiçbir sorusu prompt'a örnek olarak girmez
    root = Path(__file__).resolve().parents[1] / "eval"
    for f in ("sorular.yaml", "kontrol.yaml"):
        if (root / f).exists():
            for s in yaml.safe_load((root / f).read_text(encoding="utf-8")):
                if f == "kontrol.yaml" or s.get("beklenen") == "cevaplanamaz":
                    assert s["soru"] not in SYSTEM_TEMPLATE, s["soru"]
                    assert s["soru"].split()[0] + " " + s["soru"].split()[1] not in SYSTEM_TEMPLATE, s["soru"]


# ---------------- referans_yer: sunucu tarafında yer çözümleme ----------------
TURYOL = {"referans_yer": {"ad": "Turyol İskelesi", "tur": "iskele", "ilce": "Beyoğlu"}}
REF = {"id": 9721, "tablo": "poi", "ad": "Turyol İskelesi", "ad_veri": "Turyol İskelesi", "tur": "iskele",
       "ilce": "Beyoğlu"}
ID_SQL = ("SELECT p.ad, p.kategori, p.geom FROM poi p WHERE p.kategori = 'restoran' AND EXISTS (SELECT 1 FROM poi r "
          "WHERE r.id = 9721 AND ST_DWithin(p.geom_m, r.geom_m, 300))")
Q300 = "Turyol iskelesine 300 m içindeki restoranlar"
LIKE_SQL = ("SELECT p.ad, p.kategori, p.geom FROM poi p WHERE p.kategori = 'restoran' AND EXISTS (SELECT 1 FROM poi r "
            "WHERE r.kategori = 'iskele' AND r.ad_norm LIKE '%turyol%' AND ST_DWithin(p.geom_m, r.geom_m, 300))")


def test_reference_place_is_resolved_and_fed_back_without_using_an_attempt():
    client = FakeClient([("", "yer", TURYOL), (ID_SQL, "Beyoğlu'ndaki Turyol İskelesi çevresi")])
    asked = []
    gen = SqlGenerator(AnthropicBackend("sys", "m", client=client), max_attempts=3,
                       resolve_place=lambda ref, soru: asked.append((ref, soru)) or REF)
    out = gen.ask("Beyoğlu'ndaki Turyol iskelesine 300 m içindeki restoranlar", _rows(lambda s: 3))
    assert out.sql == ID_SQL and out.attempts == 1 and len(client.calls) == 2
    assert asked == [({"ad": "Turyol İskelesi", "tur": "iskele", "ilce": "Beyoğlu"},
                      "Beyoğlu'ndaki Turyol iskelesine 300 m içindeki restoranlar")]
    fb = client.calls[1]["messages"][-1]["content"][0]["content"]
    assert fb.startswith("Referans: poi.id=9721, Turyol İskelesi (iskele), Beyoğlu")
    assert "r.id = 9721" in fb


def test_reference_place_needs_input_is_returned_to_user():
    from app.errors import AnalysisNeedsInput

    def belirsiz(ref, soru):
        raise AnalysisNeedsInput("x", "'Turyol İskelesi' adında birden çok yer var: ... Hangisine bakayım?",
                                 "Beyoğlu ilçesindeki Turyol iskelesi çevresindeki kafeler", "Hangi yer?")

    client = FakeClient([("", "yer", TURYOL)])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client), resolve_place=belirsiz).ask(
        "Turyol iskelesi çevresindeki kafeler", _rows(lambda s: 1))
    assert len(client.calls) == 1 and out.sql is None and "Hangisine" in out.explanation
    assert out.oneri.startswith("Beyoğlu ilçesindeki") and out.baslik == "Hangi yer?"


def test_like_reference_is_bounced_once():
    client = FakeClient([(LIKE_SQL, "ilk"), ("", "yer", TURYOL), (ID_SQL, "id ile")])
    gen = SqlGenerator(AnthropicBackend("sys", "m", client=client), max_attempts=3,
                       resolve_place=lambda ref, soru: REF)
    out = gen.ask(Q300, _rows(lambda s: 2))
    assert out.sql == ID_SQL and len(client.calls) == 3 and out.attempts == 1
    msgs = client.calls[-1]["messages"]  # [soru, model, LIKE uyarısı, model, referans]
    assert "(ad_norm LIKE)" in msgs[2]["content"][0]["content"] and msgs[4]["content"][0]["content"].startswith("Referans:")
    assert "referans yer adla arandı (LIKE)" in out.errors


def test_like_warning_only_once_then_query_runs():
    client = FakeClient([(LIKE_SQL, "ilk"), (LIKE_SQL, "yine LIKE")])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask("q", _rows(lambda s: 2))
    assert out.sql == LIKE_SQL and len(client.calls) == 2


def test_resolved_reference_without_id_is_bounced_once():
    client = FakeClient([("", "yer", TURYOL), (LIKE_SQL.replace("LIKE '%turyol%'", "= norm('Turyol')"), "adla"),
                         (ID_SQL, "id")])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client), resolve_place=lambda r, s: REF).ask(
        Q300, _rows(lambda s: 2))
    assert out.sql == ID_SQL and len(client.calls) == 3
    fb = client.calls[2]["messages"][-1]["content"][0]["content"]
    assert fb.startswith("The SQL does not use the resolved reference id.")


def test_resolved_reference_empty_result_is_not_fed_back():
    client = FakeClient([("", "yer", TURYOL), (ID_SQL, "yakında restoran yok")])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client), resolve_place=lambda r, s: REF).ask(
        Q300, _rows(lambda s: 0))
    assert len(client.calls) == 2 and out.result["row_count"] == 0


def test_resolver_returning_none_keeps_model_sql():
    sql = "SELECT p.ad, p.kategori, p.geom FROM poi p WHERE p.ilce_norm = norm('Kadıköy')"
    client = FakeClient([(sql, "ilçe", {"referans_yer": {"ad": "Kadıköy", "tur": "yer"}})])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client), resolve_place=lambda r, s: None).ask(
        "q", _rows(lambda s: 4))
    assert out.sql == sql and len(client.calls) == 1


def test_exact_name_lookup_is_bounced_when_server_can_resolve():
    sql = YER_SQL.replace("Kadıköy İskelesi", "Moda")
    client = FakeClient([(sql, "adla"), ("", "yer", {"referans_yer": {"ad": "Moda", "tur": "yer"}}), (ID_SQL, "id")])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client), resolve_place=lambda r, s: REF).ask(
        "Moda'ya 300 m içindeki eczaneler", _rows(lambda s: 2))
    assert out.sql == ID_SQL and len(client.calls) == 3
    assert "(ad_norm =)" in client.calls[-1]["messages"][2]["content"][0]["content"]
    assert "referans yer adla arandı (=)" in out.errors
    # çözümleyici yoksa = / IN geri gönderilmez (yerine sunulacak bir şey yok)
    client = FakeClient([(sql, "adla")])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask("q", _rows(lambda s: 2))
    assert out.sql == sql and len(client.calls) == 1


@pytest.mark.parametrize("q,words", [
    ("En çok yorum alan kafe", ["yorum"]),
    ("En beğenilen restoran", ["begen"]),
    ("Moda'nın en popüler kafeleri", ["populer"]),
    ("Şişli'de en ucuz market", ["ucuz"]),
    ("Kadıköy'deki kafelerde kahve fiyatları ne kadar?", ["fiyat"]),
    ("Bağdat Caddesi'ndeki eczaneler saat kaçta açılıyor?", ["kacta acil"]),
    ("Taksim'deki eczaneler şu an açık mı", ["acik mi"]),
    ("Beşiktaş'ta en kalabalık kafe", ["kalabalik"]),
    ("Beşiktaş'ın en kalabalık 3 mahallesi", []),      # nüfus: veride var
    ("Sultangazi'de eczane açığı olan yerler", []),
    ("Erişim skoru en düşük 5 mahalle", []),
    ("En çok restoranı olan 5 mahalle", []),
])
def test_asks_missing_measure(q, words):
    from app.llm import asks_missing_measure
    assert asks_missing_measure(q) == words


def test_missing_measure_is_bounced_once_then_model_decides():
    client = FakeClient([("SELECT p.ad, p.kategori, p.geom FROM poi p WHERE p.kategori = 'market'", "liste"),
                         ("", "Veride fiyat yok.", "Şişli'deki marketler")])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask("Şişli'de en ucuz market", _rows(lambda s: 9))
    assert out.sql is None and out.oneri == "Şişli'deki marketler" and out.attempts == 1
    fb = client.calls[1]["messages"][-1]["content"][0]["content"]
    assert fb.startswith("The question mentions 'ucuz'.") and "sql = \"\"" in fb
    # model ısrar ederse (ör. veride olan bir şey soruluyorsa) ikinci cevap geçerli
    sql = "SELECT 1 AS x"
    client = FakeClient([(sql, "a"), (sql, "b")])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask("en popüler", _rows(lambda s: 1))
    assert out.sql == sql and len(client.calls) == 2


def test_missing_measure_bounces_analysis_too():
    calls = []
    client = FakeClient([("", "analiz", {"analiz": {"tur": "hizmet_acigi", "kategori": "kafe"}}),
                         ("", "Veride yorum yok.")])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask(
        "En çok yorum alan kafe", _rows(lambda s: 1), analyze=lambda a: calls.append(a) or ({}, {}))
    assert calls == [] and out.sql is None and out.analiz is None and len(client.calls) == 2


@pytest.mark.parametrize("sql,expected", [
    (LIKE_SQL, True),
    ("SELECT 1 FROM yerler y WHERE y.ad_norm LIKE '%moda%'", True),
    ("SELECT 1 FROM poi p WHERE p.kategori = 'kafe' AND p.ad ILIKE '%moda%'", False),
    ("SELECT 1 FROM mahalleler m WHERE m.ad_norm LIKE '%' || norm('cafer') || '%'", False),
    ("SELECT 1 FROM poi p WHERE p.mahalle_norm LIKE '%moda%'", False),
    (YER_SQL, False),
])
def test_like_reference(sql, expected):
    from app.llm import like_reference
    assert like_reference(sql) is expected


@pytest.mark.parametrize("sql,expected", [
    (YER_SQL, "="),
    (ISKELE_SQL, "IN"),
    (LIKE_SQL, "LIKE"),
    (ID_SQL, None),
    ("SELECT * FROM mahalle_karnesi k WHERE k.ad_norm = norm('Caferağa')", None),
    ("SELECT m.ad FROM mahalleler m WHERE m.ad_norm = norm('Caferağa')", None),
    ("SELECT p.ad FROM poi p WHERE p.kategori = 'kafe' AND p.ad_norm = norm('Moda Kafe')", None),
    ("SELECT a.ad FROM yerler a JOIN yerler b ON a.ad_norm = b.ad_norm", None),
])
def test_name_reference(sql, expected):
    from app.llm import name_reference
    assert name_reference(sql) == expected


def test_uses_ref_id():
    from app.llm import uses_ref_id
    assert uses_ref_id(ID_SQL, 9721) and uses_ref_id("... WHERE 9721 = r.id", 9721)
    assert uses_ref_id("... WHERE r.id IN (12, 9721)", 9721)
    assert not uses_ref_id(ID_SQL, 972) and not uses_ref_id("... r.mahalle_id = 9721", 9721)


def test_tool_schema_has_referans_yer():
    from app.llm import PLACE_TYPES, TOOL
    ry = TOOL["input_schema"]["properties"]["referans_yer"]
    assert ry["properties"]["tur"]["enum"] == PLACE_TYPES and ry["required"] == ["ad", "tur"]
    assert "referans_yer" not in TOOL["input_schema"]["required"]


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


# ---------------- metro kapsamı, mesafesiz referans yarıçapı, kısa liste sorusu ----------------
METRO_SQL = ("SELECT p.ad, p.kategori, p.geom FROM poi p WHERE p.kategori = 'park' AND EXISTS (SELECT 1 FROM poi m "
             "WHERE m.kategori = 'metro_istasyonu' AND ST_DWithin(p.geom_m, m.geom_m, 300))")
GENIS_SQL = METRO_SQL.replace("m.kategori = 'metro_istasyonu'",
                              "m.kategori IN ('metro_istasyonu', 'metrobus_duragi', 'tren_istasyonu')")


TRAM_SQL = METRO_SQL.replace("m.kategori = 'metro_istasyonu'", "(m.kategori = 'tramvay_duragi' OR m.kategori = "
                                                                "'metro_istasyonu')")
YALNIZ_TRAM = METRO_SQL.replace("'metro_istasyonu'", "'tramvay_duragi'")


@pytest.mark.parametrize("q,sql,expected", [
    ("Sarıyer'de metroya 200 m'den yakın okullar", GENIS_SQL, (["metro_istasyonu"], ["metrobus_duragi", "tren_istasyonu"])),
    ("Sarıyer'de metro istasyonuna yakın okullar", GENIS_SQL, (["metro_istasyonu"], ["metrobus_duragi", "tren_istasyonu"])),
    ("Sarıyer'de metroya 200 m'den yakın okullar", METRO_SQL, None),
    ("Beyoğlu'nda tramvay durağına yakın kafeler", TRAM_SQL, (["tramvay_duragi"], ["metro_istasyonu"])),
    ("Beyoğlu'nda tramvay durağına yakın kafeler", YALNIZ_TRAM, None),
    ("Şişli'de metrobüse yakın okullar", GENIS_SQL, (["metrobus_duragi"], ["metro_istasyonu", "tren_istasyonu"])),
    ("Pendik'te Marmaray'a yakın parklar", GENIS_SQL, (["tren_istasyonu"], ["metro_istasyonu", "metrobus_duragi"])),
    ("vapur iskelesine yakın kafeler", GENIS_SQL, (["iskele"], ["metro_istasyonu", "metrobus_duragi", "tren_istasyonu"])),
    ("metro ya da metrobüse yakın okullar", GENIS_SQL, (["metro_istasyonu", "metrobus_duragi"], ["tren_istasyonu"])),
    ("metro, metrobüs ya da trene yakın okullar", GENIS_SQL, None),   # hepsinin adı geçiyor
    ("Taksim'e yakın metro ve tramvay durakları",
     "SELECT * FROM poi WHERE kategori IN ('metro_istasyonu', 'tramvay_duragi', 'funikuler')",
     (["metro_istasyonu", "tramvay_duragi"], ["funikuler"])),
    ("raylı sisteme yakın okullar", GENIS_SQL, None),                 # genel ifade
    ("toplu taşıma ve metro durakları", GENIS_SQL, None),
    ("Kadıköy İskelesi'ne 1 km içindeki duraklar", GENIS_SQL, None),  # tür yer adında, istenen genel "duraklar"
    ("Sarıyer'deki okullar", GENIS_SQL, None),                        # tür yok
    ("metroya yakın parklar", METRO_SQL.replace("ST_DWithin", "'rayli_m' = m.kategori AND ST_DWithin"),
     (["metro_istasyonu"], ["rayli_m"])),
])
def test_transport_scope_issue(q, sql, expected):
    from app.llm import transport_scope_issue
    assert transport_scope_issue(q, sql) == expected


def test_transport_scope_is_bounced_once_then_model_decides():
    client = FakeClient([(TRAM_SQL, "geniş"), (YALNIZ_TRAM, "yalnız tramvay")])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask(
        "Fatih'te tramvay durağına 200 m'den yakın parklar", _rows(lambda s: 4))
    assert out.sql == YALNIZ_TRAM and out.attempts == 1 and len(client.calls) == 2
    fb = client.calls[1]["messages"][-1]["content"][0]["content"]
    assert fb.startswith("The question names the kind of transport") and "kategori = 'tramvay_duragi'" in fb
    assert "also uses 'metro_istasyonu'" in fb
    client = FakeClient([(GENIS_SQL, "a"), (GENIS_SQL, "ısrar")])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask("metroya yakın parklar", _rows(lambda s: 4))
    assert out.sql == GENIS_SQL and len(client.calls) == 2


@pytest.mark.parametrize("sql,expected", [
    (ID_SQL, [300.0]),
    (METRO_SQL + " AND ST_DWithin(p.geom_m, x.geom_m, 1e3)", [300.0, 1000.0]),
    ("SELECT 1 AS x", []),
    ("SELECT ((", []),
])
def test_dwithin_radii(sql, expected):
    from app.llm import dwithin_radii
    assert sorted(dwithin_radii(sql)) == expected


@pytest.mark.parametrize("q,expected", [
    ("Turyol iskelesi çevresindeki restoranlar", [300.0]),
    ("Turyol iskelesine 300 m içindeki restoranlar", []),
    ("Turyol iskelesine 300m içindeki restoranlar", []),
    ("Turyol iskelesine 1,5 km mesafedeki restoranlar", []),
    ("Turyol iskelesine 300 metreden yakın restoranlar", []),
])
def test_default_radius_issue(q, expected):
    from app.llm import default_radius_issue
    assert default_radius_issue(q, ID_SQL) == expected
    assert default_radius_issue(q, ID_SQL.replace(", 300))", ", 500))")) == []


def test_default_radius_is_bounced_once_with_resolved_reference():
    sql500 = ID_SQL.replace(", 300))", ", 500))")
    client = FakeClient([("", "yer", TURYOL), (ID_SQL, "300 m"), (sql500, "500 m")])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client), resolve_place=lambda r, s: REF).ask(
        "Turyol iskelesi civarındaki restoranlar", _rows(lambda s: 5))
    assert out.sql == sql500 and out.attempts == 1 and len(client.calls) == 3
    fb = client.calls[2]["messages"][-1]["content"][0]["content"]
    assert fb.startswith("The question gives no distance") and "uses 300 m" in fb
    # referans çözülmediyse (ör. ilçe süzgeci) ya da konum varsa yarıçap kontrolü yok
    client = FakeClient([(ID_SQL, "a")])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask("q", _rows(lambda s: 5))
    assert len(client.calls) == 1
    client = FakeClient([("", "yer", TURYOL), (ID_SQL, "a")])
    SqlGenerator(AnthropicBackend("sys", "m", client=client), resolve_place=lambda r, s: REF).ask(
        "Turyol iskelesi civarındaki restoranlar", _rows(lambda s: 5), konum=KONUM)
    assert len(client.calls) == 2


@pytest.mark.parametrize("q,expected", [
    ("besiktas metro", True),
    ("maltepe market", True),
    ("Beykoz parkları", True),
    ("Esenyurt park açığı", False),
    ("kafe sıcak noktaları", False),
    ("eczane nereye açılır", False),
    ("Kadıköy'de eczane eksik mi", False),
    ("Kadıköy'de yeni eczane nereye açılmalı", False),
    ("Beşiktaş'taki metro istasyonları ve okullar", False),   # uzun soru: kontrol yok
    ("", False),
])
def test_short_list_question(q, expected):
    from app.llm import short_list_question
    assert short_list_question(q) is expected


def test_short_list_question_analysis_is_bounced_once():
    sql = "SELECT p.ad, p.kategori, p.geom FROM poi p WHERE p.kategori = 'metro_istasyonu'"
    calls = []
    analiz = {"analiz": {"tur": "hizmet_acigi", "kategori": "metro_istasyonu", "ilce": "Beşiktaş"}}
    client = FakeClient([("", "analiz", analiz), (sql, "liste")])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask(
        "sariyer metro", _rows(lambda s: 5), analyze=lambda a: calls.append(a) or ({}, {}))
    assert out.sql == sql and calls == [] and out.attempts == 1
    assert client.calls[1]["messages"][-1]["content"][0]["content"].startswith("The question is a short")
    # ısrar ederse analiz çalışır; geçmişli kısa takip sorusu ("olur") geri gönderilmez
    client = FakeClient([("", "a", analiz), ("", "ısrar", analiz)])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask(
        "sariyer metro", _rows(lambda s: 5), analyze=lambda a: calls.append(a) or (a, {"ok": 1}))
    assert len(calls) == 1 and out.analiz is not None and len(client.calls) == 2
    client = FakeClient([("", "a", analiz)])
    SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask(
        "olur", _rows(lambda s: 5), KAFE_GECMIS, analyze=lambda a: (a, {"ok": 1}))
    assert len(client.calls) == 1


def test_prompt_metro_and_short_query_rules():
    from app.llm import SYSTEM_TEMPLATE
    assert "A transport word in the question selects only its own category" in SYSTEM_TEMPLATE
    rule = SYSTEM_TEMPLATE.split("A transport word", 1)[1].split("\n- ", 1)[0]
    assert "tramvay" not in rule.lower() and "metrob" not in rule.lower()   # türler yan yana sayılmaz
    assert "It is not an analysis" in SYSTEM_TEMPLATE
    assert "always\n  500 (not 600 or 1000)" in SYSTEM_TEMPLATE


@pytest.mark.parametrize("q,expected", [
    ("Zümrütkent Meydanı'ndaki kafeler", True),     # ek ("'ndaki") ayrı sözcük sayılmaz
    ("Moda'daki restoranlar", True),
    ("Beşiktaş’taki metro istasyonları", True),       # tipografik kesme işareti
    ("Kadıköy'deki eczaneler ve okullar", False),
])
def test_short_list_ignores_suffix_after_apostrophe(q, expected):
    from app.llm import short_list_question
    assert short_list_question(q) is expected


@pytest.mark.parametrize("q,expected", [
    ("Kadıköy'de yeni eczane nereye açılmalı", True),
    ("Ümraniye'de yeni eczane açmak için en uygun yer neresi?", True),
    ("Bahçelievler'de market açacağım, nereyi önerirsin?", True),
    ("Bebek civarında kafe açmak istiyorum, en iyi konum neresi?", True),
    ("Ataşehir'de kreş açmak için uygun yerler", True),
    ("Kadıköy iskelede en iyi nereye eczane açabilirim", True),
    ("Moda civarında market açmak", True),
    ("Kadıköy'de yeni eczane", True),
    ("Zümrütkent Meydanı'ndaki kafeler", False),
    ("Moda civarındaki marketler", False),
    ("Kadıköy'deki eczaneler", False),
])
def test_asks_site_selection(q, expected):
    from app.llm import asks_site_selection
    assert asks_site_selection(q) is expected


def test_site_selection_without_site_words_is_bounced_once():
    yer = {"analiz": {"tur": "yer_secimi", "kategori": "kafe", "merkez": "Zümrütkent Meydanı"}}
    calls = []
    client = FakeClient([("", "analiz", yer), ("", "'Zümrütkent Meydanı' veride bulunamadı.")])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask(
        "Zümrütkent Meydanı civarındaki kafeler ve barlar", _rows(lambda s: 0),
        analyze=lambda a: calls.append(a) or ({}, {}))
    assert calls == [] and out.sql is None and out.attempts == 1 and len(client.calls) == 2
    fb = client.calls[1]["messages"][-1]["content"][0]["content"]
    assert fb.startswith("The question does not ask where to open something")
    assert "yer seçimi sözcüğü olmadan yer seçimi analizi" in out.errors
    # ısrar ederse analiz çalışır
    client = FakeClient([("", "a", yer), ("", "ısrar", yer)])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask(
        "Zümrütkent Meydanı civarındaki kafeler ve barlar", _rows(lambda s: 0),
        analyze=lambda a: calls.append(a) or (a, {"ok": 1}))
    assert len(calls) == 1 and out.analiz is not None


def test_short_list_bounce_is_not_repeated_by_site_selection_check():
    yer = {"analiz": {"tur": "yer_secimi", "kategori": "kafe", "merkez": "Zümrütkent Meydanı"}}
    client = FakeClient([("", "a", yer), ("", "ısrar", yer)])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask(
        "Zümrütkent Meydanı'ndaki kafeler", _rows(lambda s: 0), analyze=lambda a: (a, {"ok": 1}))
    assert len(client.calls) == 2 and out.analiz is not None
    assert client.calls[1]["messages"][-1]["content"][0]["content"].startswith("The question is a short")


def test_site_selection_with_site_words_runs_directly():
    yer = {"analiz": {"tur": "yer_secimi", "kategori": "eczane", "ilce": "Kadıköy"}}
    client = FakeClient([("", "a", yer)])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask(
        "Kadıköy'de yeni eczane nereye açılmalı", _rows(lambda s: 0), analyze=lambda a: (a, {"ok": 1}))
    assert len(client.calls) == 1 and out.analiz is not None
