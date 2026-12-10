"""Yer seçimi sohbet entegrasyonu: model SQL yerine analiz alanını doldurur, sunucu analizi çalıştırır.
İki backend (Anthropic, OpenAI uyumlu / Gemini) gerçek API çağırmadan."""
import json
from types import SimpleNamespace

import httpx
from fastapi.testclient import TestClient

from app import main
from app.errors import AnalysisError
from app.llm import TOOL, AnthropicBackend, OpenAICompatBackend, SqlGenerator
from app.site_selection import KATEGORILER

ANALIZ = {"tur": "yer_secimi", "kategori": "eczane", "ilce": "Kadıköy"}
SONUC = {"columns": ["sira"], "rows": [{"sira": 1}], "row_count": 1, "truncated": False, "geojson": None}


class FakeAnthropic:
    def __init__(self, inputs):
        self.inputs = list(inputs)
        self.calls = []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kw):
        self.calls.append(kw)
        block = SimpleNamespace(type="tool_use", id=f"t{len(self.calls)}", input=self.inputs.pop(0))
        return SimpleNamespace(content=[block])


def _no_sql(sql):
    raise AssertionError(f"SQL çalıştırılmamalıydı: {sql}")


def _analyze_ok(seen):
    def analyze(a):
        seen.append(a)
        if a["ilce"] == "Atlantis":
            raise AnalysisError("İlçe bulunamadı: Atlantis")
        return {"tur": "yer_secimi", "kategori": a["kategori"], "ilce": a["ilce"]}, SONUC
    return analyze


def test_system_prompt_formats_and_mentions_analysis():
    from app.llm import build_system_prompt
    p = build_system_prompt("TABLO")
    assert "TABLO" in p and '{"tur": "yer_secimi"' in p and "SITE SELECTION" in p


def test_schema_has_analiz_with_categories():
    a = TOOL["input_schema"]["properties"]["analiz"]
    assert a["properties"]["kategori"]["enum"] == list(KATEGORILER)
    assert a["properties"]["tur"]["enum"] == ["yer_secimi"]
    assert "analiz" not in TOOL["input_schema"]["required"]


def test_anthropic_analysis_instead_of_sql():
    seen = []
    client = FakeAnthropic([{"sql": "", "explanation": "Hücreleri puanladım.", "baslik": "Kadıköy'de yeni eczane",
                             "analiz": ANALIZ}])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask(
        "Kadıköy'de yeni eczane nereye açılmalı", _no_sql, analyze=_analyze_ok(seen))
    assert seen == [ANALIZ]
    assert out.sql is None and out.result is SONUC and out.attempts == 1
    assert out.analiz == ANALIZ and out.baslik == "Kadıköy'de yeni eczane"
    assert "analiz" in client.calls[0]["tools"][0]["input_schema"]["properties"]


def test_anthropic_bad_district_is_fed_back():
    seen = []
    client = FakeAnthropic([
        {"sql": "", "explanation": "x", "analiz": {**ANALIZ, "ilce": "Atlantis"}},
        {"sql": "", "explanation": "y", "analiz": ANALIZ},
    ])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client), max_attempts=3).ask(
        "Atlantis'te eczane nereye açılmalı", _no_sql, analyze=_analyze_ok(seen))
    assert [a["ilce"] for a in seen] == ["Atlantis", "Kadıköy"] and out.attempts == 2
    feedback = client.calls[1]["messages"][-1]["content"][0]
    assert feedback["type"] == "tool_result" and "Atlantis" in feedback["content"]


def test_anthropic_empty_analiz_falls_back_to_sql():
    client = FakeAnthropic([{"sql": "SELECT 1 AS x", "explanation": "ok", "analiz": {"tur": "", "kategori": "",
                                                                                     "ilce": ""}}])
    out = SqlGenerator(AnthropicBackend("sys", "m", client=client)).ask(
        "Kadıköy'deki eczaneler", lambda s: (s, {"row_count": 1}), analyze=_analyze_ok([]))
    assert out.sql == "SELECT 1 AS x" and out.analiz is None


def _gemini(args_list, seen):
    def handler(request: httpx.Request):
        seen.append(json.loads(request.content))
        args = args_list.pop(0)
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": None,
            "tool_calls": [{"id": f"c{len(seen)}", "type": "function",
                            "function": {"name": "submit_query", "arguments": json.dumps(args)}}]}}]})
    return OpenAICompatBackend("sys", "gemini-test", "KEY", "https://x.test/v1beta/openai", "low",
                               transport=httpx.MockTransport(handler), retries_per_model=0)


