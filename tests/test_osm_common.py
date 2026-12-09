"""scripts/osm_common.py: kategori ve istasyon tekilleştirme kuralları (veri dosyası gerektirmez)."""
import sys
from pathlib import Path

import geopandas as gpd
from shapely.geometry import Point

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from osm_common import classify, dedupe_stations, place_type, station_key  # noqa: E402


def test_place_type():
    assert place_type({"place": "quarter", "name": "Moda"}) == "quarter"
    assert place_type({"place": "square", "name:tr": "Taksim Meydanı"}) == "square"
    assert place_type({"place": "suburb"}) is None            # adsız yer alınmaz
    assert place_type({"place": "city", "name": "İstanbul"}) is None


def test_metrobus_classification():
    assert classify({"highway": "bus_stop", "network": "Metrobüs"}) == "metrobus_duragi"
    assert classify({"public_transport": "station", "name": "Zincirlikuyu Metrobus"}) == "metrobus_duragi"
    assert classify({"amenity": "bus_station", "operator": "İETT METROBÜS"}) == "metrobus_duragi"
    assert classify({"highway": "bus_stop", "name": "Kadıköy"}) == "otobus_duragi"
    # durak olmayan objeler adında "Metrobüs" geçse de metrobüs durağı sayılmaz
    assert classify({"amenity": "cafe", "name": "Metrobüs Kafe"}) == "kafe"
    assert classify({"public_transport": "station", "railway": "station", "station": "subway",
                     "name": "Metrobüs Aktarma"}) == "metro_istasyonu"
    # yalnızca public_transport etiketi taşıyan sıradan objeler POI değildir
    assert classify({"public_transport": "platform", "name": "Kadıköy"}) is None


def test_ferry_classification():
    assert classify({"amenity": "ferry_terminal", "name": "Kadıköy İskelesi"}) == "iskele"
    assert classify({"public_transport": "station", "ferry": "yes", "name": "Karaköy"}) == "iskele"
    assert classify({"public_transport": "platform", "ferry": "yes", "name": "Eminönü"}) == "iskele"
    # ferry etiketi olmayan peron / ferry=no iskele değildir
    assert classify({"public_transport": "platform", "ferry": "no", "name": "Kadıköy"}) is None
    # demiryolu istasyonu ferry=yes taşısa da raylı istasyon kalır
    assert classify({"public_transport": "station", "railway": "station", "ferry": "yes"}) == "tren_istasyonu"


def test_station_key_ignores_transit_words():
    assert station_key("Kadıköy İskelesi") == station_key("Kadıköy Vapur İskelesi") == "kadikoy"
    assert station_key("Acıbadem") == station_key("Metrobüs Acıbadem") == station_key("Acıbadem Metrobüs")
    assert station_key("Zincirlikuyu Metrobüs (SG-2)") == "zincirlikuyu"
    assert station_key("Ayvansaray-Eyüpsultan") == station_key("Ayvansaray Eyüpsultan")
    assert station_key(None) == ""


def _gdf(rows):
    # Kadıköy civarı; 0.001° enlem ≈ 111 m
    return gpd.GeoDataFrame(
        [{"osm_id": o, "ad": a, "kategori": k, "geometry": Point(29.03, 40.99 + dy)} for o, a, k, dy in rows],
        geometry="geometry", crs=4326,
    )


def test_dedupe_merges_close_same_name_stations():
    g = _gdf([
        ("node/2", "Acıbadem Metrobüs", "metrobus_duragi", 0.0),
        ("node/1", "Metrobüs Acıbadem", "metrobus_duragi", 0.001),   # ~111 m → birleşir
        ("node/3", "Acıbadem", "metrobus_duragi", 0.02),             # ~2.2 km → ayrı kalır
        ("node/4", "Acıbadem", "metro_istasyonu", 0.0),             # başka kategori → ayrı
        ("node/5", "Acıbadem Eczanesi", "eczane", 0.0),             # istasyon değil → dokunulmaz
        ("node/6", "Acıbadem Eczanesi", "eczane", 0.0),
        ("node/7", None, "tramvay_duragi", 0.0),                    # adsız → dokunulmaz
        ("node/8", None, "tramvay_duragi", 0.0),
        ("node/9", "Kadıköy İskelesi", "iskele", 0.0),               # iskele de tekilleştirilir
        ("way/10", "Kadıköy", "iskele", 0.001),
    ])
    out = dedupe_stations(g)
    counts = out["kategori"].value_counts()
    assert counts["metrobus_duragi"] == 2
    assert counts["metro_istasyonu"] == 1 and counts["eczane"] == 2 and counts["tramvay_duragi"] == 2
    assert counts["iskele"] == 1

    merged = out[(out["kategori"] == "metrobus_duragi") & (out["osm_id"] == "node/1")].iloc[0]
    assert merged["ad"] == "Metrobüs Acıbadem"          # osm_id sırasına göre ilk kayıt
    assert abs(merged.geometry.y - 40.9905) < 1e-4       # iki noktanın centroid'i


def test_dedupe_without_stations_is_noop():
    g = _gdf([("node/1", "Eczane", "eczane", 0.0)])
    assert len(dedupe_stations(g)) == 1
