"""
Ham GeoJSON'ları DuckDB (spatial) veritabanına yükler.

- geom   : EPSG:4326 (harita çıktısı için)
- geom_m : EPSG:32635 / UTM 35N (metre cinsinden mesafe ve alan hesapları için)
- Her POI, yer adı ve mahalle, mekânsal birleştirme ile ilçe/mahalleye atanır
- yerler: ilçe/mahalle olmayan yer adları (Moda, Taksim...), OSM place etiketli noktalar
- Türkçe karakterlerden bağımsız eşleşme için norm() makrosu ve *_norm kolonları
- (Opsiyonel) data/raw/mahalle_nufus.csv varsa TÜİK nüfusu eklenir (bkz. scripts/03_prepare_population.py);
  yazım farkları için data/raw/mahalle_eslestirme.csv elle düzeltme tablosu kullanılır
- Nüfus yüklüyse mahalle_karnesi tablosu da üretilir (metrikler ve ağırlıklar: app/scorecard.py)
- Nüfus yüklüyse yer seçimi için aday_hucreler (H3 r9) de üretilir (app/site_selection.py; su / OSB
  maskeleri için önce scripts/05_extract_masks.py)

Çalıştırma:  python scripts/02_build_db.py
             (DB_PATH ortam değişkeni verilirse veritabanı oraya yazılır; uygulama aynı değişkeni okur)
"""
import csv
import os
import sys
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.scorecard import build_scorecard  # noqa: E402
from app.site_selection import build_candidate_cells  # noqa: E402

RAW = ROOT / "data" / "raw"
DB = Path(os.getenv("DB_PATH", str(ROOT / "data" / "istanbul.duckdb")))

NUFUS_CSV = RAW / "mahalle_nufus.csv"
ESLESTIRME_CSV = RAW / "mahalle_eslestirme.csv"
TUIK_IL_TOPLAMI = 15_754_053  # ADNKS 2025 İstanbul nüfusu (TÜİK bülteni); yalnızca kontrol için

# Nüfus eşleştirme anahtarı: norm(), ardından "Mahallesi / Mahalesi / Mahalle / Mah." eki atılır ve harf/rakam
# dışındaki her şey (boşluk, nokta, kesme, tire, parantez) silinir:
#   "Nene hatun Mahallesi" = "Nenehatun", "5. Levent Mahallesi" = "5.Levent", "Yeni Mahalle" = "Yeni".
# Ek iki kez soyulur: "Yeni Mahalle Mahallesi" → "yeni mahalle" → "yeni" = "Yenimahalle" → "yeni".
# Yalnızca nüfus eşleştirmesinde kullanılır; LLM'in kullandığı ad_norm kolonları değişmez.
KEY_MACRO = r"""
CREATE OR REPLACE TEMP MACRO ek_sil(s) AS regexp_replace(s, '\s*(mahallesi|mahalesi|mahalle|mah\.?)$', '');
CREATE OR REPLACE TEMP MACRO eslesme_anahtari(s) AS
    regexp_replace(ek_sil(ek_sil(norm(s))), '[^a-z0-9]', '', 'g');
"""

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

    if NUFUS_CSV.exists():
        add_population(con)
        drop_unmatched_mahalleler(con)

    assign_coastal_piers(con)

    print("→ R-tree indeksleri")
    for t in ("ilceler", "mahalleler", "poi", "yerler"):
        con.execute(f"CREATE INDEX {t}_geom_m_idx ON {t} USING RTREE (geom_m)")

    # Mahalle karnesi (nüfus gerekir; yoksa atlanır). Metrikler ve ağırlıklar: app/scorecard.py
    build_scorecard(con)

    # Yer seçimi aday hücreleri (H3 r9; nüfus gerekir). Yöntem: app/site_selection.py
    if NUFUS_CSV.exists():
        print("→ aday_hucreler (yer seçimi)")
        try:
            build_candidate_cells(con, RAW / "maskeler.geojson")
        except duckdb.Error as e:  # h3 eklentisi kurulamadıysa (ağ yok vb.) veritabanının geri kalanı yine hazır
            print(f"  ! aday_hucreler üretilemedi: {e}\n    sonra: python scripts/06_build_candidates.py")

    print("\nÖzet")
    for t in ("ilceler", "mahalleler", "poi", "yerler"):
        print(f"  {t:<11}", con.execute(f"SELECT count(*) FROM {t}").fetchone()[0])
    unassigned = con.execute("SELECT count(*) FROM poi WHERE mahalle_id IS NULL").fetchone()[0]
    print(f"  mahalleye atanamayan POI: {unassigned}")
    con.close()
    print("✓ Veritabanı hazır:", DB)


