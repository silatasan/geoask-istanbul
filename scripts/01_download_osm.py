"""
İstanbul ilçe / mahalle sınırlarını ve ilgi noktalarını (POI) OpenStreetMap'ten indirir.

Çıktılar (EPSG:4326 GeoJSON):
  data/raw/ilceler.geojson
  data/raw/mahalleler.geojson
  data/raw/poi.geojson

Çalıştırma:  python scripts/01_download_osm.py
Not: İlk çalıştırma Overpass API yüküne göre 5-15 dk sürebilir. Sunucu meşgulse script yedek
sunuculara geçer ve bekleyip tekrar dener. Başarılı parçalar OSMnx önbelleğine (./cache) yazıldığı
için yarıda kesilse bile tekrar çalıştırınca kaldığı yerden hızlıca devam eder.
"""
import os
import re
import time
from pathlib import Path

import geopandas as gpd
import osmnx as ox
import pandas as pd

PLACE = "İstanbul, Türkiye"
OUT = Path(__file__).resolve().parents[1] / "data" / "raw"

ox.settings.use_cache = True
ox.settings.log_console = False
# Çoğu Overpass sunucusu çok uzun zaman aşımı isteyen sorguları reddeder; 180 sn güvenli sınır.
ox.settings.requests_timeout = 180

# Ana Overpass sunucusu yoğunsa sırayla yedeklere geçilir. Kendi sunucunu OVERPASS_URL ile ekleyebilirsin.
OVERPASS_ENDPOINTS = [u for u in [
    os.getenv("OVERPASS_URL"),
    "https://overpass-api.de/api",
    "https://overpass.private.coffee/api",
    "https://maps.vk.com/osm/tools/overpass/api",
    "https://ovp.dresel.systems/api",
] if u]


def _reason(e: Exception) -> str:
    """Overpass HTML hata sayfasından okunur sebebi çıkarır."""
    text = str(e)
    m = re.search(r"<strong[^>]*>\s*Error\s*</strong>\s*:?\s*(.*?)</p>", text, re.S | re.I)
    if m:
        return re.sub(r"<[^>]+>|\s+", " ", m.group(1)).strip()[:200]
    return re.sub(r"\s+", " ", text)[:160]

AMENITY_MAP = {
    "school": "okul",
    "kindergarten": "anaokulu",
    "university": "universite",
    "college": "universite",
    "hospital": "hastane",
    "clinic": "saglik_merkezi",
    "doctors": "saglik_merkezi",
    "pharmacy": "eczane",
    "library": "kutuphane",
    "fire_station": "itfaiye",
    "police": "polis",
    "fuel": "akaryakit",
    "cafe": "kafe",
    "restaurant": "restoran",
}

POI_TAGS = {
    "amenity": list(AMENITY_MAP) + ["place_of_worship"],
    "railway": ["station", "halt", "tram_stop"],
    "highway": "bus_stop",
    "leisure": "park",
    "emergency": "assembly_point",
    "shop": "supermarket",
}


BBOX = None  # main() içinde İstanbul sınırından hesaplanır: (batı, güney, doğu, kuzey)


def fetch(tags, rounds=4):
    """Overpass sorgusunu yedek sunucular ve artan bekleme süresiyle dener.

    Karmaşık il poligonu yerine basit sınır kutusuyla (bbox) sorgular; İstanbul dışında
    kalan objeler sonradan _inside() ile ayıklanır. Bu, sunucu yükünü ciddi azaltır.
    """
    last_err = None
    for r in range(rounds):
        for url in OVERPASS_ENDPOINTS:
            ox.settings.overpass_url = url
            ox.settings.overpass_rate_limit = url == "https://overpass-api.de/api"
            try:
                return ox.features_from_bbox(BBOX, tags)
            except Exception as e:  # noqa: BLE001 - ağ/sunucu hataları
                last_err = e
                print(f"  ! {url.split('/')[2]} yanıt vermedi ({type(e).__name__}: {_reason(e)})")
        wait = 30 * 2 ** r
        print(f"  Tüm sunucular meşgul. {wait} sn bekleyip tekrar denenecek ({r + 1}/{rounds})...")
        time.sleep(wait)
    raise SystemExit(f"OSM verisi indirilemedi, biraz sonra tekrar dene. Son hata: {last_err}")


