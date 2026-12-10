"""
Yer seçimi analizinde aday dışı tutulacak alanları (maskeleri) Türkiye OSM .pbf dosyasından çıkarır:

  su  : natural=water, landuse=reservoir / basin, waterway=riverbank (göller, barajlar, dereler)
  osb : landuse=industrial ve adı "Organize Sanayi" / "OSB" geçen poligonlar

Parklar (leisure=park) zaten poi tablosunda olduğundan buraya alınmaz. Deniz, mahalle poligonları kıyıda
bittiği için ayrıca maskelenmez.

Çıktı: data/raw/maskeler.geojson (tur, ad, geometry). Dosya yoksa build maskesiz devam eder ve uyarır.

Çalıştırma:  python scripts/05_extract_masks.py [pbf yolu]      (varsayılan data/raw/turkey-latest.osm.pbf)
"""
import re
import sys
import time
from pathlib import Path

import geopandas as gpd
import osmium
import shapely.wkb
from shapely.geometry import box

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "raw"
PBF = Path(sys.argv[1]) if len(sys.argv) > 1 else OUT / "turkey-latest.osm.pbf"
BBOX = box(27.95, 40.72, 29.98, 41.69)  # İstanbul ili sınır kutusu (01b_from_pbf.py ile aynı)

SU = {("natural", "water"), ("landuse", "reservoir"), ("landuse", "basin"), ("waterway", "riverbank")}
OSB_AD = re.compile(r"organi[zs]e\s+sanayi|\bo\.?\s?s\.?\s?b\b", re.IGNORECASE)


def tur(tags: dict) -> str | None:
    if any(tags.get(k) == v for k, v in SU):
        return "su"
    if tags.get("landuse") == "industrial" and OSB_AD.search(tags.get("name", "") or tags.get("name:tr", "")):
        return "osb"
    return None


def main():
    if not PBF.exists():
        raise SystemExit(f"Dosya bulunamadı: {PBF} (bkz. scripts/01b_from_pbf.py)")
    pairs = sorted(SU | {("landuse", "industrial")})
    tf = osmium.filter.TagFilter(*pairs)
    fab = osmium.geom.WKBFactory()
    rows, t0 = [], time.time()
    print(f"→ {PBF.name} okunuyor (alan poligonları kurulur, birkaç dakika sürebilir)...")
    for obj in osmium.FileProcessor(str(PBF)).with_locations().with_areas(tf).with_filter(tf):
        if not obj.is_area():
            continue
        tags = dict(obj.tags)
        t = tur(tags)
        if not t:
            continue
        try:
            g = shapely.wkb.loads(fab.create_multipolygon(obj), hex=True)
        except Exception:  # noqa: BLE001 - bozuk geometri atlanır
            continue
        if not g.intersects(BBOX):
            continue
        rows.append({"tur": t, "ad": tags.get("name"), "geometry": g})
    print(f"  okuma bitti: {time.time() - t0:.0f} sn")
    g = gpd.GeoDataFrame(rows, geometry="geometry", crs=4326)
    g["geometry"] = g.geometry.make_valid()
    OUT.mkdir(parents=True, exist_ok=True)
    g.to_file(OUT / "maskeler.geojson", driver="GeoJSON")
    alan = g.to_crs(32635).area / 1e6
    for t, grp in g.assign(km2=alan).groupby("tur"):
        print(f"  {t}: {len(grp)} poligon, {grp.km2.sum():.1f} km² (en büyükleri: "
              + ", ".join(f"{a or '?'} {k:.1f}" for a, k in grp.nlargest(4, 'km2')[['ad', 'km2']].values) + ")")
    print("✓", OUT / "maskeler.geojson")


if __name__ == "__main__":
    main()
