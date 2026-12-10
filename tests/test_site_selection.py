"""Yer seçimi: aday hücre build'i (sentetik küçük veritabanı) ve puanlama."""
from pathlib import Path

import duckdb
import numpy as np
import pytest
import shapely

from app import site_selection as ss

EXT = (Path(__file__).resolve().parents[1] / "data" / ".duckdb_extensions").as_posix()
TO_M = "'EPSG:4326', 'EPSG:32635', always_xy := true"


def _con():
    con = duckdb.connect()
    con.execute(f"SET extension_directory = '{EXT}'")
    try:
        con.execute("LOAD spatial")
        ss._yukle_h3(con)
    except duckdb.Error as e:
        pytest.skip(f"spatial / h3 eklentisi yüklenemedi: {e}")
    return con


@pytest.fixture(scope="module")
def mini():
    """Kadıköy civarında 4 km × 2 km'lik tek ilçe, iki mahalle (10 000 ve 2 000 kişi), bir büyük park,
    bir metro istasyonu ve bir otobüs durağı."""
    con = _con()
    con.execute(f"""
        CREATE TABLE ilceler AS SELECT 1 AS id, 'Deneme' AS ad,
            ST_GeomFromText('POLYGON((29.00 40.98, 29.048 40.98, 29.048 40.998, 29.00 40.998, 29.00 40.98))') AS geom;
        CREATE TABLE mahalleler AS SELECT * FROM (VALUES
            (1, 'Bir', 1, 'Deneme', 'deneme', 10000,
             ST_GeomFromText('POLYGON((29.00 40.98, 29.024 40.98, 29.024 40.998, 29.00 40.998, 29.00 40.98))')),
            (2, 'İki', 1, 'Deneme', 'deneme', 2000,
             ST_GeomFromText('POLYGON((29.024 40.98, 29.048 40.98, 29.048 40.998, 29.024 40.998, 29.024 40.98))'))
        ) t(id, ad, ilce_id, ilce, ilce_norm, nufus, geom);
        ALTER TABLE mahalleler ADD COLUMN geom_m GEOMETRY;
        UPDATE mahalleler SET geom_m = ST_Transform(geom, {TO_M});
        CREATE MACRO norm(s) AS
            trim(strip_accents(lower(replace(replace(replace(s, 'İ', 'i'), 'I', 'i'), 'ı', 'i'))));
        CREATE TABLE poi AS SELECT * FROM (VALUES
            (1, 'Park', 'park', ST_GeomFromText('POLYGON((29.002 40.982, 29.012 40.982, 29.012 40.990, 29.002 40.990, 29.002 40.982))')),
            (2, 'İstasyon', 'metro_istasyonu', ST_GeomFromText('POINT(29.020 40.990)')),
            (3, 'Durak', 'otobus_duragi', ST_GeomFromText('POINT(29.040 40.985)')),
            (4, 'Bir Eczanesi', 'eczane', ST_GeomFromText('POINT(29.018 40.992)')),
            (5, 'İki Eczanesi', 'eczane', ST_GeomFromText('POINT(29.019 40.993)'))
        ) t(id, ad, kategori, geom);
        ALTER TABLE poi ADD COLUMN ilce VARCHAR DEFAULT 'Deneme';
        ALTER TABLE poi ADD COLUMN geom_m GEOMETRY;
        UPDATE poi SET geom_m = ST_Transform(geom, {TO_M});
    """)
    ozet = ss.build_candidate_cells(con, None, log=lambda *_: None)
    return con, ozet


def test_build_population_is_preserved(mini):
    con, ozet = mini
    assert abs(ozet["hucre_nufus"] - 12000) < 0.5
    toplam = con.execute("SELECT sum(nufus) FROM aday_hucreler").fetchone()[0]
    assert abs(toplam - 12000) < 0.05 * ozet["hucre"]  # hücre başına 0,1 kişi yuvarlama
    # mahalle bazında: nüfus kendi mahallesinin alanına dağıtılır (2. mahalle 5 kat seyrek)
    yog = dict(con.execute("SELECT mahalle_id, avg(nufus) FILTER (WHERE maske_orani = 0 AND merkez_karada) "
                           "FROM aday_hucreler GROUP BY 1").fetchall())
    assert yog[1] > 3 * yog[2]


