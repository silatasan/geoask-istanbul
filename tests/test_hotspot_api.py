"""Sıcak nokta analizi: cevap (özet, öneri, GeoJSON), /api/sicak-nokta, dışa aktarma ve sohbet entegrasyonu."""
import io
import zipfile
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import hotspot as hs
from app import main
from app.llm import TOOL, AnthropicBackend, SqlGenerator, _analiz_arg, build_system_prompt
from tests.test_site_selection import _DB, mini  # noqa: F401 - fixture
from tests.test_site_selection_llm import FakeAnthropic


@pytest.fixture()
def istemci(mini, monkeypatch):  # noqa: F811
    con, _ = mini
    monkeypatch.setitem(main.state, "db", _DB(con))
    main.analiz_limiter.hits.clear()
    return TestClient(main.app)


# ---------------- cevap ----------------
def test_sicak_nokta_cevap(mini):  # noqa: F811
    con, _ = mini
    r = hs.sicak_nokta(hs.SicakVeri(_DB(con).query), "eczane", "yogunluk", "Deneme", "deneme")
    fc = r["sonuc"]["geojson"]
    assert r["hucre_sayisi"] == len(fc["features"]) == r["sonuc"]["row_count"] > 4
    assert sum(r["sinif_sayilari"].values()) == r["hucre_sayisi"]
    assert r["toplam_sayi"] == 2 and r["cozunurluk"] == 9 and r["k"] in hs.K_ARALIK
    assert len(r["moran_egrisi"]) == len(hs.K_ARALIK) and r["komsuluk"].startswith(f"komşuluk: {r['k']} halka")
    assert r["permutasyon"] == hs.PERMUTASYON and r["k_gerekce"] in ("tepe", "duzlesme", "ust_sinir", "en_yuksek")
    # çalışma alanı yerleşik hücreler (nüfus ≥ MIN_NUFUS), yoğunlukta da
    assert all(f["properties"]["nufus"] >= hs.MIN_NUFUS for f in fc["features"])
    p = fc["features"][0]["properties"]
    assert {"h3", "sinif", "sinif_ad", "z", "p", "p_fdr", "sayi", "nufus", "mahalle", "ilce"} <= set(p)
    ring = fc["features"][0]["geometry"]["coordinates"][0]
    assert len(ring) == 7 and ring[0] == ring[-1]
    assert r["ozet"].startswith("Eczaneler Deneme'de ") and "Moran's I" in r["ozet"]
    # bulgu: özetin yöntem cümlesi (komşuluk) olmadan hali
    assert r["ozet"].startswith(r["bulgu"]) and "Moran's I" in r["bulgu"] and "omşuluk" not in r["bulgu"]
    assert r["baslik"] == "Sıcak nokta analizi: eczaneler (Deneme)"
    assert r["istek"] == {"tur": "sicak_nokta", "kategori": "eczane", "ilce": "Deneme", "olcu": "yogunluk"}
    # iki eczanenin hücresi ve çevresi: en güçlü sıcak nokta (varsa) onların mahallesi
    if r["en_sicak"]:
        assert r["en_sicak"][0]["mahalle"] == "Bir" and r["oneri"] == "Deneme Bir Mahallesi'nin karnesi"
    # nüfus ölçüsü: oran kolonu, EB K
    n = hs.sicak_nokta(hs.SicakVeri(_DB(con).query), "eczane", "nufus", "Deneme", "deneme")
    assert n["eb_k"] > 0 and "oran_10b" in n["sonuc"]["columns"] and "10 bin kişiye" in n["ozet"]
    with pytest.raises(hs.AnalizHatasi):
        hs.sicak_nokta(hs.SicakVeri(_DB(con).query), "sinema", "yogunluk")
    with pytest.raises(hs.AnalizHatasi) as e:
        hs.sicak_nokta(hs.SicakVeri(_DB(con).query), "eczane", "yogunluk", "Yok", "yok")
    assert e.value.durum == 404


