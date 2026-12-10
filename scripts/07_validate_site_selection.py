"""
Yer seçimi analizinin akıl sağlığı testi (README → "Yöntem doğrulaması").

Fikir: rekabet ağırlığı 0 iken skor yalnızca talep ve erişimden oluşur. Mevcut işletmeler genellikle talebin
ve erişimin iyi olduğu yerlerde açıldığından, bulundukları hücrelerin skoru ilçe ortalamasından yüksek
olmalıdır. Her ilçe ayrı puanlanır (skor ilçe içinde göreli), sonuçlar 39 ilçe için birleştirilir.

  - mevcut yerin hücresi: yerin (alanlarda merkezinin) içinde kaldığı aday hücre
  - aday olmayan hücreye düşen yerler (su / OSB / park ya da 500 m'de < 100 kişi) ayrıca sayılır

Çalıştırma:  python scripts/07_validate_site_selection.py [kategori ...]     (varsayılan: tüm kategoriler)
"""
import os
import sys
from pathlib import Path

import numpy as np
import shapely

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.db import Database  # noqa: E402
from app.site_selection import KATEGORILER, HucreVerisi, score  # noqa: E402

DB = os.getenv("DB_PATH", str(ROOT / "data" / "istanbul.duckdb"))
AGIRLIK = {"rekabet0": {"talep": 2 / 3, "rekabet": 0.0, "erisim": 1 / 3},   # varsayılanın oranları, rekabet 0
           "varsayilan": {"talep": 0.4, "rekabet": 0.4, "erisim": 0.2}}


def kategori_testi(veri, db, kategori, w):
    ilceler = sorted(set(veri.ilce_norm))
    hucre_skor, yer_skor, yer_yuzdelik, disarida = [], [], [], 0
    for ilce in ilceler:
        r = score(veri, kategori, n=1, agirlik=w, ilce_norm=ilce)
        feats = r["hucreler"]["features"]
        skor = np.array([f["properties"]["skor"] for f in feats])
        poly = [shapely.Polygon(f["geometry"]["coordinates"][0]) for f in feats]
        hucre_skor.extend(skor)
        pts = [shapely.Point(f["geometry"]["coordinates"]) for f in r["mevcut"]["features"]]
        if not pts:
            continue
        hi, pj = shapely.STRtree(poly).query(pts, predicate="within")
        disarida += len(pts) - len(set(hi))
        sirali = np.sort(skor)
        for j in pj[np.unique(hi, return_index=True)[1]]:
            yer_skor.append(skor[j])
            yer_yuzdelik.append(100 * np.searchsorted(sirali, skor[j], side="right") / len(sirali))
    hucre_skor, yer_skor, yer_yuzdelik = map(np.array, (hucre_skor, yer_skor, yer_yuzdelik))
    return {"hucre": len(hucre_skor), "hucre_ort": hucre_skor.mean(), "yer": len(yer_skor),
            "yer_ort": yer_skor.mean() if len(yer_skor) else float("nan"),
            "ust_yari": (yer_yuzdelik > 50).mean() * 100 if len(yer_skor) else float("nan"),
            "ust_beste1": (yer_yuzdelik > 80).mean() * 100 if len(yer_skor) else float("nan"),
            "disarida": disarida}


def main():
    db = Database(DB)
    veri = HucreVerisi(db.query)
    kategoriler = sys.argv[1:] or list(KATEGORILER)
    print("39 ilçe ayrı ayrı puanlandı; skor ilçe içinde göreli (0–100). 'üst yarı' / 'üst %20': mevcut yerin")
    print("hücresinin kendi ilçesindeki skor dağılımında nerede olduğu (rastgele yerleşimde %50 / %20 beklenir).\n")
    print(f"{'kategori':<15}{'ağırlık':<12}{'yer':>6}{'hücre ort.':>11}{'yer hücresi ort.':>18}{'üst yarı':>10}"
          f"{'üst %20':>9}{'aday dışı':>11}")
    for k in kategoriler:
        for ad, w in AGIRLIK.items():
            s = kategori_testi(veri, db, k, w)
            print(f"{k:<15}{ad:<12}{s['yer']:>6}{s['hucre_ort']:>11.1f}{s['yer_ort']:>18.1f}{s['ust_yari']:>9.0f}%"
                  f"{s['ust_beste1']:>8.0f}%{s['disarida']:>11}")
    db.con.close()


if __name__ == "__main__":
    main()