def test_build_masks_and_candidates(mini):
    con, ozet = mini
    rows = con.execute("SELECT maske_orani, nufus, aday, talep_500 FROM aday_hucreler").fetchall()
    maskeli = [r for r in rows if r[0] > ss.MASKE_ESIK]
    assert maskeli, "park poligonu en az bir hücrenin yarısından fazlasını kaplamalı"
    assert not any(r[2] for r in maskeli)
    assert all(r[1] < 1 for r in rows if r[0] > 0.99)      # tamamen parkta: nüfus yok
    assert all(r[3] >= r[1] - 0.5 for r in rows)            # talep hücrenin kendi nüfusunu içerir
    assert all(r[3] >= ss.MIN_TALEP for r in rows if r[2])  # aday → yeterli talep
    assert ozet["aday"] == sum(1 for r in rows if r[2]) > 0


def test_build_access_distances(mini):
    con, _ = mini
    x, y, rayli, otobus = con.execute("SELECT x, y, rayli_m, otobus_m FROM aday_hucreler LIMIT 1").fetchone()
    mx, my = con.execute(f"SELECT ST_X(geom_m), ST_Y(geom_m) FROM poi WHERE kategori = 'metro_istasyonu'").fetchone()
    assert abs(rayli - np.hypot(x - mx, y - my)) <= 1
    assert otobus >= 0
    # hücre geometrisi H3 altıgeni (7 köşe noktası, kapalı halka) ve merkezini içerir
    wkt, lon, lat = con.execute("SELECT ST_AsText(geom), lon, lat FROM aday_hucreler LIMIT 1").fetchone()
    g = shapely.from_wkt(wkt)
    assert len(g.exterior.coords) == 7 and g.contains(shapely.Point(lon, lat))


# ---------------- puanlama ----------------
def test_yuzdelik_mid_rank():
    assert ss.yuzdelik([1, 2, 2, 3]).tolist() == [0, 50, 50, 100]
    assert ss.yuzdelik([1, 2, 2, 3], yuksek_iyi=False).tolist() == [100, 50, 50, 0]
    assert ss.yuzdelik([5]).tolist() == [100]
    assert ss.yuzdelik([7, 7, 7]).tolist() == [50, 50, 50]


def test_agirliklar_normalized():
    assert ss.agirliklar() == {"talep": 0.4, "rekabet": 0.4, "erisim": 0.2}
    assert ss.agirliklar(1, 1, 2) == {"talep": 0.25, "rekabet": 0.25, "erisim": 0.5}
    assert ss.agirliklar(rekabet=0) == {"talep": 0.6667, "rekabet": 0.0, "erisim": 0.3333}
    for bad in [(0, 0, 0), (-1, 1, 1), (float("nan"), 1, 1)]:
        with pytest.raises(ss.AnalizHatasi):
            ss.agirliklar(*bad)


class _DB:
    def __init__(self, con):
        self.con = con

    def query(self, sql, params=()):
        cur = self.con.cursor()
        cur.execute(sql, list(params))
        return [d[0] for d in cur.description], cur.fetchall()


def test_score_candidates(mini):
    con, ozet = mini
    veri = ss.HucreVerisi(_DB(con).query)
    r = ss.score(veri, "eczane", "Deneme", n=5, ilce_norm="deneme")
    assert r["hucre_sayisi"] == ozet["aday"] == len(r["hucreler"]["features"])
    assert r["mevcut_sayisi"] == 2 and 1 <= len(r["adaylar"]) <= 5
    skorlar = [f["properties"]["skor"] for f in r["hucreler"]["features"]]
    assert all(0 <= s <= 100 for s in skorlar)
    assert r["adaylar"][0]["skor"] == max(skorlar)
    assert [a["skor"] for a in r["adaylar"]] == sorted((a["skor"] for a in r["adaylar"]), reverse=True)
    # adaylar arası en az 500 m
    xy = [shapely.Point(veri.x[i], veri.y[i]) for i in
          [list(veri.h3).index(a["h3"]) for a in r["adaylar"]]]
    assert all(a.distance(b) >= ss.YARICAP_M for i, a in enumerate(xy) for b in xy[i + 1:])
    # haritadaki sıra numaraları adaylarla aynı
    assert sorted(f["properties"]["sira"] for f in r["hucreler"]["features"] if f["properties"]["sira"]) == \
        list(range(1, len(r["adaylar"]) + 1))
    a = r["adaylar"][0]
    assert a["gerekce"].startswith("500 m içinde ") and "en yakın eczane" in a["gerekce"]


