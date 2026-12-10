"""app/sqlinfo.py: sonucun kaynağı/kategorisi ve referans yer çıkarımı."""
from pathlib import Path

import pytest

from app.sqlinfo import outer_categories, reference_specs, result_poi_alias

ISKELE = ("SELECT p.ad, p.mahalle, p.geom FROM poi p WHERE p.kategori = 'eczane' AND EXISTS (SELECT 1 FROM poi r "
          "WHERE r.kategori = 'iskele' AND r.ad_norm IN (norm('Kadıköy'), norm('Kadıköy İskelesi')) "
          "AND ST_DWithin(p.geom_m, r.geom_m, 500))")
TAKSIM = ("SELECT p.ad, p.geom FROM poi p WHERE p.kategori IN ('metro_istasyonu', 'tramvay_duragi') AND EXISTS "
          "(SELECT 1 FROM yerler y WHERE y.ad_norm = norm('Taksim') AND ST_DWithin(p.geom_m, y.geom_m, 1000))")
JOIN = ("SELECT p.ad, p.geom FROM poi p, yerler y WHERE p.kategori = 'kafe' AND y.ad_norm = norm('Moda') "
        "AND ST_Distance(p.geom_m, y.geom_m) <= 400")
ILCE = "SELECT p.ad, p.geom FROM poi p WHERE p.kategori = 'eczane' AND p.ilce_norm = norm('Kadıköy')"
MAHALLE = ("SELECT m.ad, m.geom FROM mahalleler m WHERE NOT EXISTS "
           "(SELECT 1 FROM poi x WHERE x.kategori = 'eczane' AND x.mahalle_id = m.id)")
KONUM = ("WITH k AS (SELECT ST_Point(29.0, 41.0) AS g) SELECT p.ad, p.geom FROM poi p, k "
         "WHERE p.kategori = 'eczane' ORDER BY ST_Distance(p.geom_m, k.g) LIMIT 3")


def test_result_alias_is_outer_poi_only():
    assert result_poi_alias(ISKELE) == "p" and result_poi_alias(JOIN) == "p" and result_poi_alias(KONUM) == "p"
    assert result_poi_alias(MAHALLE) is None          # poi yalnızca alt sorguda
    assert result_poi_alias("SELECT y.ad, y.geom FROM yerler y") is None


def test_outer_categories_ignore_exists():
    assert outer_categories(ISKELE) == ["eczane"]     # 'iskele' referans yere ait
    assert outer_categories(TAKSIM) == ["metro_istasyonu", "tramvay_duragi"]
    assert outer_categories(ILCE) == ["eczane"]
    assert outer_categories(MAHALLE) == []


def test_reference_specs():
    (r,) = reference_specs(ISKELE)
    assert r["tablo"] == "poi" and r["mesafe_m"] == 500 and "ad_norm IN" in r["kosul"] and "kategori = 'iskele'" in r["kosul"]
    (r,) = reference_specs(TAKSIM)
    assert r["tablo"] == "yerler" and r["mesafe_m"] == 1000
    (r,) = reference_specs(JOIN)
    assert r["tablo"] == "yerler" and r["mesafe_m"] == 400 and "geom_m" not in r["kosul"]
    assert reference_specs(ILCE) == [] and reference_specs(MAHALLE) == [] and reference_specs(KONUM) == []


def test_reference_specs_by_resolved_id():
    # sunucunun çözdüğü kayıt kimliğiyle yazılan sorgu da haritada referans işaretçisi verir
    sql = ("SELECT p.ad, p.kategori, p.geom FROM poi p WHERE p.kategori = 'eczane' AND EXISTS (SELECT 1 FROM poi r "
           "WHERE r.id = 9717 AND ST_DWithin(p.geom_m, r.geom_m, 300))")
    (r,) = reference_specs(sql)
    assert r["tablo"] == "poi" and r["mesafe_m"] == 300 and "id = 9717" in r["kosul"]
    # sonuç tablosunun kendi id'si referans değildir
    assert reference_specs("SELECT p.ad, p.geom FROM poi p WHERE p.id = 5") == []


DB = Path(__file__).resolve().parents[1] / "data" / "istanbul.duckdb"
needs_db = pytest.mark.skipif(not DB.exists(), reason="data/istanbul.duckdb yok")


@pytest.fixture(scope="module")
def db():
    from app.db import Database
    d = Database(str(DB))
    yield d
    d.con.close()


def _cats(res):
    return {f["properties"].get("kategori") for f in res["geojson"]["features"]}


@needs_db
def test_category_added_from_outer_filter(db):
    from app.sqlinfo import add_poi_category
    res = db.run(ISKELE)
    assert add_poi_category(res, ISKELE, db.con) == "tek_kategori"
    assert _cats(res) == {"eczane"} and res["columns"][:2] == ["ad", "kategori"]
    assert all(r["kategori"] == "eczane" for r in res["rows"])


@needs_db
def test_category_by_geometry_for_several_categories(db):
    from app.sqlinfo import add_poi_category
    res = db.run(TAKSIM)
    assert add_poi_category(res, TAKSIM, db.con) == "geometri"
    assert _cats(res) <= {"metro_istasyonu", "tramvay_duragi"} and None not in _cats(res)


@needs_db
def test_category_by_id(db):
    from app.sqlinfo import add_poi_category
    sql = "SELECT p.id, p.ad, p.geom FROM poi p WHERE p.kategori IN ('kafe', 'restoran') AND p.ilce_norm = norm('Adalar')"
    res = db.run(sql)
    assert add_poi_category(res, sql, db.con) == "id" and _cats(res) == {"kafe", "restoran"}


@needs_db
def test_existing_category_and_non_poi_untouched(db):
    from app.sqlinfo import add_poi_category
    sql = "SELECT p.ad, p.kategori, p.geom FROM poi p WHERE p.kategori = 'eczane' AND p.ilce_norm = norm('Adalar')"
    res = db.run(sql)
    assert add_poi_category(res, sql, db.con) is None and res["columns"].count("kategori") == 1
    res = db.run(MAHALLE)
    assert add_poi_category(res, MAHALLE, db.con) is None and "kategori" not in res["columns"]


@needs_db
def test_reference_places(db):
    from app.sqlinfo import reference_places
    (r,) = reference_places(ISKELE, db.con)
    assert r["ad"] == "Kadıköy" and r["tur"] == "iskele" and r["mesafe_m"] == 500 and r["geometry"]["type"] == "Point"
    refs = reference_places(TAKSIM, db.con)
    assert refs and all(x["tur"] == "yer" and x["mesafe_m"] == 1000 for x in refs)
    assert reference_places(ILCE, db.con) == []
