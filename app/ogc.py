"""
OGC API – Features servisi (salt okunur): Part 1 Core + GeoJSON + HTML + OpenAPI 3.0, Part 2 CRS by Reference.

  /ogc                                  landing page
  /ogc/conformance                      uyumluluk sınıfları
  /ogc/collections                      ilceler, mahalleler (karne alanlarıyla), poi, yerler
  /ogc/collections/{id}                 koleksiyon
  /ogc/collections/{id}/items           bbox, bbox-crs, crs, limit, offset, özellik eşitliği (poi: kategori, ilce)
  /ogc/collections/{id}/items/{fid}     tek obje

Bütün sorgular sunucunun kendi şablonlarıdır; kullanıcı değerleri yalnızca ? parametresi olarak girer, kolon
adları beyaz listeden seçilir. Bağlantı salt okunurdur (Database). Çıktı CRS'si varsayılan CRS84 (boylam, enlem);
crs ile EPSG:5254 / 5253 / 32635 istenebilir: koordinatlar o CRS'in eksen sırasındadır (EPSG:5254 ve 5253
kuzey, doğu; 32635 doğu, kuzey). Dönüşüm pyproj ile.
"""
import datetime as dt
import html
import json
import math
from functools import lru_cache
from urllib.parse import urlencode

import numpy as np
import shapely
import shapely.geometry
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pyproj import Transformer

CRS84 = "http://www.opengis.net/def/crs/OGC/1.3/CRS84"
EPSG_URI = "http://www.opengis.net/def/crs/EPSG/0/{}"
CRS_URIS = {CRS84: "OGC:CRS84", **{EPSG_URI.format(c): f"EPSG:{c}" for c in (5254, 5253, 32635)}}
# Kısa yazımlar da kabul edilir (ör. crs=EPSG:5254)
CRS_ALIASES = {"OGC:CRS84": CRS84, "CRS84": CRS84,
               **{f"EPSG:{c}": EPSG_URI.format(c) for c in (5254, 5253, 32635)}}

CONFORMANCE = [
    "http://www.opengis.net/spec/ogcapi-features-1/1.0/conf/core",
    "http://www.opengis.net/spec/ogcapi-features-1/1.0/conf/geojson",
    "http://www.opengis.net/spec/ogcapi-features-1/1.0/conf/html",
    "http://www.opengis.net/spec/ogcapi-features-1/1.0/conf/oas30",
    "http://www.opengis.net/spec/ogcapi-features-2/1.0/conf/crs",
]
LIMIT_DEFAULT, LIMIT_MAX = 100, 10_000
RESERVED = {"f", "limit", "offset", "bbox", "bbox-crs", "crs", "datetime"}

COLLECTIONS = {
    "ilceler": {"title": "İlçeler", "description": "İstanbul'un 39 ilçesi: alan (km²) ve TÜİK 2025 nüfusu.",
                "from": "ilceler t"},
    "mahalleler": {"title": "Mahalleler", "description": "961 mahalle: nüfus ve mahalle karnesi alanları (erişim "
                   "skoru, en yakın hizmetlere ortalama mesafe, 10 bin kişiye düşen hizmet sayıları).",
                   "from": "mahalleler t LEFT JOIN mahalle_karnesi k ON k.mahalle_id = t.id"},
    "poi": {"title": "İlgi noktaları (POI)", "description": "OpenStreetMap ilgi noktaları: eczane, okul, hastane, "
            "durak, iskele, park... kategori ve ilce parametreleriyle süzülebilir.", "from": "poi t"},
    "yerler": {"title": "Yerler", "description": "İlçe/mahalle olmayan yer adları (Moda, Taksim, Bebek...).",
               "from": "yerler t"},
}
# Normalize edilmiş (Türkçe karakterden bağımsız) eşitlikle süzülen alanlar: ilce=kadıköy = ilce=Kadıköy
NORM_FILTERS = {
    "ilceler": {"ad": "t.ad_norm"},
    "mahalleler": {"ad": "t.ad_norm", "ilce": "t.ilce_norm"},
    "poi": {"ilce": "t.ilce_norm", "mahalle": "t.mahalle_norm"},
    "yerler": {"ad": "t.ad_norm", "ilce": "t.ilce_norm"},
}
SKIP_COLS = {"geom", "geom_m"}


