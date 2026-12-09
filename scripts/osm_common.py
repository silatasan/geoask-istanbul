"""
OSM → POI dönüşümünün ortak kuralları.

Hem 01_download_osm.py (Overpass) hem 01b_from_pbf.py (.pbf dosyası) bu modülü kullanır;
böylece iki yol aynı kategorileri ve aynı tekilleştirilmiş istasyonları üretir.
"""
import math
import re
import unicodedata

import geopandas as gpd
import pandas as pd
from shapely.geometry import Point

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

# OSM'den okunacak etiketler (anahtar → değerler).
POI_TAGS = {
    # bus_station: bazı metrobüs istasyonları bu etiketle işaretlenir
    "amenity": list(AMENITY_MAP) + ["place_of_worship", "bus_station", "ferry_terminal"],
    "railway": ["station", "halt", "tram_stop"],
    "highway": ["bus_stop"],
    "leisure": ["park"],
    "emergency": ["assembly_point"],
    "shop": ["supermarket"],
    # Metrobüs durakları çoğunlukla highway=bus_stop değil, bu etiketlerle işaretlenir.
    "public_transport": ["station", "platform"],
}
POI_PAIRS = [(key, value) for key, values in POI_TAGS.items() for value in values]

# İlçe/mahalle olmayan yer adları (Moda, Taksim, Bağdat Caddesi çevresi...) → yerler tablosu
PLACE_TYPES = ("neighbourhood", "quarter", "suburb", "square", "locality")
PLACE_TAGS = {"place": list(PLACE_TYPES)}
PLACE_PAIRS = [("place", t) for t in PLACE_TYPES]

METROBUS_KEYS = ("network", "name", "operator")

STATION_CATEGORIES = ("metro_istasyonu", "metrobus_duragi", "tren_istasyonu", "tramvay_duragi", "funikuler",
                      "iskele")
STATION_MERGE_M = 300
METRIC_CRS = 32635  # UTM 35N

_TR_FOLD = str.maketrans({"İ": "i", "I": "i", "ı": "i"})
_PAREN = re.compile(r"\([^)]*\)")
# İstasyon adındaki ulaşım ekleri: "Acıbadem", "Acıbadem Metrobüs" ve "Metrobüs Acıbadem" aynı istasyondur.
_STATION_NOISE = {"metrobus", "istasyonu", "istasyon", "duragi", "durak", "peronlari", "peronu", "peron",
                  "iett", "aktarma", "metro", "iskele", "iskelesi", "vapur"}


def is_metrobus(tags: dict) -> bool:
    """network/name/operator etiketlerinden birinde "Metrobüs" (veya "Metrobus") geçiyor mu?"""
    for key in METROBUS_KEYS:
        value = (tags.get(key) or "").lower()
        if "metrobüs" in value or "metrobus" in value:
            return True
    return False


def classify(tags: dict):
    """OSM etiketlerinden (yalnızca metin değerleri) POI kategorisini döndürür; ilgisizse None."""
    amenity = tags.get("amenity")
    if amenity == "place_of_worship":
        return "cami" if tags.get("religion") == "muslim" else "diger_ibadethane"
    if amenity in AMENITY_MAP:
        return AMENITY_MAP[amenity]
    railway = tags.get("railway")
    # Vapur/motor iskeleleri: amenity=ferry_terminal ya da ferry=yes taşıyan istasyon/peron objeleri.
    if amenity == "ferry_terminal" or (
        tags.get("public_transport") in ("station", "platform") and tags.get("ferry") == "yes" and not railway
    ):
        return "iskele"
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


def place_type(tags: dict):
    """Adı olan place=neighbourhood/quarter/suburb/square/locality objeleri için türü döndürür; değilse None."""
    t = tags.get("place")
    if t in PLACE_TYPES and (tags.get("name") or tags.get("name:tr")):
        return t
    return None


def norm(text: str) -> str:
    """DB'deki norm() makrosunun Python karşılığı: küçük harf, Türkçe karakterler ascii."""
    s = unicodedata.normalize("NFKD", text.translate(_TR_FOLD).lower())
    return "".join(ch for ch in s if not unicodedata.combining(ch)).strip()


def station_key(name) -> str:
    """İstasyon eşleştirme anahtarı: normalize ad, parantez içi ve ulaşım ekleri atılmış."""
    if not isinstance(name, str):
        return ""
    tokens = re.split(r"[^a-z0-9]+", norm(_PAREN.sub(" ", name)))
    return " ".join(t for t in tokens if t and t not in _STATION_NOISE)


def dedupe_stations(gdf: gpd.GeoDataFrame, max_dist_m: float = STATION_MERGE_M) -> gpd.GeoDataFrame:
    """Aynı kategori + aynı normalize ad + birbirine max_dist_m'den yakın istasyon kayıtlarını birleştirir.

    gdf kolonları: osm_id, ad, kategori, geometry. OSM'de bir istasyon; istasyon objesi, peronlar ve
    durak noktaları olarak birden çok kez bulunur. Zincir halinde yakın olanlar tek kümeye girer.
    Küme tek noktaya iner (üyelerin centroid'i); osm_id ve ad, osm_id sırasına göre ilk kayıttan alınır.
    Tek kalan kayıtlar ve adsız kayıtlar değişmez.
    """
    cols = ["osm_id", "ad", "kategori", "geometry"]
    keys = gdf["ad"].map(station_key)
    is_station = gdf["kategori"].isin(STATION_CATEGORIES) & (keys != "")
    if not is_station.any():
        return gdf[cols]
    rest = gdf[~is_station]
    st = gdf[is_station].assign(_key=keys[is_station]).sort_values("osm_id")
    centroids = st.geometry.to_crs(METRIC_CRS).centroid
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
                geom = first.geometry
            else:
                c = Point(xs[members].mean(), ys[members].mean())
                geom = gpd.GeoSeries([c], crs=METRIC_CRS).to_crs(gdf.crs).iloc[0]
            out.append({"osm_id": first["osm_id"], "ad": first["ad"], "kategori": first["kategori"],
                        "geometry": geom})

    merged = gpd.GeoDataFrame(out, geometry="geometry", crs=gdf.crs)
    return gpd.GeoDataFrame(pd.concat([rest[cols], merged[cols]], ignore_index=True),
                            geometry="geometry", crs=gdf.crs)


def places_to_points(gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Yer objelerini (alan olarak çizilmiş meydanlar dahil) tek noktaya indirger: kolonlar ad, tur, geometry."""
    if gdf.empty:
        return gpd.GeoDataFrame(columns=["osm_id", "ad", "tur", "geometry"], geometry="geometry", crs=4326)
    pts = gdf.copy()
    pts["geometry"] = pts.geometry.representative_point()
    return pts[["osm_id", "ad", "tur", "geometry"]].drop_duplicates("osm_id")


def dedupe_report(before: gpd.GeoDataFrame, after: gpd.GeoDataFrame) -> str:
    b, a = before["kategori"].value_counts(), after["kategori"].value_counts()
    lines = ["  İstasyon tekilleştirme (önce → sonra):"]
    lines += [f"    {k:<16} {b.get(k, 0):>4} → {a.get(k, 0)}" for k in STATION_CATEGORIES]
    return "\n".join(lines)
