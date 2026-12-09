"""
Mahalle karnesi: her mahalle için temel hizmetlere erişim göstergeleri ve bunlardan türeyen erişim skoru.

Metrikler ve ağırlıklar YALNIZCA burada tanımlanır; build betiği (scripts/04_build_scorecard.py), API
(/api/karne) ve testler buradan okur. README'deki tablo da bu listeyle aynı tutulmalıdır.

Hesap dört adımdır:
  1. mesafe_tablosu(): her mahallenin içine IZGARA_ADIM aralıklı nokta ızgarası; her metrik için noktaların
     en yakın hedefe kuş uçuşu uzaklıklarının ortalaması ve en büyüğü (shapely STRtree)
  2. ham_sql(): mahalle başına sayılar + 1. adımın mesafeleri (DuckDB spatial gerekir)
  3. oran_sql(): 10 bin kişiye düşen oranlar, küçük nüfus için ampirik Bayes düzeltmesiyle (saf SQL)
  4. skor_sql(): her metrik için İstanbul geneline göre yüzdelik dilim (0–100, yüksek = iyi), ağırlıklı
     ortalama (erisim_skoru) ve sıralamalar. Saf SQL'dir; spatial eklenti olmadan test edilebilir.

Skor bir göstergedir, resmi bir ölçü değildir: OSM verisinin eksikleri ve mesafelerin kuş uçuşu olması
sonucu etkiler.
"""
import decimal
import json
import math
import time
from dataclasses import dataclass

# numpy / shapely yalnızca build adımında (mesafe ızgarası) gerekir; sunucu (karne()) onlarsız çalışır,
# bu yüzden fonksiyonların içinde içe aktarılırlar (Docker imajında yoklar).


@dataclass(frozen=True)
class Metrik:
    kod: str            # tablo kolonu
    ad: str             # karne kartındaki etiket
    birim: str          # "m" ya da "/ 10 bin kişi"
    yon: str            # "dusuk" (küçük değer iyi, uzaklıklar) ya da "yuksek" (büyük değer iyi, oranlar)
    agirlik: float      # erisim_skoru içindeki ağırlık
    kategoriler: tuple  # poi.kategori değerleri
    sayi_ad: str = ""   # oranlarda sayılan şeyin adı, kartta "3 eczane · 598 kişi"

    @property
    def sayi_kolonu(self) -> str:   # oranlarda ham sayının kolonu, ör. eczane_sayisi
        return self.kod.removesuffix("_10b") + "_sayisi"

    @property
    def ham_kolonu(self) -> str:    # düzeltilmemiş oran, ör. eczane_ham_10b
        return self.kod.removesuffix("_10b") + "_ham_10b"

    @property
    def maks_kolonu(self) -> str:   # mesafelerde ızgaranın en uzak noktası, ör. hastane_m_maks
        return self.kod + "_maks"


# Ağırlıklar: toplam 1.0. Mesafeler %60 (hastane ve raylı ulaşım en ağır), kişi başı oranlar %40.
METRIKLER: tuple[Metrik, ...] = (
    Metrik("hastane_m", "En yakın hastane", "m", "dusuk", 0.15, ("hastane",)),
    Metrik("rayli_m", "En yakın raylı / hızlı ulaşım", "m", "dusuk", 0.15,
           ("metro_istasyonu", "metrobus_duragi", "tramvay_duragi", "tren_istasyonu", "funikuler")),
    Metrik("eczane_m", "En yakın eczane", "m", "dusuk", 0.10, ("eczane",)),
    Metrik("okul_m", "En yakın okul", "m", "dusuk", 0.10, ("okul",)),
    Metrik("park_m", "En yakın park", "m", "dusuk", 0.10, ("park",)),
    Metrik("eczane_10b", "Eczane", "/ 10 bin kişi", "yuksek", 0.10, ("eczane",), "eczane"),
    Metrik("okul_10b", "Okul", "/ 10 bin kişi", "yuksek", 0.10, ("okul",), "okul"),
    Metrik("park_10b", "Park", "/ 10 bin kişi", "yuksek", 0.10, ("park",), "park"),
    Metrik("saglik_10b", "Sağlık (hastane + sağlık merkezi)", "/ 10 bin kişi", "yuksek", 0.10,
           ("hastane", "saglik_merkezi"), "sağlık tesisi"),
)
ORANLAR = tuple(m for m in METRIKLER if m.yon == "yuksek")
MESAFELER = tuple(m for m in METRIKLER if m.yon == "dusuk")

