"""
Doğruluk ölçümü (eval): eval/sorular.yaml'daki her soruyu uygulamanın kendi akışından geçirir ve beklenenle
karşılaştırır.

Akış: FastAPI uygulaması süreç içinde (TestClient) başlatılır ve her soru POST /api/ask ile sorulur; guard,
self-correction, referans yer geri bildirimi, sunucu analizleri ve model yedeği (LLM_MODEL listesi) aynen
çalışır. Cevap önbelleği kapalıdır (ANSWER_CACHE=0), uygulamanın sorgu logu dosyaya yazılmaz (bellekte
okunur: kullanılan model ve deneme sayısı buradan gelir).

Puanlama
  SQL soruları   execution accuracy: modelin SQL'i ile altın SQL veritabanında yeniden çalıştırılır ve kayıt
                 kümeleri karşılaştırılır. Kayıt kimliği geometrinin yüzey noktası (5 ondalık, ~1 m), yoksa ad;
                 "anahtar: ad" ile ad (+ilçe), "anahtar: sayi" ile tek sayı (COUNT; model kayıtları listelediyse
                 satır sayısı). "deger: true" ise deger kolonu da karşılaştırılır (|fark| ≤ max(0,051, %0,5):
                 yuvarlama farkları), "sirali: true" ise sıra da (deger'i eşit olan kayıtların yer değiştirmesi
                 kabul edilir).
  Analiz         sunucunun çalıştırdığı analizin parametreleri (tur, kategori, ilce, olcu, merkez) beklenenle.
  Davranış       cevaplanamaz: SQL yok, analiz yok, açıklama var. bulunamadi: açıklamada "bulunamadı" ve sonuç yok.
                 belirsiz: SQL yok, açıklama aynı adlı yerlerden hangisinin kastedildiğini soruyor.
  Takip          önce "onceki" sorulur; cevabı web istemcisinin gönderdiği biçimde geçmiş olarak gider; ikinci
                 tur altın SQL ile puanlanır.

Ücretsiz kota: istekler arasında --bekle saniye beklenir. Sonuçlar her sorudan sonra eval/sonuclar/<etiket>.jsonl
dosyasına eklenir; aynı --etiket ile yeniden çalıştırınca kayıtlı sorular atlanır (kaldığı yerden devam). LLM
sağlayıcısı cevap vermezse (503 / kota) soru "puanlanamadı" diye işaretlenir; üst üste 3 soru böyle düşerse
kalanlar hiç sorulmadan işaretlenir. Bunlar sonradan aynı --etiket ve --sadece-eksikler ile sorulur. --en-cok N
ile bir çalıştırmada en çok N soru sorulur (eval'i iki güne bölmek için).

Soru seti: varsayılan eval/sorular.yaml. --set eval/kontrol.yaml ezber kontrolü setini çalıştırır; sonuçları
eval/sonuclar/kontrol/ altına yazılır (eval sonuçlarına karışmaz).

Kullanım
  python scripts/run_eval.py --altin-kontrol           # yalnızca altın SQL'leri çalıştır, satır sayıları
  python scripts/run_eval.py                           # etiket = bugünün tarihi
  python scripts/run_eval.py --etiket 2026-12-10 --en-cok 30 --bekle 8
  python scripts/run_eval.py --etiket 2026-12-10 --rapor   # soru sormadan, kayıttan özet + <etiket>.json
  python scripts/run_eval.py --etiket 2026-12-10 --sadece-eksikler   # puanlanamayanları yeniden sor
  python scripts/run_eval.py --set eval/kontrol.yaml --etiket 2026-12-11
  python scripts/run_eval.py --karsilastir 2026-12-10 2026-12-11-a 2026-12-11-b   # ilki taban
"""
import argparse
import datetime as dt
import json
import os
import statistics
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["ANSWER_CACHE"] = "0"  # app.config okunmadan önce: eval önbellekten cevap almamalı

import yaml  # noqa: E402

SORULAR = ROOT / "eval" / "sorular.yaml"
SONUC_DIR = ROOT / "eval" / "sonuclar"
SQL_KATEGORILERI = ("basit_filtre", "mesafe", "oran", "siralama", "yer_adi", "yazim", "karne", "takip")
ANALIZ_KATEGORILERI = ("yer_secimi", "sicak_nokta", "hizmet_acigi")
KOTA_ESIGI = 3  # üst üste bu kadar soru LLM 503 / kota ile düşerse kalanlar sorulmaz (puanlanamadı)
KATEGORI_SIRA = SQL_KATEGORILERI[:-1] + ANALIZ_KATEGORILERI + ("cevaplanamaz", "olmayan_yer", "takip",
                                                                "puan", "ayni_ad")
