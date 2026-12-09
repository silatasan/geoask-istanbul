"""Koordinat sistemi seçimi: pyproj dönüşüm doğruluğu ve projeksiyonlu Shapefile / GeoPackage / CSV."""
import io
import zipfile

import geopandas as gpd
import pyogrio
import pytest
from fastapi.testclient import TestClient
from pyproj import CRS, Geod, Proj

from app import main
from app.export import CRS_OPTIONS, crs_stem, to_csv, to_geopackage, to_shapefile_zip, transform_coords

# Bilinen noktalar (boylam, enlem; WGS84 / TUREF farkı < 1 cm, TUREF ≈ ITRF96)
NOKTALAR = {
    "Galata Kulesi": (28.974163, 41.025650),
    "Kız Kulesi": (29.004110, 41.021130),
    "Ayasofya": (28.980175, 41.008583),
    "Silivri (TM30 dışı)": (28.246440, 41.073950),
}
# PROJ'un doğrudan tanımları (EPSG kayıtlarındaki parametreler)
DOGRUDAN = {
    "EPSG:5254": "+proj=tmerc +lat_0=0 +lon_0=30 +k=1 +x_0=500000 +y_0=0 +ellps=GRS80 +units=m +no_defs",
    "EPSG:5253": "+proj=tmerc +lat_0=0 +lon_0=27 +k=1 +x_0=500000 +y_0=0 +ellps=GRS80 +units=m +no_defs",
    "EPSG:32635": "+proj=utm +zone=35 +datum=WGS84 +units=m +no_defs",
}
GEOD = Geod(ellps="WGS84")


def gidis_donus(crs):
    """4326 → crs → 4326: her nokta için (x, y, geri dönüş hatası metre)."""
    from app.export import transformer
    back = transformer("EPSG:4326", crs)
    out = {}
    for ad, (lon, lat) in NOKTALAR.items():
        x, y = transform_coords(lon, lat, crs)
        lon2, lat2 = back.transform(x, y)
        _, _, hata = GEOD.inv(lon, lat, lon2, lat2)
        out[ad] = (x, y, hata)
    return out


@pytest.mark.parametrize("crs", ["EPSG:5254", "EPSG:5253", "EPSG:32635"])
def test_roundtrip_under_1cm_and_equal_to_direct_proj(crs):
    direct = Proj(DOGRUDAN[crs])
    for ad, (x, y, hata) in gidis_donus(crs).items():
        assert hata < 0.01, f"{ad}: {hata} m"
        dx, dy = direct(*NOKTALAR[ad])
        assert abs(x - dx) < 1e-6 and abs(y - dy) < 1e-6, f"{ad}: {(x, y)} != {(dx, dy)}"


def test_tm30_known_values_are_easting_northing():
    x, y = transform_coords(*NOKTALAR["Galata Kulesi"], "EPSG:5254")
    # TM30: orta meridyen 30°D, yalancı doğu 500 000 m; Galata (28,97°D) meridyenin ~86 km batısında
    assert 413_000 < x < 415_000 and 4_542_000 < y < 4_544_000


def test_crs_stem():
    assert crs_stem("kadikoy-eczaneler", "EPSG:5254") == "kadikoy-eczaneler-tm30"
    assert crs_stem("x-tm30", "EPSG:5254") == "x-tm30"
    assert [v[0] for v in CRS_OPTIONS.values()] == ["wgs84", "utm35n", "tm30", "tm27"]


PT = {"type": "Feature", "geometry": {"type": "Point", "coordinates": list(NOKTALAR["Galata Kulesi"])},
      "properties": {"ad": "Galata Kulesi", "deger": 1.5}}
POLY = {"type": "Feature", "geometry": {"type": "Polygon", "coordinates": [[[29.0, 41.0], [29.01, 41.0],
                                                                            [29.01, 41.01], [29.0, 41.0]]]},
        "properties": {"ad": "Üçgen", "deger": None}}
FC = {"type": "FeatureCollection", "features": [PT]}