class OGCError(Exception):
    def __init__(self, status: int, code: str, description: str):
        super().__init__(description)
        self.status, self.code, self.description = status, code, description


def _err(e: OGCError) -> JSONResponse:
    return JSONResponse({"code": e.code, "description": e.description}, status_code=e.status)


# ---------------- CRS ----------------
def parse_crs(value: str | None, param: str) -> str:
    if value is None or value == "":
        return CRS84
    v = value.strip().strip("[]")
    v = CRS_ALIASES.get(v, v)
    if v not in CRS_URIS:
        raise OGCError(400, "InvalidParameterValue",
                       f"{param}={value} desteklenmiyor. Desteklenenler: {', '.join(CRS_URIS)}")
    return v


@lru_cache(maxsize=8)
def _transformer(src: str, dst: str) -> Transformer:
    # always_xy kullanılmaz: koordinatlar CRS'in kendi eksen sırasındadır (OGC API Part 2).
    return Transformer.from_crs(CRS_URIS[src], CRS_URIS[dst])


def transform_geometry(geom: dict, crs: str) -> dict:
    """CRS84 GeoJSON geometrisini hedef CRS'e (o CRS'in eksen sırasıyla) çevirir."""
    if crs == CRS84 or not geom:
        return geom
    t = _transformer(CRS84, crs)

    def fn(xy):
        a, b = t.transform(xy[:, 0], xy[:, 1])
        return np.round(np.column_stack([a, b]), 3)  # metre: mm hassasiyeti yeter

    return shapely.geometry.mapping(shapely.transform(shapely.geometry.shape(geom), fn))


def bbox_to_crs84(bbox: list[float], crs: str) -> str:
    """bbox-crs'teki kutuyu CRS84 poligonu (WKT) olarak verir. Projeksiyonlu kutu CRS84'te hafif dönük bir
    dörtgendir: zarfı değil, kenarları sıklaştırılmış kendisi kullanılır, yoksa köşelerde kutu dışı obje döner."""
    box = shapely.box(*bbox)
    if crs == CRS84:
        return box.wkt
    t = _transformer(crs, CRS84)
    ring = shapely.segmentize(box, max(bbox[2] - bbox[0], bbox[3] - bbox[1]) / 50)

    def fn(xy):
        a, b = t.transform(xy[:, 0], xy[:, 1])
        return np.column_stack([a, b])

    return shapely.transform(ring, fn).wkt


# ---------------- yardımcılar ----------------
def _url(request: Request, path: str, **params) -> str:
    base = str(request.base_url).rstrip("/")
    q = {k: v for k, v in params.items() if v is not None}
    return f"{base}{path}" + (f"?{urlencode(q)}" if q else "")


def _format(request: Request) -> str:
    f = request.query_params.get("f")
    if f is not None:
        if f not in ("json", "html"):
            raise OGCError(400, "InvalidParameterValue", "f yalnızca json ya da html olabilir.")
        return f
    accept = request.headers.get("accept", "")
    return "html" if "text/html" in accept else "json"


def _links(request: Request, path: str, fmt: str, json_type="application/json", **params):
    other = "html" if fmt == "json" else "json"
    types = {"json": json_type, "html": "text/html"}
    return [
        {"href": _url(request, path, f=fmt, **params), "rel": "self", "type": types[fmt], "title": "Bu belge"},
        {"href": _url(request, path, f=other, **params), "rel": "alternate", "type": types[other],
         "title": "HTML olarak" if other == "html" else "JSON olarak"},
    ]


def _jsonable(v):
    if v is None or isinstance(v, (bool, int, str)):
        return v
    if isinstance(v, float):
        return None if math.isnan(v) or math.isinf(v) else v
    if isinstance(v, (dt.date, dt.datetime)):
        return v.isoformat()
    try:
        return float(v)
    except (TypeError, ValueError):
        return str(v)


