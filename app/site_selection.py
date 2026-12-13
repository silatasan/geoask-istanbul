"""
Yer seçimi (uygunluk analizi): "X ilçesinde yeni bir eczane nereye açılmalı?"

Analiz birimi H3 çözünürlük 9 altıgenleridir (~0,105 km², kenar ~174 m). İki aşama:

  1. build_candidate_cells(): build sırasında bir kez. aday_hucreler tablosu: her hücrenin nüfusu (mahalle
     nüfusu, su / OSB / park dışında kalan alana oranla dağıtılır), 500 m çevresindeki nüfus (talep) ve
     raylı / otobüs durağına kuş uçuşu uzaklık (erişim). DuckDB h3 (community) eklentisi yalnızca burada
     gerekir; sunucu hazır tabloyu okur.
  2. score(): istek anında, kategoriye göre. Rekabet (en yakın aynı kategori POI'ye uzaklık ve 500 m içindeki
     sayısı) burada hesaplanır; üç kriter seçilen alan içinde yüzdelik dilime çevrilir (mahalle karnesiyle
     aynı: eşit değerler orta sırayı alır), ağırlıklı toplam 0–100 uygunluk skorudur. En iyi N aday,
     aralarında en az 500 m olacak şekilde açgözlü seçilir.

Mesafeler EPSG:32635 (UTM 35N) metre, kuş uçuşu. Bir göstergedir, yatırım tavsiyesi değildir.
"""
import math
import re
import time

from .scorecard import METRIKLER

H3_RES = 9
YARICAP_M = 500          # talep ve rekabet yarıçapı, adaylar arası en kısa uzaklık
MASKE_ESIK = 0.5         # hücrenin yarısından fazlası su / OSB / park ise aday değildir
# Doygunluk uyarısı: skorlar alan içinde göreli; alanın kendisi doygunsa en iyi aday bile kötü olabilir.
DOYGUNLUK = {
    "oran_kat": 1.5,      # alandaki 10 bin kişiye düşen yer sayısı ≥ İstanbul ortalamasının bu katı
    "en_yakin_m": 100,    # ya da en iyi adayın en yakın rakibine uzaklığı bundan az
    "min_nufus": 5000,    # oran ancak alanda en az bu kadar kişi yaşıyorsa anlamlı (küçük daireler)
}
VARSAYILAN_YARICAP_M = 1000  # bir yerin çevresinde analiz: yarıçap söylenmemişse
YARICAP_SINIR = (300, 5000)  # daire en az ~2 hücre, en çok ~670 hücre
MIN_TALEP = 100         # 500 m içinde bundan az kişi yaşayan hücre aday olamaz ("nüfus ≈ 0")
RAYLI = next(m for m in METRIKLER if m.kod == "rayli_m").kategoriler  # karnedeki raylı / hızlı ulaşım
OTOBUS = ("otobus_duragi",)

# Analiz edilebilen kategoriler: poi.kategori → okunur ad (cevap ve gerekçe metinleri)
KATEGORILER = {
    "eczane": "eczane",
    "market": "market",
    "kafe": "kafe",
    "restoran": "restoran",
    "saglik_merkezi": "sağlık merkezi",
    "kutuphane": "kütüphane",
    "anaokulu": "anaokulu",
}
# Kullanıcının mesajında kategoriyi gösteren kelimeler (katla() edilmiş, kök olarak aranır). Model bir kategori
# uydurmasın diye: "sinema nereye açılmalı" sorusuna eczane analizi dönmez (bkz. soru_uyumu).
KATEGORI_KELIMELERI = {
    "eczane": ("eczane",),
    "market": ("market", "bakkal", "supermarket"),
    "kafe": ("kafe", "cafe", "kahve"),
    "restoran": ("restoran", "restaurant", "lokanta"),
    "saglik_merkezi": ("saglik", "aile hekim", "asm"),
    "kutuphane": ("kutuphane",),
    "anaokulu": ("anaokul", "kres", "yuva"),
}
VARSAYILAN_AGIRLIK = {"talep": 0.4, "rekabet": 0.4, "erisim": 0.2}
ERISIM_PAYI = {"rayli": 0.6, "otobus": 0.4}   # erişim kriterinin içindeki pay (yüzdelikler üzerinden)
REKABET_PAYI = {"uzaklik": 0.5, "sayi": 0.5}   # rekabet: en yakın rakip uzaklığı ve 500 m içindeki sayı
TO_M = "'EPSG:4326', 'EPSG:32635', always_xy := true"


# ======================================================================================
# 1. build: aday_hucreler
# ======================================================================================
def _yukle_h3(con):
    con.execute("INSTALL h3 FROM community; LOAD h3;")


def _maskeler(con, maske_dosyasi, log):
    """Aday dışı alanlar (EPSG:32635): su + OSB (maskeler.geojson) ve leisure=park poligonları (poi)."""
    import shapely
    geoms = []
    if maske_dosyasi is not None and maske_dosyasi.exists():
        rows = con.execute(f"SELECT ST_AsWKB(ST_Transform(geom, {TO_M})) FROM ST_Read(?)",
                           [str(maske_dosyasi)]).fetchall()
        geoms += [shapely.from_wkb(bytes(r[0])) for r in rows]
    else:
        log(f"  ! {maske_dosyasi} yok: su ve OSB maskesiz (scripts/05_extract_masks.py)")
    parks = con.execute("SELECT ST_AsWKB(geom_m) FROM poi WHERE kategori = 'park' "
                        "AND ST_GeometryType(geom_m) IN ('POLYGON', 'MULTIPOLYGON')").fetchall()
    geoms += [shapely.from_wkb(bytes(r[0])) for r in parks]
    geoms = shapely.make_valid(shapely.buffer(shapely.make_valid(geoms), 0))
    birlesik = shapely.union_all(geoms, grid_size=0.01)
    parcalar = shapely.get_parts(birlesik)
    return parcalar[shapely.area(parcalar) > 1]