def test_p_metni_ve_moran_yorumu():
    assert hs.p_metni(0.0004) == "p < 0,001" and hs.p_metni(0.0334) == "p = 0,033"
    assert hs.moran_yorumu({"I": 0.4, "beklenen": -0.01, "z": 9, "p": 0.0}) == "anlamlı biçimde kümelenmiş"
    assert hs.moran_yorumu({"I": -0.3, "beklenen": -0.01, "z": -5, "p": 0.0}).startswith("anlamlı biçimde dağınık")
    assert hs.moran_yorumu({"I": 0.01, "beklenen": -0.01, "z": 0.5, "p": 0.6}).startswith("rastgele")
    assert hs.moran_yorumu({"I": None, "beklenen": None, "z": None, "p": None}).endswith("hesaplanamadı")


def test_takip_onerisi():
    sicak = [{"mahalle": "Caferağa", "ilce": "Kadıköy", "z": 5.1, "h3": "x"}]
    soguk = [{"mahalle": "Pınar", "ilce": "Esenyurt", "z": -2.4, "h3": "y"}]
    # nüfusa göre soğuk nokta + yer seçimi kategorisi: orada yeni yer
    assert hs.takip_onerisi("eczane", "nufus", sicak, soguk, None) == \
        "Esenyurt Pınar çevresinde yeni eczane nereye açılmalı?"
    # nüfusa göre, soğuk nokta yok, ilçe analizi: ilçede yer seçimi
    assert hs.takip_onerisi("eczane", "nufus", sicak, [], "Kadıköy") == "Kadıköy'de yeni eczane nereye açılmalı?"
    # yoğunluk ya da yer seçimi olmayan kategori: en güçlü sıcak (yoksa soğuk) noktanın karnesi
    assert hs.takip_onerisi("eczane", "yogunluk", sicak, soguk, None) == "Kadıköy Caferağa Mahallesi'nin karnesi"
    assert hs.takip_onerisi("park", "nufus", [], soguk, "Esenyurt") == "Esenyurt Pınar Mahallesi'nin karnesi"
    assert hs.takip_onerisi("park", "yogunluk", [], [], None) is None