PIER_SNAP_M = 300


def assign_coastal_piers(con):
    """İskele noktaları çoğunlukla kıyı çizgisinin dışında, denizde durur ve hiçbir mahalleye düşmez.
    İlçesi bulunamayan iskeleler PIER_SNAP_M içindeki en yakın mahalleye (ve onun ilçesine) atanır."""
    before = con.execute("SELECT count(*) FROM poi WHERE kategori = 'iskele' AND ilce_id IS NULL").fetchone()[0]
    con.execute(f"""
        UPDATE poi SET mahalle_id = n.mahalle_id, mahalle = n.mahalle, mahalle_norm = n.mahalle_norm,
                       ilce_id = n.ilce_id, ilce = n.ilce, ilce_norm = n.ilce_norm
        FROM (
            SELECT p.id, m.id AS mahalle_id, m.ad AS mahalle, m.ad_norm AS mahalle_norm,
                   m.ilce_id, m.ilce, m.ilce_norm
            FROM poi p JOIN mahalleler m ON ST_DWithin(p.geom_m, m.geom_m, {PIER_SNAP_M})
            WHERE p.kategori = 'iskele' AND p.ilce_id IS NULL
            QUALIFY row_number() OVER (PARTITION BY p.id ORDER BY ST_Distance(p.geom_m, m.geom_m), m.id) = 1
        ) n
        WHERE poi.id = n.id
    """)
    after = con.execute("SELECT count(*) FROM poi WHERE kategori = 'iskele' AND ilce_id IS NULL").fetchone()[0]
    print(f"→ kıyıdaki iskeleler: {before - after}/{before} iskele {PIER_SNAP_M} m içindeki mahalleye atandı"
          + (f", {after} iskele açıkta kaldı" if after else ""))


def _fmt(n) -> str:
    return f"{int(n or 0):,}".replace(",", ".")


