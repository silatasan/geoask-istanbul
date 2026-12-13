"""API katmanını sahte DB + sahte LLM ile uçtan uca test eder (spatial eklenti gerektirmez)."""
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import main
from app.errors import QueryError
from app.llm import AnthropicBackend, SqlGenerator
from tests.test_llm_loop import FakeClient

FC = {"type": "FeatureCollection", "features": [
    {"type": "Feature", "geometry": {"type": "Point", "coordinates": [29.03, 40.99]},
     "properties": {"ad": "Moda Eczanesi", "mahalle": "Caferağa"}}]}


class FakeDB:
    def run(self, sql):
        if "olmayan_kolon" in sql:
            raise QueryError('Binder Error: Referenced column "olmayan_kolon" not found')
        return {"columns": ["ad", "mahalle"], "rows": [FC["features"][0]["properties"]],
                "row_count": 1, "truncated": False, "geojson": FC}


def make_client(answers):
    fake = FakeClient(answers)
    main.state["db"] = FakeDB()
    main.state["gen"] = SqlGenerator(AnthropicBackend("sys", "m", client=fake), max_attempts=3)
    main.state["cache"] = None  # önbellek testleri kendi geçici önbelleğini kurar
    main.limiter.hits.clear()
    main.gunluk_llm.sayi = 0
    c = TestClient(main.app)
    c.fake_llm = fake
    return c


