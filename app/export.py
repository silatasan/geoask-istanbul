"""Sorgu sonucunu CBS formatlarına çevirir: Shapefile (zip), GeoPackage ve (projeksiyonlu) CSV.

Girdi, Database.run() çıktısındaki GeoJSON FeatureCollection'dır (EPSG:4326); böylece dışa aktarma ekrandakiyle
aynı satır limitine, zaman aşımına ve guard'a tabidir. ArcGIS Pro bir katmanda tek geometri tipi beklediği için
karışık sonuçlar (ör. nokta + poligon) tip başına ayrı katmana yazılır.

Koordinat sistemi seçilebilir (CRS_OPTIONS). Dönüşüm pyproj ile, always_xy=True (boylam/doğu önce) yapılır;
dosyalara da bu sırayla (x = doğu, y = kuzey) yazılır.
"""
import io
import math
import re
import tempfile
import unicodedata
import zipfile
from functools import lru_cache
from pathlib import Path

import geopandas as gpd
import numpy as np
import pyogrio
import shapely
import shapely.geometry
from pyproj import Transformer

CRS = "EPSG:4326"
# Seçilebilir koordinat sistemleri: kod → (dosya adı eki, açıklama)
CRS_OPTIONS = {
    "EPSG:4326": ("wgs84", "WGS 84 (EPSG:4326), boylam/enlem derece"),
    "EPSG:32635": ("utm35n", "WGS 84 / UTM 35N (EPSG:32635), metre"),
    "EPSG:5254": ("tm30", "TUREF / TM30 (EPSG:5254), metre"),
    "EPSG:5253": ("tm27", "TUREF / TM27 (EPSG:5253), metre"),
}


@lru_cache(maxsize=8)
def transformer(crs: str, source: str = CRS) -> Transformer:
    return Transformer.from_crs(source, crs, always_xy=True)


def transform_coords(xs, ys, crs: str):
    """EPSG:4326 boylam/enlem → hedef sistem (x = doğu, y = kuzey)."""
    return transformer(crs).transform(xs, ys)


def reproject(gdf: gpd.GeoDataFrame, crs: str) -> gpd.GeoDataFrame:
    """GeoDataFrame'i (EPSG:4326) pyproj ile hedef sisteme çevirir."""
    if crs == CRS:
        return gdf

    def fn(xy):
        x, y = transform_coords(xy[:, 0], xy[:, 1], crs)
        return np.column_stack([x, y])

    geoms = shapely.transform(np.asarray(gdf.geometry.values, dtype=object), fn)
    return gpd.GeoDataFrame(gdf.drop(columns="geometry"), geometry=list(geoms), crs=crs)


def crs_stem(stem: str, crs: str) -> str:
    """Dosya adına koordinat sistemi eki: "kadikoy-eczaneler" → "kadikoy-eczaneler-tm30"."""
    suffix = CRS_OPTIONS[crs][0]
    return stem if stem.endswith("-" + suffix) else f"{stem}-{suffix}"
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


def named_layers(layers: dict[str, tuple[dict, list[str]]]) -> dict[str, gpd.GeoDataFrame]:
    """{katman adı: (FeatureCollection, kolonlar)} → {katman adı: GeoDataFrame}. Her katman tek geometri ailesi
    olmalı (ör. yer seçimi: aday noktaları + hücre altıgenleri). Boş katmanlar atlanır."""
    out = {}
    for name, (fc, cols) in layers.items():
        feats = [f for f in fc.get("features", []) if FAMILY.get((f.get("geometry") or {}).get("type"))]
        if not feats:
            continue
        gdf = gpd.GeoDataFrame.from_features(feats, crs=CRS)
        for c in cols:
            if c not in gdf.columns:
                gdf[c] = None
        out[name] = gdf[list(cols) + ["geometry"]]
    if not out:
        raise ExportError("Bu sonuçta dışa aktarılacak geometri yok.")
    return out


def _family(gdf: gpd.GeoDataFrame) -> str:
    return FAMILY.get(gdf.geom_type.iloc[0], "")


def _write(gdf: gpd.GeoDataFrame, path: Path, driver: str, layer: str, **kw):
    types = set(gdf.geom_type)
    mixed = len(types) > 1  # ör. Polygon + MultiPolygon: hepsi Multi'ye yükseltilir
    pyogrio.write_dataframe(gdf, path, layer=layer, driver=driver, promote_to_multi=True if mixed else None, **kw)


def _groups(fc, columns, layers):
    """layers verilmişse adlı katmanlar (her biri ayrı dosya/katman), yoksa geometri ailesine göre bölme."""
    if layers:
        return named_layers(layers), True
    groups = split_by_geometry(fc, columns)
    return groups, len(groups) > 1


