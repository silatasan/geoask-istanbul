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
        CREATE TABLE poi AS SELECT * FROM (VALUES
            ('park', ST_GeomFromText('POLYGON((29.002 40.982, 29.012 40.982, 29.012 40.990, 29.002 40.990, 29.002 40.982))')),
            ('metro_istasyonu', ST_GeomFromText('POINT(29.020 40.990)')),
            ('otobus_duragi', ST_GeomFromText('POINT(29.040 40.985)'))
        ) t(kategori, geom);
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