def _hucre_idleri(con):
    """İlçe poligonlarını hücre çapından biraz fazla büyütüp merkez kuralıyla doldurur: mahalle alanına değen
    her hücre kapsanır (kenar hücreleri dahil)."""
    import shapely
    ids = set()
    for (wkb,) in con.execute("SELECT ST_AsWKB(geom) FROM ilceler").fetchall():
        g = shapely.buffer(shapely.from_wkb(bytes(wkb)), 0.005)
        for part in shapely.get_parts(g):
            ids.update(con.execute("SELECT h3_polygon_wkt_to_cells_string(?, ?)", [part.wkt, H3_RES]).fetchone()[0])
    return sorted(ids)


def build_candidate_cells(con, maske_dosyasi=None, log=print) -> dict:
    """aday_hucreler tablosunu (yeniden) üretir. con: yazılabilir, spatial yüklü bağlantı. Özet döner."""
    import numpy as np
    import pandas as pd
    import shapely
    from pyproj import Transformer

    t0 = time.time()
    _yukle_h3(con)
    to_m = Transformer.from_crs("EPSG:4326", "EPSG:32635", always_xy=True)

    def utm(g):
        return shapely.transform(g, lambda xy: np.column_stack(to_m.transform(xy[:, 0], xy[:, 1])))

    mah = con.execute("SELECT id, ad, ilce_id, ilce, COALESCE(nufus, 0), ST_AsWKB(geom_m) FROM mahalleler "
                      "ORDER BY id").fetchall()
    m_id = np.array([r[0] for r in mah])
    m_nufus = np.array([float(r[4]) for r in mah])
    m_geom = shapely.make_valid(np.array([shapely.from_wkb(bytes(r[5])) for r in mah], dtype=object))
    m_alan = shapely.area(m_geom)

    log("→ maskeler (su, OSB, park)")
    maske = _maskeler(con, maske_dosyasi, log)
    maske_agac = shapely.STRtree(maske)

    # Yaşanabilir alan: mahalle − maske. Neredeyse tamamı maskeli mahallede (göl kıyısı köy vb.) tüm alan.
    oturulan = m_geom.copy()
    mi, pj = maske_agac.query(m_geom, predicate="intersects")
    for i in np.unique(mi):
        oturulan[i] = shapely.difference(m_geom[i], shapely.union_all(maske[pj[mi == i]]), grid_size=0.01)
    o_alan = shapely.area(oturulan)
    tum_alan = o_alan < 0.05 * m_alan
    oturulan[tum_alan] = m_geom[tum_alan]
    o_alan = shapely.area(oturulan)
    yogunluk = np.where(o_alan > 0, m_nufus / np.maximum(o_alan, 1), 0)

    log("→ H3 hücreleri")
    ids = _hucre_idleri(con)
    rows = con.execute("SELECT c, h3_cell_to_boundary_wkt(c), h3_cell_to_latlng(c) FROM unnest(?) t(c)",
                       [ids]).fetchall()
    h3 = np.array([r[0] for r in rows])
    hucre = shapely.from_wkt([r[1] for r in rows])
    lat = np.array([r[2][0] for r in rows])
    lon = np.array([r[2][1] for r in rows])
    hucre_m = utm(hucre)
    x, y = to_m.transform(lon, lat)
    merkez = shapely.points(x, y)

    # hücre × mahalle kesişimleri: nüfus (yaşanabilir alan oranıyla) ve hücrenin bağlı olduğu mahalle
    m_agac = shapely.STRtree(m_geom)
    ci, mj = m_agac.query(hucre_m, predicate="intersects")
    kes_alan = shapely.area(shapely.intersection(hucre_m[ci], m_geom[mj], grid_size=0.01))
    kes_otur = shapely.area(shapely.intersection(hucre_m[ci], oturulan[mj], grid_size=0.01))
    nufus = np.bincount(ci, weights=yogunluk[mj] * kes_otur, minlength=len(h3))
    # hücrenin mahallesi: merkezi hangi mahalledeyse o; merkez denizdeyse en çok örtüştüğü mahalle
    sahip = np.full(len(h3), -1)
    pi, pm = m_agac.query(merkez, predicate="within")
    sahip[pi[::-1]] = pm[::-1]  # aynı noktaya birden çok mahalle düşerse ilki kalır
    merkez_karada = sahip >= 0
    sira = np.lexsort((-kes_alan, ci))
    ilk = sira[np.r_[True, ci[sira][1:] != ci[sira][:-1]]]
    eksik = sahip < 0
    en_cok = np.full(len(h3), -1)
    en_cok[ci[ilk]] = mj[ilk]
    sahip[eksik] = en_cok[eksik]
    var = sahip >= 0  # hiçbir mahalleye değmeyen hücreler (tampondan gelen deniz hücreleri) atılır

    # maske oranı
    hi, kj = maske_agac.query(hucre_m, predicate="intersects")
    maske_alan = np.bincount(hi, weights=shapely.area(shapely.intersection(hucre_m[hi], maske[kj], grid_size=0.01)),
                             minlength=len(h3))
    maske_orani = maske_alan / shapely.area(hucre_m)

    # talep: merkezi 500 m içinde olan hücrelerin nüfusu (kendisi dahil)
    log("→ talep (500 m) ve erişim")
    nokta_agac = shapely.STRtree(merkez)
    a, b = nokta_agac.query(merkez, predicate="dwithin", distance=YARICAP_M)
    talep = np.bincount(a, weights=nufus[b], minlength=len(h3))

    def en_yakin(kategoriler):
        q = ", ".join("'" + k + "'" for k in kategoriler)
        g = [shapely.from_wkb(bytes(r[0])) for r in
             con.execute(f"SELECT ST_AsWKB(geom_m) FROM poi WHERE kategori IN ({q})").fetchall()]
        if not g:
            return np.full(len(h3), np.nan)
        (i, _), d = shapely.STRtree(np.array(g, dtype=object)).query_nearest(merkez, return_distance=True,
                                                                             all_matches=False)
        out = np.empty(len(h3))
        out[i] = d
        return out

    rayli = en_yakin(RAYLI)
    otobus = en_yakin(OTOBUS)

    aday = var & merkez_karada & (maske_orani <= MASKE_ESIK) & (talep >= MIN_TALEP)
    s = sahip[var]
    df = pd.DataFrame({
        "h3": h3[var],
        "mahalle_id": m_id[s].astype("int32"),
        "nufus": np.round(nufus[var], 1),
        "talep_500": np.round(talep[var]).astype("int64"),
        "rayli_m": np.round(rayli[var]).astype("int32"),
        "otobus_m": np.round(otobus[var]).astype("int32"),
        "maske_orani": np.round(maske_orani[var], 3),
        "merkez_karada": merkez_karada[var],
        "aday": aday[var],
        "lon": np.round(lon[var], 6), "lat": np.round(lat[var], 6),
        "x": np.round(np.asarray(x)[var], 1), "y": np.round(np.asarray(y)[var], 1),
        "wkb": shapely.to_wkb(hucre[var]),
    })
    con.register("_hucre_df", df)
    con.execute("""
        CREATE OR REPLACE TABLE aday_hucreler AS
        SELECT d.h3, d.mahalle_id, m.ad AS mahalle, m.ilce_id, m.ilce, m.ilce_norm,
               d.nufus, d.talep_500, d.rayli_m, d.otobus_m, d.maske_orani, d.merkez_karada, d.aday,
               d.lon, d.lat, d.x, d.y, ST_GeomFromWKB(d.wkb) AS geom
        FROM _hucre_df d JOIN mahalleler m ON m.id = d.mahalle_id
        ORDER BY m.ilce_id, d.h3
    """)
    con.unregister("_hucre_df")

    toplam = float(m_nufus.sum())
    hucre_toplam = float(nufus.sum())
    ozet = {
        "hucre": int(var.sum()), "aday": int(aday.sum()),
        "maskeli": int((var & (maske_orani > MASKE_ESIK)).sum()),
        "dusuk_talep": int((var & merkez_karada & (maske_orani <= MASKE_ESIK) & (talep < MIN_TALEP)).sum()),
        "mahalle_nufus": toplam, "hucre_nufus": hucre_toplam,
        "fark": hucre_toplam - toplam, "maske_km2": float(shapely.area(maske).sum() / 1e6),
        "sure_sn": round(time.time() - t0, 1),
    }
    log(f"  {ozet['hucre']:,} hücre, {ozet['aday']:,} aday ({ozet['maskeli']:,} maskeli, "
        f"{ozet['dusuk_talep']:,} düşük talep); nüfus {hucre_toplam:,.0f} / mahalle toplamı {toplam:,.0f} "
        f"(fark {ozet['fark']:+.1f}); {ozet['sure_sn']} sn")
    return ozet


