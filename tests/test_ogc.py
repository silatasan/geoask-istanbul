"""OGC API – Features (/ogc): uç noktalar, sayfalama, süzme, CRS (Part 2) ve gerçek istemciler (owslib, geopandas).
Gerçek veritabanı gerekir (data/istanbul.duckdb); yoksa atlanır."""
import json
import os
import socket
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

import pytest
import shapely
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pyproj import Transformer

from app import main
from app.main import RateLimiter
from app.ogc import make_router

DB_PATH = Path(os.getenv("DB_PATH", Path(__file__).resolve().parents[1] / "data" / "istanbul.duckdb"))
pytestmark = pytest.mark.skipif(not DB_PATH.exists(), reason="data/istanbul.duckdb yok")

CRS84 = "http://www.opengis.net/def/crs/OGC/1.3/CRS84"
TM30 = "http://www.opengis.net/def/crs/EPSG/0/5254"


@pytest.fixture(scope="module")
def db():
    from app.db import Database
    d = Database(str(DB_PATH))
    yield d
    d.con.close()


def ogc_app(db, per_hour=100000):
    app = FastAPI()
    app.include_router(make_router(lambda: db, RateLimiter(per_hour, "sınır")))
    return app


@pytest.fixture(scope="module")
def client(db):
    return TestClient(ogc_app(db))


def J(client, path, **params):
    r = client.get(path, params={"f": "json", **params})
    assert r.status_code == 200, r.text
    return r


# ---------------- Part 1 Core ----------------
def test_landing_and_conformance(client):
    d = J(client, "/ogc").json()
    rels = {l["rel"] for l in d["links"]}
    assert {"self", "service-desc", "service-doc", "conformance", "data"} <= rels
    conf = J(client, "/ogc/conformance").json()["conformsTo"]
    assert "http://www.opengis.net/spec/ogcapi-features-1/1.0/conf/core" in conf
    assert "http://www.opengis.net/spec/ogcapi-features-1/1.0/conf/geojson" in conf
    assert "http://www.opengis.net/spec/ogcapi-features-2/1.0/conf/crs" in conf


def test_collections(client):
    d = J(client, "/ogc/collections").json()
    ids = [c["id"] for c in d["collections"]]
    assert ids == ["ilceler", "mahalleler", "poi", "yerler"]
    for c in d["collections"]:
        assert c["itemType"] == "feature"
        assert c["crs"][0] == CRS84 and TM30 in c["crs"]
        assert c["storageCrs"] == CRS84
        assert len(c["extent"]["spatial"]["bbox"][0]) == 4
        assert any(l["rel"] == "items" and l["type"] == "application/geo+json" for l in c["links"])
    one = J(client, "/ogc/collections/mahalleler").json()
    assert one["id"] == "mahalleler"


def test_items_paging_and_counts(client):
    r = J(client, "/ogc/collections/poi/items", limit=3)
    assert r.headers["content-type"].startswith("application/geo+json")
    assert r.headers["content-crs"] == f"<{CRS84}>"
    d = r.json()
    assert d["type"] == "FeatureCollection" and d["numberReturned"] == 3 and d["numberMatched"] > 1000
    assert "timeStamp" in d
    nxt = next(l["href"] for l in d["links"] if l["rel"] == "next")
    assert "offset=3" in nxt and "limit=3" in nxt
    assert not any(l["rel"] == "prev" for l in d["links"])
    d2 = J(client, "/ogc/collections/poi/items", limit=3, offset=3).json()
    assert any(l["rel"] == "prev" for l in d2["links"])
    ids1, ids2 = [f["id"] for f in d["features"]], [f["id"] for f in d2["features"]]
    assert not set(ids1) & set(ids2) and ids1 == sorted(ids1)
    # son sayfada next yok
    last = J(client, "/ogc/collections/ilceler/items", limit=10, offset=35).json()
    assert last["numberMatched"] == 39 and last["numberReturned"] == 4
    assert not any(l["rel"] == "next" for l in last["links"])


def test_limit_default_and_max(client):
    assert J(client, "/ogc/collections/poi/items").json()["numberReturned"] == 100
    d = J(client, "/ogc/collections/poi/items", limit=50000).json()
    assert d["numberReturned"] == 10000
    assert client.get("/ogc/collections/poi/items", params={"f": "json", "limit": 0}).status_code == 400
    assert client.get("/ogc/collections/poi/items", params={"f": "json", "offset": -1}).status_code == 400


