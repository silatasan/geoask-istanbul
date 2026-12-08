"""
B PLANI: Overpass sunucuları çalışmıyorsa OSM verisini hazır bir .pbf dosyasından üretir.

1) Türkiye OSM dosyasını tarayıcıdan indir:
     https://download.geofabrik.de/europe/turkey-latest.osm.pbf
   ve data/raw/ klasörüne koy (adı turkey-latest.osm.pbf kalsın).
2) Çalıştır:  python scripts/01b_from_pbf.py

Çıktılar 01_download_osm.py ile birebir aynıdır:
  data/raw/ilceler.geojson, data/raw/mahalleler.geojson, data/raw/poi.geojson
İşlem bilgisayar hızına göre 5-15 dk sürebilir ve 2-3 GB RAM kullanabilir.
"""
import math
import re
import sys
import time
import unicodedata
from pathlib import Path

import geopandas as gpd
import osmium
import pandas as pd
import shapely.wkb
from shapely.geometry import Point, box

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "raw"
PBF = Path(sys.argv[1]) if len(sys.argv) > 1 else OUT / "turkey-latest.osm.pbf"

# İstanbul ili sınır kutusu (batı, güney, doğu, kuzey). Kesin sınır dosyadan (admin_level=4) okunur.
BBOX = box(27.95, 40.72, 29.98, 41.69)
IL_NAMES = {"İstanbul", "Istanbul"}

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

POI_PAIRS = (
    [("amenity", v) for v in list(AMENITY_MAP) + ["place_of_worship"]]
    + [("railway", "station"), ("railway", "halt"), ("railway", "tram_stop"),
       ("highway", "bus_stop"), ("leisure", "park"), ("emergency", "assembly_point"),
       ("shop", "supermarket"),
       # Metrobüs durakları çoğunlukla highway=bus_stop değil, bu etiketlerle işaretlenir.
       ("public_transport", "station"), ("public_transport", "platform"), ("amenity", "bus_station")]
)
METROBUS_KEYS = ("network", "name", "operator")
ADMIN_PAIRS = [("admin_level", "4"), ("admin_level", "6"), ("admin_level", "8")]


def is_metrobus(tags: dict) -> bool:
    """network/name/operator etiketlerinden birinde "Metrobüs" (veya "Metrobus") geçiyor mu?"""
    for key in METROBUS_KEYS:
        value = (tags.get(key) or "").lower()
        if "metrobüs" in value or "metrobus" in value:
            return True
    return False


def classify(tags: dict):
    amenity = tags.get("amenity")
    if amenity == "place_of_worship":
        return "cami" if tags.get("religion") == "muslim" else "diger_ibadethane"
    if amenity in AMENITY_MAP:
        return AMENITY_MAP[amenity]
    railway = tags.get("railway")
    # Yalnızca durak/istasyon objeleri: adında "Metrobüs" geçen bir kafe metrobüs durağı sayılmaz.
    is_stop = (
        tags.get("highway") == "bus_stop"
        or amenity == "bus_station"
        or tags.get("public_transport") in ("station", "platform")
    )
    if is_stop and not railway and is_metrobus(tags):
        return "metrobus_duragi"
    if railway in ("station", "halt"):
        station = tags.get("station")
        if station in ("subway", "light_rail") or tags.get("subway") == "yes" or tags.get("light_rail") == "yes":
            return "metro_istasyonu"
        if station == "funicular":
            return "funikuler"
        return "tren_istasyonu"
    if railway == "tram_stop":
        return "tramvay_duragi"
    if tags.get("highway") == "bus_stop":
        return "otobus_duragi"
    if tags.get("leisure") == "park":
        return "park"
    if tags.get("emergency") == "assembly_point":
        return "toplanma_alani"
    if tags.get("shop") == "supermarket":
        return "market"
    return None


STATION_CATEGORIES = ("metro_istasyonu", "metrobus_duragi", "tren_istasyonu", "tramvay_duragi", "funikuler")
STATION_MERGE_M = 300
_TR_FOLD = str.maketrans({"İ": "i", "I": "i", "ı": "i"})
_PAREN = re.compile(r"\([^)]*\)")
# İstasyon adındaki ulaşım ekleri: "Acıbadem", "Acıbadem Metrobüs" ve "Metrobüs Acıbadem" aynı istasyondur.
_STATION_NOISE = {"metrobus", "istasyonu", "istasyon", "duragi", "durak", "peronlari", "peronu", "peron",
                  "iett", "aktarma", "metro"}