def test_score_weights_move_candidates(mini):
    con, _ = mini
    veri = ss.HucreVerisi(_DB(con).query)
    yalniz_rekabet = ss.score(veri, "eczane", n=1, agirlik={"talep": 0, "rekabet": 1, "erisim": 0}, ilce_norm="deneme")
    uzak = max(f["properties"]["rakip_m"] for f in yalniz_rekabet["hucreler"]["features"])
    assert yalniz_rekabet["adaylar"][0]["rakip_m"] == uzak  # rakipten en uzak hücre
    yalniz_talep = ss.score(veri, "eczane", n=1, agirlik={"talep": 1, "rekabet": 0, "erisim": 0}, ilce_norm="deneme")
    assert yalniz_talep["adaylar"][0]["talep_500"] == max(
        f["properties"]["talep_500"] for f in yalniz_talep["hucreler"]["features"])
    with pytest.raises(ss.AnalizHatasi):
        ss.score(veri, "sinema", ilce_norm="deneme")


def test_gerekce_text():
    a = {"talep_500": 12400, "rakip_m": 640, "rakip_500": 0, "rayli_m": 220, "rayli_tur": "metro_istasyonu",
         "otobus_m": 90}
    assert ss.gerekce(a, "eczane") == "500 m içinde 12.400 kişi · en yakın eczane 640 m · metroya 220 m"
    a.update(rakip_m=1530, rakip_500=0, rayli_m=2600, rayli_tur="tren_istasyonu", otobus_m=120)
    assert ss.gerekce(a, "market") == "500 m içinde 12.400 kişi · en yakın market 1,5 km · otobüs durağına 120 m"
    a.update(rakip_m=None)
    assert "hiç market yok" in ss.gerekce(a, "market")


def test_api(mini, monkeypatch):
    from fastapi.testclient import TestClient

    from app import main
    con, _ = mini
    monkeypatch.setitem(main.state, "db", _DB(con))
    main.analiz_limiter.hits.clear()
    c = TestClient(main.app)
    r = c.get("/api/yer-secimi", params={"kategori": "eczane", "ilce": "DENEME", "n": 3, "w_rekabet": 0})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ilce"] == "Deneme" and d["agirlik"]["rekabet"] == 0 and len(d["adaylar"]) <= 3
    assert c.get("/api/yer-secimi", params={"kategori": "eczane"}).status_code == 400            # ilçe zorunlu
    assert c.get("/api/yer-secimi", params={"kategori": "sinema", "ilce": "Deneme"}).status_code == 400
    assert c.get("/api/yer-secimi", params={"kategori": "eczane", "ilce": "Yok"}).status_code == 404
    assert c.get("/api/yer-secimi", params={"kategori": "eczane", "ilce": "Deneme", "n": 0}).status_code == 422
    assert c.get("/api/yer-secimi", params={"kategori": "eczane", "ilce": "Deneme",
                                            "w_talep": 0, "w_rekabet": 0, "w_erisim": 0}).status_code == 400


