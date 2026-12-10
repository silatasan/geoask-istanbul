"""Mahalle karnesi skoru: yön (uzaklık küçük = iyi), eşitlikler, sıralama tutarlılığı. Spatial eklenti gerekmez:
skor adımı (skor_sql) düz sayılardan oluşan karne_ham tablosu üzerinde çalışır."""
import os
from pathlib import Path

import duckdb
import pytest

import shapely

from app.scorecard import (EB_K, METRIKLER, ORANLAR, anahtar_sql, izgara_mesafeleri, izgara_noktalari, karne,
                           oran_sql, sinif, skor_sql)

KODLAR = [m.kod for m in METRIKLER]
SAYI_KOLONLARI = [m.sayi_kolonu for m in ORANLAR]
IYI = {m.kod: (100 if m.yon == "dusuk" else 50) for m in METRIKLER}    # kısa mesafe, yüksek oran
ORTA = {m.kod: (800 if m.yon == "dusuk" else 5) for m in METRIKLER}
KOTU = {m.kod: (9000 if m.yon == "dusuk" else 0) for m in METRIKLER}


def make_db(rows):
    """rows: [(mahalle_id, ilce_id, nufus, {metrik: değer})] → mahalle_karnesi tablosu olan bellek içi DB.
    Oranlar doğrudan verilir (düzeltme adımı atlanır); ham sayı, oranın tamsayıya yuvarlanmışıdır."""
    con = duckdb.connect()
    metric_cols = ", ".join(f"{k} DOUBLE" for k in KODLAR + SAYI_KOLONLARI)
    cols = KODLAR + SAYI_KOLONLARI
    con.execute(f"""CREATE TEMP TABLE karne_ham (mahalle_id INTEGER, ad VARCHAR, ad_norm VARCHAR, ilce VARCHAR,
                    ilce_id INTEGER, ilce_norm VARCHAR, nufus BIGINT, alan_km2 DOUBLE, yogunluk DOUBLE,
                    {metric_cols}, geom VARCHAR)""")
    for mid, ilce_id, nufus, vals in rows:
        sayilar = [vals[m.sayi_kolonu] if m.sayi_kolonu in vals else
                   (None if vals.get(m.kod) is None else round(vals[m.kod])) for m in ORANLAR]
        con.execute(f"INSERT INTO karne_ham VALUES (?, ?, ?, ?, ?, ?, ?, 1.0, ?, {', '.join('?' * len(cols))}, NULL)",
                    [mid, f"M{mid}", f"m{mid}", f"İlçe{ilce_id}", ilce_id, f"ilce{ilce_id}", nufus, nufus,
                     *[vals.get(k) for k in KODLAR], *sayilar])
    con.execute(skor_sql())
    return con


def test_grid_points_fill_the_polygon_and_tiny_ones_get_one_point():
    from shapely.geometry import Polygon, box
    sq = box(0, 0, 300, 300)
    pts = izgara_noktalari(sq, 150)
    assert sorted(map(tuple, pts)) == [(75, 75), (75, 225), (225, 75), (225, 225)]
    # hizalı ızgara: kaydırılmış kare de aynı şehir ızgarasının noktalarını alır
    assert {tuple(p) for p in izgara_noktalari(box(140, 0, 440, 300), 150)} <= {(x, y) for x in (225, 375)
                                                                                 for y in (75, 225)}
    tiny = box(10, 10, 40, 40)   # ızgara noktası düşmez → PointOnSurface
    one = izgara_noktalari(tiny, 150)
    assert one.shape == (1, 2) and tiny.contains(shapely.points(one[0]))
    # L biçimli poligon: noktalar yalnızca içeride
    ell = Polygon([(0, 0), (300, 0), (300, 150), (150, 150), (150, 300), (0, 300)])
    assert sorted(map(tuple, izgara_noktalari(ell, 150))) == [(75, 75), (75, 225), (225, 75)]


def test_grid_distances_are_mean_and_max_over_points():
    from shapely.geometry import Point, box
    mah = [(7, box(0, 0, 300, 300)), (8, box(10_000, 0, 10_030, 30))]
    hedef = {"hastane_m": [Point(75, 75)], "park_m": [box(0, 0, 150, 150)], "okul_m": []}
    out = {r["mahalle_id"]: r for r in izgara_mesafeleri(mah, hedef, 150)}
    a = out[7]
    assert a["nokta_sayisi"] == 4
    # noktalar (75,75) (75,225) (225,75) (225,225) → hastaneye 0, 150, 150, 212.1
    assert a["hastane_m"] == round((0 + 150 + 150 + 150 * 2 ** 0.5) / 4) and a["hastane_m_maks"] == 212
    # parkın içindeki nokta 0; diğerleri kenara 75, 75, 106.1
    assert a["park_m"] == round((0 + 75 + 75 + 75 * 2 ** 0.5) / 4) and a["park_m_maks"] == 106
    assert a["okul_m"] is None and a["okul_m_maks"] is None   # hedef yok
    assert out[8]["nokta_sayisi"] == 1   # küçük mahalle: tek nokta