# Mesafe ızgarası: mahalle poligonunun içine bu aralıkla (metre, EPSG:32635) düzenli noktalar serpilir.
IZGARA_ADIM = 150

# Küçük nüfus düzeltmesi (ampirik Bayes): düzeltilmiş oran = (sayı + k × ilçe oranı) / (nüfus + k).
# k "önsel" nüfustur: nüfusu k olan mahallede kendi sayısı ile ilçe oranı eşit ağırlık taşır; çok küçük
# mahalleler ilçe oranına yaklaşır, büyük mahallelerde oran ham değere çok yakın kalır.
EB_K = 5000

# Yüzdelik dilime göre karne sınıfı (kartta renk + metin): ≥67 iyi, 33–67 orta, <33 zayıf
SINIF_SINIRLARI = ((67.0, "iyi"), (33.0, "orta"), (0.0, "zayif"))


def sinif(yuzdelik: float | None) -> str | None:
    if yuzdelik is None:
        return None
    return next(ad for alt, ad in SINIF_SINIRLARI if yuzdelik >= alt)


def anahtar_sql(m: Metrik) -> str:
    """Yüzdeliğin sıralandığı değer. Oranlarda sayısı 0 olan mahalle, düzeltilmiş oranı ne olursa olsun 0
    sayılır: hiç eczanesi olmayan mahalle her zaman en alt dilimdedir. Mesafelerde değerin kendisi."""
    if m.yon == "yuksek":
        return f"CASE WHEN {m.sayi_kolonu} = 0 THEN 0 ELSE {m.kod} END"
    return m.kod


def _q(values) -> str:
    return ", ".join("'" + v.replace("'", "''") + "'" for v in values)


def izgara_noktalari(poligon, adim: float = IZGARA_ADIM):
    """Poligonun içindeki düzenli ızgara noktaları, (N, 2) numpy dizisi. Izgara tüm şehirde aynı hizadadır
    (adımın katlarının ortası), böylece komşu mahallelerin noktaları kaymaz. Hiç nokta düşmeyen küçük
    mahallede tek nokta: ST_PointOnSurface (her zaman poligonun içinde)."""
    import numpy as np
    import shapely
    minx, miny, maxx, maxy = poligon.bounds
    xs = np.arange(math.floor(minx / adim) * adim + adim / 2, maxx, adim)
    ys = np.arange(math.floor(miny / adim) * adim + adim / 2, maxy, adim)
    gx, gy = (a.ravel() for a in np.meshgrid(xs, ys))
    icinde = shapely.contains_xy(poligon, gx, gy) if gx.size else np.zeros(0, bool)
    if not icinde.any():
        p = shapely.point_on_surface(poligon)
        return np.array([[p.x, p.y]])
    return np.column_stack([gx[icinde], gy[icinde]])


def izgara_mesafeleri(mahalleler, hedefler: dict, adim: float = IZGARA_ADIM) -> list[dict]:
    """mahalleler: [(mahalle_id, poligon)], hedefler: {metrik kodu: [geometri, ...]} (metre CRS'inde).

    Her mahalle için: nokta_sayisi ve her metrikte noktaların en yakın hedefe uzaklıklarının ortalaması
    (kod) ile en büyüğü (kod_maks), tam metre. Uzaklık ST_Distance ile aynıdır: alan hedeflerde kenara,
    nokta alanın içindeyse 0. Hedefi olmayan metrik NULL kalır."""
    import numpy as np
    import shapely
    parcalar = [izgara_noktalari(g, adim) for _, g in mahalleler]
    sahip = np.repeat(np.arange(len(mahalleler)), [len(p) for p in parcalar])
    xy = np.concatenate(parcalar) if parcalar else np.zeros((0, 2))
    noktalar = shapely.points(xy)
    n_mah = len(mahalleler)
    adet = np.bincount(sahip, minlength=n_mah)
    satirlar = [{"mahalle_id": mid, "nokta_sayisi": int(adet[i])} for i, (mid, _) in enumerate(mahalleler)]
    for kod, geoms in hedefler.items():
        if not len(geoms) or not len(noktalar):
            for s in satirlar:
                s[kod] = s[kod + "_maks"] = None
            continue
        agac = shapely.STRtree(np.asarray(geoms, dtype=object))
        (giris, _), uzaklik = agac.query_nearest(noktalar, return_distance=True, all_matches=False)
        d = np.empty(len(noktalar))
        d[giris] = uzaklik
        ort = np.bincount(sahip, weights=d, minlength=n_mah) / np.maximum(adet, 1)
        maks = np.full(n_mah, -np.inf)
        np.maximum.at(maks, sahip, d)
        for i, s in enumerate(satirlar):
            s[kod], s[kod + "_maks"] = float(round(ort[i])), float(round(maks[i]))
    return satirlar