# ======================================================================================
# 2. puanlama (istek anında)
# ======================================================================================
class AnalizHatasi(ValueError):
    """Kullanıcıya gösterilecek hata (bilinmeyen kategori / ilçe vb.). durum: HTTP kodu."""

    def __init__(self, mesaj: str, durum: int = 400):
        super().__init__(mesaj)
        self.durum = durum


def katla(s: str) -> str:
    """SQL'deki norm() ile aynı katlama: İ/I/ı → i, küçük harf, aksanlar (ç ğ ö ş ü) atılır."""
    import unicodedata
    s = (s or "").replace("İ", "i").replace("I", "i").replace("ı", "i").lower()
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c)).strip()


def bulunma_eki(ad: str) -> str:
    """Türkçe bulunma hâli: Kadıköy'de, Beşiktaş'ta, Esenyurt'ta, Fatih'te, Şile'de, Sarıyer'de.
    Son ünlü özgün metinden okunur (katla() ı ile i'yi ayırt etmez)."""
    unlu = "e"
    for c in reversed(ad.replace("I", "ı").replace("İ", "i").lower()):
        if c in "aıou":
            unlu = "a"
            break
        if c in "eiöü":
            unlu = "e"
            break
    sert = ad[-1].lower() in "fstkçşhp"
    return f"{ad}'{'t' if sert else 'd'}{unlu}"


def soru_uyumu(kategori: str, ilce: str, metin: str, merkez: str | None = None) -> tuple[str, str] | None:
    """Modelin analiz parametreleri kullanıcının yazdıklarına dayanıyor mu? metin: soru + önceki turlar.
    Dayanmıyorsa (sorun, modele geri beslenecek İngilizce mesaj): sorun "kategori" ya da "ilce". Önce kategori
    denetlenir: desteklenmeyen bir yer türünde ilçe sorulmaz. merkez (soruda geçen bir yer) varsa ilçe gerekmez."""
    m = katla(metin)
    if not any(k in m for k in KATEGORI_KELIMELERI.get(kategori, ())):
        return "kategori", (f"The user did not ask about '{kategori}'. Site selection supports only: "
                            f"{', '.join(KATEGORILER)}. For any other kind of place return sql = \"\" without "
                            "analiz, say in Turkish that it is not supported and give an oneri with a supported "
                            "category.")
    if merkez:
        return None
    if not ilce or katla(ilce) not in m:
        return "ilce", f"The user did not name the district '{ilce}'; the analysis needs one."
    return None


