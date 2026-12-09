"""
Doğrulanmış SQL'in yapısından sonuç hakkında bilgi: sonuç poi'den mi geliyor, hangi kategoriye süzülmüş,
kategori kolonu yoksa hangi kategoriye süzülmüş.

Yalnızca DIŞ sorgunun FROM/WHERE'i sonucu tanımlar: EXISTS ve alt sorgulardaki kategori filtreleri
(ör. "iskeleye 500 m içindeki eczaneler"deki 'iskele') referans yere aittir, sonucun kategorisi değildir.
"""
import json

import sqlglot
from sqlglot import exp

def _parse(sql: str):
    try:
        tree = sqlglot.parse_one(sql, read="duckdb")
    except Exception:  # noqa: BLE001
        return None
    return tree if isinstance(tree, exp.Select) else None


def _tables(select: exp.Select) -> dict[str, str]:
    """Bu SELECT'in kendi FROM/JOIN tabloları: alias → tablo adı (alt sorgular hariç)."""
    out = {}
    items = []
    if select.args.get("from_") is not None:
        items.append(select.args["from_"].this)
    items += [j.this for j in select.args.get("joins") or []]
    for t in items:
        if isinstance(t, exp.Table):
            out[t.alias_or_name.lower()] = t.name.lower()
    return out


def _conjuncts(select: exp.Select) -> list:
    """WHERE'in en üst düzey AND parçaları (EXISTS gövdelerine inilmez)."""
    where = select.args.get("where")
    if where is None:
        return []
    out, stack = [], [where.this]
    while stack:
        node = stack.pop()
        if isinstance(node, exp.And):
            stack += [node.this, node.expression]
        elif isinstance(node, exp.Paren) and isinstance(node.this, exp.And):
            stack.append(node.this)
        else:
            out.append(node)
    return out


def _is_col(node, alias: str | None, name: str) -> bool:
    return (isinstance(node, exp.Column) and node.name.lower() == name
            and (alias is None or node.table.lower() == alias))


def result_poi_alias(sql: str) -> str | None:
    """Sonuç satırları dış sorgudaki bir poi alias'ından mı geliyor? (geom kolonu o alias'ın geom'u)"""
    tree = _parse(sql)
    if tree is None:
        return None
    tables = _tables(tree)
    ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    poi = [a for a, t in tables.items() if t == "poi" and t not in ctes]
    if not poi:
        return None
    for e in tree.expressions:
        src = e.this if isinstance(e, exp.Alias) else e
        if e.alias_or_name.lower() == "geom" and isinstance(src, exp.Column) and src.name.lower() == "geom":
            a = src.table.lower()
            if not a:
                return poi[0] if len(tables) == 1 else None
            return a if tables.get(a) == "poi" else None
    # geom yoksa: tek tablo poi ise satırlar yine poi satırlarıdır
    return poi[0] if len(tables) == 1 else None


def outer_categories(sql: str, alias: str | None = None) -> list[str]:
    """Dış sorgunun WHERE'indeki <alias>.kategori = 'x' / IN ('x', 'y') değerleri (alt sorgular hariç)."""
    tree = _parse(sql)
    if tree is None:
        return []
    alias = alias or result_poi_alias(sql)
    if not alias:
        return []
    cats = []
    for c in _conjuncts(tree):
        if isinstance(c, exp.EQ):
            col, lit = (c.this, c.expression) if isinstance(c.this, exp.Column) else (c.expression, c.this)
            if _is_col(col, alias, "kategori") and isinstance(lit, exp.Literal) and lit.is_string:
                cats.append(lit.this)
        elif isinstance(c, exp.In) and _is_col(c.this, alias, "kategori"):
            cats += [v.this for v in c.expressions if isinstance(v, exp.Literal) and v.is_string]
    return list(dict.fromkeys(cats))


def _geom_key(geometry) -> str:
    return json.dumps(geometry, sort_keys=True, separators=(",", ":"))


def add_poi_category(result: dict, sql: str, con) -> str | None:
    """Sonuç poi'den geliyor ve kategori kolonu yoksa ekler. Dönüş: kullanılan yol (test/log için) ya da None.

    Sıra: (1) id/osm_id kolonu → poi'den eşleştir, (2) dış WHERE tek kategori → sabit,
    (3) geometri eşleştirmesi (dış WHERE'deki kategorilerle sınırlı). EXISTS/alt sorgu kategorileri yok sayılır.
    """
    if not isinstance(result, dict) or "kategori" in (result.get("columns") or []):
        return None
    alias = result_poi_alias(sql)
    if not alias:
        return None
    feats = result.get("geojson", {}).get("features", [])
    props = [f["properties"] for f in feats] + list(result.get("rows") or [])
    if not props:
        return None
    cats = outer_categories(sql, alias)
    cur = con.cursor()
    try:
        tree = _parse(sql)
        out_cols = {}
        for e in tree.expressions:
            src = e.this if isinstance(e, exp.Alias) else e
            if isinstance(src, exp.Column) and src.table.lower() in ("", alias) and src.name.lower() in ("id", "osm_id"):
                out_cols[src.name.lower()] = e.alias_or_name
        key = next(((k, out_cols[k]) for k in ("id", "osm_id") if k in out_cols), None)
        how = None
        if key and all(p.get(key[1]) is not None for p in props):
            vals = list({p[key[1]] for p in props})
            got = dict(cur.execute(f"SELECT {key[0]}, kategori FROM poi WHERE {key[0]} IN (SELECT unnest(?))",
                                   [vals]).fetchall())
            for p in props:
                p["kategori"] = got.get(p[key[1]])
            how = key[0]
        elif len(cats) == 1:
            for p in props:
                p["kategori"] = cats[0]
            how = "tek_kategori"
        elif feats:
            xs, ys = [], []

            def walk(c):
                if c and isinstance(c[0], (int, float)):
                    xs.append(c[0]); ys.append(c[1])
                else:
                    for x in c:
                        walk(x)
            for f in feats:
                if f.get("geometry"):
                    walk(f["geometry"]["coordinates"])
            if not xs:
                return None
            q = ("SELECT kategori, ST_AsGeoJSON(geom) FROM poi "
                 "WHERE ST_Intersects(geom, ST_MakeEnvelope(?, ?, ?, ?))")
            params = [min(xs) - 1e-6, min(ys) - 1e-6, max(xs) + 1e-6, max(ys) + 1e-6]
            if cats:
                q += " AND kategori IN (SELECT unnest(?))"
                params.append(cats)
            lookup = {}
            for k, g in cur.execute(q, params).fetchall():
                lookup.setdefault(_geom_key(json.loads(g)), k)
            for f in feats:
                f["properties"]["kategori"] = lookup.get(_geom_key(f.get("geometry")))
            how = "geometri"
        else:
            return None
    finally:
        cur.close()
    cols = result["columns"]
    at = cols.index("ad") + 1 if "ad" in cols else len(cols)
    cols.insert(at, "kategori")
    return how