def test_ask_happy_path_with_self_correction():
    c = make_client([
        ("SELECT olmayan_kolon, geom FROM poi", "ilk"),
        ("SELECT ad, mahalle, geom FROM poi WHERE kategori='eczane'", "Kadıköy'deki eczaneler."),
    ])
    r = c.post("/api/ask", json={"soru": "Kadıköy'deki eczaneler"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["deneme"] == 2 and d["sonuc"]["row_count"] == 1
    assert d["sonuc"]["geojson"]["features"][0]["properties"]["ad"] == "Moda Eczanesi"


def test_unsafe_sql_is_never_executed():
    c = make_client([("DROP TABLE poi", "x")] * 3)
    r = c.post("/api/ask", json={"soru": "her şeyi sil"})
    assert r.status_code == 422
    assert "SELECT" in r.json()["detail"]["hatalar"][0]


def test_gecmis_reaches_llm_and_oneri_is_returned():
    c = make_client([("SELECT ad, geom FROM poi WHERE kategori='kafe'", "Kadıköy'deki kafeler.",
                      "Moda'daki kafeleri göster")])
    gecmis = [{"soru": f"eski soru {i}", "aciklama": "a" * 2000, "sql": "SELECT " + "x" * 5000,
               "satir_sayisi": i} for i in range(5)]
    gecmis[-1].update(soru="bana kadıköydeki en popüler kafeleri göster", oneri="Kadıköy'deki kafeleri listele")
    r = c.post("/api/ask", json={"soru": "olur", "gecmis": gecmis})
    assert r.status_code == 200, r.text
    assert r.json()["oneri"] == "Moda'daki kafeleri göster"

    msg = c.fake_llm.calls[0]["messages"][0]["content"]
    assert "eski soru 0" not in msg and "eski soru 1" in msg      # yalnızca son 4 tur
    assert "Öneri: Kadıköy'deki kafeleri listele" in msg
    assert "x" * 1500 not in msg and "a" * 501 not in msg            # alanlar kırpıldı
    assert msg.endswith("<yeni_mesaj>olur</yeni_mesaj>")


def test_oneri_is_null_when_model_gives_none():
    c = make_client([("SELECT ad, geom FROM poi", "ok")])
    r = c.post("/api/ask", json={"soru": "test sorusu"})
    assert r.status_code == 200 and r.json()["oneri"] is None


KADIKOY = {"lon": 29.024, "lat": 40.9915}
YAKIN_SQL = ("WITH k AS (SELECT ST_Transform(ST_Point(29.02399, 40.99151), 'EPSG:4326', 'EPSG:32635', "
             "always_xy := true) AS g) SELECT p.ad, ROUND(ST_Distance(p.geom_m, k.g)) AS mesafe_m, p.geom "
             "FROM poi p, k WHERE p.kategori = 'eczane' ORDER BY mesafe_m LIMIT 1")


def test_konum_reaches_llm_and_rota_is_returned():
    c = make_client([(YAKIN_SQL, "Konumuna en yakın eczane.", None, True)])
    r = c.post("/api/ask", json={"soru": "en yakın eczaneye yol tarifi", "konum": KADIKOY})
    assert r.status_code == 200, r.text
    assert r.json()["rota"] is True
    msg = c.fake_llm.calls[0]["messages"][0]["content"]
    assert "<konum>Kullanıcının konumu: lon 29.02400, lat 40.99150</konum>" in msg


def test_without_konum_no_context_and_rota_false():
    c = make_client([("SELECT ad, geom FROM poi", "ok")])
    r = c.post("/api/ask", json={"soru": "Kadıköy'deki eczaneler"})
    assert r.status_code == 200 and r.json()["rota"] is False
    assert "<konum>" not in c.fake_llm.calls[0]["messages"][0]["content"]


@pytest.mark.parametrize("konum", [
    {"lon": 26.99, "lat": 41.0}, {"lon": 31.01, "lat": 41.0},     # boylam 27–31 dışı
    {"lon": 29.0, "lat": 39.99}, {"lon": 29.0, "lat": 42.01},     # enlem 40–42 dışı
    {"lon": 41.0, "lat": 29.0},                                   # ters sıra
    {"lon": "abc", "lat": 41.0}, {"lat": 41.0},                   # sayı değil / eksik
])
def test_out_of_range_konum_is_rejected(konum):
    c = make_client([("SELECT ad, geom FROM poi", "ok")])
    r = c.post("/api/ask", json={"soru": "bana en yakın eczane", "konum": konum})
    assert r.status_code == 422
    assert c.fake_llm.calls == []  # LLM'e hiç gitmedi


def test_konum_boundary_values_are_accepted():
    c = make_client([("SELECT ad, geom FROM poi", "ok")] * 2)
    for k in ({"lon": 27.0, "lat": 40.0}, {"lon": 31.0, "lat": 42.0}):
        assert c.post("/api/ask", json={"soru": "bana en yakın eczane", "konum": k}).status_code == 200


def test_log_does_not_store_coordinates():
    c = make_client([(YAKIN_SQL, "ok")])
    assert c.post("/api/ask", json={"soru": "bana en yakın eczane", "konum": KADIKOY}).status_code == 200
    rec = json.loads(Path(main.settings.log_path).read_text(encoding="utf-8").splitlines()[-1])
    assert rec["konum"] is True
    assert "ST_Point(<lon>, <lat>)" in rec["sql"] and "29.02" not in rec["sql"] and "40.99" not in rec["sql"]
    # her LLM denemesi: model, süre, sonuç
    assert [(x["model"], x["sonuc"]) for x in rec["llm"]] == [("m", "ok")] and isinstance(rec["llm"][0]["ms"], int)


def test_invented_location_without_konum_is_sent_back_to_llm():
    uydurma = YAKIN_SQL.replace("29.02399, 40.99151", "28.9785, 41.0082")
    c = make_client([(uydurma, "Konumunuza en yakın eczane."),
                     ("", "Bunun için konumuna ihtiyacım var.", "Kadıköy'deki eczaneler")])
    r = c.post("/api/ask", json={"soru": "yürüme mesafesindeki eczaneler"})   # "bana en yakın" modele hiç gitmez
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["sql"] is None and d["deneme"] == 2 and "konumuna ihtiyacım var" in d["aciklama"]
    feedback = c.fake_llm.calls[1]["messages"][-1]["content"][0]["content"]
    assert "no <konum> block" in feedback


def test_point_other_than_konum_is_rejected():
    baska = YAKIN_SQL.replace("29.02399, 40.99151", "28.9785, 41.0082")
    c = make_client([(baska, "x"), (YAKIN_SQL, "Konumuna en yakın eczane.")])
    r = c.post("/api/ask", json={"soru": "bana en yakın eczane", "konum": KADIKOY})
    assert r.status_code == 200 and r.json()["deneme"] == 2
    assert "<konum> block" in c.fake_llm.calls[1]["messages"][-1]["content"][0]["content"]


def test_coordinates_typed_by_user_are_allowed():
    sql = YAKIN_SQL.replace("29.02399, 40.99151", "29.05, 41.02")
    c = make_client([(sql, "ok")])
    r = c.post("/api/ask", json={"soru": "29.05, 41.02 noktasına en yakın eczane"})
    assert r.status_code == 200 and r.json()["deneme"] == 1


def test_baslik_is_returned():
    c = make_client([("SELECT ad, geom FROM poi WHERE kategori='eczane'", "Eczaneleri buldum.", None, None,
                      "Kağıthane'deki eczaneler")])
    r = c.post("/api/ask", json={"soru": "Kağıthanedeki eczaneleri sorgula bi bakayım"})
    assert r.status_code == 200 and r.json()["baslik"] == "Kağıthane'deki eczaneler"


def test_baslik_is_null_when_model_gives_none():
    c = make_client([("SELECT ad, geom FROM poi", "ok")])
    r = c.post("/api/ask", json={"soru": "test sorusu"})
    assert r.status_code == 200 and r.json()["baslik"] is None


def test_deger_etiketi_is_returned():
    c = make_client([("SELECT ad, geom FROM poi WHERE kategori='eczane'", "ok", None, None,
                      "10 bin kişiye düşen eczane", "10 bin kişiye eczane")])
    r = c.post("/api/ask", json={"soru": "İlçelere göre 10 bin kişiye düşen eczane sayısı"})
    assert r.status_code == 200 and r.json()["deger_etiketi"] == "10 bin kişiye eczane"


def test_deger_etiketi_is_null_when_model_gives_none():
    c = make_client([("SELECT ad, geom FROM poi", "ok")])
    r = c.post("/api/ask", json={"soru": "test sorusu"})
    assert r.status_code == 200 and r.json()["deger_etiketi"] is None


def test_static_and_examples():
    c = make_client([])
    r = c.get("/api/ornekler")
    assert r.status_code == 200 and len(r.json()) == 8
    assert "GeoAsk" in c.get("/").text


def test_rate_limit():
    c = make_client([("SELECT ad, geom FROM poi", "ok")] * 3)
    main.limiter.per_hour = 2
    try:
        codes = [c.post("/api/ask", json={"soru": "test sorusu"}).status_code for _ in range(3)]
    finally:
        main.limiter.per_hour = 30
    assert codes[-1] == 429


class _SaglayiciHatasi:
    def ask(self, *a, **k):
        from app.llm import LLMProviderError
        raise LLMProviderError("API anahtarı geçersiz. .env dosyasındaki GEMINI_API_KEY değerini kontrol et.")


def test_provider_error_shows_a_plain_message_and_logs_the_detail():
    c = make_client([])
    main.state["gen"] = _SaglayiciHatasi()
    r = c.post("/api/ask", json={"soru": "Üsküdar'daki eczaneler"})
    assert r.status_code == 503
    assert r.json()["detail"] == {"mesaj": main.SAGLAYICI_MESAJI}
    assert "Gemini" not in r.text and ".env" not in r.text and "anahtar" not in r.text
    rec = json.loads(Path(main.settings.log_path).read_text(encoding="utf-8").splitlines()[-1])
    assert rec["llm_hatasi"] is True and "GEMINI_API_KEY" in rec["hata"]


def test_provider_error_detail_only_in_developer_mode():
    c = make_client([])
    main.state["gen"] = _SaglayiciHatasi()
    r = c.post("/api/ask", json={"soru": "Üsküdar'daki eczaneler", "gelistirici": True})
    d = r.json()["detail"]
    assert r.status_code == 503 and d["mesaj"] == main.SAGLAYICI_MESAJI and "GEMINI_API_KEY" in d["ayrinti"]