def test_api_export(mini, monkeypatch, tmp_path):
    """Yer seçimi sonucu Shapefile / GeoPackage (adaylar + hücreler ayrı katman) ve projeksiyonlu CSV olarak."""
    import io
    import zipfile

    import pyogrio
    from fastapi.testclient import TestClient

    from app import main
    con, _ = mini
    monkeypatch.setitem(main.state, "db", _DB(con))
    main.analiz_limiter.hits.clear()
    c = TestClient(main.app)
    params = {"kategori": "eczane", "ilce": "Deneme", "n": 2, "w_talep": 0.6667, "w_rekabet": 0, "w_erisim": 0.3333}
    ys = c.get("/api/yer-secimi", params=params).json()

    def post(fmt, crs="EPSG:4326", **kw):
        return c.post("/api/export", json={"format": fmt, "crs": crs, "ad": "deneme-eczane", **kw})

    r = post("shp", "EPSG:5254", analiz=params)
    assert r.status_code == 200, r.text
    z = zipfile.ZipFile(io.BytesIO(r.content))
    names = set(z.namelist())
    assert {"deneme-eczane-tm30_aday.shp", "deneme-eczane-tm30_hucre.shp", "alanlar.txt"} <= names
    z.extractall(tmp_path)
    aday = pyogrio.read_dataframe(tmp_path / "deneme-eczane-tm30_aday.shp")
    hucre = pyogrio.read_dataframe(tmp_path / "deneme-eczane-tm30_hucre.shp")
    assert list(aday["sira"]) == [a["sira"] for a in ys["adaylar"]]      # aynı parametre → aynı adaylar
    assert list(aday["h3"]) == [a["h3"] for a in ys["adaylar"]]
    assert "gerekce" in aday.columns and "gerekce" not in hucre.columns
    assert len(hucre) == ys["hucre_sayisi"] and set(hucre.geom_type) == {"Polygon"}
    assert "TM30" in aday.crs.to_wkt() or aday.crs.to_epsg() == 5254
    assert aday.geometry.x.min() > 100000                                   # metre, derece değil

    r = post("gpkg", "EPSG:32635", analiz=params)
    assert r.status_code == 200, r.text
    p = tmp_path / "s.gpkg"
    p.write_bytes(r.content)
    layers = dict(pyogrio.list_layers(p))
    assert set(layers) == {"deneme-eczane-utm35n_aday", "deneme-eczane-utm35n_hucre"}
    assert pyogrio.read_info(p, layer="deneme-eczane-utm35n_aday")["crs"] == "EPSG:32635"

    r = post("csv", "EPSG:5254", analiz=params)
    assert r.status_code == 200, r.text
    lines = r.content.decode("utf-8-sig").splitlines()
    assert lines[0].split(";")[:2] == ["katman", "sira"] and lines[0].endswith("x;y;wkt")
    assert sum(ln.startswith("aday;") for ln in lines) == len(ys["adaylar"])
    assert sum(ln.startswith("hucre;") for ln in lines) == ys["hucre_sayisi"]

    assert post("shp", analiz={**params, "ilce": "Yok"}).status_code == 404
    assert post("shp", analiz={**params, "w_talep": 0, "w_erisim": 0}).status_code == 400
    assert post("shp").status_code == 422                                   # sql de analiz de yok
    assert post("shp", sql="SELECT 1", analiz=params).status_code == 422    # ikisi birden


# ---------------- bir yerin çevresinde (merkez + yarıçap) ----------------
@pytest.fixture(scope="module")
def mini_yer(mini):
    """mini'ye yer çözümlemesi için yerler tablosu ve ad_norm / ilce_norm kolonları ekler."""
    con, ozet = mini
    con.execute(f"""
        CREATE TABLE IF NOT EXISTS yerler AS SELECT 1 AS id, 'Meydan' AS ad, 'meydan' AS ad_norm, 'square' AS tur,
            'Deneme' AS ilce, 'deneme' AS ilce_norm, ST_GeomFromText('POINT(29.024 40.989)') AS geom,
            ST_Transform(ST_GeomFromText('POINT(29.024 40.989)'), {TO_M}) AS geom_m;
        ALTER TABLE poi ADD COLUMN IF NOT EXISTS ad_norm VARCHAR;
        ALTER TABLE poi ADD COLUMN IF NOT EXISTS ilce_norm VARCHAR;
        UPDATE poi SET ad_norm = norm(ad), ilce_norm = norm(ilce);
        ALTER TABLE mahalleler ADD COLUMN IF NOT EXISTS ad_norm VARCHAR;
        UPDATE mahalleler SET ad_norm = norm(ad);
    """)
    return con, ozet


