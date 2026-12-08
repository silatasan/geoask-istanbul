"""Sorgu sonucunu CBS formatlarına çevirir: Shapefile (zip) ve GeoPackage.

Girdi, Database.run() çıktısındaki GeoJSON FeatureCollection'dır (EPSG:4326); böylece dışa aktarma ekrandakiyle
aynı satır limitine, zaman aşımına ve guard'a tabidir. ArcGIS Pro bir katmanda tek geometri tipi beklediği için
karışık sonuçlar (ör. nokta + poligon) tip başına ayrı katmana yazılır.
"""
import io
import re
import tempfile
import unicodedata
import zipfile
from pathlib import Path

import geopandas as gpd
import pyogrio

CRS = "EPSG:4326"
FAMILY = {"Point": "nokta", "MultiPoint": "nokta", "LineString": "cizgi", "MultiLineString": "cizgi",
          "Polygon": "alan", "MultiPolygon": "alan"}
SHP_PARTS = (".shp", ".shx", ".dbf", ".prj", ".cpg")
_TR = str.maketrans({"ç": "c", "ğ": "g", "ı": "i", "İ": "I", "ö": "o", "ş": "s", "ü": "u",
                     "Ç": "C", "Ğ": "G", "Ö": "O", "Ş": "S", "Ü": "U"})


class ExportError(ValueError):
    """Sonuç bu formata aktarılamıyor (ör. geometri yok)."""


def _ascii(text: str) -> str:
    text = str(text).translate(_TR)
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()


def safe_stem(name: str | None, default: str = "geoask-sonuc") -> str:
    """Dosya/katman adı: yalnızca a-z, 0-9 ve tire; en fazla 80 karakter."""
    s = re.sub(r"[^a-z0-9]+", "-", _ascii(name or "").lower()).strip("-")[:80].strip("-")
    return s or default


def shp_field_names(columns: list[str]) -> dict[str, str]:
    """DBF alan adları en fazla 10 karakter (ASCII) ve büyük/küçük harf duyarsız benzersiz olmalı.
    Çakışan kısaltmalar _1, _2 ... ile ayrılır: {'eczane_sayisi': 'eczane_say', ...}."""
    out: dict[str, str] = {}
    used: set[str] = set()
    for col in columns:
        base = re.sub(r"[^A-Za-z0-9_]+", "_", _ascii(col)).strip("_") or "alan"
        if base[0].isdigit():
            base = "f_" + base
        name, i = base[:10], 1
        while name.lower() in used:
            suffix = f"_{i}"
            name, i = base[: 10 - len(suffix)] + suffix, i + 1
        used.add(name.lower())
        out[col] = name
    return out


def split_by_geometry(fc: dict, columns: list[str]) -> dict[str, gpd.GeoDataFrame]:
    """FeatureCollection → {'nokta'|'cizgi'|'alan': GeoDataFrame}. Desteklenmeyen tipler (GeometryCollection) atlanır."""
    groups: dict[str, list[dict]] = {}
    for f in fc.get("features", []):
        fam = FAMILY.get((f.get("geometry") or {}).get("type"))
        if fam:
            groups.setdefault(fam, []).append(f)
    if not groups:
        raise ExportError("Bu sonuçta dışa aktarılacak geometri yok.")
    out = {}
    for fam, feats in groups.items():
        gdf = gpd.GeoDataFrame.from_features(feats, crs=CRS)
        cols = [c for c in columns if c in gdf.columns]
        out[fam] = gdf[cols + ["geometry"]]
    return out


def _write(gdf: gpd.GeoDataFrame, path: Path, driver: str, layer: str, **kw):
    types = set(gdf.geom_type)
    mixed = len(types) > 1  # ör. Polygon + MultiPolygon: hepsi Multi'ye yükseltilir
    pyogrio.write_dataframe(gdf, path, layer=layer, driver=driver, promote_to_multi=True if mixed else None, **kw)


def to_shapefile_zip(fc: dict, columns: list[str], stem: str) -> bytes:
    groups = split_by_geometry(fc, columns)
    names = shp_field_names(columns)
    multi = len(groups) > 1
    buf = io.BytesIO()
    with tempfile.TemporaryDirectory() as tmp, zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        layers = []
        for fam, gdf in groups.items():
            layer = f"{stem}_{fam}" if multi else stem
            path = Path(tmp) / f"{layer}.shp"
            _write(gdf.rename(columns=names), path, "ESRI Shapefile", layer, encoding="UTF-8")
            cpg = path.with_suffix(".cpg")
            if not cpg.exists():
                cpg.write_text("UTF-8", encoding="ascii")
            for ext in SHP_PARTS:
                z.write(path.with_suffix(ext), f"{layer}{ext}")
            layers.append((layer, fam, len(gdf)))
        z.writestr("alanlar.txt", _fields_txt(columns, names, layers).encode("utf-8"))
    return buf.getvalue()


def _fields_txt(columns, names, layers) -> str:
    lines = ["GeoAsk İstanbul - Shapefile dışa aktarma",
             "Koordinat sistemi: EPSG:4326 (WGS 84), karakter kodlaması: UTF-8", "",
             "Katmanlar:"]
    lines += [f"  {layer}.shp\t{fam}\t{n} kayıt" for layer, fam, n in layers]
    lines += ["", "Alan adları (Shapefile en fazla 10 karakter):", "  kısa ad\tsorgudaki kolon"]
    lines += [f"  {names[c]}\t{c}" for c in columns]
    return "\n".join(lines) + "\n"


def to_geopackage(fc: dict, columns: list[str], stem: str) -> bytes:
    groups = split_by_geometry(fc, columns)
    multi = len(groups) > 1
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"{stem}.gpkg"
        for fam, gdf in groups.items():
            _write(gdf, path, "GPKG", f"{stem}_{fam}" if multi else stem)
        return path.read_bytes()