def mesafe_tablosu(con, adim: float = IZGARA_ADIM, hedef: str = "karne_mesafe") -> dict:
    """mahalleler + poi → TEMP TABLE karne_mesafe (mahalle_id, nokta_sayisi, <kod>, <kod>_maks).
    Spatial eklenti gerekir (geometriler WKB olarak okunur). Özet döndürür: nokta sayısı, süre."""
    import shapely
    t0 = time.perf_counter()
    rows = con.execute("SELECT id, ST_AsWKB(geom_m) FROM mahalleler ORDER BY id").fetchall()
    mahalleler = list(zip([r[0] for r in rows], shapely.from_wkb([bytes(r[1]) for r in rows])))
    hedefler = {}
    for m in MESAFELER:
        g = con.execute(f"SELECT ST_AsWKB(geom_m) FROM poi WHERE kategori IN ({_q(m.kategoriler)}) "
                        "AND geom_m IS NOT NULL").fetchall()
        hedefler[m.kod] = shapely.from_wkb([bytes(r[0]) for r in g])
    satirlar = izgara_mesafeleri(mahalleler, hedefler, adim)
    kolonlar = ["mahalle_id", "nokta_sayisi"] + [k for m in MESAFELER for k in (m.kod, m.maks_kolonu)]
    tipler = ["INTEGER", "INTEGER"] + ["DOUBLE"] * (len(kolonlar) - 2)
    con.execute(f"CREATE OR REPLACE TEMP TABLE {hedef} ("
                + ", ".join(f"{k} {t}" for k, t in zip(kolonlar, tipler)) + ")")
    con.executemany(f"INSERT INTO {hedef} VALUES ({', '.join('?' * len(kolonlar))})",
                    [[s[k] for k in kolonlar] for s in satirlar])
    adet = [s["nokta_sayisi"] for s in satirlar]
    return {"nokta": int(sum(adet)), "tek_noktali": sum(1 for a in adet if a == 1),
            "en_cok": max(adet, default=0), "sure_s": time.perf_counter() - t0}


def ham_sql(hedef: str = "karne_sayim", mesafe: str = "karne_mesafe") -> str:
    """mahalleler + poi + karne_mesafe → TEMP TABLE karne_sayim (mahalle başına sayılar ve mesafeler).
    Spatial eklenti gerekir. Sayılar, nesnenin mahalleye atanmış olmasına (poi.mahalle_id) dayanır;
    mesafeler mesafe_tablosu()'ndan gelir (ızgara noktalarının ortalaması ve en uzak noktası)."""
    sayim, sayi = [], []
    for m in ORANLAR:
        sayim.append(f"count(*) FILTER (WHERE kategori IN ({_q(m.kategoriler)})) AS {m.sayi_kolonu}")
        sayi.append(f"COALESCE(s.{m.sayi_kolonu}, 0) AS {m.sayi_kolonu}")
    mesafe_kol = [f"d.{k}" for m in MESAFELER for k in (m.kod, m.maks_kolonu)] + ["d.nokta_sayisi"]
    return f"""
    CREATE OR REPLACE TEMP TABLE {hedef} AS
    WITH s AS (
        SELECT mahalle_id, {", ".join(sayim)}
        FROM poi WHERE mahalle_id IS NOT NULL GROUP BY mahalle_id
    )
    SELECT m.id AS mahalle_id, m.ad, m.ad_norm, m.ilce, m.ilce_id, m.ilce_norm, m.nufus, m.alan_km2,
           ROUND(m.nufus / NULLIF(m.alan_km2, 0)) AS yogunluk,
           {", ".join(sayi)},
           {", ".join(mesafe_kol)},
           m.geom
    FROM mahalleler m LEFT JOIN s ON s.mahalle_id = m.id LEFT JOIN {mesafe} d ON d.mahalle_id = m.id
    """