def norm(text: str) -> str:
    """DB'deki norm() makrosunun Python karşılığı: küçük harf, Türkçe karakterler ascii."""
    s = unicodedata.normalize("NFKD", text.translate(_TR_FOLD).lower())
    return "".join(ch for ch in s if not unicodedata.combining(ch)).strip()


def station_key(name) -> str:
    if not isinstance(name, str):
        return ""
    tokens = re.split(r"[^a-z0-9]+", norm(_PAREN.sub(" ", name)))
    return " ".join(t for t in tokens if t and t not in _STATION_NOISE)


def dedupe_stations(gdf: gpd.GeoDataFrame, max_dist_m: float = STATION_MERGE_M) -> gpd.GeoDataFrame:
    """Aynı kategori + aynı normalize ad + birbirine max_dist_m'den yakın istasyon kayıtlarını birleştirir.

    OSM'de bir istasyon; istasyon objesi, peronlar ve durak noktaları olarak birden çok kez bulunur.
    Zincir halinde yakın olanlar tek kümeye girer. Küme tek noktaya iner (üyelerin centroid'i);
    osm_id ve ad, osm_id sırasına göre ilk kayıttan alınır. Tek kalan kayıtlar değişmez.
    """
    keys = gdf["ad"].map(station_key)
    is_station = gdf["kategori"].isin(STATION_CATEGORIES) & (keys != "")
    if not is_station.any():
        return gdf
    rest = gdf[~is_station]
    st = gdf[is_station].assign(_key=keys[is_station]).sort_values("osm_id")
    centroids = st.geometry.to_crs(32635).centroid
    st = st.assign(_x=centroids.x.values, _y=centroids.y.values)

    out = []
    for _, grp in st.groupby(["kategori", "_key"], sort=False):
        n = len(grp)
        parent = list(range(n))

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        xs, ys = grp["_x"].to_numpy(), grp["_y"].to_numpy()
        for i in range(n):
            for j in range(i + 1, n):
                if math.hypot(xs[i] - xs[j], ys[i] - ys[j]) < max_dist_m:
                    parent[find(j)] = find(i)

        clusters: dict[int, list[int]] = {}
        for i in range(n):
            clusters.setdefault(find(i), []).append(i)
        for members in clusters.values():
            first = grp.iloc[members[0]]
            if len(members) == 1:
                out.append({"osm_id": first["osm_id"], "ad": first["ad"], "kategori": first["kategori"],
                            "geometry": first.geometry})
                continue
            c = Point(xs[members].mean(), ys[members].mean())
            c = gpd.GeoSeries([c], crs=32635).to_crs(gdf.crs).iloc[0]
            out.append({"osm_id": first["osm_id"], "ad": first["ad"], "kategori": first["kategori"],
                        "geometry": c})

    merged = gpd.GeoDataFrame(out, geometry="geometry", crs=gdf.crs)
    cols = ["osm_id", "ad", "kategori", "geometry"]
    return gpd.GeoDataFrame(pd.concat([rest[cols], merged[cols]], ignore_index=True),
                            geometry="geometry", crs=gdf.crs)


def osm_id(obj) -> str:
    if obj.is_node():
        return f"node/{obj.id}"
    if obj.is_area():
        return f"{'way' if obj.from_way() else 'relation'}/{obj.orig_id()}"
    return f"other/{obj.id}"


