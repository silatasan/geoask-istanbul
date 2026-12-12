import datetime as dt
import decimal
import json
import math
import threading

from pathlib import Path

import duckdb

from .errors import QueryError

TO_WGS84 = "'EPSG:32635', 'EPSG:4326', always_xy := true"
# Yer arama 2. aşamasındaki adlı ulaşım durakları (app/llm.py PLACE LOOKUP)
SIMILAR_CATEGORIES = "('iskele', 'metro_istasyonu', 'metrobus_duragi', 'tren_istasyonu', 'tramvay_duragi', 'funikuler')"


def _qident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _jsonable(v):
    if v is None or isinstance(v, (bool, int, str)):
        return v
    if isinstance(v, float):
        return None if math.isnan(v) or math.isinf(v) else v
    if isinstance(v, decimal.Decimal):
        return float(v)
    if isinstance(v, (dt.date, dt.datetime, dt.time)):
        return v.isoformat()
    if isinstance(v, (bytes, bytearray, memoryview)):
        return None
    return str(v)


class Database:
    def __init__(self, path: str, max_rows: int = 5000, timeout_s: float = 15, threads: int | None = None,
                 memory_limit: str | None = None, temp_dir: str | None = None):
        self.max_rows = max_rows
        self.timeout_s = timeout_s
        # Kaynak sınırları bağlantı açılırken verilir; aşağıdaki lock_configuration'dan sonra değiştirilemez.
        # Verilmeyen değer için DuckDB varsayılanı geçerli kalır.
        config = {k: v for k, v in (("threads", threads), ("memory_limit", memory_limit),
                                    ("temp_directory", temp_dir)) if v not in (None, "")}
        self.con = duckdb.connect(path, read_only=True, config=config)
        ext_dir = (Path(__file__).resolve().parents[1] / "data" / ".duckdb_extensions").as_posix()
        self.con.execute(f"SET extension_directory = '{ext_dir}'")
        self.con.execute("INSTALL spatial; LOAD spatial;")
        self.con.execute("SET enable_external_access = false")
        self.con.execute("SET lock_configuration = true")

    def cursor(self):
        return self.con.cursor()

    def query(self, sql: str, params: list | tuple = ()) -> tuple[list[str], list[tuple]]:
        """Parametreli sorgu (sunucunun kendi SQL şablonları için; kullanıcı değerleri yalnızca ? ile girer).
        Zaman aşımı run() ile aynı. Dönüş: (kolon adları, satırlar)."""
        cur = self.con.cursor()
        timer = threading.Timer(self.timeout_s, cur.interrupt)
        timer.start()
        try:
            cur.execute(sql, list(params))
            return [d[0] for d in cur.description], cur.fetchall()
        except duckdb.InterruptException as e:
            raise QueryError(f"Sorgu {self.timeout_s:.0f} sn içinde bitmedi.") from e
        finally:
            timer.cancel()
            cur.close()

    def similar_places(self, names: list[str], limit: int = 3, min_sim: float = 0.88) -> list[dict]:
        """Bulunamayan yer adlarına en benzer gerçek adlar: yerler + adlı ulaşım durakları, jaro_winkler_similarity
        (norm() edilmiş adlar üzerinde). Eşiğin altındakiler dönmez. Her öğe: ad, tur, ilce, benzerlik."""
        if not names:
            return []
        cur = self.con.cursor()
        try:
            rows = cur.execute(
                f"""
                WITH q AS (SELECT norm(unnest(?::VARCHAR[])) AS n),
                aday AS (
                    SELECT ad, 'yer' AS tur, ilce, ad_norm FROM yerler
                    UNION ALL
                    SELECT ad, kategori, ilce, ad_norm FROM poi
                    WHERE kategori IN {SIMILAR_CATEGORIES} AND ad IS NOT NULL
                )
                SELECT ad, tur, ilce, max(jaro_winkler_similarity(a.ad_norm, q.n)) AS s
                FROM aday a, q
                GROUP BY ad, tur, ilce
                HAVING s >= ?
                ORDER BY s DESC, ad
                LIMIT ?
                """,
                [list(names), min_sim, limit],
            ).fetchall()
        finally:
            cur.close()
        return [{"ad": a, "tur": t, "ilce": i, "benzerlik": round(float(s), 3)} for a, t, i, s in rows]

    def run(self, sql: str) -> dict:
        cur = self.con.cursor()
        timer = threading.Timer(self.timeout_s, cur.interrupt)
        timer.start()
        try:
            base = f"SELECT * FROM ({sql}) AS q LIMIT {self.max_rows + 1}"
            rel = cur.sql(base)
            cols = list(rel.columns)
            types = [str(t).upper() for t in rel.types]

            geom_cols = [c for c, t in zip(cols, types) if t.startswith("GEOMETRY")]
            other_cols = [c for c in cols if c not in geom_cols]
            gcol = "geom" if "geom" in geom_cols else (geom_cols[0] if geom_cols else None)

            parts = []
            if gcol:
                gexpr = _qident(gcol)
                if gcol.endswith("_m"):
                    gexpr = f"ST_Transform({gexpr}, {TO_WGS84})"
                parts.append(f"ST_AsGeoJSON({gexpr}) AS __geojson")
            parts += [_qident(c) for c in other_cols]
            if not parts:
                raise QueryError("Sorgu hiç kolon döndürmedi.")

            rows = cur.execute(f"SELECT {', '.join(parts)} FROM ({base}) AS r").fetchall()
        except duckdb.InterruptException as e:
            raise QueryError(
                f"Sorgu {self.timeout_s:.0f} sn içinde bitmedi. Daha verimli yaz "
                "(ör. önce ilçeye göre filtrele, EXISTS + ST_DWithin kullan)."
            ) from e
        except duckdb.Error as e:
            raise QueryError(str(e).strip()[:1500]) from e
        finally:
            timer.cancel()
            cur.close()

        truncated = len(rows) > self.max_rows
        rows = rows[: self.max_rows]

        features, table = [], []
        for row in rows:
            if gcol:
                geojson, values = row[0], row[1:]
            else:
                geojson, values = None, row
            props = {c: _jsonable(v) for c, v in zip(other_cols, values)}
            table.append(props)
            if geojson:
                features.append(
                    {"type": "Feature", "geometry": json.loads(geojson), "properties": props}
                )

        return {
            "columns": other_cols,
            "rows": table[:200],
            "row_count": len(rows),
            "truncated": truncated,
            "geojson": {"type": "FeatureCollection", "features": features},
        }