RAYLI_AD = {"metro_istasyonu": "metroya", "metrobus_duragi": "metrobüse", "tramvay_duragi": "tramvaya",
            "tren_istasyonu": "trene", "funikuler": "füniküler"}


class HucreVerisi:
    """aday_hucreler ve POI'lerin bellekteki kopyası (sunucu başına bir kez yüklenir, ~20 MB)."""

    def __init__(self, query):
        import numpy as np
        import shapely
        self._query = query
        cols, rows = query("SELECT h3, mahalle, ilce, ilce_norm, nufus, talep_500, rayli_m, otobus_m, x, y, "
                           "lon, lat, ST_AsWKB(geom) FROM aday_hucreler WHERE aday ORDER BY ilce_id, h3")
        if not rows:
            raise AnalizHatasi("Aday hücre yok; scripts/06_build_candidates.py ile üret.", 503)
        kol = list(zip(*rows))
        self.h3 = np.array(kol[0])
        self.mahalle = np.array(kol[1], dtype=object)
        self.ilce = np.array(kol[2], dtype=object)
        self.ilce_norm = np.array(kol[3], dtype=object)
        self.talep = np.array(kol[5], dtype=float)
        self.rayli = np.array(kol[6], dtype=float)
        self.otobus = np.array(kol[7], dtype=float)
        self.x = np.array(kol[8], dtype=float)
        self.y = np.array(kol[9], dtype=float)
        self.lon = np.array(kol[10], dtype=float)
        self.lat = np.array(kol[11], dtype=float)
        self.merkez = shapely.points(self.x, self.y)
        # harita için altıgen köşeleri (6 basamak ≈ 10 cm)
        self.halka = [[[round(a, 6), round(b, 6)] for a, b in shapely.from_wkb(bytes(w)).exterior.coords]
                      for w in kol[12]]
        # Tüm hücrelerin nüfusu (aday olmayanlar dahil): alanın nüfusu ve İstanbul toplamı (doygunluk oranı)
        _, tum = query("SELECT x, y, nufus, ilce_norm FROM aday_hucreler")
        kt = list(zip(*tum))
        self.tum_x = np.array(kt[0], dtype=float)
        self.tum_y = np.array(kt[1], dtype=float)
        self.tum_nufus = np.array(kt[2], dtype=float)
        self.tum_ilce_norm = np.array(kt[3], dtype=object)
        self.toplam_nufus = float(self.tum_nufus.sum())
        self._poi: dict[str, tuple] = {}
        self._rayli = None

    def poi(self, kategori: str):
        """(STRtree, geometriler (metre), ad, ilce, lon, lat) — kategori başına bir kez."""
        if kategori not in self._poi:
            import numpy as np
            import shapely
            _, rows = self._query("SELECT ST_AsWKB(geom_m), ad, ilce, ST_X(ST_Centroid(geom)), "
                                  "ST_Y(ST_Centroid(geom)), kategori FROM poi WHERE kategori = ? ORDER BY id",
                                  [kategori])
            g = np.array([shapely.from_wkb(bytes(r[0])) for r in rows], dtype=object)
            self._poi[kategori] = (shapely.STRtree(g) if len(g) else None, g, [r[1] for r in rows],
                                   [r[2] for r in rows], [r[3] for r in rows], [r[4] for r in rows])
        return self._poi[kategori]

    def rayli_turu(self, noktalar):
        """Noktalara en yakın raylı istasyonun türü (gerekçe metni için)."""
        import numpy as np
        import shapely
        if self._rayli is None:
            q = ", ".join("?" for _ in RAYLI)
            _, rows = self._query(f"SELECT ST_AsWKB(geom_m), kategori FROM poi WHERE kategori IN ({q})", list(RAYLI))
            g = np.array([shapely.from_wkb(bytes(r[0])) for r in rows], dtype=object)
            self._rayli = (shapely.STRtree(g), [r[1] for r in rows])
        agac, tur = self._rayli
        (i, j) = agac.query_nearest(noktalar, all_matches=False)
        out = [None] * len(noktalar)
        for a, b in zip(i, j):
            out[a] = tur[b]
        return out


def yuzdelik(deger, yuksek_iyi: bool = True):
    """0–100 yüzdelik dilim, eşit değerler orta sırayı alır (mahalle karnesindeki mesafelerle aynı):
    100 × (ortalama sıra − 1) / (n − 1). Tek eleman 100. yuksek_iyi=False: küçük değer yüksek yüzdelik."""
    import numpy as np
    v = np.asarray(deger, dtype=float)
    n = len(v)
    if n == 0:
        return v
    if n == 1:
        return np.array([100.0])
    sira = np.argsort(v, kind="mergesort")
    sv = v[sira]
    yeni = np.r_[True, sv[1:] != sv[:-1]]
    grup = np.cumsum(yeni) - 1
    bas = np.flatnonzero(yeni)
    son = np.r_[bas[1:], n] - 1
    ort = (bas + son) / 2.0              # 0 tabanlı ortalama sıra
    r = np.empty(n)
    r[sira] = ort[grup]
    p = 100.0 * r / (n - 1)
    return p if yuksek_iyi else 100.0 - p


