"""Mahalle karnesi skoru: yön (uzaklık küçük = iyi), eşitlikler, sıralama tutarlılığı. Spatial eklenti gerekmez:
skor adımı (skor_sql) düz sayılardan oluşan karne_ham tablosu üzerinde çalışır."""
import os
from pathlib import Path

import duckdb
import pytest

from app.scorecard import METRIKLER, karne, sinif, skor_sql

KODLAR = [m.kod for m in METRIKLER]
IYI = {m.kod: (100 if m.yon == "dusuk" else 50) for m in METRIKLER}    # kısa mesafe, yüksek oran
ORTA = {m.kod: (800 if m.yon == "dusuk" else 5) for m in METRIKLER}
KOTU = {m.kod: (9000 if m.yon == "dusuk" else 0) for m in METRIKLER}


def make_db(rows):
    """rows: [(mahalle_id, ilce_id, nufus, {metrik: değer})] → mahalle_karnesi tablosu olan bellek içi DB."""
    con = duckdb.connect()
    metric_cols = ", ".join(f"{k} DOUBLE" for k in KODLAR)
    con.execute(f"""CREATE TEMP TABLE karne_ham (mahalle_id INTEGER, ad VARCHAR, ad_norm VARCHAR, ilce VARCHAR,
                    ilce_id INTEGER, ilce_norm VARCHAR, nufus BIGINT, alan_km2 DOUBLE, yogunluk DOUBLE,
                    {metric_cols}, geom VARCHAR)""")
    for mid, ilce_id, nufus, vals in rows:
        con.execute(f"INSERT INTO karne_ham VALUES (?, ?, ?, ?, ?, ?, ?, 1.0, ?, {', '.join('?' * len(KODLAR))}, NULL)",
                    [mid, f"M{mid}", f"m{mid}", f"İlçe{ilce_id}", ilce_id, f"ilce{ilce_id}", nufus, nufus,
                     *[vals.get(k) for k in KODLAR]])
    con.execute(skor_sql())
    return con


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


def test_sinif_boundaries():
    assert sinif(90) == "iyi" and sinif(66.7) == "iyi" and sinif(50) == "orta" and sinif(10) == "zayif"
    assert sinif(None) is None


def test_karne_includes_medians():
    con = make_db([(1, 1, 1000, IYI), (2, 1, 1000, ORTA), (3, 2, 1000, KOTU)])
    k = karne(con, 1)
    assert k["istanbul_sira"] == 1 and k["istanbul_toplam"] == 3 and k["ilce_toplam"] == 2
    h = next(m for m in k["metrikler"] if m["kod"] == "hastane_m")
    assert h["deger"] == 100 and h["istanbul_medyan"] == 800 and h["ilce_medyan"] == 450 and h["sinif"] == "iyi"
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
    # her uzaklık metriğinde: daha kısa mesafe hiçbir zaman daha düşük yüzdelik almaz
    for m in METRIKLER:
        order = "ASC" if m.yon == "dusuk" else "DESC"
        ps = [r[0] for r in con.execute(f"SELECT p_{m.kod} FROM mahalle_karnesi ORDER BY {m.kod} {order}").fetchall()]
        assert ps == sorted(ps, reverse=True), m.kod