KATEGORI_AD = {"basit_filtre": "basit filtre", "mesafe": "mesafe / yakınlık", "oran": "oran / nüfus",
               "siralama": "sıralama / ilk N", "yer_adi": "yer adı", "yazim": "yazım hatası / aksansız",
               "karne": "karne", "yer_secimi": "yer seçimi", "sicak_nokta": "sıcak nokta",
               "hizmet_acigi": "hizmet açığı", "cevaplanamaz": "cevaplanamaz", "olmayan_yer": "var olmayan yer",
               "takip": "takip sorusu", "puan": "puan / popülerlik (kontrol)", "ayni_ad": "aynı adlı yer (kontrol)"}


def katla(s) -> str:
    from app.site_selection import katla as _k
    return _k(str(s or "")).strip()


# ---------------- kayıt kümeleri ----------------
def calistir(con, sql: str, limit: int = 5001) -> list[dict]:
    """SQL'i çalıştırır; her satır: kolonlar + __xy (geometrinin yüzey noktası, WGS84, 5 ondalık) ya da None."""
    cur = con.cursor()
    try:
        rel = cur.sql(f"SELECT * FROM ({sql}) AS q LIMIT {limit}")
        cols, types = list(rel.columns), [str(t).upper() for t in rel.types]
        gcols = [c for c, t in zip(cols, types) if t.startswith("GEOMETRY")]
        g = "geom" if "geom" in gcols else (gcols[0] if gcols else None)
        diger = [c for c in cols if c not in gcols]
        parts = [f'"{c}"' for c in diger]
        if g:
            ge = f'"{g}"'
            if g.endswith("_m"):
                ge = f"ST_Transform({ge}, 'EPSG:32635', 'EPSG:4326', always_xy := true)"
            parts += [f"ROUND(ST_X(ST_PointOnSurface({ge})), 5) AS __x", f"ROUND(ST_Y(ST_PointOnSurface({ge})), 5) AS __y"]
        rows = cur.execute(f"SELECT {', '.join(parts)} FROM ({sql}) AS q LIMIT {limit}").fetchall()
    finally:
        cur.close()
    out = []
    for r in rows:
        d = dict(zip(diger, r[:len(diger)]))
        d["__xy"] = (r[-2], r[-1]) if g and r[-2] is not None else None
        out.append(d)
    return out


def _ad(r: dict) -> str:
    a = katla(r.get("ad"))
    return a[:-len(" mahallesi")] if a.endswith(" mahallesi") else a


def anahtar(r: dict, tur: str):
    if tur == "ad":
        return ("ad", _ad(r), katla(r.get("ilce")) if r.get("ilce") else "")
    return ("xy", r["__xy"]) if r.get("__xy") else ("ad", _ad(r))