def make_sayim(rows):
    """rows: [(mahalle_id, ilce_id, nufus, eczane_sayisi)] → oran_sql uygulanmış karne_ham (diğer sayılar 0)."""
    con = duckdb.connect()
    sayi_cols = ", ".join(f"{c} BIGINT" for c in SAYI_KOLONLARI)
    con.execute(f"CREATE TEMP TABLE karne_sayim (mahalle_id INTEGER, ilce_id INTEGER, nufus BIGINT, {sayi_cols}, "
                "geom VARCHAR)")
    for mid, ilce_id, nufus, eczane in rows:
        con.execute(f"INSERT INTO karne_sayim VALUES (?, ?, ?, {', '.join('?' * len(SAYI_KOLONLARI))}, NULL)",
                    [mid, ilce_id, nufus, *[eczane if c == "eczane_sayisi" else 0 for c in SAYI_KOLONLARI]])
    con.execute(oran_sql())
    return {r[0]: r[1:] for r in con.execute(
        "SELECT mahalle_id, eczane_ham_10b, eczane_10b FROM karne_ham").fetchall()}


def test_small_population_ratio_is_pulled_to_district_rate():
    # ilçe 1: 100 bin kişi, 23 eczane → ilçe oranı 2,3 / 10 bin. Küçük mahallede 3 eczane = ham 60 / 10 bin.
    out = make_sayim([(1, 1, 500, 3), (2, 1, 99_500, 20), (3, 2, 0, 1), (4, 2, 10_000, 10)])
    ilce = 23 / 100_000
    ham, duz = out[1]
    assert ham == 60.0
    assert duz == pytest.approx(round(10_000 * (3 + EB_K * ilce) / (500 + EB_K), 2))
    assert 2.3 < duz < 10  # ilçe oranına doğru çekildi
    ham2, duz2 = out[2]
    assert abs(duz2 - ham2) < 0.05  # büyük nüfus: ham değere çok yakın
    assert out[3] == (None, None)  # nüfusu 0: oran yok
    assert out[4][1] == pytest.approx(10.0)  # ilçe 2'nin oranı yalnızca nüfuslu mahalleden: 10 / 10 bin
    assert out[4][0] == 10.0


def row(con, mid):
    cur = con.execute("SELECT * FROM mahalle_karnesi WHERE mahalle_id = ?", [mid])
    return dict(zip([d[0] for d in cur.description], cur.fetchone()))


def test_weights_sum_to_one_and_directions_are_valid():
    assert abs(sum(m.agirlik for m in METRIKLER) - 1.0) < 1e-9
    assert {m.yon for m in METRIKLER} <= {"dusuk", "yuksek"}
    assert all(m.kod.endswith("_m") == (m.yon == "dusuk") for m in METRIKLER)
    assert not any("toplanma_alani" in m.kategoriler for m in METRIKLER)


def test_smaller_distance_gives_higher_percentile_and_score():
    near = dict(ORTA, hastane_m=200)
    far = dict(ORTA, hastane_m=5000)  # yalnızca hastane mesafesi farklı
    con = make_db([(1, 1, 1000, near), (2, 1, 1000, far)])
    a, b = row(con, 1), row(con, 2)
    assert a["p_hastane_m"] > b["p_hastane_m"]
    assert a["erisim_skoru"] > b["erisim_skoru"]


def test_higher_ratio_gives_higher_percentile_and_score():
    con = make_db([(1, 1, 1000, dict(ORTA, eczane_10b=12)), (2, 1, 1000, dict(ORTA, eczane_10b=1))])
    assert row(con, 1)["p_eczane_10b"] > row(con, 2)["p_eczane_10b"]
    assert row(con, 1)["erisim_skoru"] > row(con, 2)["erisim_skoru"]


def test_best_and_worst_get_extreme_scores():
    con = make_db([(1, 1, 1000, IYI), (2, 1, 1000, ORTA), (3, 2, 1000, KOTU)])
    assert row(con, 1)["erisim_skoru"] == 100.0
    assert row(con, 3)["erisim_skoru"] == 0.0
    assert row(con, 1)["erisim_skoru"] > row(con, 2)["erisim_skoru"] > row(con, 3)["erisim_skoru"]