def agirliklar(talep=None, rekabet=None, erisim=None) -> dict:
    """Ağırlıkları toplamı 1 olacak şekilde normalize eder. Verilmeyen varsayılanı alır; hepsi 0 olamaz."""
    w = {"talep": talep, "rekabet": rekabet, "erisim": erisim}
    w = {k: VARSAYILAN_AGIRLIK[k] if v is None else float(v) for k, v in w.items()}
    if any(not math.isfinite(v) or v < 0 for v in w.values()):
        raise AnalizHatasi("Ağırlıklar 0 ya da pozitif sayı olmalı.")
    s = sum(w.values())
    if s <= 0:
        raise AnalizHatasi("Ağırlıkların en az biri 0'dan büyük olmalı.")
    return {k: round(v / s, 4) for k, v in w.items()}


def _bin(n: float) -> str:
    return f"{n:,.0f}".replace(",", ".")


def _mesafe(m: float) -> str:
    return f"{m / 1000:.1f} km".replace(".", ",") if m >= 1000 else f"{m:.0f} m"


def gerekce(a: dict, kategori_ad: str) -> str:
    """"500 m içinde 12.400 kişi · en yakın eczane 640 m · metroya 220 m" """
    parca = [f"500 m içinde {_bin(a['talep_500'])} kişi"]
    if a["rakip_m"] is None:
        parca.append(f"İstanbul'da hiç {kategori_ad} yok")
    else:
        parca.append(f"en yakın {kategori_ad} {_mesafe(a['rakip_m'])}"
                     + (f" ({a['rakip_500']} tanesi 500 m içinde)" if a["rakip_500"] else ""))
    rayli = f"{RAYLI_AD.get(a['rayli_tur'], 'raylı sisteme')} {_mesafe(a['rayli_m'])}"
    parca.append(rayli if a["rayli_m"] <= 1000 or a["otobus_m"] >= a["rayli_m"]
                 else f"otobüs durağına {_mesafe(a['otobus_m'])}")
    return " · ".join(parca)


YONELME = {"eczane": "eczaneye", "market": "markete", "kafe": "kafeye", "restoran": "restorana",
           "saglik_merkezi": "sağlık merkezine", "kutuphane": "kütüphaneye", "anaokulu": "anaokuluna"}


def _ondalik(v: float) -> str:
    return f"{v:.1f}".replace(".", ",")


def doygunluk(kategori: str, alan_sayi: int | None, alan_nufus: float | None, ist_sayi: int, ist_nufus: float,
              en_iyi_rakip_m: int | None, merkez: dict | None = None, ilce: str | None = None) -> dict:
    """Analiz alanı doygun mu? Skorlar alan içinde göreli olduğundan doygun bir alanda en iyi aday bile kötü
    olabilir. Eşikler DOYGUNLUK'ta. Dönüş: {uyari, metin, oneri, nedenler, oran_10b, istanbul_10b, alan_nufus,
    alan_sayi, en_iyi_rakip_m}. Tüm İstanbul analizinde (alan_nufus None) oran karşılaştırması yapılmaz."""
    kad = KATEGORILER[kategori]
    ist = ist_sayi * 10000 / ist_nufus if ist_nufus else None
    oran = alan_sayi * 10000 / alan_nufus if alan_nufus else None
    nedenler = []
    if (oran is not None and ist and alan_nufus >= DOYGUNLUK["min_nufus"]
            and oran >= DOYGUNLUK["oran_kat"] * ist):
        nedenler.append("oran")
    if en_iyi_rakip_m is not None and en_iyi_rakip_m < DOYGUNLUK["en_yakin_m"]:
        nedenler.append("mesafe")
    out = {"uyari": bool(nedenler), "metin": None, "sade": None, "oneri": None, "nedenler": nedenler,
           "oran_10b": None if oran is None else round(oran, 2), "istanbul_10b": None if ist is None else round(ist, 2),
           "alan_nufus": None if alan_nufus is None else round(alan_nufus), "alan_sayi": alan_sayi,
           "en_iyi_rakip_m": en_iyi_rakip_m}
    if not nedenler:
        return out
    yer = "Bu çevre" if merkez else "Bu ilçe"
    oranli = oran is not None and bool(ist)
    oran_txt = f"10 bin kişiye {_ondalik(oran)} {kad} (İstanbul ortalaması {_ondalik(ist)})" if oranli else None
    mesafe_txt = f"en iyi aday bile en yakın {YONELME[kategori]} {en_iyi_rakip_m} m" if "mesafe" in nedenler else None
    if "oran" in nedenler:
        metin = f"{yer} {kad} açısından doygun görünüyor: {oran_txt}."
        if mesafe_txt:
            metin += f" {mesafe_txt[0].upper()}{mesafe_txt[1:]}."
    else:
        metin = f"{'Bu çevrede' if merkez else 'Bu ilçede'} rakipten uzak bir nokta yok: {mesafe_txt}" \
                + (f" (10 bin kişiye {_ondalik(oran)} {kad}, İstanbul ortalaması {_ondalik(ist)})." if oranli else ".")
    if merkez:  # daha geniş bir alan öner: ilçe geneli ya da iki kat yarıçap
        r2 = min(merkez["yaricap_m"] * 2, YARICAP_SINIR[1])
        secenek = ([f"{yaricap_metni(r2)} çevresinde"] if r2 > merkez["yaricap_m"] else []) \
            + ([f"{ilce} genelinde"] if ilce else [])
        if secenek:
            metin += f" Daha geniş bir alana bak: {' ya da '.join(secenek)}."
        if ilce:
            out["oneri"] = f"{ilce} genelinde yeni {kad} nereye açılmalı?"
        elif r2 > merkez["yaricap_m"]:
            out["oneri"] = f"{merkez['ad']} çevresinde {yaricap_metni(r2)} içinde yeni {kad} nereye açılmalı?"
    out["metin"] = metin
    # Arayüzün normal modundaki kısa hali (metin: geliştirici modunda)
    nerede = f"{merkez['ad']} çevresinde" if merkez else bulunma_eki(ilce) if ilce else "Bu alanda"
    yakin = f"En uygun yerin bile {en_iyi_rakip_m} m yakınında {kad} var." if "mesafe" in nedenler else None
    if "oran" in nedenler:
        cok = (f"{nerede} {kad} zaten çok: 10 bin kişiye {_ondalik(oran)} {kad}, "
               f"İstanbul ortalaması {_ondalik(ist)}.")
        out["sade"] = f"{cok} {yakin}" if yakin else cok
    else:
        out["sade"] = f"{nerede} {kad} olmayan boş bir nokta pek yok. {yakin}"
    return out