def test_shapefile_tm30_prj_and_coordinates(tmp_path):
    z = zipfile.ZipFile(io.BytesIO(to_shapefile_zip(FC, ["ad", "deger"], "galata-tm30", "EPSG:5254")))
    z.extractall(tmp_path)
    prj = z.read("galata-tm30.prj").decode()
    assert "TM30" in prj and "TUREF" in prj and "Transverse_Mercator" in prj
    assert "Central_Meridian\",30" in prj.replace(" ", "")
    assert "TUREF / TM30 (EPSG:5254)" in z.read("alanlar.txt").decode("utf-8")
    gdf = gpd.read_file(tmp_path / "galata-tm30.shp")
    assert CRS(gdf.crs).equals(CRS.from_epsg(5254), ignore_axis_order=True)
    x, y = transform_coords(*NOKTALAR["Galata Kulesi"], "EPSG:5254")
    assert abs(gdf.geometry[0].x - x) < 1e-6 and abs(gdf.geometry[0].y - y) < 1e-6


@pytest.mark.parametrize("crs", ["EPSG:5254", "EPSG:5253", "EPSG:32635"])
def test_geopackage_srs(tmp_path, crs):
    p = tmp_path / "a.gpkg"
    p.write_bytes(to_geopackage(FC, ["ad", "deger"], "a", crs))
    assert pyogrio.read_info(p)["crs"] == crs
    gdf = gpd.read_file(p)
    x, y = transform_coords(*NOKTALAR["Galata Kulesi"], crs)
    assert abs(gdf.geometry[0].x - x) < 1e-6 and abs(gdf.geometry[0].y - y) < 1e-6


def test_csv_projected_has_x_y_in_metres():
    res = {"columns": ["ad", "deger"], "geojson": {"type": "FeatureCollection", "features": [PT, POLY]}}
    text = to_csv(res, "EPSG:5254").decode("utf-8")
    assert text.startswith("﻿")
    lines = text.lstrip("﻿").split("\r\n")
    assert lines[0] == "ad;deger;x;y;wkt"
    x, y = transform_coords(*NOKTALAR["Galata Kulesi"], "EPSG:5254")
    assert lines[1] == f"Galata Kulesi;1,5;{x:.3f};{y:.3f};".replace(".", ",").replace(",3f", "")
    assert lines[2].startswith("Üçgen;;;;POLYGON ((")
    first = lines[2].split("((")[1].split(",")[0].split()   # WKT'de ondalık ayırıcı nokta kalır
    px, py = transform_coords(29.0, 41.0, "EPSG:5254")
    assert abs(float(first[0]) - px) < 0.001 and abs(float(first[1]) - py) < 0.001


def test_csv_wgs84_has_lon_lat():
    res = {"columns": ["ad"], "geojson": FC}
    lines = to_csv(res).decode("utf-8").lstrip("﻿").split("\r\n")
    assert lines[0] == "ad;lon;lat" and lines[1] == "Galata Kulesi;28,974163;41,02565"


class FakeDB:
    def __init__(self):
        self.calls = []

    def run(self, sql):
        self.calls.append(sql)
        return {"columns": ["ad", "deger"], "rows": [PT["properties"]], "row_count": 1, "truncated": False,
                "geojson": FC}


@pytest.fixture
def client():
    main.state["db"] = FakeDB()
    main.limiter.hits.clear()
    return TestClient(main.app)


@pytest.mark.parametrize("fmt,crs,name", [
    ("gpkg", "EPSG:5254", "galata-tm30.gpkg"), ("shp", "EPSG:5253", "galata-tm27.zip"),
    ("csv", "EPSG:32635", "galata-utm35n.csv"), ("csv", "EPSG:4326", "galata-wgs84.csv"),
])
def test_export_endpoint_crs(client, fmt, crs, name):
    r = client.post("/api/export", json={"sql": "SELECT p.ad, p.geom FROM poi p", "format": fmt, "crs": crs,
                                         "ad": "galata"})
    assert r.status_code == 200, r.text
    assert f'filename="{name}"' in r.headers["content-disposition"]
    if fmt == "csv":
        head = r.content.decode("utf-8").lstrip("﻿").split("\r\n")[0]
        assert head == ("ad;deger;lon;lat" if crs == "EPSG:4326" else "ad;deger;x;y")


def test_export_rejects_unknown_crs(client):
    r = client.post("/api/export", json={"sql": "SELECT p.ad, p.geom FROM poi p", "format": "gpkg",
                                         "crs": "EPSG:3857"})
    assert r.status_code == 422
