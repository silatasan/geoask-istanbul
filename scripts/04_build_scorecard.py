"""
Mahalle karnesi tablosunu (mahalle_karnesi) mevcut veritabanında yeniden üretir.

02_build_db.py nüfus verisi yüklüyse bunu zaten çalıştırır; bu betik yalnızca karneyi tazelemek
(ör. ağırlıkları değiştirdikten sonra) içindir. Metrikler ve ağırlıklar: app/scorecard.py.

Veritabanına yazar: uygulama sunucusu dosyayı açık tutuyorsa önce onu durdur.

Çalıştırma:  python scripts/04_build_scorecard.py      (DB_PATH ortam değişkeni desteklenir)
"""
import os
import sys
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.scorecard import build_scorecard  # noqa: E402

DB = Path(os.getenv("DB_PATH", str(ROOT / "data" / "istanbul.duckdb")))


def main():
    if not DB.exists():
        raise SystemExit(f"Veritabanı yok: {DB} — önce scripts/02_build_db.py çalıştır.")
    try:
        con = duckdb.connect(str(DB))
    except duckdb.IOException as e:
        raise SystemExit(f"Veritabanı yazmak için açılamadı (sunucu açık tutuyor olabilir): {e}")
    con.execute(f"SET extension_directory = '{(ROOT / 'data' / '.duckdb_extensions').as_posix()}'")
    con.execute("INSTALL spatial; LOAD spatial;")
    out = build_scorecard(con)
    con.close()
    if out.get("hesaplanamayan"):
        print(f"  ! {len(out['hesaplanamayan'])} mahalle hesaplanamadı (yukarıda listelendi)")
    print("✓ mahalle_karnesi hazır:", DB)


if __name__ == "__main__":
    main()
