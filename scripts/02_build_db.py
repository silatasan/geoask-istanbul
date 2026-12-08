"""
Ham GeoJSON'ları DuckDB (spatial) veritabanına yükler.

- geom   : EPSG:4326 (harita çıktısı için)
- geom_m : EPSG:32635 / UTM 35N (metre cinsinden mesafe ve alan hesapları için)
- Her POI, yer adı ve mahalle, mekânsal birleştirme ile ilçe/mahalleye atanır
- yerler: ilçe/mahalle olmayan yer adları (Moda, Taksim...), OSM place etiketli noktalar
- Türkçe karakterlerden bağımsız eşleşme için norm() makrosu ve *_norm kolonları
- (Opsiyonel) data/raw/mahalle_nufus.csv varsa TÜİK nüfusu eklenir

Çalıştırma:  python scripts/02_build_db.py
"""
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data" / "raw"
DB = ROOT / "data" / "istanbul.duckdb"

TO_M = "'EPSG:4326', 'EPSG:32635', always_xy := true"
MAH_SUFFIX = r"'\s+(mahallesi|mah\.?)$'"


def main():
    for f in ("ilceler.geojson", "mahalleler.geojson", "poi.geojson", "yerler.geojson"):
        if not (RAW / f).exists():
            raise SystemExit(f"Eksik dosya: {RAW / f} — önce scripts/01_download_osm.py çalıştır.")

    DB.unlink(missing_ok=True)
    con = duckdb.connect(str(DB))
    ext_dir = (ROOT / "data" / ".duckdb_extensions").as_posix()
    con.execute(f"SET extension_directory = '{ext_dir}'")
    con.execute("INSTALL spatial; LOAD spatial;")

    con.execute(
        """
        CREATE OR REPLACE MACRO norm(s) AS
            trim(strip_accents(lower(replace(replace(replace(s, 'İ', 'i'), 'I', 'i'), 'ı', 'i'))))
        """
    )

    print("→ ilceler")
    con.execute(
        f"""
        CREATE TABLE ilceler AS
        WITH src AS (
            SELECT ad, geom, ST_Transform(geom, {TO_M}) AS geom_m
            FROM ST_Read('{RAW / "ilceler.geojson"}')
        )
        SELECT CAST(row_number() OVER (ORDER BY ad) AS INTEGER) AS id,
               ad,
               norm(ad) AS ad_norm,
               ROUND(ST_Area(geom_m) / 1e6, 2) AS alan_km2,
               CAST(NULL AS BIGINT) AS nufus,
               geom, geom_m
        FROM src
        """
    )

    print("→ mahalleler")
    con.execute(
        f"""
        CREATE TABLE mahalleler AS
        WITH src AS (
            SELECT ad, geom, ST_Transform(geom, {TO_M}) AS geom_m
            FROM ST_Read('{RAW / "mahalleler.geojson"}')
        )
        SELECT CAST(row_number() OVER (ORDER BY i.ad, s.ad) AS INTEGER) AS id,
               s.ad,
               regexp_replace(norm(s.ad), {MAH_SUFFIX}, '') AS ad_norm,
               i.id AS ilce_id,
               i.ad AS ilce,
               i.ad_norm AS ilce_norm,
               ROUND(ST_Area(s.geom_m) / 1e6, 3) AS alan_km2,
               CAST(NULL AS BIGINT) AS nufus,
               s.geom, s.geom_m
        FROM src s
        LEFT JOIN ilceler i ON ST_Within(ST_PointOnSurface(s.geom_m), i.geom_m)
        """
    )

    print("→ poi")
    con.execute(
        f"""
        CREATE TABLE poi AS
        WITH src AS (
            SELECT osm_id, ad, kategori, geom, ST_Transform(geom, {TO_M}) AS geom_m
            FROM ST_Read('{RAW / "poi.geojson"}')
            WHERE geom IS NOT NULL
        ),
        joined AS (
            SELECT s.*, m.id AS mahalle_id, m.ad AS mahalle, m.ad_norm AS mahalle_norm,
                   m.ilce_id, m.ilce, m.ilce_norm
            FROM src s
            LEFT JOIN mahalleler m ON ST_Within(ST_PointOnSurface(s.geom_m), m.geom_m)
            QUALIFY row_number() OVER (PARTITION BY s.osm_id ORDER BY m.id) = 1
        )
        SELECT CAST(row_number() OVER (ORDER BY kategori, osm_id) AS INTEGER) AS id,
               osm_id, ad, norm(ad) AS ad_norm, kategori,
               mahalle_id, mahalle, mahalle_norm, ilce_id, ilce, ilce_norm,
               geom, geom_m
        FROM joined
        """
    )

    print("→ yerler")
    con.execute(
        f"""
        CREATE TABLE yerler AS
        WITH src AS (
            SELECT osm_id, ad, tur, geom, ST_Transform(geom, {TO_M}) AS geom_m
            FROM ST_Read('{RAW / "yerler.geojson"}')
            WHERE geom IS NOT NULL AND ad IS NOT NULL
        ),
        joined AS (
            SELECT s.*, m.ad AS mahalle, m.ilce, m.ilce_norm
            FROM src s
            LEFT JOIN mahalleler m ON ST_Within(s.geom_m, m.geom_m)
            QUALIFY row_number() OVER (PARTITION BY s.osm_id ORDER BY m.id) = 1
        )
        SELECT CAST(row_number() OVER (ORDER BY ilce, ad) AS INTEGER) AS id,
               ad, norm(ad) AS ad_norm, tur, ilce, ilce_norm, mahalle, geom, geom_m
        FROM joined
        """
    )

    nufus_csv = RAW / "mahalle_nufus.csv"
    if nufus_csv.exists():
        print("→ nüfus (TÜİK) ekleniyor")
        con.execute(
            f"""
            UPDATE mahalleler SET nufus = n.nufus
            FROM (
                SELECT norm(ilce) AS ilce_norm,
                       regexp_replace(norm(mahalle), {MAH_SUFFIX}, '') AS ad_norm,
                       CAST(nufus AS BIGINT) AS nufus
                FROM read_csv_auto('{nufus_csv}')
            ) n
            WHERE mahalleler.ilce_norm = n.ilce_norm AND mahalleler.ad_norm = n.ad_norm
            """
        )
        con.execute(
            """
            UPDATE ilceler SET nufus = s.toplam
            FROM (SELECT ilce_id, SUM(nufus) AS toplam FROM mahalleler GROUP BY ilce_id) s
            WHERE ilceler.id = s.ilce_id
            """
        )
        matched, total = con.execute(
            "SELECT count(nufus), count(*) FROM mahalleler"
        ).fetchone()
        print(f"  nüfus eşleşmesi: {matched}/{total} mahalle")

    print("→ R-tree indeksleri")
    for t in ("ilceler", "mahalleler", "poi", "yerler"):
        con.execute(f"CREATE INDEX {t}_geom_m_idx ON {t} USING RTREE (geom_m)")

    print("\nÖzet")
    for t in ("ilceler", "mahalleler", "poi", "yerler"):
        print(f"  {t:<11}", con.execute(f"SELECT count(*) FROM {t}").fetchone()[0])
    unassigned = con.execute("SELECT count(*) FROM poi WHERE mahalle_id IS NULL").fetchone()[0]
    print(f"  mahalleye atanamayan POI: {unassigned}")
    con.close()
    print("✓ Veritabanı hazır:", DB)


if __name__ == "__main__":
    main()