def test_score_around_place(mini_yer):
    from app.places import yer_bul
    con, ozet = mini_yer
    db = _DB(con)
    veri = ss.HucreVerisi(db.query)
    yer = yer_bul(db.query, "Meydan")
    r = ss.score(veri, "eczane", n=5, merkez=yer, yaricap_m=1000)
    ilce = ss.score(veri, "eczane", "Deneme", n=5, ilce_norm="deneme")
    assert 0 < r["hucre_sayisi"] < ilce["hucre_sayisi"]
    merkez_xy = shapely.Point(yer["x"], yer["y"])
    for f in r["hucreler"]["features"]:   # yalnızca dairedeki hücreler (merkezleri)
        g = list(veri.h3).index(f["properties"]["h3"])
        assert shapely.Point(veri.x[g], veri.y[g]).distance(merkez_xy) <= 1000
    # yüzdelikler daire içinde: yalnız talebe bakılınca dairenin en kalabalık hücresi 100 alır
    t = ss.score(veri, "eczane", n=1, agirlik={"talep": 1, "rekabet": 0, "erisim": 0}, merkez=yer, yaricap_m=1000)
    assert t["adaylar"][0]["p_talep"] == 100 == t["adaylar"][0]["skor"]
    assert t["adaylar"][0]["talep_500"] == max(f["properties"]["talep_500"] for f in r["hucreler"]["features"])
    ilce_skor = {f["properties"]["h3"]: f["properties"]["skor"] for f in ilce["hucreler"]["features"]}
    assert any(f["properties"]["skor"] != ilce_skor[f["properties"]["h3"]] for f in r["hucreler"]["features"])
    assert r["baslik"] == "Meydan çevresinde (1 km) yeni eczane için uygun yerler"
    assert ilce["baslik"] == "Deneme'de yeni eczane için uygun yerler"
    assert r["merkez"] == {"ad": "Meydan", "tur": "yer", "ilce": "Deneme", "lon": 29.024, "lat": 40.989,
                           "yaricap_m": 1000}
    assert r["istek"] == {"kategori": "eczane", "merkez": "Meydan", "ilce": None, "yaricap_m": 1000, "n": 5}
    assert ilce["istek"] == {"kategori": "eczane", "ilce": "Deneme", "n": 5} and ilce["merkez"] is None
    assert r["mevcut_sayisi"] == 2   # iki eczane de dairenin 500 m yakınında
    with pytest.raises(ss.BosAlan) as e:
        ss.score(veri, "eczane", merkez={**yer, "x": yer["x"] + 50000}, yaricap_m=500)
    assert "Meydan çevresinde (500 m)" in str(e.value) and e.value.durum == 404
    assert ss.yaricap_metni(1500) == "1,5 km" and ss.yaricap_metni(2000) == "2 km"


def test_api_around_place(mini_yer, monkeypatch):
    from fastapi.testclient import TestClient

    from app import main
    con, _ = mini_yer

    class DB(_DB):
        def similar_places(self, names, limit=3, min_sim=0.88):
            return []

    monkeypatch.setitem(main.state, "db", DB(con))
    main.analiz_limiter.hits.clear()
    c = TestClient(main.app)
    r = c.get("/api/yer-secimi", params={"kategori": "eczane", "merkez": "meydan", "yaricap_m": 800, "n": 3})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["merkez"]["yaricap_m"] == 800 and d["istek"]["merkez"] == "meydan"
    assert d["baslik"].startswith("Meydan çevresinde (800 m)")
    # ilçe adı merkez olarak verilirse ilçe analizi
    d2 = c.get("/api/yer-secimi", params={"kategori": "eczane", "merkez": "Deneme"}).json()
    assert d2["merkez"] is None and d2["ilce"] == "Deneme"
    r3 = c.get("/api/yer-secimi", params={"kategori": "eczane", "merkez": "Atlantis Meydanı"})
    assert r3.status_code == 404 and "veride bulunamadı" in r3.json()["detail"]
    assert c.get("/api/yer-secimi", params={"kategori": "eczane", "merkez": "Meydan",
                                            "yaricap_m": 100}).status_code == 422
    # dışa aktarma aynı alanı kullanır
    r4 = c.post("/api/export", json={"format": "csv", "crs": "EPSG:5254",
                                     "analiz": {"kategori": "eczane", "merkez": "Meydan", "yaricap_m": 800, "n": 3}})
    assert r4.status_code == 200, r4.text
    assert sum(ln.startswith("hucre;") for ln in r4.content.decode("utf-8-sig").splitlines()) == d["hucre_sayisi"]