def oran_sql(kaynak: str = "karne_sayim", hedef: str = "karne_ham", k: float = EB_K) -> str:
    """karne_sayim → karne_ham: her oran için ham (*_ham_10b) ve düzeltilmiş (*_10b) değer. Saf SQL.

    Düzeltilmiş oran = (sayı + k × ilçe oranı) / (nüfus + k), 10 bin kişiye. İlçe oranı = ilçedeki nüfuslu
    mahallelerin toplam sayısı / toplam nüfusu; ilçede hiç nüfus yoksa İstanbul oranı kullanılır. Skor ve
    yüzdelikler düzeltilmiş değerden hesaplanır. Nüfusu olmayan mahallede iki oran da NULL'dır.
    """
    toplam = ", ".join(f"sum({m.sayi_kolonu}) * 1.0 / NULLIF(sum(nufus), 0) AS {m.kod}" for m in ORANLAR)
    kolonlar = []
    for m in ORANLAR:
        on = f"COALESCE(i.{m.kod}, t.{m.kod}, 0)"
        kolonlar.append(f"CASE WHEN x.nufus > 0 THEN ROUND(x.{m.sayi_kolonu} * 10000.0 / x.nufus, 2) END "
                        f"AS {m.ham_kolonu}")
        kolonlar.append(f"CASE WHEN x.nufus > 0 THEN ROUND(10000.0 * (x.{m.sayi_kolonu} + {k!r} * {on}) "
                        f"/ (x.nufus + {k!r}), 2) END AS {m.kod}")
    return f"""
    CREATE OR REPLACE TEMP TABLE {hedef} AS
    WITH i AS (SELECT ilce_id, {toplam} FROM {kaynak} WHERE nufus > 0 GROUP BY ilce_id),
         t AS (SELECT {toplam} FROM {kaynak} WHERE nufus > 0)
    SELECT x.* EXCLUDE (geom), {", ".join(kolonlar)}, x.geom
    FROM {kaynak} x LEFT JOIN i ON i.ilce_id = x.ilce_id CROSS JOIN t
    """


def skor_sql(kaynak: str = "karne_ham", hedef: str = "mahalle_karnesi") -> str:
    """karne_ham → mahalle_karnesi: yüzdelikler (p_*), erisim_skoru ve sıralamalar. Saf SQL.

    Yüzdelik (0–100, yüksek = iyi):
      - mesafeler ("dusuk"): büyükten küçüğe percent_rank, eşit değerlerde orta sıra ile (parka uzaklığı 0 m
        olan yüzlerce mahalle grubun ortasındaki yüzdeliği alır, en alttakinin değerini değil);
      - oranlar ("yuksek"): küçükten büyüğe percent_rank, eşit değerler grubun EN DÜŞÜK yüzdeliğini alır ve
        sayısı 0 olan mahalleler 0 sayılır (anahtar_sql). Böylece 0 her zaman en alt dilimdir (zayıf).
    Bir metriği eksik ya da nüfusu 0 olan mahalle hesaplanmaz (skor NULL).
    """
    kodlar = [m.kod for m in METRIKLER]
    gecerli = " AND ".join([f"{k} IS NOT NULL" for k in kodlar] + ["nufus > 0"])
    yuzdelik = []
    for m in METRIKLER:
        if m.yon == "yuksek":
            yuzdelik.append(f"100 * percent_rank() OVER (ORDER BY {anahtar_sql(m)} ASC) AS p_{m.kod}")
        else:
            over = f"OVER (ORDER BY {m.kod} DESC)"
            # orta sıra: (percent_rank + son sıranın yüzdeliği) / 2
            yuzdelik.append(f"100 * (percent_rank() {over} + (cume_dist() {over} * n - 1) / NULLIF(n - 1, 0)) / 2 "
                            f"AS p_{m.kod}")
    toplam_agirlik = sum(m.agirlik for m in METRIKLER)
    agirlikli = " + ".join(f"{m.agirlik!r} * p_{m.kod}" for m in METRIKLER)
    yuvarla = ", ".join(f"ROUND(r.p_{k}, 1) AS p_{k}" for k in kodlar)
    return f"""
    CREATE OR REPLACE TABLE {hedef} AS
    WITH v AS (SELECT *, count(*) OVER () AS n FROM {kaynak} WHERE {gecerli}),
    p AS (SELECT mahalle_id, {", ".join(yuzdelik)} FROM v),
    s AS (SELECT p.*, ROUND(({agirlikli}) / {toplam_agirlik!r}, 1) AS erisim_skoru FROM p),
    r AS (
        SELECT s.*,
               rank() OVER (ORDER BY erisim_skoru DESC) AS istanbul_sira,
               count(*) OVER () AS istanbul_toplam
        FROM s
    )
    SELECT k.* EXCLUDE (geom), {yuvarla}, r.erisim_skoru, r.istanbul_sira, r.istanbul_toplam,
           CASE WHEN r.erisim_skoru IS NOT NULL THEN
                rank() OVER (PARTITION BY k.ilce_id ORDER BY r.erisim_skoru DESC NULLS LAST) END AS ilce_sira,
           count(r.erisim_skoru) OVER (PARTITION BY k.ilce_id) AS ilce_toplam,
           k.geom
    FROM {kaynak} k LEFT JOIN r ON r.mahalle_id = k.mahalle_id
    ORDER BY k.mahalle_id
    """