def _page(title: str, body: str, json_href: str) -> HTMLResponse:
    return HTMLResponse(f"""<!DOCTYPE html><html lang="tr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{html.escape(title)}</title>
<style>body{{font:15px/1.5 system-ui,sans-serif;max-width:1100px;margin:24px auto;padding:0 16px;color:#1f2933}}
a{{color:#0b6e6e}}table{{border-collapse:collapse;font-size:13px;margin:12px 0}}td,th{{border:1px solid #d9dee3;
padding:4px 8px;text-align:left;vertical-align:top}}th{{background:#f3f5f7}}code{{background:#f3f5f7;padding:1px 4px}}
.nav{{color:#52606d;font-size:13px}}</style></head><body>
<p class="nav"><a href="/ogc?f=html">OGC API – Features</a> · <a href="{html.escape(json_href)}">JSON</a></p>
<h1>{html.escape(title)}</h1>{body}</body></html>""")


def _table(rows: list[dict], cols: list[str]) -> str:
    head = "".join(f"<th>{html.escape(c)}</th>" for c in cols)
    body = "".join("<tr>" + "".join(f"<td>{html.escape('' if r.get(c) is None else str(r.get(c)))}</td>"
                                    for c in cols) + "</tr>" for r in rows)
    return f"<table><tr>{head}</tr>{body}</table>"