def test_ties_share_the_middle_percentile():
    # park_m: üç mahalle 0 m (parkın içinde), biri 500 m. Eşitler en alt sıranın değil, grubun ortasının yüzdeliğini alır.
    con = make_db([(1, 1, 1000, dict(ORTA, park_m=0)), (2, 1, 1000, dict(ORTA, park_m=0)),
                   (3, 1, 1000, dict(ORTA, park_m=0)), (4, 1, 1000, dict(ORTA, park_m=500))])
    ps = [row(con, i)["p_park_m"] for i in (1, 2, 3, 4)]
    assert ps[0] == ps[1] == ps[2] == pytest.approx(66.7, abs=0.05)  # sıralar 2–4 → orta 3 → (3-1)/3
    assert ps[3] == 0.0


def test_rankings_are_consistent():
    rows = [(i, 1 + i % 3, 1000 + i, {k: (v * (1 + i) if k.endswith("_m") else v / (1 + i))
                                     for k, v in ORTA.items()}) for i in range(1, 13)]
    rows.append((99, 1, 0, ORTA))  # nüfusu 0: hesaplanmaz
    con = make_db(rows)
    data = con.execute("SELECT mahalle_id, ilce_id, erisim_skoru, istanbul_sira, istanbul_toplam, ilce_sira, "
                       "ilce_toplam FROM mahalle_karnesi WHERE erisim_skoru IS NOT NULL "
                       "ORDER BY erisim_skoru DESC").fetchall()
    assert [r[3] for r in data] == sorted(r[3] for r in data) and data[0][3] == 1
    assert all(r[4] == 12 for r in data)
    for ilce in {r[1] for r in data}:
        mine = [r for r in data if r[1] == ilce]
        assert [r[5] for r in mine] == list(range(1, len(mine) + 1))
        assert all(r[6] == len(mine) for r in mine)
    skipped = row(con, 99)
    assert skipped["erisim_skoru"] is None and skipped["istanbul_sira"] is None and skipped["ilce_sira"] is None


def test_tied_ratios_get_the_lowest_percentile_and_zero_is_always_weak():
    # (düzeltilmiş oran, park sayısı). 1 ve 3: parkı yok ama düzeltme oranı ilçe oranına çekmiş (0,8 ve 0,3);
    # 0,8 sayısı 1 olan 2 ve 4'ün oranından büyük olsa da sıfırlar en altta ve eşit kalır.
    vals = [(0.8, 0), (0.5, 1), (0.3, 0), (0.6, 1), (5, 5), (5, 5), (9, 9)]
    rows = [(i, 1, 1000, dict(ORTA, park_10b=v, park_sayisi=s)) for i, (v, s) in enumerate(vals, start=1)]
    con = make_db(rows)
    ps = {i: row(con, i)["p_park_10b"] for i in range(1, 8)}
    assert ps[1] == ps[3] == 0.0
    assert 0 < ps[2] < ps[4] < ps[5]
    assert ps[5] == ps[6] < ps[7] == 100.0  # eşitler grubun en düşük yüzdeliği
    assert ps[5] == pytest.approx(100 * 4 / 6, abs=0.05)
    k = karne(con, 1)
    assert next(m for m in k["metrikler"] if m["kod"] == "park_10b")["sinif"] == "zayif"


def test_mean_replaces_zero_median_as_reference():
    # sağlık: 5 mahallenin 3'ünde 0 → medyan 0, çizgi ortalamayı gösterir
    rows = [(i, 1, 1000, dict(ORTA, saglik_10b=v)) for i, v in enumerate([0, 0, 0, 2, 8], start=1)]
    k = karne(make_db(rows), 4)
    s = next(m for m in k["metrikler"] if m["kod"] == "saglik_10b")
    assert s["istanbul_medyan"] == 0 and s["istanbul_referans_tur"] == "ortalama"
    assert s["istanbul_referans"] == pytest.approx(2.0)          # (0+0+0+2+8) / 5
    assert s["referans_yuzdelik"] == pytest.approx(75.0)         # 3 mahalle ortalamanın altında, n-1 = 4
    e = next(m for m in k["metrikler"] if m["kod"] == "hastane_m")
    assert e["istanbul_referans_tur"] == "medyan" and e["referans_yuzdelik"] == 50.0


def test_sinif_boundaries():
    assert sinif(90) == "iyi" and sinif(67) == "iyi" and sinif(66.9) == "orta"
    assert sinif(33) == "orta" and sinif(32.9) == "zayif" and sinif(0) == "zayif"
    assert sinif(None) is None


def test_karne_includes_medians():
    con = make_db([(1, 1, 1000, IYI), (2, 1, 1000, ORTA), (3, 2, 1000, KOTU)])
    k = karne(con, 1)
    assert k["istanbul_sira"] == 1 and k["istanbul_toplam"] == 3 and k["ilce_toplam"] == 2
    h = next(m for m in k["metrikler"] if m["kod"] == "hastane_m")
    assert h["deger"] == 100 and h["istanbul_medyan"] == 800 and h["ilce_medyan"] == 450 and h["sinif"] == "iyi"
    e = next(m for m in k["metrikler"] if m["kod"] == "eczane_10b")
    assert e["sayi"] == 50 and e["sayi_ad"] == "eczane" and "sayi" not in h
    assert k["eb_k"] == EB_K
    assert k["geometry"] is None and k["satir"]["ad"] == "M1"
    assert karne(con, 12345) is None