SADE_UYARI = "Bu bir öneri, kesin karar değil."
YONTEM = ("Alanı küçük altıgen hücrelere ayırıp her birini nüfus (talep), aynı türden mevcut yerler (rekabet) ve "
          "toplu taşımaya yakınlık (erişim) ile 0–100 arası puanladım; en iyi yerleri aralarında en az 500 m olacak "
          "şekilde seçtim. Bir göstergedir, yatırım tavsiyesi değildir.")


def sade_cevap(adaylar: list, ilce: str | None) -> dict:
    """Normal moddaki cevap: {cevap: kalın ilk cümle, ek: devamı}. ilce None ise adların yanına ilçe yazılır."""
    from .sade import sirala
    if not adaylar:
        return {"cevap": "Uygun bir yer bulunamadı.", "ek": None}
    adlar = list(dict.fromkeys(a["mahalle"] + ("" if ilce else f" ({a['ilce']})") for a in adaylar))
    kisa = [re.sub(r"\s+mahallesi\b", "", x, flags=re.I) for x in adlar[1:3]]
    ek = f"Ardından {sirala(kisa)} geliyor. " if kisa else ""
    return {"cevap": f"En uygun yer: {adlar[0]}.", "ek": ek + SADE_UYARI}


TAKIP_YARICAP_M = 2000  # merkez çevresindeki analizden sonra önerilen daha geniş daire


def karne_sorusu(ilce: str | None, mahalle: str) -> str:
    """"Kadıköy Göztepe Mahallesi'nin karnesi" (ilçe: aynı adlı mahalleler başka ilçelerde de var)."""
    ad = mahalle if katla(mahalle).endswith("mahallesi") else f"{mahalle} Mahallesi"
    return f"{ilce + ' ' if ilce else ''}{ad}'nin karnesi"


def takip_onerisi(kategori: str, doygun: dict, adaylar: list, merkez: dict | None, ilce: str | None) -> str | None:
    """Yer seçimi cevabının önerisi (modele bırakılmaz; analizdeki alan ve kategoriyle tutarlı):
    1. doygunluk uyarısının önerisi (daha geniş alan / ilçe geneli) varsa o;
    2. merkez çevresinde: aynı merkezde 2 km'lik analiz (zaten ≥ 2 km ise ilçe geneli);
    3. ilçede (ya da başka öneri yoksa): en iyi adayın mahallesinin karnesi."""
    if doygun.get("uyari") and doygun.get("oneri"):
        return doygun["oneri"]
    kad = KATEGORILER[kategori]
    if merkez:
        if merkez["yaricap_m"] < TAKIP_YARICAP_M:
            return f"{merkez['ad']} çevresinde {yaricap_metni(TAKIP_YARICAP_M)} içinde yeni {kad} nereye açılmalı?"
        if ilce:
            return f"{ilce} genelinde yeni {kad} nereye açılmalı?"
    if adaylar and adaylar[0].get("mahalle"):
        return karne_sorusu(adaylar[0].get("ilce"), adaylar[0]["mahalle"])
    return None


def yaricap_metni(m: float) -> str:
    """1000 → "1 km", 1500 → "1,5 km", 500 → "500 m"."""
    return f"{m / 1000:g} km".replace(".", ",") if m >= 1000 else f"{m:.0f} m"


class BosAlan(AnalizHatasi):
    """Merkezin çevresinde aday hücre yok (deniz, orman, park, sanayi alanı)."""

    def __init__(self, yer: dict, yaricap_m: float):
        self.yer, self.yaricap_m = yer, yaricap_m
        super().__init__(f"{yer['ad']} çevresinde ({yaricap_metni(yaricap_m)}) analiz edilecek yerleşim alanı yok: "
                         "bu daire deniz, orman, park ya da sanayi alanında kalıyor.", 404)