# ---------------- servis ----------------
class OGCService:
    def __init__(self, get_db):
        self.get_db = get_db
        self._cols: dict[str, list[tuple[str, str, str]]] = {}   # koleksiyon → [(ad, ifade, tip)]
        self._extent: dict[str, list[float]] = {}

    def columns(self, cid: str) -> list[tuple[str, str, str]]:
        """Özellik kolonları: (çıktı adı, SQL ifadesi, DuckDB tipi). *_norm ve geometri kolonları hariç."""
        if cid not in self._cols:
            db = self.get_db()
            out, seen = [], set()
            tables = [("t", cid)] + ([("k", "mahalle_karnesi")] if cid == "mahalleler" else [])
            for alias, table in tables:
                cols, rows = db.query(f"DESCRIBE {table}")
                for r in rows:
                    name, typ = r[0], str(r[1])
                    if name in SKIP_COLS or name.endswith("_norm") or name in seen or name == "mahalle_id" and alias == "k":
                        continue
                    seen.add(name)
                    out.append((name, f"{alias}.{name}", typ))
            self._cols[cid] = out
        return self._cols[cid]

    def extent(self, cid: str) -> list[float]:
        if cid not in self._extent:
            _, rows = self.get_db().query(
                f"SELECT min(ST_XMin(geom)), min(ST_YMin(geom)), max(ST_XMax(geom)), max(ST_YMax(geom)) FROM {cid}")
            self._extent[cid] = [round(float(v), 6) for v in rows[0]]
        return self._extent[cid]

    def collection_doc(self, request: Request, cid: str, fmt: str = "json") -> dict:
        c = COLLECTIONS[cid]
        path = f"/ogc/collections/{cid}"
        return {
            "id": cid, "title": c["title"], "description": c["description"], "itemType": "feature",
            "extent": {"spatial": {"bbox": [self.extent(cid)], "crs": CRS84}},
            "crs": list(CRS_URIS), "storageCrs": CRS84,
            "links": _links(request, path, fmt) + [
                {"href": _url(request, f"{path}/items", f="json"), "rel": "items", "type": "application/geo+json",
                 "title": "Objeler (GeoJSON)"},
                {"href": _url(request, f"{path}/items", f="html"), "rel": "items", "type": "text/html",
                 "title": "Objeler (HTML)"},
            ],
        }

    def _where(self, cid: str, request: Request) -> tuple[str, list]:
        cols = {name: expr for name, expr, _ in self.columns(cid)}
        params = request.query_params
        clauses, args = [], []
        for key in params.keys():
            if key in RESERVED:
                continue
            if key not in cols:
                raise OGCError(400, "InvalidParameterValue",
                               f"Bilinmeyen parametre: {key}. Süzme için özellik adları: {', '.join(cols)}")
            values = params.getlist(key)
            norm_col = NORM_FILTERS[cid].get(key)
            if norm_col:
                clauses.append(f"{norm_col} = norm(?)")
            else:
                clauses.append(f"CAST({cols[key]} AS VARCHAR) = ?")
            args.append(values[-1])
        if "datetime" in params:
            raise OGCError(400, "InvalidParameterValue", "Bu koleksiyonlarda zaman bilgisi yok (datetime).")
        if "bbox" in params:
            try:
                b = [float(x) for x in params["bbox"].split(",")]
            except ValueError as e:
                raise OGCError(400, "InvalidParameterValue", "bbox dört sayı olmalı: minx,miny,maxx,maxy") from e
            if len(b) == 6:
                b = [b[0], b[1], b[3], b[4]]
            if len(b) != 4 or not all(math.isfinite(x) for x in b):
                raise OGCError(400, "InvalidParameterValue", "bbox dört sayı olmalı: minx,miny,maxx,maxy")
            if b[0] > b[2] or b[1] > b[3]:
                raise OGCError(400, "InvalidParameterValue", "bbox: alt-sol köşe üst-sağ köşeden büyük olamaz.")
            clauses.append("ST_Intersects(t.geom, ST_GeomFromText(?))")
            args.append(bbox_to_crs84(b, parse_crs(params.get("bbox-crs"), "bbox-crs")))
        elif "bbox-crs" in params:
            parse_crs(params.get("bbox-crs"), "bbox-crs")
        return (" WHERE " + " AND ".join(clauses)) if clauses else "", args

    @staticmethod
    def _int(request: Request, name: str, default: int, lo: int) -> int:
        raw = request.query_params.get(name)
        if raw is None:
            return default
        try:
            v = int(raw)
        except ValueError as e:
            raise OGCError(400, "InvalidParameterValue", f"{name} bir tam sayı olmalı.") from e
        if v < lo:
            raise OGCError(400, "InvalidParameterValue", f"{name} en az {lo} olmalı.")
        return v

    def _features(self, cid: str, where: str, args: list, crs: str, limit: int | None = None, offset: int = 0):
        cols = self.columns(cid)
        select = ", ".join(f"{expr} AS \"{name}\"" for name, expr, _ in cols)
        sql = (f"SELECT {select}, ST_AsGeoJSON(t.geom) AS __geom FROM {COLLECTIONS[cid]['from']}{where} "
               f"ORDER BY t.id" + (" LIMIT ? OFFSET ?" if limit is not None else ""))
        names, rows = self.get_db().query(sql, args + ([limit, offset] if limit is not None else []))
        feats = []
        for r in rows:
            props = {n: _jsonable(v) for n, v in zip(names[:-1], r[:-1])}
            geom = json.loads(r[-1]) if r[-1] else None
            feats.append({"type": "Feature", "id": props.get("id"), "geometry": transform_geometry(geom, crs),
                          "properties": props})
        return feats

    def items(self, request: Request, cid: str):
        fmt = _format(request)
        crs = parse_crs(request.query_params.get("crs"), "crs")
        limit = min(self._int(request, "limit", LIMIT_DEFAULT, 1), LIMIT_MAX)
        offset = self._int(request, "offset", 0, 0)
        where, args = self._where(cid, request)
        _, cnt = self.get_db().query(f"SELECT count(*) FROM {COLLECTIONS[cid]['from']}{where}", args)
        matched = int(cnt[0][0])
        feats = self._features(cid, where, args, crs, limit, offset)

        path = f"/ogc/collections/{cid}/items"
        keep = {k: v for k, v in request.query_params.items() if k not in ("f", "limit", "offset")}
        links = _links(request, path, fmt, "application/geo+json", limit=limit, offset=offset, **keep)
        if offset + len(feats) < matched:
            links.append({"href": _url(request, path, f=fmt, limit=limit, offset=offset + limit, **keep),
                          "rel": "next", "type": "application/geo+json" if fmt == "json" else "text/html",
                          "title": "Sonraki sayfa"})
        if offset > 0:
            links.append({"href": _url(request, path, f=fmt, limit=limit, offset=max(0, offset - limit), **keep),
                          "rel": "prev", "type": "application/geo+json" if fmt == "json" else "text/html",
                          "title": "Önceki sayfa"})
        links.append({"href": _url(request, f"/ogc/collections/{cid}", f="json"), "rel": "collection",
                      "type": "application/json", "title": COLLECTIONS[cid]["title"]})
        doc = {"type": "FeatureCollection", "features": feats, "numberMatched": matched,
               "numberReturned": len(feats), "timeStamp": dt.datetime.now(dt.timezone.utc).isoformat(
                   timespec="seconds").replace("+00:00", "Z"), "links": links}
        headers = {"Content-Crs": f"<{crs}>"}
        if fmt == "html":
            cols = [n for n, _, _ in self.columns(cid)][:12]
            nav = " · ".join(f'<a href="{html.escape(l["href"])}">{html.escape(l["title"])}</a>'
                             for l in links if l["rel"] in ("prev", "next", "collection"))
            toplam = f"{matched:,}".replace(",", ".")
            body = (f"<p>{toplam} objeden {offset + 1 if feats else 0}–{offset + len(feats)} arası "
                    f"(limit {limit}). {nav}</p>" + _table([f["properties"] for f in feats], cols))
            r = _page(f"{COLLECTIONS[cid]['title']} – objeler", body, links[1]["href"])
            r.headers.update(headers)
            return r
        return JSONResponse(doc, media_type="application/geo+json", headers=headers)

    def item(self, request: Request, cid: str, fid: str):
        fmt = _format(request)
        crs = parse_crs(request.query_params.get("crs"), "crs")
        unknown = set(request.query_params) - {"f", "crs"}
        if unknown:
            raise OGCError(400, "InvalidParameterValue", f"Bilinmeyen parametre: {', '.join(sorted(unknown))}")
        try:
            fid_int = int(fid)
        except ValueError as e:
            raise OGCError(404, "NotFound", f"{cid} içinde {fid} kimlikli obje yok.") from e
        feats = self._features(cid, " WHERE t.id = ?", [fid_int], crs)
        if not feats:
            raise OGCError(404, "NotFound", f"{cid} içinde {fid} kimlikli obje yok.")
        f = feats[0]
        path = f"/ogc/collections/{cid}/items/{fid_int}"
        f["links"] = _links(request, path, fmt, "application/geo+json") + [
            {"href": _url(request, f"/ogc/collections/{cid}", f="json"), "rel": "collection",
             "type": "application/json", "title": COLLECTIONS[cid]["title"]}]
        headers = {"Content-Crs": f"<{crs}>"}
        if fmt == "html":
            props = f["properties"]
            body = _table([{"alan": k, "değer": v} for k, v in props.items()], ["alan", "değer"])
            r = _page(f"{COLLECTIONS[cid]['title']} – {props.get('ad') or fid_int}", body, f["links"][1]["href"])
            r.headers.update(headers)
            return r
        return JSONResponse(f, media_type="application/geo+json", headers=headers)