def build_scorecard(con, verbose: bool = True) -> dict:
    """mahalle_karnesi tablosunu (yeniden) üretir. Nüfus yoksa atlar. Özet döndürür."""
    with_pop = con.execute("SELECT count(nufus) FROM mahalleler").fetchone()[0]
    if not with_pop:
        if verbose:
            print("→ mahalle_karnesi: nüfus verisi yok, atlandı")
        return {"atlandi": True}
    izgara = mesafe_tablosu(con)
    if verbose:
        print(f"→ mesafe ızgarası ({IZGARA_ADIM} m): {izgara['nokta']:,} nokta, {izgara['tek_noktali']} mahalle tek "
              f"noktalı (PointOnSurface), en çok {izgara['en_cok']:,} nokta; {izgara['sure_s']:.1f} sn")
    con.execute(ham_sql())
    con.execute(oran_sql())
    con.execute(skor_sql())
    for t in ("karne_mesafe", "karne_sayim", "karne_ham"):
        con.execute(f"DROP TABLE {t}")
    n, ok = con.execute("SELECT count(*), count(erisim_skoru) FROM mahalle_karnesi").fetchone()
    eksik = con.execute("SELECT ilce, ad FROM mahalle_karnesi WHERE erisim_skoru IS NULL ORDER BY ilce, ad").fetchall()
    if verbose:
        print(f"→ mahalle_karnesi: {ok}/{n} mahalle hesaplandı")
        for ilce, ad in eksik:
            print(f"  ✗ hesaplanamadı: {ilce} / {ad}")
        agirliklar = ", ".join(f"{m.kod} {m.agirlik:g}" for m in METRIKLER)
        print(f"  ağırlıklar: {agirliklar}")
        print(f"  oranlar: ampirik Bayes düzeltmesi, k = {EB_K} kişi")
        lo, med, hi = con.execute("SELECT min(erisim_skoru), median(erisim_skoru), max(erisim_skoru) "
                                  "FROM mahalle_karnesi").fetchone()
        print(f"  erisim_skoru: en düşük {lo}, ortanca {med}, en yüksek {hi}")
    return {"mahalle": n, "hesaplanan": ok, "hesaplanamayan": eksik, "izgara": izgara}