def to_shapefile_zip(fc: dict, columns: list[str], stem: str, crs: str = CRS,
                     layers: dict[str, tuple[dict, list[str]]] | None = None) -> bytes:
    groups, multi = _groups(fc, columns, layers)
    names = shp_field_names(columns)
    buf = io.BytesIO()
    with tempfile.TemporaryDirectory() as tmp, zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        written = []
        for key, gdf in groups.items():
            layer = f"{stem}_{key}" if multi else stem
            path = Path(tmp) / f"{layer}.shp"
            _write(reproject(gdf, crs).rename(columns=names), path, "ESRI Shapefile", layer, encoding="UTF-8")
            cpg = path.with_suffix(".cpg")
            if not cpg.exists():
                cpg.write_text("UTF-8", encoding="ascii")
            for ext in SHP_PARTS:
                z.write(path.with_suffix(ext), f"{layer}{ext}")
            written.append((layer, _family(gdf), len(gdf)))
        z.writestr("alanlar.txt", _fields_txt(columns, names, written, crs).encode("utf-8"))
    return buf.getvalue()


def _fields_txt(columns, names, layers, crs=CRS) -> str:
    lines = ["GeoAsk İstanbul - Shapefile dışa aktarma",
             f"Koordinat sistemi: {CRS_OPTIONS[crs][1]}, karakter kodlaması: UTF-8", "",
             "Katmanlar:"]
    lines += [f"  {layer}.shp\t{fam}\t{n} kayıt" for layer, fam, n in layers]
    lines += ["", "Alan adları (Shapefile en fazla 10 karakter):", "  kısa ad\tsorgudaki kolon"]
    lines += [f"  {names[c]}\t{c}" for c in columns]
    return "\n".join(lines) + "\n"


def to_geopackage(fc: dict, columns: list[str], stem: str, crs: str = CRS,
                  layers: dict[str, tuple[dict, list[str]]] | None = None) -> bytes:
    groups, multi = _groups(fc, columns, layers)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"{stem}.gpkg"
        for key, gdf in groups.items():
            _write(reproject(gdf, crs), path, "GPKG", f"{stem}_{key}" if multi else stem)
        return path.read_bytes()


# ---- CSV (web/export.js toCSV ile aynı biçim: UTF-8 BOM, ";" ayraç, ondalık virgül) ----
def _cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        s = "true" if v else "false"
    elif isinstance(v, (int, float)):
        if isinstance(v, float) and not math.isfinite(v):
            return ""
        return (str(int(v)) if isinstance(v, float) and v.is_integer() else str(v)).replace(".", ",")
    else:
        s = str(v)
    if re.match(r"^[=+\-@\t\r]", s):
        s = "'" + s  # Excel formül enjeksiyonu
    return f'"{s.replace(chr(34), chr(34) * 2)}"' if re.search(r'[;"\r\n]|^\s|\s$', s) else s


def _coord(v: float) -> str:
    return f"{v:.3f}".replace(".", ",")  # metre: mm hassasiyeti


def to_csv(res: dict, crs: str = CRS) -> bytes:
    """Database.run() sonucu → CSV. Nokta: lon/lat (EPSG:4326) ya da x/y (metre); diğer geometriler: wkt."""
    cols = list(res.get("columns") or [])
    feats = (res.get("geojson") or {}).get("features") or []
    rows = [(f.get("properties") or {}, f.get("geometry")) for f in feats] if feats \
        else [(r, None) for r in res.get("rows") or []]
    projected = crs != CRS
    geoms = [shapely.geometry.shape(g) if g else None for _, g in rows]
    if projected:
        geoms = [shapely.transform(g, lambda xy: np.column_stack(transform_coords(xy[:, 0], xy[:, 1], crs)))
                 if g is not None else None for g in geoms]
    is_pt = [g is not None and g.geom_type == "Point" for g in geoms]
    has_pt, has_other = any(is_pt), any(g is not None and not p for g, p in zip(geoms, is_pt))

    header = cols + (["x", "y"] if projected else ["lon", "lat"]) * has_pt + ["wkt"] * has_other
    lines = [";".join(_cell(h) for h in header)]
    for (props, _), g, p in zip(rows, geoms, is_pt):
        out = [_cell(props.get(c)) for c in cols]
        if has_pt:
            if p:
                out += [_coord(g.x), _coord(g.y)] if projected else [_cell(g.x), _cell(g.y)]
            else:
                out += ["", ""]
        if has_other:
            wkt = shapely.to_wkt(g, rounding_precision=3 if projected else -1, trim=True) if g is not None and not p else ""
            out.append(_cell(wkt))
        lines.append(";".join(out))
    return ("﻿" + "\r\n".join(lines) + "\r\n").encode("utf-8")