def add_population(con):
    """TÜİK mahalle nüfusunu OSM mahallelerine bağlar; uydurma eşleşme yapmaz, eşleşmeyenleri raporlar."""
    print("→ nüfus (TÜİK) ekleniyor")
    con.execute(KEY_MACRO)
    con.execute(
        f"""
        CREATE TEMP TABLE tuik AS
        SELECT ilce, mahalle, nufus, norm(ilce) AS ilce_norm, eslesme_anahtari(mahalle) AS k
        FROM read_csv('{NUFUS_CSV.as_posix()}', header = true,
                      columns = {{'ilce': 'VARCHAR', 'mahalle': 'VARCHAR', 'nufus': 'BIGINT'}})
        """
    )
    con.execute("CREATE TEMP TABLE osm AS SELECT id, ilce, ad, ilce_norm, eslesme_anahtari(ad) AS k FROM mahalleler")

    # 1) Otomatik: aynı ilçe + aynı anahtar. Anahtar bir ilçede birden fazla kayda düşüyorsa (iki tarafta da)
    #    o anahtar için eşleşme yapılmaz; çift sayım riskine girmektense eşleşmemiş bırakılır.
    con.execute(
        """
        CREATE TEMP TABLE eslesme AS
        WITH tek_o AS (SELECT ilce_norm, k FROM osm GROUP BY ALL HAVING count(*) = 1),
             tek_t AS (SELECT ilce_norm, k FROM tuik GROUP BY ALL HAVING count(*) = 1)
        SELECT o.id AS mahalle_id, t.ilce AS t_ilce, t.mahalle AS t_mahalle, t.nufus, 'otomatik' AS yol
        FROM osm o
        JOIN tuik t USING (ilce_norm, k)
        SEMI JOIN tek_o USING (ilce_norm, k)
        SEMI JOIN tek_t USING (ilce_norm, k)
        """
    )
    for side, tbl in (("OSM", "osm"), ("TÜİK", "tuik")):
        for ilce, k, n in con.execute(f"SELECT ilce, k, count(*) FROM {tbl} GROUP BY ALL HAVING count(*) > 1").fetchall():
            print(f"  ! {side}: {ilce} ilçesinde '{k}' anahtarı {n} kayıtta, otomatik eşleştirilmedi")

    # 2) Elle düzeltme tablosu: her satır iki tarafta da tam olarak bir kayda karşılık gelmeli
    if ESLESTIRME_CSV.exists():
        with open(ESLESTIRME_CSV, encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                o = con.execute("SELECT id FROM osm WHERE ilce_norm = norm(?) AND ad = ?",
                                [row["ilce"], row["osm_ad"]]).fetchall()
                t = con.execute("SELECT ilce, mahalle, nufus FROM tuik WHERE ilce_norm = norm(?) AND mahalle = ?",
                                [row["ilce"], row["tuik_ad"]]).fetchall()
                if len(o) != 1 or len(t) != 1:
                    print(f"  ! elle eşleme uygulanamadı ({len(o)} OSM, {len(t)} TÜİK kaydı): {row}")
                    continue
                taken = con.execute("SELECT count(*) FROM eslesme WHERE mahalle_id = ? OR (t_ilce = ? AND t_mahalle = ?)",
                                    [o[0][0], t[0][0], t[0][1]]).fetchone()[0]
                if taken:
                    print(f"  ! elle eşleme zaten eşleşmiş bir kayda dokunuyor, atlandı: {row}")
                    continue
                con.execute("INSERT INTO eslesme VALUES (?, ?, ?, ?, 'elle')", [o[0][0], *t[0]])

    con.execute("UPDATE mahalleler SET nufus = e.nufus FROM eslesme e WHERE mahalleler.id = e.mahalle_id")
    con.execute(
        """
        UPDATE ilceler SET nufus = s.toplam
        FROM (SELECT ilce_id, SUM(nufus) AS toplam FROM mahalleler WHERE nufus IS NOT NULL GROUP BY ilce_id) s
        WHERE ilceler.id = s.ilce_id
        """
    )

    # Rapor
    n_t, pop_t = con.execute("SELECT count(*), sum(nufus) FROM tuik").fetchone()
    n_e, pop_e, n_auto = con.execute(
        "SELECT count(*), sum(nufus), count(*) FILTER (WHERE yol = 'otomatik') FROM eslesme").fetchone()
    n_osm = con.execute("SELECT count(*) FROM mahalleler").fetchone()[0]
    print(f"  TÜİK mahalleleri: {n_e}/{n_t} eşleşti (%{100 * n_e / n_t:.1f}; otomatik {n_auto}, elle {n_e - n_auto}), "
          f"nüfusun %{100 * pop_e / pop_t:.2f}'si")
    print(f"  OSM mahalleleri : {n_e}/{n_osm} nüfus aldı")
    il_toplam = con.execute("SELECT sum(nufus) FROM ilceler").fetchone()[0]
    print(f"  İstanbul toplamı (ilceler.nufus): {_fmt(il_toplam)} | TÜİK dosyası: {_fmt(pop_t)} | "
          f"TÜİK 2025 bülteni: {_fmt(TUIK_IL_TOPLAMI)} → fark {_fmt(il_toplam - TUIK_IL_TOPLAMI)} "
          f"(%{100 * (il_toplam - TUIK_IL_TOPLAMI) / TUIK_IL_TOPLAMI:.3f})")

    eksik_t = con.execute(
        """SELECT ilce, mahalle, nufus FROM tuik t
           WHERE NOT EXISTS (SELECT 1 FROM eslesme e WHERE e.t_ilce = t.ilce AND e.t_mahalle = t.mahalle)
           ORDER BY ilce, mahalle""").fetchall()
    print(f"  Eşleşmeyen TÜİK mahalleleri ({len(eksik_t)}, nüfus {_fmt(sum(r[2] for r in eksik_t))}):")
    for ilce, ad, n in eksik_t:
        print(f"    {ilce:<14} {ad:<32} {_fmt(n):>8}  OSM'de bulunamadı")

    # Eşleşmeyen OSM objelerinin nedeni geometriden sınıflandırılır
    eksik_o = con.execute(
        """
        SELECT m.ilce, m.ad,
          CASE
            WHEN m.alan_km2 < 0.01 THEN 'mahalle değil: bina/nokta (muhtarlık, karakol vb.)'
            WHEN regexp_matches(norm(m.ad), '\\b(osb|organize sanayi)\\b') THEN 'organize sanayi bölgesi: TÜİK listesinde yok'
            WHEN EXISTS (SELECT 1 FROM mahalleler o WHERE o.id <> m.id AND ST_Intersects(o.geom_m, m.geom_m)
                         AND ST_Area(ST_Intersection(o.geom_m, m.geom_m)) >= 0.95 * ST_Area(m.geom_m))
              THEN 'başka bir mahallenin içindeki alt alan'
            ELSE 'TÜİK listesinde karşılığı yok'
          END AS neden
        FROM mahalleler m WHERE m.nufus IS NULL ORDER BY neden, m.ilce, m.ad
        """).fetchall()
    print(f"  Nüfus almayan OSM objeleri ({len(eksik_o)}):")
    for ilce, ad, neden in eksik_o:
        print(f"    {ilce:<14} {ad:<40} {neden}")


def drop_unmatched_mahalleler(con):
    """Nüfus yüklüyken TÜİK'te karşılığı olmayan OSM 'mahalle' objelerini (muhtarlık binası, karakol, OSB, alt alan)
    çıkarır. İçlerindeki POI ve yerler kalan (gerçek) mahallelere yeniden atanır; hiçbirine düşmeyenler mahallesiz
    kalır, ilçeleri ilçe sınırından belirlenir."""
    print("→ TÜİK'te karşılığı olmayan OSM mahalle kayıtları çıkarılıyor")
    con.execute("CREATE TEMP TABLE cikan AS SELECT id, ad, ilce, alan_km2 FROM mahalleler WHERE nufus IS NULL")
    con.execute("CREATE TEMP TABLE poi_eski AS SELECT id, mahalle_id FROM poi WHERE mahalle_id IN (SELECT id FROM cikan)")
    con.execute("CREATE TEMP TABLE yer_eski AS SELECT y.id FROM yerler y JOIN cikan c ON y.mahalle = c.ad AND y.ilce = c.ilce")
    con.execute("DELETE FROM mahalleler WHERE id IN (SELECT id FROM cikan)")

    # Mahalle: kalan mahallelerden kapsayan (eskisi gibi en küçük id); yoksa NULL.
    # İlçe: bulunan mahalleninki; mahalle yoksa ilçe sınırı; o da yoksa eskisi.
    con.execute(
        """
        UPDATE poi SET mahalle_id = y.mahalle_id, mahalle = y.mahalle, mahalle_norm = y.mahalle_norm,
                       ilce_id = y.ilce_id, ilce = y.ilce, ilce_norm = y.ilce_norm
        FROM (
            SELECT p.id, m.id AS mahalle_id, m.ad AS mahalle, m.ad_norm AS mahalle_norm,
                   CASE WHEN m.id IS NOT NULL THEN m.ilce_id   WHEN i.id IS NOT NULL THEN i.id      ELSE p.ilce_id   END AS ilce_id,
                   CASE WHEN m.id IS NOT NULL THEN m.ilce      WHEN i.id IS NOT NULL THEN i.ad      ELSE p.ilce      END AS ilce,
                   CASE WHEN m.id IS NOT NULL THEN m.ilce_norm WHEN i.id IS NOT NULL THEN i.ad_norm ELSE p.ilce_norm END AS ilce_norm
            FROM poi p
            LEFT JOIN mahalleler m ON ST_Within(ST_PointOnSurface(p.geom_m), m.geom_m)
            LEFT JOIN ilceler i ON ST_Within(ST_PointOnSurface(p.geom_m), i.geom_m)
            WHERE p.id IN (SELECT id FROM poi_eski)
            QUALIFY row_number() OVER (PARTITION BY p.id ORDER BY m.id, i.id) = 1
        ) y
        WHERE poi.id = y.id
        """
    )
    con.execute(
        """
        UPDATE yerler SET mahalle = y.mahalle, ilce = y.ilce, ilce_norm = y.ilce_norm
        FROM (
            SELECT s.id, m.ad AS mahalle,
                   CASE WHEN m.id IS NOT NULL THEN m.ilce      WHEN i.id IS NOT NULL THEN i.ad      ELSE s.ilce      END AS ilce,
                   CASE WHEN m.id IS NOT NULL THEN m.ilce_norm WHEN i.id IS NOT NULL THEN i.ad_norm ELSE s.ilce_norm END AS ilce_norm
            FROM yerler s
            LEFT JOIN mahalleler m ON ST_Within(s.geom_m, m.geom_m)
            LEFT JOIN ilceler i ON ST_Within(s.geom_m, i.geom_m)
            WHERE s.id IN (SELECT id FROM yer_eski)
            QUALIFY row_number() OVER (PARTITION BY s.id ORDER BY m.id, i.id) = 1
        ) y
        WHERE yerler.id = y.id
        """
    )

    rows = con.execute(
        """
        SELECT c.ilce, c.ad, c.alan_km2,
               count(e.id) AS poi,
               count(e.id) FILTER (WHERE p.mahalle_id IS NOT NULL) AS tasinan,
               string_agg(DISTINCT p.mahalle, ', ' ORDER BY p.mahalle) AS hedef
        FROM cikan c
        LEFT JOIN poi_eski e ON e.mahalle_id = c.id
        LEFT JOIN poi p ON p.id = e.id
        GROUP BY ALL ORDER BY c.ilce, c.ad
        """
    ).fetchall()
    print(f"  Çıkarılan kayıtlar ({len(rows)}):")
    for ilce, ad, alan, n, tasinan, hedef in rows:
        poi_txt = f"{n} POI: {tasinan} gerçek mahalleye" + (f" ({hedef})" if hedef else "") + f", {n - tasinan} mahallesiz" if n else "POI yok"
        print(f"    {ilce:<12} {ad:<38} {alan:>7.3f} km²  {poi_txt}")
    n_yer = con.execute("SELECT count(*) FROM yer_eski").fetchone()[0]
    if n_yer:
        print(f"  {n_yer} yer kaydının mahallesi yeniden belirlendi")

    n_mah, n_tuik = con.execute(
        f"SELECT (SELECT count(*) FROM mahalleler), (SELECT count(*) FROM read_csv('{NUFUS_CSV.as_posix()}', header = true))"
    ).fetchone()
    if n_mah != n_tuik:
        raise SystemExit(f"  ✗ mahalle sayısı {n_mah}, TÜİK'te {n_tuik}: eşleşme eksik ya da fazla")
    print(f"  ✓ mahalle sayısı {n_mah} = TÜİK mahalle sayısı")


if __name__ == "__main__":
    main()