def _flatten(gdf):
    """OSMnx 1.x ve 2.x indeks farklarını tek bir osm_id kolonuna indirger."""
    gdf = gdf.reset_index()
    el = "element" if "element" in gdf.columns else "element_type"
    idc = "id" if "id" in gdf.columns else "osmid"
    gdf["osm_id"] = gdf[el].astype(str) + "/" + gdf[idc].astype(str)
    return gdf


def _name(gdf):
    name = gdf["name"] if "name" in gdf.columns else pd.Series(None, index=gdf.index, dtype=object)
    if "name:tr" in gdf.columns:
        name = name.fillna(gdf["name:tr"])
    return name


def _inside(gdf, boundary):
    return gdf[gdf.representative_point().within(boundary)]


def classify(row):
    def g(key):
        val = row.get(key)
        return val if isinstance(val, str) else None

    amenity = g("amenity")
    if amenity == "place_of_worship":
        return "cami" if g("religion") == "muslim" else "diger_ibadethane"
    if amenity in AMENITY_MAP:
        return AMENITY_MAP[amenity]

    railway = g("railway")
    if railway in ("station", "halt"):
        station = g("station")
        if station in ("subway", "light_rail") or g("subway") == "yes" or g("light_rail") == "yes":
            return "metro_istasyonu"
        if station == "funicular":
            return "funikuler"
        return "tren_istasyonu"
    if railway == "tram_stop":
        return "tramvay_duragi"
    if g("highway") == "bus_stop":
        return "otobus_duragi"
    if g("leisure") == "park":
        return "park"
    if g("emergency") == "assembly_point":
        return "toplanma_alani"
    if g("shop") == "supermarket":
        return "market"
    return None


def download_boundaries(il_geom):
    print("→ İdari sınırlar indiriliyor...")
    b = _flatten(fetch({"admin_level": ["6", "8"]}))
    if "boundary" in b.columns:
        b = b[b["boundary"].isna() | (b["boundary"] == "administrative")]
    b = b[b.geom_type.isin(["Polygon", "MultiPolygon"])].copy()
    b["admin_level"] = b["admin_level"].astype(str)
    b["ad"] = _name(b)
    b = _inside(b, il_geom)

    ilceler = b[b["admin_level"] == "6"][["osm_id", "ad", "geometry"]]
    mahalleler = b[b["admin_level"] == "8"][["osm_id", "ad", "geometry"]]

    if len(ilceler) != 39:
        print(f"  ! Uyarı: 39 ilçe bekleniyordu, {len(ilceler)} bulundu. OSM verisini kontrol et.")
    ilceler.to_file(OUT / "ilceler.geojson", driver="GeoJSON")
    mahalleler.to_file(OUT / "mahalleler.geojson", driver="GeoJSON")
    print(f"  ilçe: {len(ilceler)}  mahalle: {len(mahalleler)}")


def download_poi(il_geom):
    print("→ İlgi noktaları (POI) indiriliyor...")
    frames = []
    for key, values in POI_TAGS.items():
        print(f"  - {key}")
        frames.append(_flatten(fetch({key: values})))
    p = gpd.GeoDataFrame(pd.concat(frames, ignore_index=True), geometry="geometry", crs=frames[0].crs)
    p = p.drop_duplicates("osm_id")
    p = p[p.geom_type.isin(["Point", "Polygon", "MultiPolygon"])].copy()
    p["kategori"] = p.apply(classify, axis=1)
    p = p[p["kategori"].notna()].copy()
    p["ad"] = _name(p)
    p = _inside(p, il_geom)
    p = p[["osm_id", "ad", "kategori", "geometry"]]
    p.to_file(OUT / "poi.geojson", driver="GeoJSON")
    print(p["kategori"].value_counts().to_string())


def main():
    global BBOX
    OUT.mkdir(parents=True, exist_ok=True)
    il_geom = ox.geocode_to_gdf(PLACE).to_crs(4326).geometry.iloc[0]
    BBOX = tuple(round(v, 4) for v in il_geom.bounds)  # (batı, güney, doğu, kuzey)
    print(f"İstanbul sınır kutusu: {BBOX}")
    if (OUT / "ilceler.geojson").exists() and (OUT / "mahalleler.geojson").exists():
        print("→ İdari sınırlar zaten var, atlanıyor.")
    else:
        download_boundaries(il_geom)
    download_poi(il_geom)
    print("✓ Bitti:", OUT)


if __name__ == "__main__":
    main()