def karne(con, mahalle_id: int) -> dict | None:
    """Tek mahallenin karnesi + her metrik için İstanbul ve ilçe medyanı. Tablo yoksa LookupError."""
    types = {c[0]: str(c[1]).upper() for c in con.execute("DESCRIBE mahalle_karnesi").fetchall()}
    is_geo = types.get("geom", "").startswith("GEOMETRY")
    geo = ", ST_AsGeoJSON(geom) AS __geometry" if is_geo else ""
    sel = "* EXCLUDE (geom)" if "geom" in types else "*"
    cur = con.execute(f"SELECT {sel}{geo} FROM mahalle_karnesi WHERE mahalle_id = ?", [mahalle_id])
    names = [d[0] for d in cur.description]
    row = cur.fetchone()
    if row is None:
        return None
    r = dict(zip(names, row))
    geometry = r.pop("__geometry", None)

    # Referanslar, yüzdeliğin sıralandığı değer (anahtar_sql) üzerinden: medyan; medyan 0 ise ortalama
    # (ör. mahallelerin yarısından fazlasında sağlık tesisi yoksa medyan 0'dır ve çubukta bilgi taşımaz).
    has_sayi = all(m.sayi_kolonu in types for m in METRIKLER if m.yon == "yuksek")
    anahtar = [anahtar_sql(m) if has_sayi else m.kod for m in METRIKLER]
    ozet = ", ".join(f"median({a}), avg({a})" for a in anahtar)
    gecerli = "FROM mahalle_karnesi WHERE erisim_skoru IS NOT NULL"
    ist = con.execute(f"SELECT {ozet}, count(*) {gecerli}").fetchone()
    ilc = con.execute(f"SELECT {ozet} {gecerli} AND ilce_id = ?", [r["ilce_id"]]).fetchone()
    n = ist[-1]

    def num(v):
        return None if v is None else float(v)

    def referans(ozet_satiri, i):
        med, ort = num(ozet_satiri[2 * i]), num(ozet_satiri[2 * i + 1])
        return (ort, "ortalama") if med == 0 and ort is not None else (med, "medyan")

    metrikler = []
    for i, m in enumerate(METRIKLER):
        p = num(r.get(f"p_{m.kod}"))
        ist_ref, ist_tur = referans(ist, i)
        ilc_ref, ilc_tur = referans(ilc, i)
        # çubuktaki çizgi: İstanbul referansının yüzdeliği (medyanda ~50; ortalamada altındaki mahallelerin payı)
        ref_p = None
        if ist_ref is not None and n and n > 1:
            op = "<" if m.yon == "yuksek" else ">"
            alt = con.execute(f"SELECT count(*) {gecerli} AND {anahtar[i]} {op} ?", [ist_ref]).fetchone()[0]
            ref_p = 50.0 if ist_tur == "medyan" else round(100.0 * alt / (n - 1), 1)
        d = {
            "kod": m.kod, "ad": m.ad, "birim": m.birim, "yon": m.yon, "agirlik": m.agirlik,
            "deger": num(r.get(m.kod)), "yuzdelik": p, "sinif": sinif(p),
            "istanbul_medyan": num(ist[2 * i]), "ilce_medyan": num(ilc[2 * i]),
            "istanbul_referans": ist_ref, "istanbul_referans_tur": ist_tur,
            "ilce_referans": ilc_ref, "ilce_referans_tur": ilc_tur, "referans_yuzdelik": ref_p,
        }
        if m.yon == "dusuk":   # deger = ızgara noktalarının ortalaması; maks = en uzak nokta
            d["maks"] = num(r.get(m.maks_kolonu))
        if m.yon == "yuksek":  # kartta ham sayı: "3 eczane · 598 kişi"
            sayi = r.get(m.sayi_kolonu)
            d.update(sayi=None if sayi is None else int(sayi), sayi_ad=m.sayi_ad, ham_deger=num(r.get(m.ham_kolonu)))
        metrikler.append(d)
    satir = {k: (float(v) if isinstance(v, decimal.Decimal) else v) for k, v in r.items()}  # dışa aktarma satırı
    return {
        "mahalle_id": r["mahalle_id"], "ad": r["ad"], "ilce": r["ilce"], "nufus": r["nufus"],
        "alan_km2": num(r["alan_km2"]), "yogunluk": num(r.get("yogunluk")),
        "erisim_skoru": num(r.get("erisim_skoru")), "sinif": sinif(num(r.get("erisim_skoru"))),
        "istanbul_sira": r.get("istanbul_sira"), "istanbul_toplam": r.get("istanbul_toplam"),
        "ilce_sira": r.get("ilce_sira"), "ilce_toplam": r.get("ilce_toplam"),
        "metrikler": metrikler,
        "eb_k": EB_K,
        "nokta_sayisi": r.get("nokta_sayisi"), "izgara_adim": IZGARA_ADIM,
        "satir": satir,
        "geometry": json.loads(geometry) if geometry else None,
    }