def make_router(get_db, limiter) -> APIRouter:
    svc = OGCService(get_db)
    router = APIRouter(prefix="/ogc", tags=["OGC API – Features"])

    def guard(request: Request):
        ip = request.headers.get("x-forwarded-for", request.client.host if request.client else "?")
        limiter.check(ip.split(",")[0].strip())

    def run(request: Request, fn):
        guard(request)
        try:
            return fn()
        except OGCError as e:
            return _err(e)

    def known(cid: str):
        if cid not in COLLECTIONS:
            raise OGCError(404, "NotFound", f"Koleksiyon yok: {cid}. Koleksiyonlar: {', '.join(COLLECTIONS)}")

    @router.get("", summary="Landing page")
    def landing(request: Request):
        def go():
            fmt = _format(request)
            doc = {"title": "GeoAsk İstanbul – OGC API Features",
                   "description": "İstanbul ilçeleri, mahalleleri (karne alanlarıyla), ilgi noktaları ve yer adları. "
                                  "Salt okunur; veri © OpenStreetMap katkıcıları (ODbL), nüfus TÜİK ADNKS 2025.",
                   "links": _links(request, "/ogc", fmt) + [
                       {"href": _url(request, "/openapi.json"), "rel": "service-desc",
                        "type": "application/vnd.oai.openapi+json;version=3.0", "title": "API tanımı (OpenAPI)"},
                       {"href": _url(request, "/docs"), "rel": "service-doc", "type": "text/html",
                        "title": "API belgeleri"},
                       {"href": _url(request, "/ogc/conformance", f="json"), "rel": "conformance",
                        "type": "application/json", "title": "Uyumluluk sınıfları"},
                       {"href": _url(request, "/ogc/collections", f="json"), "rel": "data",
                        "type": "application/json", "title": "Koleksiyonlar"}]}
            if fmt == "html":
                body = (f"<p>{html.escape(doc['description'])}</p><ul>"
                        f'<li><a href="/ogc/collections?f=html">Koleksiyonlar</a></li>'
                        f'<li><a href="/ogc/conformance?f=html">Uyumluluk sınıfları</a></li>'
                        f'<li><a href="/docs">API belgeleri (OpenAPI)</a></li></ul>'
                        f"<p>QGIS: Katman → Katman Ekle → WFS / OGC API – Features, URL: "
                        f"<code>{html.escape(_url(request, '/ogc'))}</code></p>")
                return _page(doc["title"], body, _url(request, "/ogc", f="json"))
            return JSONResponse(doc)
        return run(request, go)

    @router.get("/conformance", summary="Conformance")
    def conformance(request: Request):
        def go():
            fmt = _format(request)
            if fmt == "html":
                return _page("Uyumluluk sınıfları", "<ul>" + "".join(f"<li><code>{c}</code></li>" for c in CONFORMANCE)
                             + "</ul>", _url(request, "/ogc/conformance", f="json"))
            return JSONResponse({"conformsTo": CONFORMANCE})
        return run(request, go)

    @router.get("/collections", summary="Collections")
    def collections(request: Request):
        def go():
            fmt = _format(request)
            docs = [svc.collection_doc(request, cid) for cid in COLLECTIONS]
            if fmt == "html":
                body = "<ul>" + "".join(
                    f'<li><a href="/ogc/collections/{d["id"]}?f=html">{html.escape(d["title"])}</a> – '
                    f'{html.escape(d["description"])} (<a href="/ogc/collections/{d["id"]}/items?f=html">objeler</a>)</li>'
                    for d in docs) + "</ul>"
                return _page("Koleksiyonlar", body, _url(request, "/ogc/collections", f="json"))
            return JSONResponse({"links": _links(request, "/ogc/collections", fmt), "collections": docs,
                                 "crs": list(CRS_URIS)})
        return run(request, go)

    @router.get("/collections/{cid}", summary="Collection")
    def collection(request: Request, cid: str):
        def go():
            known(cid)
            fmt = _format(request)
            doc = svc.collection_doc(request, cid, fmt)
            if fmt == "html":
                cols = [{"alan": n, "tip": t} for n, _, t in svc.columns(cid)]
                body = (f"<p>{html.escape(doc['description'])}</p>"
                        f'<p><a href="/ogc/collections/{cid}/items?f=html">Objeler</a> · kapsam (CRS84): '
                        f"{doc['extent']['spatial']['bbox'][0]}</p>"
                        f"<p>Koordinat sistemleri: {', '.join(f'<code>{c}</code>' for c in doc['crs'])}</p>"
                        + _table(cols, ["alan", "tip"]))
                return _page(doc["title"], body, _url(request, f"/ogc/collections/{cid}", f="json"))
            return JSONResponse(doc)
        return run(request, go)

    @router.get("/collections/{cid}/items", summary="Features")
    def items(request: Request, cid: str):
        def go():
            known(cid)
            return svc.items(request, cid)
        return run(request, go)

    @router.get("/collections/{cid}/items/{fid}", summary="Feature")
    def item(request: Request, cid: str, fid: str):
        def go():
            known(cid)
            return svc.item(request, cid, fid)
        return run(request, go)

    router.service = svc
    return router