def test_filters(client, db):
    d = J(client, "/ogc/collections/poi/items", kategori="eczane", ilce="Kadıköy", limit=10000).json()
    _, rows = db.query("SELECT count(*) FROM poi WHERE kategori = 'eczane' AND ilce = 'Kadıköy'")
    assert d["numberMatched"] == rows[0][0] == d["numberReturned"]
    assert {f["properties"]["kategori"] for f in d["features"]} == {"eczane"}
    assert {f["properties"]["ilce"] for f in d["features"]} == {"Kadıköy"}
    # ad/ilce Türkçe karakter ve büyük-küçük harften bağımsız (norm)
    a = J(client, "/ogc/collections/ilceler/items", ad="kadikoy").json()
    assert a["numberMatched"] == 1 and a["features"][0]["properties"]["ad"] == "Kadıköy"
    # diğer özelliklerde basit eşitlik
    b = J(client, "/ogc/collections/mahalleler/items", ilce_id=a["features"][0]["id"], limit=1).json()
    assert b["numberMatched"] > 1 and b["features"][0]["properties"]["ilce"] == "Kadıköy"


def test_bbox(client):
    kutu = [29.02, 40.98, 29.04, 40.995]  # Moda civarı
    d = J(client, "/ogc/collections/poi/items", bbox=",".join(map(str, kutu)), limit=10000).json()
    assert 0 < d["numberReturned"] == d["numberMatched"]
    box = shapely.box(*kutu)
    assert all(shapely.from_geojson(json.dumps(f["geometry"])).intersects(box) for f in d["features"])
    hepsi = J(client, "/ogc/collections/poi/items", limit=1).json()["numberMatched"]
    assert d["numberMatched"] < hepsi
    assert client.get("/ogc/collections/poi/items", params={"f": "json", "bbox": "1,2,3"}).status_code == 400


def test_errors(client):
    r = client.get("/ogc/collections/poi/items", params={"f": "json", "olmayan": "1"})
    assert r.status_code == 400 and r.json()["code"] == "InvalidParameterValue"
    assert client.get("/ogc/collections/yok", params={"f": "json"}).status_code == 404
    assert client.get("/ogc/collections/poi/items/999999999", params={"f": "json"}).status_code == 404
    assert client.get("/ogc/collections/poi/items", params={"f": "json", "crs": "EPSG:3857"}).status_code == 400
    # enjeksiyon denemesi sadece değer olarak gider
    r = client.get("/ogc/collections/ilceler/items", params={"f": "json", "ad": "x' OR '1'='1"})
    assert r.status_code == 200 and r.json()["numberMatched"] == 0


def test_single_item(client):
    d = J(client, "/ogc/collections/ilceler/items", ad="Kadıköy").json()
    fid = d["features"][0]["id"]
    f = J(client, f"/ogc/collections/ilceler/items/{fid}").json()
    assert f["type"] == "Feature" and f["id"] == fid and f["properties"]["ad"] == "Kadıköy"
    assert {l["rel"] for l in f["links"]} >= {"self", "collection"}