# ---- /api/karne ----
def _client(con):
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from app import main
    main.state["db"] = SimpleNamespace(cursor=con.cursor)
    return TestClient(main.app)


def test_api_karne_returns_scorecard_with_medians():
    con = make_db([(1, 1, 1000, IYI), (2, 1, 1000, ORTA), (3, 2, 1000, KOTU)])
    r = _client(con).get("/api/karne/2")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["mahalle_id"] == 2 and d["ad"] == "M2" and d["istanbul_sira"] == 2 and d["ilce_sira"] == 2
    assert [m["kod"] for m in d["metrikler"]] == KODLAR
    rayli = next(m for m in d["metrikler"] if m["kod"] == "rayli_m")
    assert rayli["deger"] == 800 and rayli["istanbul_medyan"] == 800 and rayli["yon"] == "dusuk"
    assert rayli["agirlik"] == 0.15 and rayli["sinif"] in ("iyi", "orta", "zayif")
    assert d["satir"]["erisim_skoru"] == d["erisim_skoru"]


def test_api_karne_unknown_and_missing_table():
    con = make_db([(1, 1, 1000, IYI)])
    assert _client(con).get("/api/karne/999").status_code == 404
    assert _client(con).get("/api/karne/abc").status_code == 422
    assert _client(duckdb.connect()).get("/api/karne/1").status_code == 503


def test_api_karne_bul_by_name_and_district():
    # sohbetteki karne sonucundan / önerisinden panel açmak için: ad (+ ilçe) → mahalle_id
    con = make_db([(1, 1, 1000, IYI), (2, 1, 1000, ORTA), (3, 2, 1000, KOTU)])
    con.execute("CREATE MACRO norm(s) AS trim(strip_accents(lower(replace(replace(replace(s, 'İ', 'i'), 'I', 'i'), "
                "'ı', 'i'))))")
    con.execute("UPDATE mahalle_karnesi SET ad = 'Bir Mahallesi', ad_norm = 'bir' WHERE mahalle_id IN (1, 3)")
    c = _client(con)
    assert c.get("/api/karne-bul", params={"ad": "M2"}).json()["mahalle_id"] == 2
    # aynı ad iki ilçede: ilçesiz belirsiz (409, seçeneklerle), ilçeyle tek
    r = c.get("/api/karne-bul", params={"ad": "Bir Mahallesi"})
    assert r.status_code == 409 and len(r.json()["detail"]["secenekler"]) == 2
    assert c.get("/api/karne-bul", params={"ad": "BİR mahallesi", "ilce": "İlçe2"}).json()["mahalle_id"] == 3
    assert c.get("/api/karne-bul", params={"ad": "Yok"}).status_code == 404


# ---- gerçek veritabanı (varsa): 961 mahallenin hepsi hesaplanmış ve yön mantıklı ----
REAL_DB = Path(os.getenv("DB_PATH", Path(__file__).resolve().parents[1] / "data" / "istanbul.duckdb"))


def _real():
    if not REAL_DB.exists():
        pytest.skip("veritabanı yok")
    try:
        con = duckdb.connect(str(REAL_DB), read_only=True)
    except duckdb.Error as e:
        pytest.skip(f"veritabanı açılamadı: {e}")
    if not con.execute("SELECT count(*) FROM information_schema.tables WHERE table_name = 'mahalle_karnesi'").fetchone()[0]:
        pytest.skip("mahalle_karnesi tablosu yok (scripts/04_build_scorecard.py)")
    return con


def test_real_scorecard_is_complete_and_directional():
    con = _real()
    n, ok, mah = con.execute("SELECT count(*), count(erisim_skoru), (SELECT count(*) FROM mahalleler) "
                             "FROM mahalle_karnesi").fetchone()
    assert n == ok == mah
    # her metrikte: daha iyi değer (kısa mesafe / yüksek oran) hiçbir zaman daha düşük yüzdelik almaz
    for m in METRIKLER:
        order = "ASC" if m.yon == "dusuk" else "DESC"
        ps = [r[0] for r in con.execute(
            f"SELECT p_{m.kod} FROM mahalle_karnesi ORDER BY {anahtar_sql(m)} {order}").fetchall()]
        assert ps == sorted(ps, reverse=True), m.kod
    # sayısı 0 olan her mahalle zayıf
    for m in ORANLAR:
        assert con.execute(f"SELECT max(p_{m.kod}) FROM mahalle_karnesi WHERE {m.sayi_kolonu} = 0").fetchone()[0] < 33
