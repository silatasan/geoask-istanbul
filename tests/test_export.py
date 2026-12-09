"""Shapefile / GeoPackage dışa aktarma ve /api/export (sahte DB ile; spatial eklenti gerekmez)."""
import io
import zipfile

import geopandas as gpd
import pyogrio
import pytest
from fastapi.testclient import TestClient

from app import main
from app.errors import QueryError
from app.export import ExportError, safe_stem, shp_field_names, split_by_geometry, to_geopackage, to_shapefile_zip

POLY = {"type": "Polygon", "coordinates": [[[29.0, 41.0], [29.1, 41.0], [29.1, 41.1], [29.0, 41.0]]]}
MPOLY = {"type": "MultiPolygon", "coordinates": [POLY["coordinates"]]}
PT = {"type": "Point", "coordinates": [29.0251, 40.9903]}
COLS = ["ad", "eczane_sayisi", "eczane_sayisi_10bin", "nufus", "deger"]


def feat(geom, **props):
    return {"type": "Feature", "geometry": geom, "properties": props}


ILCELER = {"type": "FeatureCollection", "features": [
    feat(POLY, ad="Kadıköy", eczane_sayisi=489, eczane_sayisi_10bin=10.66, nufus=458573, deger=10.66),
    feat(MPOLY, ad="Şişli", eczane_sayisi=176, eczane_sayisi_10bin=6.72, nufus=261959, deger=6.72),
    feat(POLY, ad="Üsküdar", eczane_sayisi=195, eczane_sayisi_10bin=3.79, nufus=None, deger=3.79),
]}
KARISIK = {"type": "FeatureCollection", "features": ILCELER["features"] + [
    feat(PT, ad="Göztepe Eczanesi", eczane_sayisi=1, eczane_sayisi_10bin=None, nufus=None, deger=None)]}


# ---------- birim ----------

@pytest.mark.parametrize("raw,expected", [
    ("Kadıköy Eczaneleri 2026", "kadikoy-eczaneleri-2026"), ("../../etc/passwd", "etc-passwd"),
    ("", "geoask-sonuc"), (None, "geoask-sonuc"), ("ŞİŞLİ çağlayan", "sisli-caglayan"), ("x" * 300, "x" * 80),
])
def test_safe_stem(raw, expected):
    assert safe_stem(raw) == expected


def test_shp_field_names_are_short_unique_and_ascii():
    names = shp_field_names(["ad", "eczane_sayisi", "eczane_sayisi_10bin", "eczane_sayisi_1000", "nüfus_yoğunluğu",
                             "10bin_kisiye", "Ad", "en yakın (m)"])
    assert names["ad"] == "ad" and names["eczane_sayisi"] == "eczane_say"
    assert names["eczane_sayisi_10bin"] == "eczane_s_1" and names["eczane_sayisi_1000"] == "eczane_s_2"
    assert names["nüfus_yoğunluğu"] == "nufus_yogu" and names["10bin_kisiye"] == "f_10bin_ki"
    assert names["Ad"] == "Ad_1" and names["en yakın (m)"] == "en_yakin_m"
    vals = list(names.values())
    assert all(len(v) <= 10 and v.isascii() for v in vals)
    assert len({v.lower() for v in vals}) == len(vals)


def test_split_by_geometry_groups_families_and_keeps_column_order():
    groups = split_by_geometry(KARISIK, COLS)
    assert set(groups) == {"alan", "nokta"}
    assert len(groups["alan"]) == 3 and len(groups["nokta"]) == 1
    assert list(groups["alan"].columns) == COLS + ["geometry"]
    assert groups["alan"].crs.to_epsg() == 4326


def test_no_geometry_is_an_error():
    with pytest.raises(ExportError):
        to_geopackage({"type": "FeatureCollection", "features": []}, ["ad"], "x")


def _read_zip(data: bytes, tmp_path):
    z = zipfile.ZipFile(io.BytesIO(data))
    z.extractall(tmp_path)
    return z


def test_shapefile_zip_contents_and_roundtrip(tmp_path):
    z = _read_zip(to_shapefile_zip(ILCELER, COLS, "ilce-eczane"), tmp_path)
    assert sorted(z.namelist()) == sorted([f"ilce-eczane{e}" for e in (".shp", ".shx", ".dbf", ".prj", ".cpg")]
                                          + ["alanlar.txt"])
    assert z.read("ilce-eczane.cpg").decode().strip().upper() in ("UTF-8", "UTF8")
    assert "WGS" in z.read("ilce-eczane.prj").decode()
    alanlar = z.read("alanlar.txt").decode("utf-8")
    assert "eczane_s_1\teczane_sayisi_10bin" in alanlar and "ilce-eczane.shp\talan\t3 kayıt" in alanlar

    gdf = gpd.read_file(tmp_path / "ilce-eczane.shp")
    assert len(gdf) == 3 and gdf.crs.to_epsg() == 4326
    assert list(gdf["ad"]) == ["Kadıköy", "Şişli", "Üsküdar"]
    assert list(gdf.columns[:-1]) == ["ad", "eczane_say", "eczane_s_1", "nufus", "deger"]
    assert set(gdf.geom_type) <= {"Polygon", "MultiPolygon"}