def score(veri: HucreVerisi, kategori: str, ilce: str | None = None, n: int = 10,
          agirlik: dict | None = None, ilce_norm: str | None = None,
          merkez: dict | None = None, yaricap_m: float = VARSAYILAN_YARICAP_M) -> dict:
    """Uygunluk skoru (0–100) ve en iyi n aday. ilce_norm: norm(ilce) (çağıran DB'deki norm() ile üretir);
    None ise tüm İstanbul. merkez (places.yer_bul sonucu) verilirse alan, merkezin yaricap_m çevresindeki hücreler
    olur (ilçe sınırından bağımsız) ve yüzdelikler bu alan içinde hesaplanır.
    Dönüş: adaylar (gerekçeli), hucreler ve mevcut (GeoJSON), baslik, istek (aynı analizi yeniden çalıştırmak
    için parametreler: kaydırıcılar ve dışa aktarma)."""
    import numpy as np
    import shapely
    t0 = time.time()
    if kategori not in KATEGORILER:
        raise AnalizHatasi(f"Bu kategori için analiz yok: {kategori}. Kategoriler: {', '.join(KATEGORILER)}")
    w = agirlik or dict(VARSAYILAN_AGIRLIK)
    if merkez is not None:
        dx, dy = veri.x - merkez["x"], veri.y - merkez["y"]
        sec = np.flatnonzero(dx * dx + dy * dy <= yaricap_m ** 2)
        if not len(sec):
            raise BosAlan(merkez, yaricap_m)
    else:
        sec = np.flatnonzero(veri.ilce_norm == ilce_norm) if ilce_norm else np.arange(len(veri.h3))
        if not len(sec):
            raise AnalizHatasi(f"Bu ilçede uygun bir yer yok: {ilce}", 404)
    merkez_n = veri.merkez[sec]

    agac, pg, p_ad, p_ilce, p_lon, p_lat = veri.poi(kategori)
    if agac is None:
        rakip_m = np.full(len(sec), np.inf)
        rakip_500 = np.zeros(len(sec), dtype=int)
    else:
        (i, _), d = agac.query_nearest(merkez_n, return_distance=True, all_matches=False)
        rakip_m = np.empty(len(sec))
        rakip_m[i] = d
        a, _ = agac.query(merkez_n, predicate="dwithin", distance=YARICAP_M)
        rakip_500 = np.bincount(a, minlength=len(sec))

    talep = veri.talep[sec]
    p_talep = yuzdelik(talep)
    p_rekabet = (REKABET_PAYI["uzaklik"] * yuzdelik(np.minimum(rakip_m, 1e9))
                 + REKABET_PAYI["sayi"] * yuzdelik(rakip_500, yuksek_iyi=False))
    p_erisim = (ERISIM_PAYI["rayli"] * yuzdelik(veri.rayli[sec], yuksek_iyi=False)
                + ERISIM_PAYI["otobus"] * yuzdelik(veri.otobus[sec], yuksek_iyi=False))
    skor = w["talep"] * p_talep + w["rekabet"] * p_rekabet + w["erisim"] * p_erisim

    # açgözlü seçim: en yüksek skordan başla, seçilenlere 500 m'den yakın olanları atla (eşitlikte talep)
    sira = np.lexsort((-talep, -skor))
    secilen: list[int] = []
    for k in sira:
        if len(secilen) >= n:
            break
        if secilen:
            dx = veri.x[sec[secilen]] - veri.x[sec[k]]
            dy = veri.y[sec[secilen]] - veri.y[sec[k]]
            if (dx * dx + dy * dy).min() < YARICAP_M ** 2:
                continue
        secilen.append(int(k))

    kad = KATEGORILER[kategori]
    turler = veri.rayli_turu(merkez_n[secilen]) if secilen else []
    adaylar = []
    for s, (k, tur) in enumerate(zip(secilen, turler), 1):
        g = sec[k]
        a = {"sira": s, "h3": str(veri.h3[g]), "skor": round(float(skor[k]), 1),
             "lon": float(veri.lon[g]), "lat": float(veri.lat[g]),
             "mahalle": veri.mahalle[g], "ilce": veri.ilce[g],
             "talep_500": int(round(talep[k])),
             "rakip_m": None if not np.isfinite(rakip_m[k]) else int(round(rakip_m[k])),
             "rakip_500": int(rakip_500[k]),
             "rayli_m": int(veri.rayli[g]), "rayli_tur": tur, "otobus_m": int(veri.otobus[g]),
             "p_talep": round(float(p_talep[k]), 1), "p_rekabet": round(float(p_rekabet[k]), 1),
             "p_erisim": round(float(p_erisim[k]), 1)}
        a["gerekce"] = gerekce(a, kad)
        adaylar.append(a)

    sira_no = {k: s for s, k in enumerate(secilen, 1)}
    hucreler = {"type": "FeatureCollection", "features": [
        {"type": "Feature", "id": int(k),
         "geometry": {"type": "Polygon", "coordinates": [veri.halka[g]]},
         "properties": {"h3": str(veri.h3[g]), "skor": round(float(skor[k]), 1),
                        "talep_500": int(round(talep[k])),
                        "rakip_m": None if not np.isfinite(rakip_m[k]) else int(round(rakip_m[k])),
                        "rakip_500": int(rakip_500[k]), "sira": sira_no.get(int(k))}}
        for k, g in enumerate(sec)]}
    if merkez is not None:
        # mevcut yerler: dairenin 500 m dışına kadar (kenardaki hücrelerin rakipleri de görünsün)
        yakin = set()
        if len(pg):
            yakin = set(np.flatnonzero(shapely.dwithin(pg, shapely.Point(merkez["x"], merkez["y"]),
                                                       yaricap_m + YARICAP_M)).tolist())
        ilce_ad = merkez.get("ilce")
        baslik = f"{merkez['ad']} çevresinde ({yaricap_metni(yaricap_m)}) yeni {kad} için uygun yerler"
        istek = {"kategori": kategori, "merkez": merkez.get("sorgu") or merkez["ad"],
                 "ilce": merkez.get("ilce_filtre"), "yaricap_m": int(yaricap_m), "n": n}
        alan = {"ad": merkez["ad"], "tur": merkez.get("tur"), "ilce": ilce_ad, "lon": merkez["lon"],
                "lat": merkez["lat"], "yaricap_m": int(yaricap_m)}
    else:
        ilce_ad = veri.ilce[sec[0]] if ilce_norm else None
        yakin = None
        baslik = f"{bulunma_eki(ilce_ad)} yeni {kad} için uygun yerler" if ilce_ad else f"Yeni {kad} için uygun yerler"
        istek = {"kategori": kategori, "ilce": ilce_ad, "n": n}
        alan = None
    mevcut = {"type": "FeatureCollection", "features": [
        {"type": "Feature", "geometry": {"type": "Point", "coordinates": [round(p_lon[j], 6), round(p_lat[j], 6)]},
         "properties": {"ad": p_ad[j], "kategori": kategori, "ilce": p_ilce[j]}}
        for j in range(len(pg))
        if (j in yakin if yakin is not None else (ilce_ad is None or p_ilce[j] == ilce_ad))]}

    # Alanın mutlak durumu: 10 bin kişiye düşen yer sayısı (tüm hücrelerin nüfusu, aday olmayanlar dahil)
    if merkez is not None:
        dx, dy = veri.tum_x - merkez["x"], veri.tum_y - merkez["y"]
        alan_nufus = float(veri.tum_nufus[dx * dx + dy * dy <= yaricap_m ** 2].sum())
        alan_sayi = int(shapely.dwithin(pg, shapely.Point(merkez["x"], merkez["y"]), yaricap_m).sum()) if len(pg) else 0
    elif ilce_norm:
        alan_nufus = float(veri.tum_nufus[veri.tum_ilce_norm == ilce_norm].sum())
        alan_sayi = sum(1 for i in p_ilce if i == ilce_ad)
    else:
        alan_nufus, alan_sayi = None, None
    doygun = doygunluk(kategori, alan_sayi, alan_nufus, len(pg), veri.toplam_nufus,
                       adaylar[0]["rakip_m"] if adaylar else None,
                       merkez=alan, ilce=ilce_ad if merkez is None else (merkez.get("ilce") or None))
    out = {
        "tur": "yer_secimi", "kategori": kategori, "kategori_ad": kad, "ilce": ilce_ad, "merkez": alan,
        "baslik": baslik, "istek": istek, "doygunluk": doygun, "yontem": YONTEM,
        "sade": {"baslik": baslik, **sade_cevap(adaylar, ilce_ad)},
        "oneri": takip_onerisi(kategori, doygun, adaylar, alan,
                               ilce_ad if merkez is None else (merkez.get("ilce") or None)),
        "agirlik": w, "n": n, "hucre_sayisi": len(sec), "mevcut_sayisi": len(mevcut["features"]),
        "adaylar": adaylar, "hucreler": hucreler, "mevcut": mevcut,
        "sure_ms": round((time.time() - t0) * 1000),
    }
    out["sonuc"] = aday_tablosu(out)
    return out