# ---------------- API ve dışa aktarma ----------------
def test_api_sicak_nokta(istemci):
    r = istemci.get("/api/sicak-nokta", params={"kategori": "eczane", "ilce": "DENEME", "olcu": "nufus"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["tur"] == "sicak_nokta" and d["ilce"] == "DENEME" and d["olcu"] == "nufus"
    assert {"moran", "en_sicak", "en_soguk", "sicak_sayisi", "soguk_sayisi", "oneri", "ozet"} <= set(d)
    assert istemci.get("/api/sicak-nokta", params={"kategori": "sinema"}).status_code == 400
    assert istemci.get("/api/sicak-nokta", params={"kategori": "eczane", "ilce": "Yok"}).status_code == 404
    assert istemci.get("/api/sicak-nokta", params={"kategori": "eczane", "olcu": "x"}).status_code == 422


def test_api_hizmet_acigi(istemci):
    for arz in ("oran", "sayi"):
        r = istemci.get("/api/hizmet-acigi", params={"kategori": "eczane", "ilce": "Deneme", "arz": arz})
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["tur"] == "hizmet_acigi" and d["arz_olcu"] == arz and d["k"] in hs.K_ARALIK
        assert sum(d["sinif_sayilari"].values()) == d["hucre_sayisi"] == len(d["sonuc"]["geojson"]["features"])
        p = d["sonuc"]["geojson"]["features"][0]["properties"]
        assert p["sinif"] in hs.ACIK_SINIF and p["talep"] >= p["nufus"] and {"arz", "arz_10b", "I", "p_fdr"} <= set(p)
        assert "Talep: halkadaki nüfus" in d["ozet"] and d["acik_sayisi"] == d["sinif_sayilari"]["acik"]
        assert d["ozet"].startswith(d["bulgu"]) and "Talep:" not in d["bulgu"] and "omşuluk" not in d["bulgu"]
    assert istemci.get("/api/hizmet-acigi", params={"kategori": "sinema"}).status_code == 400
    assert istemci.get("/api/hizmet-acigi", params={"kategori": "eczane", "ilce": "Yok"}).status_code == 404
    assert istemci.get("/api/hizmet-acigi", params={"kategori": "eczane", "arz": "x"}).status_code == 422


@pytest.mark.parametrize("fmt", ["shp", "gpkg", "csv"])
def test_export_sicak_nokta(istemci, fmt):
    analiz = {"tur": "sicak_nokta", "kategori": "eczane", "ilce": "Deneme", "olcu": "nufus"}
    n = istemci.get("/api/sicak-nokta", params={k: v for k, v in analiz.items() if k != "tur"}).json()["hucre_sayisi"]
    r = istemci.post("/api/export", json={"format": fmt, "crs": "EPSG:5254", "ad": "deneme", "analiz": analiz})
    assert r.status_code == 200, r.text
    if fmt == "shp":
        names = zipfile.ZipFile(io.BytesIO(r.content)).namelist()
        assert any(x.endswith(".shp") for x in names)
    elif fmt == "csv":
        lines = r.content.decode("utf-8-sig").strip().splitlines()
        assert len(lines) == n + 1 and "sinif_ad" in lines[0] and "oran_10b" in lines[0]
    else:
        assert r.content[:16] == b"SQLite format 3\x00"


# ---------------- sohbet ----------------
def test_schema_and_prompt():
    a = TOOL["input_schema"]["properties"]["analiz"]
    assert "sicak_nokta" in a["properties"]["tur"]["enum"] and a["properties"]["olcu"]["enum"] == list(hs.OLCULER)
    assert all(k in a["properties"]["kategori"]["description"] for k in hs.KATEGORILER)
    p = build_system_prompt("SCHEMA")
    assert "HOT SPOTS" in p and "SERVICE GAPS" in p and "toplanma_alani" in p
    assert "hizmet_acigi" in a["properties"]["tur"]["enum"]
    assert _analiz_arg({"tur": " sicak_nokta ", "kategori": "kafe"})["tur"] == "sicak_nokta"
    assert _analiz_arg({"tur": "hizmet_acigi", "kategori": "park"})["tur"] == "hizmet_acigi"
    assert _analiz_arg({"tur": "baska"}) is None


_ILCELER = SimpleNamespace(cozunurluk={hs.COZUNURLUK["ilce"]: {"ilce": ["Kadıköy", "Esenyurt", "Esenler", "Şile"]}})


def test_sorudaki_ilceler():
    assert hs.sorudaki_ilceler(_ILCELER, "Kadıköy'de kafelerin sıcak noktaları") == ["Kadıköy"]
    assert hs.sorudaki_ilceler(_ILCELER, "kadikoydeki eczaneler") == ["Kadıköy"]
    assert hs.sorudaki_ilceler(_ILCELER, "Esenyurt'ta parklar") == ["Esenyurt"]       # Esenler değil
    assert hs.sorudaki_ilceler(_ILCELER, "İstanbul'da eczaneler") == []
    assert hs.sorudaki_ilceler(_ILCELER, "teşileri") == []                            # kelime başı değil
    assert len(hs.sorudaki_ilceler(_ILCELER, "Kadıköy ve Esenyurt")) == 2


def _sohbet(monkeypatch, soru, analiz):
    calls = []

    def fake(kategori, ilce, olcu="yogunluk"):
        calls.append((kategori, ilce, olcu))
        return {"tur": "sicak_nokta", "kategori": kategori, "ilce": ilce, "olcu": olcu, "baslik": "Sunucu başlığı",
                "oneri": "Kadıköy Caferağa Mahallesi'nin karnesi", "ozet": "Özet.",
                "istek": {"tur": "sicak_nokta", "kategori": kategori, "ilce": ilce, "olcu": olcu},
                "sonuc": {"columns": ["sinif"], "rows": [{"sinif": 3}], "row_count": 1, "truncated": False,
                          "geojson": None}}

    monkeypatch.setattr(main, "sicak_nokta_calistir", fake)
    monkeypatch.setattr(main, "_sicak_verisi", lambda: _ILCELER)
    client = FakeAnthropic([{"sql": "", "explanation": "Gi* ile baktım.", "baslik": "Model başlığı",
                             "oneri": "model önerisi", "analiz": analiz}])
    monkeypatch.setitem(main.state, "db", SimpleNamespace())
    monkeypatch.setitem(main.state, "gen", SqlGenerator(AnthropicBackend("sys", "m", client=client)))
    monkeypatch.setitem(main.state, "cache", None)
    main.limiter.hits.clear()
    r = TestClient(main.app).post("/api/ask", json={"soru": soru})
    assert r.status_code == 200, r.text
    return r.json(), calls, client


def test_ask_sicak_nokta(monkeypatch):
    d, calls, _ = _sohbet(monkeypatch, "Esenyurt'ta parklar nüfusa göre nerede yetersiz",
                          {"tur": "sicak_nokta", "kategori": "park", "ilce": "Esenyurt", "olcu": "nufus"})
    assert calls == [("park", "Esenyurt", "nufus")]
    assert d["sql"] is None and d["baslik"] == "Sunucu başlığı" and d["oneri"] == "Kadıköy Caferağa Mahallesi'nin karnesi"
    assert d["analiz"]["tur"] == "sicak_nokta" and "sonuc" not in d["analiz"] and d["sonuc"]["row_count"] == 1


def test_ask_sicak_nokta_ilce_ve_olcu(monkeypatch):
    # soruda olmayan ilçe atlanır (İstanbul geneli); geçersiz ölçü yoğunluğa döner
    _, calls, _ = _sohbet(monkeypatch, "eczanelerin kümelendiği yerler",
                          {"tur": "sicak_nokta", "kategori": "eczane", "ilce": "Kadıköy", "olcu": "x"})
    assert calls == [("eczane", None, "yogunluk")]


def test_ask_sicak_nokta_atlanan_ilce(monkeypatch):
    # model ilçeyi boş bıraktı ama soruda tek bir ilçe var: o ilçede çalışır (boş = İstanbul geneli olmasın)
    _, calls, _ = _sohbet(monkeypatch, "Kadıköy'de kafelerin sıcak noktaları",
                          {"tur": "sicak_nokta", "kategori": "kafe", "ilce": ""})
    assert calls == [("kafe", "Kadıköy", "yogunluk")]


def _acik_sohbet(monkeypatch, soru, analiz, cache=None):
    calls = []

    def fake(kategori, ilce, arz="oran"):
        calls.append((kategori, ilce, arz))
        return {"tur": "hizmet_acigi", "kategori": kategori, "ilce": ilce, "baslik": "Hizmet açığı: park (Esenyurt)",
                "oneri": "Esenyurt X Mahallesi'nin karnesi", "ozet": "Özet.",
                "istek": {"tur": "hizmet_acigi", "kategori": kategori, "ilce": ilce, "arz": arz},
                "sonuc": {"columns": ["sinif"], "rows": [{"sinif": "acik"}], "row_count": 1, "truncated": False,
                          "geojson": None}}

    monkeypatch.setattr(main, "hizmet_acigi_calistir", fake)
    monkeypatch.setattr(main, "sicak_nokta_calistir", lambda *a, **k: pytest.fail("sıcak noktaya gitmemeli"))
    monkeypatch.setattr(main, "_sicak_verisi", lambda: _ILCELER)
    client = FakeAnthropic([{"sql": "", "explanation": "Açığa baktım.", "baslik": "Model", "analiz": analiz}])
    monkeypatch.setitem(main.state, "db", SimpleNamespace())
    monkeypatch.setitem(main.state, "gen", SqlGenerator(AnthropicBackend("sys", "m", client=client)))
    monkeypatch.setitem(main.state, "cache", cache)
    main.limiter.hits.clear()
    r = TestClient(main.app).post("/api/ask", json={"soru": soru})
    assert r.status_code == 200, r.text
    return r.json(), calls


def test_ask_hizmet_acigi(monkeypatch):
    d, calls = _acik_sohbet(monkeypatch, "Esenyurt'ta park açığı",
                            {"tur": "hizmet_acigi", "kategori": "park", "ilce": "Esenyurt"})
    assert calls == [("park", "Esenyurt", "oran")]
    assert d["analiz"]["tur"] == "hizmet_acigi" and d["baslik"] == "Hizmet açığı: park (Esenyurt)"
    assert d["oneri"] == "Esenyurt X Mahallesi'nin karnesi" and d["sonuc"]["row_count"] == 1
    # model ilçeyi atladı: sorudaki tek ilçe kullanılır; soruda olmayan ilçe atılır
    _, calls = _acik_sohbet(monkeypatch, "Kadıköy'de nerede kafe eksik", {"tur": "hizmet_acigi", "kategori": "kafe"})
    assert calls == [("kafe", "Kadıköy", "oran")]
    _, calls = _acik_sohbet(monkeypatch, "İstanbul'da eczane açığı en büyük bölgeler",
                            {"tur": "hizmet_acigi", "kategori": "eczane", "ilce": "Kadıköy"})
    assert calls == [("eczane", None, "oran")]


def test_analysis_example_is_cached(monkeypatch, tmp_path):
    # Boş ekrandaki analiz örneği (sql yok, analiz var) önbelleğe girer; ikinci kez ne LLM'e ne analize gidilir.
    from app.cache import AnswerCache
    db = tmp_path / "istanbul.duckdb"
    db.write_bytes(b"v1")
    cache = AnswerCache(tmp_path / "cache", db, "prompt", main.EXAMPLE_QUESTIONS)
    soru = "Esenyurt'ta park açığı olan yerler"
    assert soru in main.EXAMPLE_QUESTIONS
    analiz = {"tur": "hizmet_acigi", "kategori": "park", "ilce": "Esenyurt"}
    first, calls = _acik_sohbet(monkeypatch, soru, analiz, cache)
    assert calls == [("park", "Esenyurt", "oran")] and first["onbellek"] is False
    second, calls = _acik_sohbet(monkeypatch, soru, analiz, cache)
    assert calls == [] and second["onbellek"] is True
    assert second["analiz"] == first["analiz"] and second["sonuc"] == first["sonuc"]


@pytest.mark.parametrize("fmt", ["gpkg", "csv"])
def test_export_hizmet_acigi(istemci, fmt):
    analiz = {"tur": "hizmet_acigi", "kategori": "eczane", "ilce": "Deneme"}
    n = istemci.get("/api/hizmet-acigi", params={"kategori": "eczane", "ilce": "Deneme"}).json()["hucre_sayisi"]
    r = istemci.post("/api/export", json={"format": fmt, "ad": "deneme", "analiz": analiz})
    assert r.status_code == 200, r.text
    if fmt == "csv":
        lines = r.content.decode("utf-8-sig").strip().splitlines()
        assert len(lines) == n + 1 and lines[0].split(";")[:len(hs.ACIK_KOLONLAR)] == list(hs.ACIK_KOLONLAR)
    else:
        assert r.content[:16] == b"SQLite format 3\x00"


def test_ask_sicak_nokta_uydurma_kategori(monkeypatch):
    d, calls, client = _sohbet(monkeypatch, "İstanbul'da sinemaların sıcak noktaları",
                               {"tur": "sicak_nokta", "kategori": "kafe", "ilce": ""})
    assert calls == [] and len(client.calls) == 1 and "analiz" not in d
    assert "şu yer türleri" in d["aciklama"] and d["oneri"] == "İstanbul'da eczaneler en çok nerede toplanmış?"
