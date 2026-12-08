"""
B PLANI: Overpass sunucuları çalışmıyorsa OSM verisini hazır bir .pbf dosyasından üretir.

1) Türkiye OSM dosyasını tarayıcıdan indir:
     https://download.geofabrik.de/europe/turkey-latest.osm.pbf
   ve data/raw/ klasörüne koy (adı turkey-latest.osm.pbf kalsın).
2) Çalıştır:  python scripts/01b_from_pbf.py

Çıktılar 01_download_osm.py ile birebir aynıdır (kategori ve tekilleştirme kuralları osm_common.py'de):
  data/raw/ilceler.geojson, data/raw/mahalleler.geojson, data/raw/poi.geojson, data/raw/yerler.geojson
İşlem bilgisayar hızına göre 5-15 dk sürebilir ve 2-3 GB RAM kullanabilir.
"""
import sys
import time
from pathlib import Path

import geopandas as gpd
import osmium
import shapely.wkb
from shapely.geometry import Point, box

from osm_common import (PLACE_PAIRS, POI_PAIRS, classify, dedupe_report, dedupe_stations, place_type,
                        places_to_points)

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "raw"
PBF = Path(sys.argv[1]) if len(sys.argv) > 1 else OUT / "turkey-latest.osm.pbf"

# İstanbul ili sınır kutusu (batı, güney, doğu, kuzey). Kesin sınır dosyadan (admin_level=4) okunur.
BBOX = box(27.95, 40.72, 29.98, 41.69)
IL_NAMES = {"İstanbul", "Istanbul"}

ADMIN_PAIRS = [("admin_level", "4"), ("admin_level", "6"), ("admin_level", "8")]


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

    tag_filter = osmium.filter.TagFilter(*(POI_PAIRS + ADMIN_PAIRS + PLACE_PAIRS))
    fab = osmium.geom.WKBFactory()
    admin, pois, places, il_geom = [], [], [], None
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

        tur = place_type(tags)
        if tur:
            places.append({"osm_id": osm_id(obj), "ad": name, "tur": tur, "geometry": geom})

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
    raw = inside(pois).drop_duplicates("osm_id")[["osm_id", "ad", "kategori", "geometry"]]
    p = dedupe_stations(raw)
    print("\n" + dedupe_report(raw, p))

    OUT.mkdir(parents=True, exist_ok=True)
    ilceler.to_file(OUT / "ilceler.geojson", driver="GeoJSON")
    mahalleler.to_file(OUT / "mahalleler.geojson", driver="GeoJSON")
    p.to_file(OUT / "poi.geojson", driver="GeoJSON")
    yerler = places_to_points(inside(places))
    yerler.to_file(OUT / "yerler.geojson", driver="GeoJSON")

    print(f"\n  ilçe: {len(ilceler)}  mahalle: {len(mahalleler)}  poi: {len(p)}  yer: {len(yerler)}")
    print("  yer türleri:", yerler["tur"].value_counts().to_dict())
    if len(ilceler) != 39:
        print(f"  ! Uyarı: 39 ilçe bekleniyordu, {len(ilceler)} bulundu.")
    print(p["kategori"].value_counts().to_string())
    print("✓ Bitti:", OUT)


if __name__ == "__main__":
    main()