def test_gemini_analysis_instead_of_sql():
    seen_http, seen = [], []
    be = _gemini([{"sql": "", "explanation": "Puanladım.", "analiz": {**ANALIZ, "kategori": "market",
                                                                      "ilce": "Esenyurt"}}], seen_http)
    out = SqlGenerator(be).ask("Esenyurt'ta market açmak için en uygun yerler", _no_sql, analyze=_analyze_ok(seen))
    assert out.analiz == {"tur": "yer_secimi", "kategori": "market", "ilce": "Esenyurt"} and out.sql is None
    props = seen_http[0]["tools"][0]["function"]["parameters"]["properties"]
    assert props["analiz"]["properties"]["kategori"]["enum"] == list(KATEGORILER)


def test_gemini_analiz_as_json_string_and_feedback():
    seen_http, seen = [], []
    be = _gemini([{"sql": "", "explanation": "x", "analiz": json.dumps({**ANALIZ, "ilce": "Atlantis"})},
                  {"sql": "", "explanation": "y", "analiz": json.dumps(ANALIZ)}], seen_http)
    out = SqlGenerator(be).ask("Atlantis'te eczane", _no_sql, analyze=_analyze_ok(seen))
    assert out.analiz["ilce"] == "Kadıköy" and out.attempts == 2
    last = seen_http[1]["messages"][-1]
    assert last["role"] == "tool" and "Atlantis" in last["content"]


def test_soru_uyumu():
    from app.site_selection import katla, soru_uyumu
    assert katla("KADIKÖY'de İŞ") == "kadikoy'de is"
    assert soru_uyumu("eczane", "Kadıköy", "Kadıköy'de yeni eczane nereye açılmalı") is None
    assert soru_uyumu("kafe", "Beşiktaş", "BEŞİKTAŞ'ta kahveci açacağım") is None
    assert soru_uyumu("anaokulu", "Üsküdar", "Üsküdar'da kreş için yer") is None
    assert soru_uyumu("eczane", "Kadıköy", "İstanbul'da eczane nereye açılmalı")[0] == "ilce"
    assert soru_uyumu("eczane", "", "İstanbul'da eczane nereye açılmalı")[0] == "ilce"
    kod, mesaj = soru_uyumu("eczane", "Kadıköy", "Kadıköy'de sinema nereye açılmalı")
    assert kod == "kategori" and "did not ask about 'eczane'" in mesaj
    assert soru_uyumu("eczane", "", "İstanbul'da sinema")[0] == "kategori"  # önce kategori


def test_bulunma_eki():
    from app.site_selection import bulunma_eki
    assert [bulunma_eki(x) for x in ("Kadıköy", "Beşiktaş", "Esenyurt", "Fatih", "Şile", "Sarıyer", "Kartal",
                                     "Sultanbeyli", "Avcılar", "Silivri")] == [
        "Kadıköy'de", "Beşiktaş'ta", "Esenyurt'ta", "Fatih'te", "Şile'de", "Sarıyer'de", "Kartal'da",
        "Sultanbeyli'de", "Avcılar'da", "Silivri'de"]


def test_api_ask_unsupported_category_is_answered_by_server(monkeypatch):
    monkeypatch.setattr(main, "yer_secimi_calistir", lambda *a, **k: (_ for _ in ()).throw(AssertionError("çalışmamalı")))
    client = FakeAnthropic([{"sql": "", "explanation": "x", "analiz": {**ANALIZ, "ilce": "Beşiktaş"}}])
    monkeypatch.setitem(main.state, "db", SimpleNamespace())
    monkeypatch.setitem(main.state, "gen", SqlGenerator(AnthropicBackend("sys", "m", client=client)))
    monkeypatch.setitem(main.state, "cache", None)
    main.limiter.hits.clear()
    d = TestClient(main.app).post("/api/ask", json={"soru": "Beşiktaş'ta sinema nereye açılmalı"}).json()
    assert d["sql"] is None and "analiz" not in d and len(client.calls) == 1
    assert "yalnızca şu türler" in d["aciklama"] and "eczane" in d["aciklama"]
    assert d["oneri"] == "Beşiktaş'ta yeni kafe nereye açılmalı?"