def main():
    if not PBF.exists():
        raise SystemExit(
            f"Dosya bulunamadı: {PBF}\n"
            "https://download.geofabrik.de/europe/turkey-latest.osm.pbf adresinden indirip data/raw/ içine koy."
        )

    tag_filter = osmium.filter.TagFilter(*(POI_PAIRS + ADMIN_PAIRS))
    fab = osmium.geom.WKBFactory()
    admin, pois, il_geom = [], [], None
    t0, n = time.time(), 0

    print(f"→ {PBF.name} okunuyor (iki geçiş yapılır, birkaç dakika sürebilir)...")
    fp = osmium.FileProcessor(str(PBF)).with_locations().with_areas(tag_filter).with_filter(tag_filter)

    for obj in fp:
        if not (obj.is_node() or obj.is_area()):
            continue
        n += 1
        if n % 200_000 == 0:
            print(f"  {n:,} obje işlendi ({time.time() - t0:.0f} sn)")

        tags = dict(obj.tags)
        try:
            if obj.is_node():
                if not obj.location.valid():
                    continue
                geom = Point(obj.location.lon, obj.location.lat)
            else:
                geom = shapely.wkb.loads(fab.create_multipolygon(obj), hex=True)
        except Exception:  # noqa: BLE001 - bozuk geometri atlanır
            continue
        if not geom.intersects(BBOX):
            continue

        name = tags.get("name") or tags.get("name:tr")
        level = tags.get("admin_level")
        if obj.is_area() and level in ("4", "6", "8") and tags.get("boundary") in (None, "administrative"):
            if level == "4" and (name in IL_NAMES or tags.get("name:en") == "Istanbul"):
                il_geom = geom
            elif level in ("6", "8"):
                # Sınır relation'larının üye çizgileri de admin_level taşır; isimsiz kapalı
                # çizgiler (ör. Adalar'daki ada kıyıları) gerçek ilçe/mahalle değildir.
                if obj.from_way() and not name:
                    continue
                admin.append({"osm_id": osm_id(obj), "ad": name, "admin_level": level, "geometry": geom})
            continue

        kategori = classify(tags)
        if kategori:
            pois.append({"osm_id": osm_id(obj), "ad": name, "kategori": kategori, "geometry": geom})

    print(f"  Okuma bitti: {n:,} obje, {time.time() - t0:.0f} sn")
    if il_geom is None:
        print("  ! İstanbul il sınırı (admin_level=4) bulunamadı, sınır kutusu kullanılacak.")
        il_geom = BBOX

    def inside(rows):
        g = gpd.GeoDataFrame(rows, geometry="geometry", crs=4326)
        if g.empty:
            return g
        return g[g.representative_point().within(il_geom)]

    b = inside(admin)
    ilceler = b[b["admin_level"] == "6"][["osm_id", "ad", "geometry"]]
    # 1 km²'den küçük "ilçeler" yanlış etiketli objelerdir (ör. belediye binası, adacık).
    ilceler = ilceler[ilceler.to_crs(32635).area.values >= 1e6]
    if len(ilceler) > 39:
        # Aynı isimli parçalar varsa en büyük alanlı olanı tut (yanlış etiketli kopyalar elenir).
        alan = ilceler.to_crs(32635).area
        ilceler = ilceler.assign(_a=alan.values).sort_values("_a", ascending=False)
        ilceler = ilceler.drop_duplicates("ad").drop(columns="_a")
    mahalleler = b[b["admin_level"] == "8"][["osm_id", "ad", "geometry"]]
    p = inside(pois).drop_duplicates("osm_id")[["osm_id", "ad", "kategori", "geometry"]]
    before = p["kategori"].value_counts()
    p = dedupe_stations(p)
    after = p["kategori"].value_counts()
    print("\n  İstasyon tekilleştirme (önce → sonra):")
    for k in STATION_CATEGORIES:
        print(f"    {k:<16} {before.get(k, 0):>4} → {after.get(k, 0)}")

    OUT.mkdir(parents=True, exist_ok=True)
    ilceler.to_file(OUT / "ilceler.geojson", driver="GeoJSON")
    mahalleler.to_file(OUT / "mahalleler.geojson", driver="GeoJSON")
    p.to_file(OUT / "poi.geojson", driver="GeoJSON")

    print(f"\n  ilçe: {len(ilceler)}  mahalle: {len(mahalleler)}  poi: {len(p)}")
    if len(ilceler) != 39:
        print(f"  ! Uyarı: 39 ilçe bekleniyordu, {len(ilceler)} bulundu.")
    print(p["kategori"].value_counts().to_string())
    print("✓ Bitti:", OUT)


if __name__ == "__main__":
    main()
