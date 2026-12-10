"""
Yer seçimi analizinin aday hücre tablosunu (aday_hucreler) mevcut veritabanında yeniden üretir.

02_build_db.py nüfus verisi yüklüyse bunu zaten çalıştırır; bu betik yalnızca tabloyu tazelemek içindir.
Yöntem ve parametreler: app/site_selection.py. Su / OSB maskeleri: scripts/05_extract_masks.py
(data/raw/maskeler.geojson; yoksa yalnızca parklar maskelenir). DuckDB h3 eklentisi (community) gerekir.

Veritabanına yazar: uygulama sunucusu dosyayı açık tutuyorsa önce onu durdur.

Çalıştırma:  python scripts/06_build_candidates.py      (DB_PATH ortam değişkeni desteklenir)
"""
import os
import sys
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.site_selection import build_candidate_cells  # noqa: E402

DB = Path(os.getenv("DB_PATH", str(ROOT / "data" / "istanbul.duckdb")))
MASKELER = ROOT / "data" / "raw" / "maskeler.geojson"


def main():
    if not DB.exists():
        raise SystemExit(f"Veritabanı yok: {DB} — önce scripts/02_build_db.py çalıştır.")
    try:
        con = duckdb.connect(str(DB))
    except duckdb.IOException as e:
        raise SystemExit(f"Veritabanı yazmak için açılamadı (sunucu açık tutuyor olabilir): {e}")
    con.execute(f"SET extension_directory = '{(ROOT / 'data' / '.duckdb_extensions').as_posix()}'")
    con.execute("INSTALL spatial; LOAD spatial;")
    build_candidate_cells(con, MASKELER)
    con.close()
    print("✓ aday_hucreler hazır:", DB)


if __name__ == "__main__":
    main()