def test_html_output(client):
    r = client.get("/ogc/collections", headers={"Accept": "text/html"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html") and "Mahalleler" in r.text
    r = client.get("/ogc/collections/poi/items", params={"f": "html", "limit": 3, "ad": "<script>"})
    assert r.status_code == 200 and "<script>" not in r.text.split("<body>")[1]
    # tarayıcı dışı istemci (Accept yok) JSON alır
    assert client.get("/ogc/collections").headers["content-type"].startswith("application/json")


def test_rate_limit(db):
    c = TestClient(ogc_app(db, per_hour=2))
    assert c.get("/ogc/conformance").status_code == 200
    assert c.get("/ogc/conformance").status_code == 200
    assert c.get("/ogc/conformance").status_code == 429


def test_router_is_mounted_in_main_app(db):
    main.state["db"] = db
    main.ogc_limiter.hits.clear()
    r = TestClient(main.app).get("/ogc/collections", params={"f": "json"})
    assert r.status_code == 200 and len(r.json()["collections"]) == 4


# ---------------- Part 2: CRS ----------------
def test_crs_tm30_axis_order_and_values(client):
    d = J(client, "/ogc/collections/ilceler/items", ad="Kadıköy", crs="EPSG:5254").json()
    wgs = J(client, "/ogc/collections/ilceler/items", ad="Kadıköy").json()
    assert J(client, "/ogc/collections/ilceler/items", ad="Kadıköy", crs=TM30).headers["content-crs"] == f"<{TM30}>"
    lon, lat = wgs["features"][0]["geometry"]["coordinates"][0][0][0]
    a, b = d["features"][0]["geometry"]["coordinates"][0][0][0]
    # EPSG:5254 eksen sırası: kuzey (X), doğu (Y)
    n, e = Transformer.from_crs("EPSG:4326", "EPSG:5254").transform(lat, lon)
    assert abs(a - n) < 0.002 and abs(b - e) < 0.002
    assert 4_500_000 < a < 4_600_000 and 400_000 < b < 500_000


def test_bbox_crs(client):
    # Galata Kulesi çevresinde 400 m'lik kutu, TM30'da (kuzey, doğu sırası)
    n, e = Transformer.from_crs("EPSG:4326", "EPSG:5254").transform(41.025650, 28.974163)
    bbox = f"{n - 200},{e - 200},{n + 200},{e + 200}"
    d = J(client, "/ogc/collections/poi/items", bbox=bbox, **{"bbox-crs": "EPSG:5254"}, crs="EPSG:5254",
          limit=10000).json()
    assert d["numberReturned"] > 0
    box = shapely.box(n - 200, e - 200, n + 200, e + 200)  # dönen geometriler de TM30'da (kuzey, doğu)
    assert all(shapely.from_geojson(json.dumps(f["geometry"])).intersects(box) for f in d["features"])


# ---------------- geometri, veritabanıyla birebir ----------------
def test_mahalle_geometry_identical_to_db(client, db):
    _, rows = db.query("SELECT id, ST_AsGeoJSON(geom), ST_AsWKB(geom) FROM mahalleler "
                       "WHERE ad = 'Caferağa Mahallesi' AND ilce = 'Kadıköy'")
    mid, gj, wkb = rows[0]
    f = J(client, f"/ogc/collections/mahalleler/items/{mid}").json()
    assert f["geometry"] == json.loads(gj)
    assert shapely.from_geojson(json.dumps(f["geometry"])).equals_exact(shapely.from_wkb(bytes(wkb)), 0)
    assert "erisim_skoru" in f["properties"] and "nufus" in f["properties"]


# ---------------- gerçek istemciler: owslib ve geopandas ----------------
@pytest.fixture(scope="module")
def live_url(db):
    import uvicorn
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(ogc_app(db), host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}/ogc"
    server.should_exit = True
    t.join(5)


def test_owslib_reads_collections_and_items(live_url):
    from owslib.ogcapi.features import Features
    w = Features(live_url)
    assert "http://www.opengis.net/spec/ogcapi-features-1/1.0/conf/core" in w.conformance()["conformsTo"]
    ids = [c["id"] for c in w.collections()["collections"]]
    assert ids == ["ilceler", "mahalleler", "poi", "yerler"]
    assert w.collection("mahalleler")["title"] == "Mahalleler"
    items = w.collection_items("poi", limit=5, kategori="eczane")
    assert items["numberReturned"] == 5 and items["numberMatched"] > 1000
    assert {f["properties"]["kategori"] for f in items["features"]} == {"eczane"}
    one = w.collection_item("ilceler", str(items["features"][0]["properties"]["ilce_id"]))
    assert one["properties"]["ad"] == items["features"][0]["properties"]["ilce"]


def test_geopandas_reads_items_url(live_url):
    import geopandas as gpd
    q = urlencode({"f": "json", "ilce": "Kadıköy", "limit": 1000})
    gdf = gpd.read_file(f"{live_url}/collections/mahalleler/items?{q}")
    assert len(gdf) > 10 and set(gdf["ilce"]) == {"Kadıköy"}
    assert gdf.crs.to_epsg() == 4326 and gdf.geometry.is_valid.all()
    assert "erisim_skoru" in gdf.columns
