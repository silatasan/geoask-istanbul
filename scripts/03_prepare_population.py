"""
TÜİK ADNKS mahalle/köy nüfus tablosunu (MEDAS çıktısı) 02_build_db.py'nin okuduğu CSV'ye çevirir.

Girdi : data/raw/mahalle_nufus_tuik.xls  (MEDAS → "Belediye, Köy ve Mahalle Nüfusları", Excel 97-2003)
Çıktı : data/raw/mahalle_nufus.csv        (ilce,mahalle,nufus)

MEDAS çıktısında il/ilçe/belediye/mahalle tek hücrede birleşiktir, yanında UAVT kodu vardır:
    İstanbul(Kadıköy/Kadıköy Bel./Caferağa Mah.)-40585        → Kadıköy, Caferağa, <nüfus>
Köyler aynı dosyada "... Köyü" ekiyle gelebilir; onlar da alınır (OSM'de bazıları mahalle olarak geçer).
Yalnızca İstanbul satırları alınır. Ayrıştırılamayan satır olursa betik durur ve satırı gösterir.

Çalıştırma:  python scripts/03_prepare_population.py [girdi.xls]
"""
import csv
import re
import sys
from pathlib import Path

import xlrd

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data" / "raw"
SRC = RAW / "mahalle_nufus_tuik.xls"
OUT = RAW / "mahalle_nufus.csv"

# İl(İlçe/.../Ad Tür)-Kod ; ara segmentler (belediye, "Köyler" vb.) atlanır.
# Adın kendisi parantez içerebilir: "İstanbul(Sarıyer/Sarıyer Bel./Kumköy (Kilyos) Mah.)-191773"
ROW = re.compile(r"^(?P<il>[^(]+)\((?P<ic>.*)\)-(?P<kod>\d+)$")
TYPE = re.compile(r"\s+(?P<tur>Mah\.|Mahallesi|Köyü|Köy)$")


def parse(text: str):
    """'İstanbul(Kadıköy/Kadıköy Bel./Caferağa Mah.)-40585' → ('İstanbul', 'Kadıköy', 'Caferağa', 'mahalle')."""
    m = ROW.match(" ".join(text.split()))
    if not m:
        return None
    parts = [p.strip() for p in m["ic"].split("/")]
    if len(parts) < 2:
        return None
    last = parts[-1]
    t = TYPE.search(last)
    if not t:
        return None
    tur = "köy" if t["tur"].startswith("Köy") else "mahalle"
    return m["il"].strip(), parts[0], last[: t.start()].strip(), tur


def main():
    src = Path(sys.argv[1]) if len(sys.argv) > 1 else SRC
    if not src.exists():
        raise SystemExit(f"Eksik dosya: {src} — TÜİK MEDAS'tan 'Belediye, Köy ve Mahalle Nüfusları' tablosunu indir.")
    sh = xlrd.open_workbook(str(src)).sheet_by_index(0)

    rows, skipped_other_il, counts = [], 0, {"mahalle": 0, "köy": 0}
    for r in range(sh.nrows):
        text, value = sh.cell_value(r, 1), sh.cell_value(r, 2)
        if not (isinstance(text, str) and "(" in text and text.rstrip()[-1:].isdigit()):
            continue  # başlık / boş satır
        parsed = parse(text)
        if parsed is None:
            raise SystemExit(f"Satır {r + 1} ayrıştırılamadı: {text!r}")
        il, ilce, ad, tur = parsed
        if il != "İstanbul":
            skipped_other_il += 1
            continue
        if not isinstance(value, float) or value < 0:
            raise SystemExit(f"Satır {r + 1}: nüfus sayı değil: {value!r}")
        rows.append((ilce, ad, int(value)))
        counts[tur] += 1

    keys = [(i, a) for i, a, _ in rows]
    dup = {k for k in keys if keys.count(k) > 1}
    if dup:
        raise SystemExit(f"Aynı ilçede tekrarlanan ad: {sorted(dup)}")

    with open(OUT, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["ilce", "mahalle", "nufus"])
        w.writerows(sorted(rows))

    total = sum(n for _, _, n in rows)
    toplam = f"{total:,}".replace(",", ".")
    print(f"✓ {OUT.relative_to(ROOT)}: {len(rows)} kayıt ({counts['mahalle']} mahalle, {counts['köy']} köy), "
          f"{len({i for i, _, _ in rows})} ilçe, toplam nüfus {toplam}")
    if skipped_other_il:
        print(f"  İstanbul dışı {skipped_other_il} satır atlandı")


if __name__ == "__main__":
    main()