# ---------------- doygunluk uyarısı ----------------
def test_doygunluk_thresholds():
    ist = (4917, 15_750_000)   # İstanbul: ~3,1 eczane / 10 bin
    merkez = {"ad": "Kadıköy İskelesi", "yaricap_m": 1000}
    # 1 km çevresinde 63 eczane / 30 600 kişi, en iyi aday 28 m: iki neden de
    d = ss.doygunluk("eczane", 63, 30604, *ist, 28, merkez=merkez, ilce="Kadıköy")
    assert d["uyari"] and d["nedenler"] == ["oran", "mesafe"]
    assert d["metin"] == ("Bu çevre eczane açısından doygun görünüyor: 10 bin kişiye 20,6 eczane (İstanbul "
                          "ortalaması 3,1). En iyi aday bile en yakın eczaneye 28 m. Daha geniş bir alana bak: "
                          "2 km çevresinde ya da Kadıköy genelinde.")
    assert d["oneri"] == "Kadıköy genelinde yeni eczane nereye açılmalı?"
    # Esenyurt / market: oran ortalamanın altında, en iyi aday rakipten 1 km uzak
    d = ss.doygunluk("market", 54, 988826, 3971, 15_750_000, 1035, ilce="Esenyurt")
    assert not d["uyari"] and d["metin"] is None and d["oneri"] is None and d["oran_10b"] == 0.55
    # eşik sınırları (DOYGUNLUK tek yerde)
    assert ss.DOYGUNLUK == {"oran_kat": 1.5, "en_yakin_m": 100, "min_nufus": 5000}
    # İstanbul: 100 yer / 100 milyon kişi; alan 10 milyon kişi → 14 yer 1,4 kat, 15 yer tam 1,5 kat
    assert ss.doygunluk("eczane", 14, 10_000_000, 100, 100_000_000, 500)["nedenler"] == []
    assert ss.doygunluk("eczane", 15, 10_000_000, 100, 100_000_000, 500)["nedenler"] == ["oran"]
    assert ss.doygunluk("eczane", 0, 10_000, 100, 100_000_000, 100)["nedenler"] == []
    assert ss.doygunluk("eczane", 0, 10_000, 100, 100_000_000, 99)["nedenler"] == ["mesafe"]
    assert ss.doygunluk("eczane", 5, 4999, 100, 100_000_000, 500)["nedenler"] == []                 # az nüfus
    assert ss.doygunluk("eczane", 5, None, 100, 100_000_000, None)["uyari"] is False                # tüm İstanbul
    # yalnız mesafe: ilçe için öneri yok, metin rakibi söyler
    d = ss.doygunluk("market", 10, 100_000, 3971, 15_750_000, 40)
    assert d["metin"] == ("Bu ilçede rakipten uzak bir nokta yok: en iyi aday bile en yakın markete 40 m "
                          "(10 bin kişiye 1,0 market, İstanbul ortalaması 2,5).") and d["oneri"] is None
    # ilçesi bilinmeyen merkez: iki kat yarıçap önerilir
    d = ss.doygunluk("kafe", 77, 7909, 4111, 15_750_000, 194, merkez={"ad": "Taksim", "yaricap_m": 500})
    assert d["oneri"] == "Taksim çevresinde 1 km içinde yeni kafe nereye açılmalı?"