# Sohbet cevabındaki tablo (sonuc): adaylar, sorgu sonuçlarıyla aynı biçimde (tablo, harita, dışa aktarma)
TABLO_KOLONLARI = ("sira", "mahalle", "skor", "nufus_500m", "en_yakin_rakip_m", "rakip_500m", "rayli_m",
                   "otobus_m", "gerekce")


def aday_tablosu(res: dict) -> dict:
    rows, features = [], []
    for a in res["adaylar"]:
        row = {"sira": a["sira"], "mahalle": a["mahalle"], "skor": a["skor"], "nufus_500m": a["talep_500"],
               "en_yakin_rakip_m": a["rakip_m"], "rakip_500m": a["rakip_500"], "rayli_m": a["rayli_m"],
               "otobus_m": a["otobus_m"], "gerekce": a["gerekce"]}
        rows.append(row)
        features.append({"type": "Feature", "geometry": {"type": "Point", "coordinates": [a["lon"], a["lat"]]},
                         "properties": row})
    return {"columns": list(TABLO_KOLONLARI), "rows": rows, "row_count": len(rows), "truncated": False,
            "geojson": {"type": "FeatureCollection", "features": features}}


# Dışa aktarma (İndir): adaylar (nokta) + tüm hücreler (altıgen). Shapefile / GeoPackage'da iki ayrı katman;
# CSV / GeoJSON'da tek tablo, "katman" kolonu ayırır (web/index.html ysExportData ile aynı kolonlar).
DISA_KOLONLAR = ("katman",) + TABLO_KOLONLARI + ("h3",)
HUCRE_KOLONLARI = ("sira", "skor", "nufus_500m", "en_yakin_rakip_m", "rakip_500m", "h3")


def disa_aktarim(res: dict) -> dict:
    """score() sonucu → {columns, rows, row_count, truncated, geojson, layers}. layers: export.named_layers girdisi."""
    aday = [{"type": "Feature", "geometry": f["geometry"],
             "properties": {"katman": "aday", **f["properties"], "h3": a["h3"]}}
            for f, a in zip(res["sonuc"]["geojson"]["features"], res["adaylar"])]
    hucre = []
    for f in res["hucreler"]["features"]:
        p = f["properties"]
        props = dict.fromkeys(DISA_KOLONLAR)
        props.update(katman="hucre", sira=p["sira"], skor=p["skor"], nufus_500m=p["talep_500"],
                     en_yakin_rakip_m=p["rakip_m"], rakip_500m=p["rakip_500"], h3=p["h3"])
        hucre.append({"type": "Feature", "geometry": f["geometry"], "properties": props})
    features = aday + hucre
    fc = lambda feats: {"type": "FeatureCollection", "features": feats}  # noqa: E731
    return {"columns": list(DISA_KOLONLAR), "rows": [f["properties"] for f in features],
            "row_count": len(features), "truncated": False, "geojson": fc(features),
            "layers": {"aday": (fc(aday), list(TABLO_KOLONLARI) + ["h3"]),
                       "hucre": (fc(hucre), list(HUCRE_KOLONLARI))}}