def test_shapefile_zip_mixed_geometry_one_shapefile_per_type(tmp_path):
    z = _read_zip(to_shapefile_zip(KARISIK, COLS, "karisik"), tmp_path)
    shps = sorted(n for n in z.namelist() if n.endswith(".shp"))
    assert shps == ["karisik_alan.shp", "karisik_nokta.shp"]
    for stem in ("karisik_alan", "karisik_nokta"):
        assert {f"{stem}{e}" for e in (".shp", ".shx", ".dbf", ".prj", ".cpg")} <= set(z.namelist())
    nokta = gpd.read_file(tmp_path / "karisik_nokta.shp")
    assert list(nokta["ad"]) == ["Göztepe Eczanesi"] and list(nokta.geom_type) == ["Point"]


def test_geopackage_single_and_mixed(tmp_path):
    p = tmp_path / "a.gpkg"
    p.write_bytes(to_geopackage(ILCELER, COLS, "ilce-eczane"))
    assert [l[0] for l in pyogrio.list_layers(p)] == ["ilce-eczane"]
    gdf = gpd.read_file(p)
    assert len(gdf) == 3 and gdf.crs.to_epsg() == 4326 and "eczane_sayisi_10bin" in gdf.columns
    assert list(gdf["ad"]) == ["Kadıköy", "Şişli", "Üsküdar"]

    p2 = tmp_path / "b.gpkg"
    p2.write_bytes(to_geopackage(KARISIK, COLS, "karisik"))
    assert sorted(l[0] for l in pyogrio.list_layers(p2)) == ["karisik_alan", "karisik_nokta"]


# ---------- /api/export ----------

class FakeDB:
    def __init__(self, fc=ILCELER, cols=COLS):
        self.fc, self.cols, self.calls = fc, cols, []

    def run(self, sql):
        self.calls.append(sql)
        if "olmayan_kolon" in sql:
            raise QueryError('Binder Error: Referenced column "olmayan_kolon" not found')
        return {"columns": self.cols, "rows": [f["properties"] for f in self.fc["features"]],
                "row_count": len(self.fc["features"]), "truncated": False, "geojson": self.fc}


@pytest.fixture
def client():
    db = FakeDB()
    main.state["db"] = db
    main.limiter.hits.clear()
    c = TestClient(main.app)
    c.db = db
    return c


SQL = "SELECT i.ad, i.geom FROM ilceler i"


@pytest.mark.parametrize("sql", [
    "DROP TABLE poi", "SELECT 1; DROP TABLE poi", "SELECT * FROM read_csv('/etc/passwd')",
    "COPY poi TO 'x.shp' (FORMAT GDAL, DRIVER 'ESRI Shapefile')", "SELECT * FROM kullanicilar",
    "SELECT getenv('GEMINI_API_KEY')",
])
def test_export_rejects_unsafe_sql_without_running_it(client, sql):
    r = client.post("/api/export", json={"sql": sql, "format": "shp"})
    assert r.status_code == 422 and "dışa aktarılamadı" in r.json()["detail"]["mesaj"]
    assert client.db.calls == []


def test_export_query_error_is_422(client):
    r = client.post("/api/export", json={"sql": "SELECT olmayan_kolon, geom FROM poi", "format": "gpkg"})
    assert r.status_code == 422 and "olmayan_kolon" in r.json()["detail"]["mesaj"]


@pytest.mark.parametrize("body", [{"sql": SQL, "format": "kml"}, {"sql": SQL}, {"sql": "", "format": "shp"}])
def test_export_invalid_request(client, body):
    assert client.post("/api/export", json=body).status_code == 422


def test_export_shp_zip_response(client, tmp_path):
    r = client.post("/api/export", json={"sql": SQL, "format": "shp", "ad": "İlçelere göre eczane"})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/zip"
    assert 'filename="ilcelere-gore-eczane-wgs84.zip"' in r.headers["content-disposition"]
    assert r.headers["x-satir-sayisi"] == "3"
    z = _read_zip(r.content, tmp_path)
    assert {"ilcelere-gore-eczane-wgs84.shp", "ilcelere-gore-eczane-wgs84.shx", "ilcelere-gore-eczane-wgs84.dbf",
            "ilcelere-gore-eczane-wgs84.prj", "ilcelere-gore-eczane-wgs84.cpg", "alanlar.txt"} == set(z.namelist())
    assert list(gpd.read_file(tmp_path / "ilcelere-gore-eczane-wgs84.shp")["ad"]) == ["Kadıköy", "Şişli", "Üsküdar"]
    assert client.db.calls == [SQL]  # guard'dan geçen SQL çalıştı


def test_export_gpkg_response(client, tmp_path):
    r = client.post("/api/export", json={"sql": SQL, "format": "gpkg"})
    assert r.status_code == 200 and r.headers["content-type"] == "application/geopackage+sqlite3"
    assert 'filename="geoask-sonuc-wgs84.gpkg"' in r.headers["content-disposition"]
    p = tmp_path / "x.gpkg"
    p.write_bytes(r.content)
    assert len(gpd.read_file(p)) == 3


def test_export_without_geometry_is_422(client):
    client.db.fc = {"type": "FeatureCollection", "features": []}
    r = client.post("/api/export", json={"sql": "SELECT ad FROM ilceler", "format": "gpkg"})
    assert r.status_code == 422 and "geometri yok" in r.json()["detail"]["mesaj"]


def test_export_counts_towards_rate_limit(client, monkeypatch):
    monkeypatch.setattr(main.limiter, "per_hour", 2)
    assert client.post("/api/export", json={"sql": SQL, "format": "gpkg"}).status_code == 200
    assert client.post("/api/export", json={"sql": SQL, "format": "shp"}).status_code == 200
    assert client.post("/api/export", json={"sql": SQL, "format": "shp"}).status_code == 429
    assert len(client.db.calls) == 2