def test_score_has_doygunluk(mini_yer):
    from app.places import yer_bul
    con, _ = mini_yer
    db = _DB(con)
    veri = ss.HucreVerisi(db.query)
    r = ss.score(veri, "eczane", "Deneme", ilce_norm="deneme")
    d = r["doygunluk"]
    assert d["alan_sayi"] == 2 and abs(d["alan_nufus"] - 12000) <= 5     # ilçenin tüm hücreleri
    assert d["oran_10b"] == d["istanbul_10b"]                              # tek ilçe = İstanbul
    assert d["en_iyi_rakip_m"] == r["adaylar"][0]["rakip_m"]
    r = ss.score(veri, "eczane", merkez=yer_bul(db.query, "Meydan"), yaricap_m=1000)
    assert r["doygunluk"]["alan_nufus"] < 12000 and r["doygunluk"]["alan_sayi"] == 2


# ---------------- takip önerisi (sunucu üretir) ----------------
def test_takip_onerisi_rules():
    yok, var = {"uyari": False, "oneri": None}, {"uyari": True, "oneri": "Kadıköy genelinde yeni eczane nereye açılmalı?"}
    aday = [{"mahalle": "Göztepe Mahallesi", "ilce": "Kadıköy"}]
    iskele = {"ad": "Kadıköy İskelesi", "yaricap_m": 1000}
    # doygunluk uyarısının önerisi önce gelir
    assert ss.takip_onerisi("eczane", var, aday, iskele, "Kadıköy") == var["oneri"]
    # ilçe: en iyi adayın mahallesinin karnesi (ilçesiyle)
    assert ss.takip_onerisi("market", yok, aday, None, "Kadıköy") == "Kadıköy Göztepe Mahallesi'nin karnesi"
    # uyarı var ama önerisi yok (ilçe geneli): yine karne
    assert ss.takip_onerisi("eczane", {"uyari": True, "oneri": None}, aday, None, "Kadıköy") == \
        "Kadıköy Göztepe Mahallesi'nin karnesi"
    # merkez: aynı merkezde 2 km; zaten 2 km ise ilçe geneli, ilçe de yoksa karne
    assert ss.takip_onerisi("eczane", yok, aday, iskele, "Kadıköy") == \
        "Kadıköy İskelesi çevresinde 2 km içinde yeni eczane nereye açılmalı?"
    assert ss.takip_onerisi("kafe", yok, aday, {**iskele, "yaricap_m": 2000}, "Kadıköy") == \
        "Kadıköy genelinde yeni kafe nereye açılmalı?"
    assert ss.takip_onerisi("kafe", yok, aday, {**iskele, "yaricap_m": 3000}, None) == \
        "Kadıköy Göztepe Mahallesi'nin karnesi"
    assert ss.takip_onerisi("kafe", yok, [], None, "Kadıköy") is None
    assert ss.karne_sorusu("Fatih", "Balat") == "Fatih Balat Mahallesi'nin karnesi"


def test_score_oneri(mini_yer):
    from app.places import yer_bul
    con, _ = mini_yer
    db = _DB(con)
    veri = ss.HucreVerisi(db.query)
    r = ss.score(veri, "eczane", "Deneme", ilce_norm="deneme")
    a = r["adaylar"][0]
    assert r["oneri"] == f"Deneme {a['mahalle']} Mahallesi'nin karnesi"     # mini: mahalle adları eksiz
    # mini'de Meydan çevresi doygun (iki eczane, az nüfus): öneri uyarınınki, ilçe geneli
    r = ss.score(veri, "eczane", merkez=yer_bul(db.query, "Meydan"), yaricap_m=1000)
    assert r["doygunluk"]["uyari"] and r["oneri"] == r["doygunluk"]["oneri"] == \
        "Deneme genelinde yeni eczane nereye açılmalı?"
    # kafe yok → doygun değil: aynı merkezde 2 km
    r = ss.score(veri, "kafe", merkez=yer_bul(db.query, "Meydan"), yaricap_m=1000)
    assert not r["doygunluk"]["uyari"] and r["oneri"] == "Meydan çevresinde 2 km içinde yeni kafe nereye açılmalı?"