# ---------------- /api/ask: cevap biçimi ----------------
def test_api_ask_returns_analysis(monkeypatch):
    res = {"tur": "yer_secimi", "kategori": "eczane", "kategori_ad": "eczane", "ilce": "Kadıköy",
           "agirlik": {"talep": 0.4, "rekabet": 0.4, "erisim": 0.2}, "adaylar": [{"sira": 1}],
           "hucreler": {"type": "FeatureCollection", "features": []}, "mevcut": {"type": "FeatureCollection",
                                                                                   "features": []},
           "sonuc": SONUC}
    calls = []

    def fake(kategori, ilce, n=10, agirlik=None, **kw):
        calls.append((kategori, ilce))
        return res

    monkeypatch.setattr(main, "yer_secimi_calistir", fake)
    client = FakeAnthropic([{"sql": "", "explanation": "Hücreleri puanladım.", "baslik": "Yeni eczane",
                             "analiz": ANALIZ}])
    monkeypatch.setitem(main.state, "db", SimpleNamespace())
    monkeypatch.setitem(main.state, "gen", SqlGenerator(AnthropicBackend("sys", "m", client=client)))
    monkeypatch.setitem(main.state, "cache", None)
    main.limiter.hits.clear()
    r = TestClient(main.app).post("/api/ask", json={"soru": "Kadıköy'de yeni eczane nereye açılmalı"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert calls == [("eczane", "Kadıköy")]
    assert d["sql"] is None and d["sonuc"] == SONUC and d["baslik"] == "Yeni eczane"
    assert d["analiz"]["kategori"] == "eczane" and "sonuc" not in d["analiz"] and "hucreler" in d["analiz"]


def test_api_ask_rejects_invented_district(monkeypatch):
    """İlçe soruda yoksa analiz çalışmaz ve model yeniden denenmez: sunucu hangi ilçe olduğunu sorar."""
    monkeypatch.setattr(main, "yer_secimi_calistir", lambda *a, **k: (_ for _ in ()).throw(AssertionError("çalışmamalı")))
    for ilce in ("Kadıköy", ""):  # uydurulan ilçe ya da boş ilçe
        client = FakeAnthropic([{"sql": "", "explanation": "x", "analiz": {**ANALIZ, "ilce": ilce}}])
        monkeypatch.setitem(main.state, "db", SimpleNamespace())
        monkeypatch.setitem(main.state, "gen", SqlGenerator(AnthropicBackend("sys", "m", client=client)))
        monkeypatch.setitem(main.state, "cache", None)
        main.limiter.hits.clear()
        r = TestClient(main.app).post("/api/ask", json={"soru": "İstanbul'da eczane nereye açılmalı"})
        d = r.json()
        assert r.status_code == 200 and d["sql"] is None and "analiz" not in d and d["deneme"] == 1
        assert "hangi ilçeye" in d["aciklama"] and d["oneri"] == "Kadıköy'de yeni eczane nereye açılmalı?"
        assert len(client.calls) == 1
    # takip mesajı: ilçe önceki turun önerisinde geçiyorsa geçerli
    seen = []
    monkeypatch.setattr(main, "yer_secimi_calistir", lambda k, i, n=10, agirlik=None, **kw: seen.append((k, i)) or {
        "kategori": k, "ilce": i, "sonuc": SONUC})
    client2 = FakeAnthropic([{"sql": "", "explanation": "x", "analiz": ANALIZ}])
    monkeypatch.setitem(main.state, "gen", SqlGenerator(AnthropicBackend("sys", "m", client=client2)))
    r = TestClient(main.app).post("/api/ask", json={"soru": "olur", "gecmis": [
        {"soru": "İstanbul'da eczane nereye açılmalı", "oneri": "Kadıköy'de yeni eczane nereye açılmalı"}]})
    assert r.status_code == 200 and seen == [("eczane", "Kadıköy")]


# ---------------- bir yerin çevresinde (merkez) ----------------
def _ask(monkeypatch, soru, analiz, fake):
    monkeypatch.setattr(main, "yer_secimi_calistir", fake)
    client = FakeAnthropic([{"sql": "", "explanation": "Çevresini puanladım.", "baslik": "Model başlığı",
                             "analiz": analiz}])
    monkeypatch.setitem(main.state, "db", SimpleNamespace())
    monkeypatch.setitem(main.state, "gen", SqlGenerator(AnthropicBackend("sys", "m", client=client)))
    monkeypatch.setitem(main.state, "cache", None)
    main.limiter.hits.clear()
    r = TestClient(main.app).post("/api/ask", json={"soru": soru})
    assert r.status_code == 200, r.text
    return r.json(), client


def test_schema_has_merkez_and_radius():
    a = TOOL["input_schema"]["properties"]["analiz"]
    assert {"merkez", "yaricap_m"} <= set(a["properties"]) and a["required"] == ["tur", "kategori"]


def test_api_ask_around_place(monkeypatch):
    calls = []
    yer = {"ad": "Kadıköy İskelesi", "tur": "iskele", "ilce": "Kadıköy", "lon": 29.02226, "lat": 40.99245}

    def fake(kategori, ilce, n=10, agirlik=None, merkez=None, yaricap_m=None):
        calls.append((kategori, ilce, merkez, yaricap_m))
        return {"tur": "yer_secimi", "kategori": kategori, "kategori_ad": "eczane", "ilce": "Kadıköy",
                "merkez": {**yer, "yaricap_m": yaricap_m},
                "baslik": "Kadıköy İskelesi çevresinde (1 km) yeni eczane için uygun yerler", "sonuc": SONUC}
    d, _ = _ask(monkeypatch, "kadıköy iskelede en iyi nereye eczane açabilirim",
                {"tur": "yer_secimi", "kategori": "eczane", "ilce": "", "merkez": "Kadıköy İskelesi"}, fake)
    assert calls == [("eczane", "", "Kadıköy İskelesi", 1000)]          # yarıçap söylenmedi: 1000 m
    assert d["baslik"] == "Kadıköy İskelesi çevresinde (1 km) yeni eczane için uygun yerler"
    assert d["referans"] == [{"ad": "Kadıköy İskelesi", "tur": "iskele", "mesafe_m": 1000,
                              "geometry": {"type": "Point", "coordinates": [29.02226, 40.99245]}}]
    assert d["analiz"]["merkez"]["ad"] == "Kadıköy İskelesi"
    # yarıçap modelden; uydurulan ilçe yalnızca filtre olduğu için atlanır
    calls.clear()
    _ask(monkeypatch, "Taksim'e 500 m içinde kafe açmak için en iyi yer",
         {"tur": "yer_secimi", "kategori": "kafe", "ilce": "Şişli", "merkez": "Taksim", "yaricap_m": 500}, fake)
    assert calls == [("kafe", "", "Taksim", 500)]


def test_api_ask_invented_place_is_dropped(monkeypatch):
    """Soruda geçmeyen merkez yok sayılır: ilçe geneli analiz (ve 'Kadıköy' merkez değil ilçedir)."""
    calls = []

    def fake(kategori, ilce, n=10, agirlik=None, merkez=None, yaricap_m=None):
        calls.append((ilce, merkez))
        return {"kategori": kategori, "ilce": ilce, "sonuc": SONUC}
    d, _ = _ask(monkeypatch, "Kadıköy'de yeni eczane nereye açılmalı",
                {**ANALIZ, "merkez": "Moda"}, fake)
    assert calls == [("Kadıköy", None)] and d["referans"] == []


def test_api_ask_place_not_found_is_answered_by_server(monkeypatch):
    from app.places import YerBulunamadi

    def fake_yok(*a, **k):
        raise YerBulunamadi("Atlantis Meydanı", [])
    d, client = _ask(monkeypatch, "Atlantis meydanında market açmak",
                     {"tur": "yer_secimi", "kategori": "market", "merkez": "Atlantis Meydanı"}, fake_yok)
    assert d["aciklama"] == "'Atlantis Meydanı' veride bulunamadı." and d["oneri"] is None
    assert d["baslik"] == "Yer bulunamadı" and "analiz" not in d and len(client.calls) == 1

    def fake_benzer(*a, **k):
        raise YerBulunamadi("Taksimm", [{"ad": "Taksim", "tur": "yer", "ilce": "Beyoğlu"}])
    d, _ = _ask(monkeypatch, "Taksimm'de kafe açmak",
                {"tur": "yer_secimi", "kategori": "kafe", "merkez": "Taksimm"}, fake_benzer)
    assert "Bunlardan birini mi demek istediniz: Taksim (Beyoğlu)?" in d["aciklama"]
    assert d["oneri"] == "Taksim çevresinde yeni kafe nereye açılmalı?"


def test_api_ask_saturation_warning_sets_oneri(monkeypatch):
    """Doygun alan: uyarı analiz alanında gelir, öneri daha geniş alan / ilçe geneli olur."""
    doygun = {"uyari": True, "metin": "Bu çevre eczane açısından doygun görünüyor: ...",
              "oneri": "Kadıköy genelinde yeni eczane nereye açılmalı?", "nedenler": ["oran", "mesafe"]}

    def fake(kategori, ilce, n=10, agirlik=None, merkez=None, yaricap_m=None, doygunluk=doygun):
        return {"kategori": kategori, "ilce": "Kadıköy", "doygunluk": doygunluk, "sonuc": SONUC,
                "merkez": {"ad": "Kadıköy İskelesi", "tur": "iskele", "lon": 29.02, "lat": 40.99,
                           "yaricap_m": 1000}}
    d, _ = _ask(monkeypatch, "kadıköy iskelede en iyi nereye eczane açabilirim",
                {"tur": "yer_secimi", "kategori": "eczane", "merkez": "Kadıköy İskelesi"}, fake)
    assert d["analiz"]["doygunluk"]["uyari"] and d["oneri"] == "Kadıköy genelinde yeni eczane nereye açılmalı?"

    def fake_ok(*a, **k):
        return fake(*a, **k, doygunluk={"uyari": False, "metin": None, "oneri": None, "nedenler": []})
    d, _ = _ask(monkeypatch, "Esenyurt'ta market açmak için en uygun yerler",
                {"tur": "yer_secimi", "kategori": "market", "ilce": "Esenyurt"}, fake_ok)
    assert d["oneri"] is None and d["analiz"]["doygunluk"]["uyari"] is False   # modelin önerisi (yok) kalır
