import pytest

from app.errors import UnsafeSQL
from app.guard import validate

OK = [
    "SELECT p.ad, p.geom FROM poi p WHERE p.kategori = 'eczane' AND p.ilce_norm = norm('Kadıköy')",
    """SELECT o.ad, o.geom FROM poi o WHERE o.kategori='okul'
       AND EXISTS (SELECT 1 FROM poi m WHERE m.kategori='metro_istasyonu' AND ST_DWithin(o.geom_m, m.geom_m, 500))""",
    """WITH c AS (SELECT ilce_id, count(*) AS n FROM poi WHERE kategori='park' GROUP BY 1)
       SELECT i.ad, c.n AS deger, i.geom FROM ilceler i JOIN c ON c.ilce_id = i.id;""",
    "SELECT ad FROM mahalleler UNION ALL SELECT ad FROM ilceler",
    "SELECT ST_Transform(ST_Buffer(ST_Transform(ST_Point(29,41),'EPSG:4326','EPSG:32635', always_xy := true),1000),'EPSG:32635','EPSG:4326', always_xy := true) AS geom",
    "SELECT r.range AS i FROM range(10) r",
    "SELECT k.ad, k.erisim_skoru AS deger, k.geom FROM mahalle_karnesi k WHERE k.ilce_norm = norm('Kadıköy') "
    "ORDER BY k.erisim_skoru DESC LIMIT 5",
]

BAD = [
    "DROP TABLE poi",
    "DELETE FROM poi",
    "INSERT INTO poi (ad) VALUES ('x')",
    "UPDATE poi SET ad = 'x'",
    "SELECT 1; DROP TABLE poi",
    "SELECT * FROM read_csv('/etc/passwd')",
    "SELECT * FROM '/etc/passwd'",
    "SELECT * FROM st_read('x.shp')",
    "ATTACH 'x.db' AS x",
    "COPY poi TO 'out.csv'",
    "PRAGMA database_list",
    "SET enable_external_access = true",
    "SELECT * FROM information_schema.tables",
    "SELECT * FROM kullanicilar",
    "SELECT getenv('ANTHROPIC_API_KEY')",
    "SELECT * FROM duckdb_settings()",
    "INSTALL httpfs",
    "",
]


@pytest.mark.parametrize("sql", OK)
def test_allows_safe_selects(sql):
    assert validate(sql)


@pytest.mark.parametrize("sql", BAD)
def test_blocks_unsafe(sql):
    with pytest.raises(UnsafeSQL):
        validate(sql)