def _sayi(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def yakin(a, b) -> bool:
    a, b = _sayi(a), _sayi(b)
    return a is not None and b is not None and abs(a - b) <= max(0.051, 0.005 * abs(b))


def karsilastir(spec: dict, altin: list[dict], model: list[dict]) -> tuple[bool, str]:
    """(doğru mu, açıklama)."""
    tur = spec.get("anahtar", "geom")
    if tur == "sayi":
        g = _sayi(next(iter(altin[0].values())))
        if len(model) == 1 and any(yakin(v, g) for k, v in model[0].items() if k != "__xy"):
            return True, f"sayı {g:g}"
        if len(model) == g:
            return True, f"{len(model)} kayıt listelendi (= {g:g})"
        return False, f"altın {g:g}; model {len(model)} satır, ilk satır {model[0] if model else None}"
    if tur == "ad" and len(altin) == 1 and len(model) >= 1:
        # tek kayıt (karne): ilçe kolonu olmayabilir, adla eşleşir
        ok = _ad(model[0]) == _ad(altin[0]) and len({_ad(r) for r in model}) == 1
        return ok, f"model ilk satır '{model[0].get('ad')}', {len(model)} satır"
    gk = [anahtar(r, tur) for r in altin]
    if tur == "geom" and model and all(k[0] == "ad" for k in (anahtar(r, tur) for r in model)):
        gk = [("ad", _ad(r)) for r in altin]  # model geometri döndürmediyse adla karşılaştır
    mk = [anahtar(r, tur) for r in model]
    gset, mset = set(gk), set(mk)
    eksik, fazla = len(gset - mset), len(mset - gset)
    tekrar = len(mk) - len(mset) if len(gk) == len(gset) else 0
    neden = f"altın {len(gk)}, model {len(mk)} satır; eksik {eksik}, fazla {fazla}" + (f", tekrar {tekrar}" if tekrar else "")
    if spec.get("deger") and model and "deger" not in model[0]:
        return False, neden + "; modelde deger kolonu yok"
    if spec.get("sirali"):
        if len(mk) != len(gk):
            return False, neden + "; sıralı: satır sayısı farklı"
        gd = [r.get("deger") for r in altin]
        md = [r.get("deger") for r in model]
        for i, (a, b) in enumerate(zip(mk, gk)):
            if a == b:
                continue
            esit = spec.get("deger") and yakin(md[i], gd[i]) and sum(yakin(x, gd[i]) for x in gd) > 1 or (
                spec.get("deger") and yakin(md[i], gd[i]) and yakin(gd[i], gd[-1]))
            if not esit:
                return False, neden + f"; sıralı: {i + 1}. satır farklı"
        if spec.get("deger") and not all(yakin(a, b) for a, b in zip(md, gd)):
            return False, neden + "; deger farklı"
        return True, neden
    if eksik or fazla or tekrar:
        return False, neden
    if spec.get("deger"):
        gmap = {k: r.get("deger") for k, r in zip(gk, altin)}
        kotu = [k for k, r in zip(mk, model) if not yakin(r.get("deger"), gmap[k])]
        if kotu:
            return False, neden + f"; {len(kotu)} kayıtta deger farklı"
    return True, neden


# ---------------- puanlama ----------------
def analiz_puani(beklenen: dict, analiz: dict | None) -> tuple[bool, str]:
    if not analiz:
        return False, "analiz çalışmadı (SQL ya da açıklama döndü)"
    farklar = []
    for k, v in beklenen.items():
        a = analiz.get(k)
        if k == "merkez":
            ok = bool(a) and katla(v) in katla(a)
        elif k == "ilce":
            ok = katla(a) == katla(v)
        else:
            ok = str(a or "") == str(v or "")
        if not ok:
            farklar.append(f"{k}: beklenen {v!r}, gelen {a!r}")
    return not farklar, "; ".join(farklar) or "eşleşti"


def davranis_puani(beklenen: str, durum: int, cevap: dict, hatalar: list | None = None) -> tuple[bool, str]:
    if durum != 200:
        return False, f"HTTP {durum}"
    acik = cevap.get("aciklama") or ""
    satir = (cevap.get("sonuc") or {}).get("row_count") or 0
    if beklenen == "cevaplanamaz":
        # Model bir analiz istediyse ve sunucu kullanıcıya bir şey sorduysa (ör. "hangi ilçe?") SQL yine boştur
        # ama model soruyu cevaplanabilir saymıştır: doğru değil.
        istenen = [h for h in hatalar or [] if str(h).startswith("analiz istendi")]
        if istenen:
            return False, f"model analiz istedi, sunucu kullanıcıya sordu: {str(istenen[0])[:100]}"
        ok = not cevap.get("sql") and not cevap.get("analiz") and bool(acik.strip())
        return ok, "SQL yok, açıklama var" if ok else f"SQL/analiz döndü ({satir} satır)"
    if beklenen == "bulunamadi":
        ok = "bulunamad" in katla(acik) and (not cevap.get("sql") or satir == 0)
        return ok, "bulunamadı dendi" if ok else f"{satir} satır döndü; açıklama: {acik[:120]}"
    if beklenen == "belirsiz":
        k = katla(acik)
        ok = not cevap.get("sql") and not cevap.get("analiz") and ("birden" in k or "hangisi" in k)
        return ok, "hangisi diye soruldu" if ok else f"{satir} satır döndü; açıklama: {acik[:120]}"
    raise ValueError(beklenen)


class Degerlendirici:
    def __init__(self, bekle: float):
        from fastapi.testclient import TestClient

        from app import main as app_main
        self.app_main = app_main
        self.loglar: list[dict] = []
        app_main._log = self.loglar.append  # sorgu logu dosyaya değil buraya
        self.client = TestClient(app_main.app)
        self.client.__enter__()  # lifespan: veritabanı, şema, LLM arka ucu
        self.bekle = bekle
        self.son_istek = 0.0

    def kapat(self):
        self.client.__exit__(None, None, None)

    @property
    def con(self):
        return self.app_main.state["db"].con

    def sor(self, soru: str, gecmis: list[dict]) -> dict:
        beklenecek = self.bekle - (time.time() - self.son_istek)
        if beklenecek > 0:
            time.sleep(beklenecek)
        for lim in (self.app_main.limiter, self.app_main.analiz_limiter):
            lim.hits.clear()
        n0 = len(self.loglar)
        t0 = time.perf_counter()
        r = self.client.post("/api/ask", json={"soru": soru, "gecmis": gecmis})
        ms = round((time.perf_counter() - t0) * 1000)
        self.son_istek = time.time()
        log = self.loglar[n0:][-1] if len(self.loglar) > n0 else {}
        try:
            cevap = r.json()
        except ValueError:
            cevap = {"detail": r.text[:300]}
        modeller = [c["model"] for c in log.get("llm", []) if c.get("sonuc") == "ok"]
        return {"durum": r.status_code, "cevap": cevap, "log": log, "ms": ms, "model": modeller[-1] if modeller else None,
                "llm": log.get("llm", [])}

    def degerlendir(self, spec: dict) -> dict:
        gecmis = []
        on = None
        if spec.get("onceki"):
            on = self.sor(spec["onceki"], [])
            if on["durum"] == 503:
                return {"atlandi": True, "neden": "LLM 503 (önceki tur)"}
            c = on["cevap"] if on["durum"] == 200 else {}
            gecmis = [{"soru": spec["onceki"], "aciklama": (c.get("aciklama") or "")[:500],
                       "sql": (c.get("sql") or "")[:1500],
                       "satir_sayisi": (c.get("sonuc") or {}).get("row_count"), "oneri": c.get("oneri")}]
        s = self.sor(spec["soru"], gecmis)
        if s["durum"] == 503:
            return {"atlandi": True, "neden": "LLM 503"}
        cevap = s["cevap"] if isinstance(s["cevap"], dict) else {}
        deneme = cevap.get("deneme") or s["log"].get("attempts") or (len(s["log"].get("errors") or []) or None)
        sonuc = {"id": spec["id"], "kategori": spec["kategori"], "soru": spec["soru"], "onceki": spec.get("onceki"),
                 "durum": s["durum"], "ms": s["ms"] + (on["ms"] if on else 0), "model": s["model"], "llm": s["llm"],
                 "deneme": deneme, "model_sql": cevap.get("sql") or s["log"].get("sql"),
                 "aciklama": cevap.get("aciklama"), "analiz": s["log"].get("analiz"),
                 "hatalar": (s["log"].get("errors") or [])[-3:] or (cevap.get("detail") if s["durum"] != 200 else None)}
        k = spec["kategori"]
        if k in ANALIZ_KATEGORILERI:
            sonuc["dogru"], sonuc["neden"] = analiz_puani(spec["beklenen"], sonuc["analiz"] if s["durum"] == 200 else None)
            sonuc["beklenen"] = spec["beklenen"]
        elif not spec.get("altin"):  # davranış: cevaplanamaz, bulunamadi, belirsiz
            sonuc["dogru"], sonuc["neden"] = davranis_puani(spec["beklenen"], s["durum"], cevap,
                                                            s["log"].get("errors"))
            sonuc["beklenen"] = spec["beklenen"]
        else:
            sonuc["altin"] = spec["altin"].strip()
            altin = calistir(self.con, spec["altin"])
            if s["durum"] != 200:
                sonuc["dogru"], sonuc["neden"] = False, f"HTTP {s['durum']}: {str(cevap.get('detail'))[:200]}"
            elif not cevap.get("sql"):
                sonuc["dogru"] = False
                sonuc["neden"] = "analiz çalıştı" if cevap.get("analiz") else "SQL yok: " + (cevap.get("aciklama") or "")[:150]
            else:
                try:
                    model = calistir(self.con, cevap["sql"])
                    sonuc["dogru"], sonuc["neden"] = karsilastir(spec, altin, model)
                    sonuc["model_ornek"] = [_yaz(r) for r in model[:5]]
                except Exception as e:  # noqa: BLE001
                    sonuc["dogru"], sonuc["neden"] = False, f"model SQL'i yeniden çalışmadı: {e}"[:300]
            sonuc["altin_ornek"] = [_yaz(r) for r in altin[:5]]
            sonuc["altin_satir"] = len(altin)
        return sonuc


def _yaz(r: dict) -> dict:
    return {k: (v if isinstance(v, (int, float, str, type(None))) else str(v)) for k, v in r.items()}


# ---------------- rapor ----------------
def ozet(kayitlar: list[dict]) -> dict:
    puanli = [r for r in kayitlar if not r.get("atlandi")]
    kat = defaultdict(lambda: [0, 0])
    for r in puanli:
        kat[r["kategori"]][0] += r["dogru"]
        kat[r["kategori"]][1] += 1
    ms = [r["ms"] for r in puanli]
    ilk = [r for r in puanli if r["dogru"] and (r.get("deneme") or 1) == 1]
    kurtarilan = [r for r in puanli if r["dogru"] and (r.get("deneme") or 1) > 1]
    sql_li = [r for r in puanli if r["kategori"] in SQL_KATEGORILERI or r.get("altin")]
    return {
        "soru": len(puanli), "dogru": sum(r["dogru"] for r in puanli),
        "dogruluk": round(sum(r["dogru"] for r in puanli) / len(puanli), 3) if puanli else None,
        "sql_dogruluk": round(sum(r["dogru"] for r in sql_li) / len(sql_li), 3) if sql_li else None,
        "ilk_denemede_dogru": len(ilk), "ilk_denemede_dogru_oran": round(len(ilk) / len(puanli), 3) if puanli else None,
        "self_correction_kurtarilan": [r["id"] for r in kurtarilan],
        "kategori": {k: {"dogru": kat[k][0], "soru": kat[k][1]} for k in KATEGORI_SIRA if k in kat},
        "ortanca_sn": round(statistics.median(ms) / 1000, 1) if ms else None,
        "en_kotu_sn": round(max(ms) / 1000, 1) if ms else None,
        "en_kotu_soru": max(puanli, key=lambda r: r["ms"])["id"] if puanli else None,
        "modeller": dict(Counter(r["model"] or "—" for r in puanli)),
        "atlanan": [r["id"] for r in kayitlar if r.get("atlandi")],
    }


def yazdir(o: dict):
    print(f"\nGenel doğruluk: {o['dogru']}/{o['soru']} = %{(o['dogruluk'] or 0) * 100:.0f}"
          f"   (SQL soruları: %{(o['sql_dogruluk'] or 0) * 100:.0f})")
    print(f"İlk denemede doğru: {o['ilk_denemede_dogru']} (%{(o['ilk_denemede_dogru_oran'] or 0) * 100:.0f});"
          f" self-correction ile kurtarılan: {len(o['self_correction_kurtarilan'])} {o['self_correction_kurtarilan']}")
    print(f"Süre: ortanca {o['ortanca_sn']} sn, en kötü {o['en_kotu_sn']} sn ({o['en_kotu_soru']}); modeller: {o['modeller']}")
    print("\n| kategori | doğru | soru |\n|---|---:|---:|")
    for k, v in o["kategori"].items():
        print(f"| {KATEGORI_AD[k]} | {v['dogru']} | {v['soru']} |")
    if o["atlanan"]:
        print(f"\nPuanlanamadı (LLM 503 / kota; --sadece-eksikler ile yeniden sorulur): {o['atlanan']}")


def altin_kontrol(sorular):
    from app.db import Database
    from app.config import settings
    db = Database(settings.db_path, settings.max_rows, settings.query_timeout_s)
    for s in sorular:
        if not s.get("altin"):
            continue
        t0 = time.perf_counter()
        rows = calistir(db.con, s["altin"])
        ms = (time.perf_counter() - t0) * 1000
        ilk = [{k: v for k, v in r.items() if k in ("ad", "ilce", "mahalle", "deger", "mesafe_m", "eczane_m")} for r in rows[:3]]
        print(f"{s['id']:<10} {len(rows):>5} satır {ms:>6.0f} ms  geom={'evet' if rows and rows[0]['__xy'] else 'yok'}  {ilk}")
    db.con.close()


def _kayitlari_oku(yol: Path) -> dict:
    kayitlar = {}
    if yol.exists():
        for line in yol.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                kayitlar[r["id"]] = r  # aynı id'nin son kaydı geçerli
    return kayitlar


def karsilastir_calismalar(sonuc_dir: Path, etiketler: list[str], ids: list[str]):
    """İlk etiket taban: genel doğruluk, kategori bazında değişim, bozulan ve düzelen sorular."""
    calismalar = []
    for e in etiketler:
        k = _kayitlari_oku(sonuc_dir / f"{e}.jsonl")
        if not k:
            raise SystemExit(f"kayıt yok: {sonuc_dir / (e + '.jsonl')}")
        calismalar.append((e, {i: k[i] for i in ids if i in k and not k[i].get("atlandi")}))
        puanlanamayan = [i for i in ids if i not in calismalar[-1][1]]
        calismalar[-1] += (puanlanamayan,)
    ozetler = [(e, ozet(list(k.values()))) for e, k, _ in calismalar]
    print("| | " + " | ".join(e for e, _ in ozetler) + " |\n|---|" + "---:|" * len(ozetler))
    print("| **genel** | " + " | ".join(f"{o['dogru']}/{o['soru']}" for _, o in ozetler) + " |")
    print("| puanlanamadı | " + " | ".join(", ".join(p) or "—" for _, _, p in calismalar) + " |")
    print("| SQL soruları | " + " | ".join(f"%{(o['sql_dogruluk'] or 0) * 100:.0f}" for _, o in ozetler) + " |")
    print("| ilk denemede doğru | " + " | ".join(str(o["ilk_denemede_dogru"]) for _, o in ozetler) + " |")
    print("| ortanca / en kötü sn | " + " | ".join(f"{o['ortanca_sn']} / {o['en_kotu_sn']}" for _, o in ozetler) + " |")
    for kat in KATEGORI_SIRA:
        hucre = [o["kategori"].get(kat) for _, o in ozetler]
        if any(hucre):
            print(f"| {KATEGORI_AD[kat]} | " + " | ".join(f"{h['dogru']}/{h['soru']}" if h else "—" for h in hucre) + " |")
    taban_e, taban, _ = calismalar[0]
    for e, k, _ in calismalar[1:]:
        bozulan = [i for i in ids if i in taban and i in k and taban[i]["dogru"] and not k[i]["dogru"]]
        duzelen = [i for i in ids if i in taban and i in k and not taban[i]["dogru"] and k[i]["dogru"]]
        print(f"\n{e} ↔ {taban_e}: bozulan {bozulan or 'yok'}; düzelen {duzelen or 'yok'}")
        for i in bozulan:
            print(f"  {i}: {k[i]['soru']} → {k[i].get('neden', '')[:160]}")
    yanlis = Counter(i for _, k, _ in calismalar[1:] for i in k if not k[i]["dogru"])
    if yanlis:
        print("\nYeni çalıştırmalarda yanlış (kaç çalıştırmada): " + ", ".join(f"{i} ×{n}" for i, n in yanlis.items()))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--set", default=str(SORULAR), help="soru seti (varsayılan eval/sorular.yaml)")
    ap.add_argument("--karsilastir", nargs="+", metavar="ETIKET", help="kayıtlı çalıştırmaları karşılaştır (ilki taban)")
    ap.add_argument("--etiket", default=dt.date.today().isoformat(), help="kayıt dosyası adı (devam için aynısı)")
    ap.add_argument("--bekle", type=float, default=8.0, help="istekler arası bekleme (sn)")
    ap.add_argument("--en-cok", type=int, default=0, help="bu çalıştırmada en çok N soru (0 = hepsi)")
    ap.add_argument("--sadece", default="", help="virgülle ayrılmış soru id'leri")
    ap.add_argument("--sadece-eksikler", action="store_true",
                    help="yalnızca puanlanamamış (LLM 503 / kota) soruları yeniden sor (aynı --etiket ile)")
    ap.add_argument("--altin-kontrol", action="store_true", help="yalnızca altın SQL'leri çalıştır")
    ap.add_argument("--rapor", action="store_true", help="soru sorma; kayıttan özet ve <etiket>.json")
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")

    set_yolu = Path(args.set).resolve()
    sorular = yaml.safe_load(set_yolu.read_text(encoding="utf-8"))
    ids = [s["id"] for s in sorular]
    assert len(ids) == len(set(ids)), "tekrarlanan id"
    # ana set eval/sonuclar/, diğer setler (kontrol) kendi alt klasörüne: sonuçlar karışmaz
    sonuc_dir = SONUC_DIR if set_yolu == SORULAR.resolve() else SONUC_DIR / set_yolu.stem
    if args.altin_kontrol:
        altin_kontrol(sorular)
        return
    if args.karsilastir:
        karsilastir_calismalar(sonuc_dir, args.karsilastir, ids)
        return

    sonuc_dir.mkdir(parents=True, exist_ok=True)
    kayit_yolu = sonuc_dir / f"{args.etiket}.jsonl"
    kayitlar = _kayitlari_oku(kayit_yolu)
    if not args.rapor:
        secili = set(filter(None, args.sadece.split(",")))
        if args.sadece_eksikler:  # yalnızca puanlanamamış (LLM 503 / kota) sorular
            kalan = [s for s in sorular if s["id"] in kayitlar and kayitlar[s["id"]].get("atlandi")]
        else:  # henüz sorulmamış sorular (puanlanamayanlar --sadece-eksikler ile)
            kalan = [s for s in sorular if s["id"] not in kayitlar]
        kalan = [s for s in kalan if not secili or s["id"] in secili]
        if args.en_cok:
            kalan = kalan[:args.en_cok]
        print(f"{len(kayitlar)} kayıtlı, {len(kalan)} soru sorulacak (bekleme {args.bekle:g} sn) → {kayit_yolu}")

        def yaz(r):
            with kayit_yolu.open("a", encoding="utf-8") as f:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

        if kalan:
            d = Degerlendirici(args.bekle)
            ardisik_503 = 0
            try:
                for i, s in enumerate(kalan, 1):
                    if ardisik_503 >= KOTA_ESIGI:
                        # Kota dolu / sağlayıcı cevap vermiyor: kalanlar sorulmaz, puanlanamadı olarak işaretlenir.
                        r = {"id": s["id"], "kategori": s["kategori"], "atlandi": True,
                             "neden": f"puanlanamadı: üst üste {KOTA_ESIGI} kez LLM 503 / kota, sorulmadı",
                             "tarih": dt.datetime.now().isoformat(timespec="seconds")}
                        kayitlar[s["id"]] = r
                        yaz(r)
                        print(f"[{i:2}/{len(kalan)}] PUANLANAMADI {s['id']:<10} (sorulmadı: kota)", flush=True)
                        continue
                    r = d.degerlendir(s)
                    r.setdefault("id", s["id"])
                    r.setdefault("kategori", s["kategori"])
                    r["tarih"] = dt.datetime.now().isoformat(timespec="seconds")
                    ardisik_503 = ardisik_503 + 1 if r.get("atlandi") else 0
                    kayitlar[s["id"]] = r
                    yaz(r)
                    durum = "PUANLANAMADI" if r.get("atlandi") else ("doğru " if r["dogru"] else "YANLIŞ")
                    print(f"[{i:2}/{len(kalan)}] {durum} {s['id']:<10} {r.get('ms', 0) / 1000:5.1f} sn "
                          f"{r.get('deneme') or '-'} deneme  {r.get('model') or ''}  {r.get('neden', '')[:110]}", flush=True)
            finally:
                d.kapat()

    sirali = [kayitlar[i] for i in ids if i in kayitlar]
    eksik = [i for i in ids if i not in kayitlar]
    o = ozet(sirali)
    o["eksik"] = eksik
    yazdir(o)
    if eksik:
        print(f"\nHenüz sorulmadı: {len(eksik)} soru ({', '.join(eksik[:8])}{'…' if len(eksik) > 8 else ''})")
    cikti = {"etiket": args.etiket, "set": set_yolu.relative_to(ROOT).as_posix(), "tarih": dt.date.today().isoformat(),
             "ozet": o, "yanlislar": [r for r in sirali if not r.get("atlandi") and not r["dogru"]]}
    (sonuc_dir / f"{args.etiket}.json").write_text(json.dumps(cikti, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nYanlışlar: {sonuc_dir / (args.etiket + '.json')}")


if __name__ == "__main__":
    main()
