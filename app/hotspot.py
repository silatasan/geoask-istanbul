"""Sıcak nokta analizi: Getis-Ord Gi* (yerel) ve Moran's I (küresel), H3 hücreleri üzerinde.

Analiz birimi aday_hucreler'deki (yer seçimi altyapısı) H3 çözünürlük 9 hücreleridir; İstanbul geneli için
bunların çözünürlük 8 üst hücreleri (parent) kullanılır. Çalışma alanı, bir mahalle poligonuyla kesişen TÜM
hücrelerdir (kıyı hücreleri dahil: merkezi denizde kalan 1.448 hücrede sahil kafeleri, iskeleler var), sayısı 0
olanlar da (sıfırları atlamak ortalamayı ve varyansı bozar, her yer "sıcak" çıkar).

Ölçüler
  yogunluk: hücredeki yer (POI) sayısı.
  nufus:    10 bin kişiye düşen sayı, mahalle karnesindeki ampirik Bayes düzeltmesiyle:
            (sayı + K × ilçe oranı) / (nüfus + K); nüfusu MIN_NUFUS'tan az hücreler dışarıda kalır.

Komşuluk: H3 k-ring (k halka, Gi* için hücrenin kendisi dahil), ikili ağırlık. Komşular çalışma alanıyla
sınırlıdır (denizdeki / alan dışındaki hücreler komşu sayılmaz). k sabit değil, her analizde seçilir
(ArcGIS Incremental Spatial Autocorrelation): K_ARALIK'taki her k için küresel Moran's I z-skoru hesaplanır,
ilk tepe noktası (z'nin iki komşu k'dan da yüksek olduğu k) seçilir; tepe yoksa z'nin en yüksek olduğu k.

Gi* z-skoru (Getis & Ord 1995; ArcGIS Hot Spot Analysis ile aynı), haritada ve tabloda gösterilir:
    z_i = (Σ_j w_ij x_j − x̄ W_i) / (S √((n W_i − W_i²) / (n − 1))),  W_i = Σ_j w_ij,  S² = Σ x²/n − x̄²
Anlamlılık normal yaklaşımdan değil, koşullu permütasyondan gelir (PERMUTASYON kez, sabit TOHUM): hücrenin kendi
değeri sabit tutulur, komşularının değerleri diğer hücrelerden rastgele çekilir; sözde p iki yönlüdür.
Normal yaklaşım çarpık sayılarda (binlerce sıfır, birkaç çok yüksek hücre) gereğinden cömerttir. Çoklu test için
Benjamini-Hochberg FDR (ArcGIS'teki FDR seçeneğinin karşılığı): her güven düzeyi (%99/%95/%90) için BH eşiği
bulunur, hücre geçtiği en yüksek düzeyin sınıfını alır.

Moran's I: aynı k-ring komşuluğu (kendisi hariç), satır standardize; p-değeri rastgeleleştirme varsayımıyla
(Cliff & Ord), iki yönlü. PySAL esda'nın G_Local (star=True, koşullu permütasyon) ve Moran sonuçlarıyla
karşılaştırılır (tests/test_hotspot.py).

h3 (Python) yalnızca hücre kimliği → üst hücre, k-ring ve sınır için kullanılır; hesap numpy'dir.
"""
import math
import re
import time
from collections import OrderedDict

import numpy as np

from .site_selection import KATEGORILER as YER_SECIMI_KATEGORILERI
from .site_selection import AnalizHatasi, bulunma_eki, karne_sorusu

COZUNURLUK = {"istanbul": 8, "ilce": 9}   # İstanbul geneli / ilçe
K_ARALIK = range(1, 7)                     # denenen H3 k-ring halka sayıları (artımsal Moran's I)
PERMUTASYON = 9999                         # koşullu permütasyon sayısı (en küçük sözde p = 2 / 10 000)
# Tepe yoksa k: Moran z eğrisinin düzleştiği ilk k. k → k+1 artışı, ilk adımdaki (1 → 2) artışın
# DUZLESME_ORANI katının altına düşünce orada durulur; en çok DUZLESME_UST_K halka.
DUZLESME_ORANI = 0.25
DUZLESME_UST_K = 4
TOHUM = 12345                              # sabit rastgele tohum: aynı soru aynı sonucu verir
SONUC_ONBELLEK = 32                        # bellekte tutulan analiz sonucu (kategori, ölçü, ilçe)
GUVEN = (0.99, 0.95, 0.90)                 # sınıflar: %99 / %95 / %90 güven (FDR düzeltmeli)
MIN_NUFUS = 200                            # çalışma alanı: bundan az kişi yaşayan (yerleşik olmayan) hücreler dışarıda
EB_ORAN = 0.4                              # ampirik Bayes K = EB_ORAN × dahil hücrelerin medyan nüfusu
#                                            (karnede K = 5.000 ≈ 0,4 × mahalle nüfusu medyanı 12.489)
OLCULER = ("yogunluk", "nufus")
SINIF_AD = {3: "Sıcak nokta – %99 güven", 2: "Sıcak nokta – %95 güven", 1: "Sıcak nokta – %90 güven",
            0: "Anlamsız", -1: "Soğuk nokta – %90 güven", -2: "Soğuk nokta – %95 güven",
            -3: "Soğuk nokta – %99 güven"}

# poi.kategori → (tekil, çoğul, soruda kategoriyi gösteren kökler (katla() edilmiş))
KATEGORILER = {
    "eczane": ("eczane", "eczaneler", ("eczane",)),
    "market": ("market", "marketler", ("market", "bakkal", "supermarket")),
    "kafe": ("kafe", "kafeler", ("kafe", "cafe", "kahve")),
    "restoran": ("restoran", "restoranlar", ("restoran", "restaurant", "lokanta")),
    "park": ("park", "parklar", ("park",)),
    "okul": ("okul", "okullar", ("okul",)),
    "anaokulu": ("anaokulu", "anaokulları", ("anaokul", "kres", "yuva")),
    "universite": ("üniversite", "üniversiteler", ("universite",)),
    "hastane": ("hastane", "hastaneler", ("hastane",)),
    "saglik_merkezi": ("sağlık merkezi", "sağlık merkezleri", ("saglik", "aile hekim", "asm")),
    "kutuphane": ("kütüphane", "kütüphaneler", ("kutuphane",)),
    "cami": ("cami", "camiler", ("cami",)),
    "diger_ibadethane": ("ibadethane", "ibadethaneler", ("ibadethane", "kilise", "sinagog", "cemevi")),
    "akaryakit": ("akaryakıt istasyonu", "akaryakıt istasyonları", ("akaryakit", "benzin")),
    "polis": ("polis noktası", "polis noktaları", ("polis", "karakol")),
    "itfaiye": ("itfaiye", "itfaiye istasyonları", ("itfaiye",)),
    "otobus_duragi": ("otobüs durağı", "otobüs durakları", ("otobus", "durak")),
    "metro_istasyonu": ("metro istasyonu", "metro istasyonları", ("metro",)),
    "toplanma_alani": ("toplanma alanı", "toplanma alanları", ("toplanma",)),
}


# ======================================================================================
# istatistik (numpy)
# ======================================================================================
def _normal_p(z):
    """İki yönlü normal p-değeri: P(|Z| ≥ |z|) = erfc(|z| / √2)."""
    return np.array([math.erfc(abs(v) / math.sqrt(2.0)) for v in np.asarray(z, dtype=float)])


def gi_star(x, i, j):
    """Getis-Ord Gi* z-skorları ve iki yönlü p-değerleri. i, j: komşu çiftleri (her hücre kendisiyle de çift,
    ikili ağırlık). Varyans sıfırsa (ör. hiç yer yok) z = 0, p = 1."""
    x = np.asarray(x, dtype=float)
    n = len(x)
    xbar = x.mean()
    s = math.sqrt(max((x * x).mean() - xbar * xbar, 0.0))
    W = np.bincount(i, minlength=n).astype(float)
    Sx = np.bincount(i, weights=x[j], minlength=n)
    payda = s * np.sqrt(np.maximum(n * W - W * W, 0.0) / (n - 1)) if n > 1 else np.zeros(n)
    z = np.divide(Sx - xbar * W, payda, out=np.zeros(n), where=payda > 0)
    return z, _normal_p(z)


def fdr_esik(p, alpha: float) -> float:
    """Benjamini-Hochberg: p_(k) ≤ α k / m koşulunu sağlayan en büyük p_(k). Hiçbiri sağlamıyorsa -1."""
    ps = np.sort(np.asarray(p, dtype=float))
    m = len(ps)
    if not m:
        return -1.0
    ok = np.flatnonzero(ps <= alpha * np.arange(1, m + 1) / m)
    return float(ps[ok[-1]]) if len(ok) else -1.0


def fdr_q(p):
    """BH düzeltmeli p-değerleri (q): q ≤ α ⇔ p ≤ fdr_esik(p, α)."""
    p = np.asarray(p, dtype=float)
    m = len(p)
    if not m:
        return p
    sira = np.argsort(p)
    q = p[sira] * m / np.arange(1, m + 1)
    q = np.minimum.accumulate(q[::-1])[::-1]
    out = np.empty(m)
    out[sira] = np.minimum(q, 1.0)
    return out


def siniflar(z, p, guven=GUVEN) -> np.ndarray:
    """-3..3: işaret z'den, düzey FDR düzeltmeli eşiklerden (geçilen en yüksek güven düzeyi)."""
    z, p = np.asarray(z), np.asarray(p)
    duzey = np.zeros(len(p), dtype=int)
    for d, g in zip((1, 2, 3), sorted(guven)):          # %90 → 1, %95 → 2, %99 → 3
        esik = fdr_esik(p, 1 - g)
        duzey[(p <= esik) & (esik >= 0)] = d
    return np.where(z > 0, duzey, -duzey)


def moran(x, i, j) -> dict:
    """Küresel Moran's I, satır standardize ağırlık (i, j: kendisi hariç komşu çiftleri, simetrik).
    p rastgeleleştirme varsayımıyla (Cliff & Ord), iki yönlü."""
    x = np.asarray(x, dtype=float)
    n = len(x)
    z = x - x.mean()
    m2 = (z * z).sum()
    derece = np.bincount(i, minlength=n).astype(float)
    if n < 4 or m2 == 0 or not len(i):
        return {"I": None, "beklenen": None, "z": None, "p": None}
    w = 1.0 / derece[i]                                   # satır standardize
    S0 = w.sum()
    I = n / S0 * (w * z[i] * z[j]).sum() / m2
    EI = -1.0 / (n - 1)
    w_ji = 1.0 / derece[j]                                # simetrik komşuluk: w_ji = 1 / derece_j
    S1 = 0.5 * ((w + w_ji) ** 2).sum()
    satir = np.bincount(i, weights=w, minlength=n)
    sutun = np.bincount(j, weights=w, minlength=n)
    S2 = ((satir + sutun) ** 2).sum()
    b2 = n * (z ** 4).sum() / m2 ** 2                     # basıklık
    S02 = S0 * S0
    EI2 = (n * ((n * n - 3 * n + 3) * S1 - n * S2 + 3 * S02)
           - b2 * ((n * n - n) * S1 - 2 * n * S2 + 6 * S02)) / ((n - 1) * (n - 2) * (n - 3) * S02)
    VI = EI2 - EI * EI
    zI = (I - EI) / math.sqrt(VI) if VI > 0 else 0.0
    return {"I": float(I), "beklenen": float(EI), "z": float(zI), "p": float(_normal_p([zI])[0])}


def permutasyon_kimlikleri(n: int, en_cok: int, permutasyon: int = PERMUTASYON, tohum: int = TOHUM) -> np.ndarray:
    """(permutasyon, en_cok) kimlik tablosu: her satır 0..n-2 arasından yerine koymadan çekilmiş en_cok sayı.
    Hücre i için kimlik r, "i hariç" dizideki r. eleman demektir (esda.crand ile aynı kurgu)."""
    rng = np.random.default_rng(tohum)
    en_cok = min(en_cok, n - 1)
    return np.stack([rng.choice(n - 1, size=en_cok, replace=False) for _ in range(permutasyon)])


def kosullu_permutasyon(x, i, j, permutasyon: int = PERMUTASYON, tohum: int = TOHUM, kimlikler=None,
                        parti: int = 2_000_000):
    """Koşullu permütasyon (vektörleştirilmiş). i, j: komşu çiftleri, ikili ağırlık; (i, i) çifti varsa (Gi*)
    hücrenin kendi değeri toplamda sabit kalır, yoksa toplam yalnız komşulardır. Hücre i'nin değeri sabit kalır; c_i komşusunun değerleri, i dışındaki hücrelerden aynı kimlik tablosuyla
    çekilir. S ve x̄ permütasyonda değişmediğinden Gi* z'yi karşılaştırmak toplamı karşılaştırmakla aynıdır.
    Dönüş: (buyuk, kucuk, yon): rastgele toplamların gözlenenden ≥ / ≤ olduğu permütasyon sayısı ve yön
    (+1 gözlenen rastgelelerin ortalamasından büyük, -1 küçük). kimlikler: dışarıdan tablo (esda testi)."""
    x = np.asarray(x, dtype=float)
    n = len(x)
    gozlenen = np.bincount(i, weights=x[j], minlength=n)
    kendi = i == j
    kard = np.bincount(i[~kendi], minlength=n)                       # kendisi hariç komşu sayısı
    sabit = np.bincount(i[kendi], weights=x[j[kendi]], minlength=n)  # (i, i) çifti varsa kendi değeri, yoksa 0
    if kimlikler is None:
        kimlikler = permutasyon_kimlikleri(n, int(kard.max()) if n else 0, permutasyon, tohum)
    P = kimlikler.shape[0]
    buyuk, kucuk = np.zeros(n, dtype=np.int64), np.zeros(n, dtype=np.int64)
    yon = np.zeros(n)
    tol = 1e-9 * (np.abs(x).sum() + 1.0)                             # kayan nokta eşitlikleri
    for c in np.unique(kard):
        hucre = np.flatnonzero(kard == c)
        if c == 0:                                                   # ada: rastgele toplam = kendi değeri
            buyuk[hucre] = kucuk[hucre] = P
            continue
        # "i hariç" dizideki r. eleman gerçek indekste r (r < i) ya da r + 1 (r ≥ i). Bu yüzden hücre i'nin
        # rastgele toplamı = Σ x[r] + Σ_{r ≥ i} (x[r+1] − x[r]). Satır başına kimlikler sıralanıp farkların
        # sonek toplamı alınınca ikinci terim her hücre için bir searchsorted ile bulunur (hücre × komşu
        # sayısı kadar toplama yerine).
        s = np.sort(kimlikler[:, :c], axis=1)                               # (P, c)
        taban = x[s].sum(axis=1)                                            # (P,)
        fark = x[s + 1] - x[s]
        sonek = np.zeros((P, c + 1))
        sonek[:, :c] = np.cumsum(fark[:, ::-1], axis=1)[:, ::-1]            # sonek[p, m] = Σ_{t ≥ m} fark
        satir = np.arange(P)[:, None]
        duz = (s + satir * n).ravel()                                       # satırlar ayrık aralıklarda: sıralı
        adim = max(1, parti // P)
        for b in range(0, len(hucre), adim):
            h = hucre[b:b + adim]
            konum = np.searchsorted(duz, (h[None, :] + satir * n).ravel()).reshape(P, len(h)) - satir * c
            rast = taban[:, None] + sonek[satir, konum] + sabit[h][None, :]  # (P, B)
            g = gozlenen[h][None, :]
            buyuk[h] = (rast >= g - tol).sum(axis=0)
            kucuk[h] = (rast <= g + tol).sum(axis=0)
            yon[h] = np.sign(gozlenen[h] - rast.mean(axis=0))
    return buyuk, kucuk, yon


def p_permutasyon(buyuk, kucuk, permutasyon: int) -> np.ndarray:
    """İki yönlü sözde p: 2 × (uçtaki permütasyon sayısı + 1) / (permütasyon + 1), en çok 1."""
    uc = np.minimum(np.asarray(buyuk), np.asarray(kucuk))
    return np.minimum(1.0, 2.0 * (uc + 1.0) / (permutasyon + 1.0))


def halka_km(res: int, k: int) -> float:
    """k halkanın yaklaşık uzunluğu: komşu iki hücre merkezi arası (ortalama kenar × √3) × k."""
    import h3
    return k * h3.average_hexagon_edge_length(res, unit="km") * math.sqrt(3.0)


def k_sec(egri: list[dict], kural: str = "duzlesme") -> tuple[int, str]:
    """Artımsal Moran's I eğrisinden k ve gerekçesi. Önce ilk tepe (z, iki komşu k'dan da yüksek): "tepe".
    Tepe yoksa (kural = "duzlesme"):
      - eğri ilk adımda artıyorsa, k → k+1 artışının ilk adımdaki artışın DUZLESME_ORANI katının altına
        düştüğü ilk k: "duzlesme"; DUZLESME_UST_K'ya kadar düzleşmezse DUZLESME_UST_K: "ust_sinir";
      - eğri baştan düşüyorsa (yayılım küçük ölçekte en güçlü), DUZLESME_UST_K'ya kadar en yüksek z: "en_yuksek".
    kural = "en_yuksek": tepe yoksa tüm aralıkta en yüksek z (önceki sürüm, karşılaştırma için)."""
    zs = [e["z"] if e["z"] is not None else -math.inf for e in egri]
    for a in range(1, len(zs) - 1):
        if zs[a] > zs[a - 1] and zs[a] > zs[a + 1]:
            return egri[a]["k"], "tepe"
    if kural == "en_yuksek":
        return egri[int(np.argmax(zs))]["k"], "en_yuksek"
    ust = [a for a, e in enumerate(egri) if e["k"] <= DUZLESME_UST_K]
    ilk_artis = zs[1] - zs[0] if len(zs) > 1 else 0.0
    if not math.isfinite(ilk_artis) or ilk_artis <= 0:
        a = max(ust, key=lambda a: zs[a])
        return egri[a]["k"], "en_yuksek"
    for a in ust[1:]:
        if a + 1 >= len(zs) or zs[a + 1] - zs[a] < DUZLESME_ORANI * ilk_artis:
            return egri[a]["k"], "duzlesme"
    return egri[ust[-1]]["k"], "ust_sinir"


def komsu_ciftleri(hucreler: list[str], k: int = 1, kendisi: bool = True):
    """H3 k-ring komşu çiftleri (i, j), yalnızca listedeki hücreler arasında. kendisi: (i, i) çiftleri dahil."""
    import h3
    sira = {h: n for n, h in enumerate(hucreler)}
    ii, jj = [], []
    for a, h in enumerate(hucreler):
        for g in h3.grid_disk(h, k):
            b = sira.get(g)
            if b is not None and (kendisi or b != a):
                ii.append(a)
                jj.append(b)
    return np.array(ii, dtype=np.int64), np.array(jj, dtype=np.int64)


class SicakVeri:
    """Çalışma alanı: aday_hucreler'in kara hücreleri (çözünürlük 9) ve üst hücreleri (çözünürlük 8), bellekte.
    Kara hücresi: bir mahalle poligonuyla kesişen hücre (mahalle_id dolu). POI'ler kategori başına bir kez
    hücrelere atanır (temsil noktası: ST_PointOnSurface)."""

    def __init__(self, query):
        import h3
        self._query = query
        _, rows = query("SELECT h3, mahalle, ilce, ilce_norm, nufus FROM aday_hucreler WHERE mahalle_id IS NOT NULL "
                        "ORDER BY h3")
        if not rows:
            raise ValueError("aday_hucreler boş")
        r9 = {"h3": [r[0] for r in rows], "mahalle": [r[1] for r in rows], "ilce": [r[2] for r in rows],
              "ilce_norm": [r[3] for r in rows], "nufus": np.array([r[4] or 0.0 for r in rows], float)}
        r9["ebeveyn"] = [h3.cell_to_parent(h, COZUNURLUK["istanbul"]) for h in r9["h3"]]
        # çözünürlük 8: kara çocuklarının nüfus toplamı; mahalle / ilçe en kalabalık çocuktan
        grup: dict[str, list[int]] = {}
        for n, e in enumerate(r9["ebeveyn"]):
            grup.setdefault(e, []).append(n)
        anahtar = sorted(grup)
        temsil = [max(grup[e], key=lambda n: (r9["nufus"][n], -n)) for e in anahtar]
        r8 = {"h3": anahtar, "mahalle": [r9["mahalle"][t] for t in temsil], "ilce": [r9["ilce"][t] for t in temsil],
              "ilce_norm": [r9["ilce_norm"][t] for t in temsil],
              "nufus": np.array([r9["nufus"][grup[e]].sum() for e in anahtar])}
        self.cozunurluk = {COZUNURLUK["ilce"]: r9, COZUNURLUK["istanbul"]: r8}
        for d in self.cozunurluk.values():
            d["sira"] = {h: n for n, h in enumerate(d["h3"])}
            d["ilce_norm"] = np.array(d["ilce_norm"], dtype=object)
        self._poi: dict[str, dict] = {}
        self._komsu: dict = {}
        self._sonuc: OrderedDict = OrderedDict()   # hesapla() önbelleği (LRU)

    def sayilar(self, kategori: str, res: int) -> tuple[np.ndarray, int]:
        """Hücre başına yer sayısı (çalışma alanındaki tüm hücreler) ve alan dışında kalan yer sayısı."""
        import h3
        if kategori not in self._poi:
            _, rows = self._query("SELECT ST_Y(ST_PointOnSurface(geom)), ST_X(ST_PointOnSurface(geom)) "
                                  "FROM poi WHERE kategori = ?", [kategori])
            r9 = [h3.latlng_to_cell(lat, lon, COZUNURLUK["ilce"]) for lat, lon in rows]
            self._poi[kategori] = {COZUNURLUK["ilce"]: r9,
                                   COZUNURLUK["istanbul"]: [h3.cell_to_parent(h, COZUNURLUK["istanbul"]) for h in r9]}
        d = self.cozunurluk[res]
        x = np.zeros(len(d["h3"]))
        disarida = 0
        for h in self._poi[kategori][res]:
            n = d["sira"].get(h)
            if n is None:
                disarida += 1
            else:
                x[n] += 1
        return x, disarida

    def komsular(self, res: int, secim: np.ndarray, kendisi: bool, k: int = 1):
        """secim (hücre indeksleri) içindeki k-ring çiftleri; (res, seçim, k) için önbellekli."""
        anahtar = (res, secim.tobytes(), k)
        if anahtar not in self._komsu:
            if len(self._komsu) > 48:
                self._komsu.clear()
            h = self.cozunurluk[res]["h3"]
            self._komsu[anahtar] = komsu_ciftleri([h[n] for n in secim], k, kendisi=True)
        i, j = self._komsu[anahtar]
        return (i, j) if kendisi else (i[i != j], j[i != j])

    def artimsal_moran(self, res: int, secim: np.ndarray, x) -> list[dict]:
        """K_ARALIK'taki her k için küresel Moran's I (ArcGIS Incremental Spatial Autocorrelation)."""
        egri = []
        for k in K_ARALIK:
            m = moran(x, *self.komsular(res, secim, kendisi=False, k=k))
            egri.append({"k": k, "mesafe_km": round(halka_km(res, k), 2),
                         "I": None if m["I"] is None else round(m["I"], 6),
                         "z": None if m["z"] is None else round(m["z"], 4)})
        return egri


def hesapla(veri: SicakVeri, kategori: str, olcu: str = "yogunluk", ilce_norm: str | None = None,
            k_sabit: int | None = None, permutasyon: int = PERMUTASYON, yerlesik: bool = True,
            k_kurali: str = "duzlesme") -> dict:
    """Çalışma alanını kurar, k'yı seçer (artımsal Moran's I; k_sabit verilirse o) ve Gi* / koşullu permütasyon
    / FDR / Moran'ı hesaplar. permutasyon = 0: normal yaklaşım (yalnızca karşılaştırma için). Dönüş: hücre
    dizileri (indeks, h3, x, z, p, q, sınıf, sayı, nüfus) ve özet sayılar. ilce_norm None ise İstanbul geneli
    (çözünürlük 8)."""
    if olcu not in OLCULER:
        raise ValueError(f"olcu: {', '.join(OLCULER)}")
    # Sonuç belirlenimci (sabit tohum): aynı analiz önbellekten gelir (İstanbul geneli k = 6'da ~5 sn sürer).
    anahtar = (kategori, olcu, ilce_norm, k_sabit, permutasyon, yerlesik, k_kurali)
    if anahtar in veri._sonuc:
        veri._sonuc.move_to_end(anahtar)
        return veri._sonuc[anahtar]
    sonuc = _hesapla(veri, kategori, olcu, ilce_norm, k_sabit, permutasyon, yerlesik, k_kurali)
    veri._sonuc[anahtar] = sonuc
    while len(veri._sonuc) > SONUC_ONBELLEK:
        veri._sonuc.popitem(last=False)
    return sonuc


def _hesapla(veri, kategori, olcu, ilce_norm, k_sabit, permutasyon, yerlesik=True, k_kurali="duzlesme") -> dict:
    res = COZUNURLUK["ilce"] if ilce_norm else COZUNURLUK["istanbul"]
    d = veri.cozunurluk[res]
    alan = np.flatnonzero(d["ilce_norm"] == ilce_norm) if ilce_norm else np.arange(len(d["h3"]))
    sayi_tum, disarida = veri.sayilar(kategori, res)
    sayi, nufus = sayi_tum[alan], d["nufus"][alan]           # disarida: hiçbir kara hücresine düşmeyenler
    # Çalışma alanı: yerleşik hücreler (nüfus ≥ MIN_NUFUS), iki ölçüde de. Ormanda, boş arazide, gölde hizmet
    # olmaması bir bulgu değildir; bu hücreler kalırsa her kırsal alan "soğuk nokta" çıkar.
    # yerlesik=False: eski davranış (yoğunlukta tüm kara hücreleri), yalnızca karşılaştırma için.
    dahil = nufus >= MIN_NUFUS if (yerlesik or olcu == "nufus") else np.ones(len(alan), dtype=bool)
    yerlesik_disi_yer = int(sayi[~dahil].sum())
    eb_k = None
    if olcu == "nufus":
        # önsel: hücrenin ilçesinin oranı (alandaki tüm hücreler, karnedeki gibi)
        ilce_ad = d["ilce_norm"][alan]
        onsel = np.zeros(len(alan))
        for i in set(ilce_ad):
            m = ilce_ad == i
            onsel[m] = sayi[m].sum() / nufus[m].sum() if nufus[m].sum() > 0 else 0.0
        eb_k = EB_ORAN * float(np.median(nufus[dahil])) if dahil.any() else 0.0
        x = eb_oran(sayi[dahil], nufus[dahil], onsel[dahil], eb_k)
    else:
        x = sayi[dahil]
    secim = alan[dahil]
    sayi, nufus = sayi[dahil], nufus[dahil]
    if len(secim) < 4:
        raise ValueError("Bu alanda analiz için yeterli veri yok.")
    egri = veri.artimsal_moran(res, secim, x)
    k, k_gerekce = (k_sabit, "sabit") if k_sabit else k_sec(egri, k_kurali)
    i, j = veri.komsular(res, secim, kendisi=True, k=k)
    z, p_normal = gi_star(x, i, j)
    if permutasyon:
        buyuk, kucuk, yon = kosullu_permutasyon(x, i, j, permutasyon)
        p = p_permutasyon(buyuk, kucuk, permutasyon)
    else:                                   # karşılaştırma için: normal yaklaşım
        p, yon = p_normal, z
    sinif = siniflar(yon, p)
    mi, mj = veri.komsular(res, secim, kendisi=False, k=k)
    return {"res": res, "secim": secim, "h3": [d["h3"][n] for n in secim], "x": x, "z": z, "p": p, "q": fdr_q(p),
            "p_normal": p_normal, "k": k, "k_gerekce": k_gerekce, "k_km": halka_km(res, k), "egri": egri,
            "permutasyon": permutasyon,
            "sinif": sinif, "sayi": sayi, "nufus": nufus, "moran": moran(x, mi, mj),
            "alan_hucre": len(alan), "haric_hucre": len(alan) - len(secim), "disarida": disarida, "eb_k": eb_k,
            "yerlesik_disi_yer": yerlesik_disi_yer,
            "mahalle": [d["mahalle"][n] for n in secim], "ilce": [d["ilce"][n] for n in secim]}


# ======================================================================================
# cevap (API ve sohbet)
# ======================================================================================
TABLO_KOLONLARI = ("sinif", "mahalle", "ilce", "z", "p", "p_fdr", "sayi", "nufus", "oran_10b", "h3")


def _ondalik(v: float, nd: int = 2) -> str:
    return f"{v:.{nd}f}".replace(".", ",")


def p_metni(p: float) -> str:
    return "p < 0,001" if p < 0.001 else f"p = {_ondalik(p, 3)}"


def _kisa(mahalle: str | None) -> str:
    m = (mahalle or "").strip()
    return m[: -len(" Mahallesi")] if m.endswith(" Mahallesi") else m


def _en_guclu(r: dict, isaret: int, adet: int = 3) -> list[dict]:
    """Anlamlı sıcak (isaret=1) ya da soğuk (-1) hücrelerden en güçlüleri; aynı mahalle bir kez."""
    aday = np.flatnonzero(r["sinif"] * isaret > 0)
    out, gorulen = [], set()
    for k in aday[np.argsort(-isaret * r["z"][aday])]:
        anahtar = (r["mahalle"][k], r["ilce"][k])
        if anahtar in gorulen:
            continue
        gorulen.add(anahtar)
        out.append({"mahalle": r["mahalle"][k], "ilce": r["ilce"][k], "z": round(float(r["z"][k]), 2),
                    "h3": r["h3"][k]})
        if len(out) >= adet:
            break
    return out


def _halka(h: str) -> list:
    import h3
    ring = [[round(lng, 5), round(lat, 5)] for lat, lng in h3.cell_to_boundary(h)]   # ~1 m
    return ring + [ring[0]]


def disa_aktarim(cevap: dict) -> dict:
    """Dışa aktarma: analizdeki tüm hücreler (anlamsızlar dahil) tek katman, tüm öznitelikleriyle."""
    fc = cevap["sonuc"]["geojson"]
    kolonlar = [c for c in ("h3", "sinif", "sinif_ad", "z", "p", "p_fdr", "sayi", "nufus", "oran_10b", "mahalle",
                            "ilce") if c != "oran_10b" or cevap["olcu"] == "nufus"]
    features = [{**f, "properties": {c: f["properties"][c] for c in kolonlar}} for f in fc["features"]]
    return {"columns": kolonlar, "rows": [f["properties"] for f in features], "row_count": len(features),
            "truncated": False, "geojson": {"type": "FeatureCollection", "features": features}}


ACIK_KOLONLAR = ("h3", "sinif", "sinif_ad", "talep", "arz", "arz_10b", "nufus", "sayi", "I", "p", "p_fdr",
                 "mahalle", "ilce")


def acik_disa_aktarim(cevap: dict) -> dict:
    """Hizmet açığı dışa aktarma: analizdeki tüm hücreler (anlamsızlar dahil) tek katman."""
    fc = cevap["sonuc"]["geojson"]
    features = [{**f, "properties": {c: f["properties"][c] for c in ACIK_KOLONLAR}} for f in fc["features"]]
    return {"columns": list(ACIK_KOLONLAR), "rows": [f["properties"] for f in features],
            "row_count": len(features), "truncated": False,
            "geojson": {"type": "FeatureCollection", "features": features}}


def sorudaki_ilceler(veri: SicakVeri, metin: str) -> list[str]:
    """Metinde (katla() edilmiş) kelime başında geçen ilçe adları: "Kadıköy'de", "Esenyurt'taki", "kadikoyde".
    Boş ilçe İstanbul geneli demek olduğundan, modelin atladığı ilçe sunucuda buradan bulunur."""
    from .site_selection import katla
    m = katla(metin)
    adlar = sorted(set(veri.cozunurluk[COZUNURLUK["ilce"]]["ilce"]) - {None})
    return [a for a in adlar if re.search(r"(?<![a-z0-9])" + re.escape(katla(a)), m)]


def komsuluk_metni(k: int, km: float, gerekce: str) -> str:
    """"komşuluk: 3 halka ≈ 1,2 km, Moran's I'nın tepe yaptığı mesafe" (cevapta, lejantta ve README'de)."""
    halka = f"komşuluk: {k} halka ≈ {_ondalik(km, 1)} km"
    if gerekce == "tepe":
        return f"{halka}, Moran's I'nın tepe yaptığı mesafe"
    if gerekce == "duzlesme":
        return f"{halka}; Moran's I'da tepe yok, eğrinin düzleştiği mesafe seçildi"
    if gerekce == "ust_sinir":
        return (f"{halka}; Moran's I'da tepe yok ve eğri {DUZLESME_UST_K} halkaya kadar düzleşmedi, "
                f"üst sınır seçildi")
    if gerekce == "en_yuksek":
        return f"{halka}; Moran's I'da tepe yok, z-skorunun en yüksek olduğu mesafe"
    return halka


def moran_yorumu(m: dict) -> str:
    if m["I"] is None:
        return "küresel kümelenme hesaplanamadı"
    if m["p"] < 0.05:
        return "anlamlı biçimde kümelenmiş" if m["I"] > m["beklenen"] else "anlamlı biçimde dağınık (düzenli)"
    return "rastgele bir dağılımdan ayırt edilemiyor"


def sicak_nokta(veri: SicakVeri, kategori: str, olcu: str = "yogunluk", ilce: str | None = None,
                ilce_norm: str | None = None) -> dict:
    """Sıcak nokta analizi cevabı: hücre sınıfları ve z-skorları (sonuc.geojson, haritada ve dışa aktarmada),
    sınıf sayıları, en güçlü sıcak / soğuk noktaların mahalleleri, Moran's I, özet metni, başlık, öneri."""
    t0 = time.time()
    if kategori not in KATEGORILER:
        raise AnalizHatasi(f"Bu kategori için sıcak nokta analizi yok: {kategori}. "
                           f"Kategoriler: {', '.join(KATEGORILER)}")
    if olcu not in OLCULER:
        raise AnalizHatasi(f"Ölçü yogunluk ya da nufus olmalı: {olcu}")
    tekil, cogul, _ = KATEGORILER[kategori]
    if ilce_norm and ilce_norm not in set(veri.cozunurluk[COZUNURLUK["ilce"]]["ilce_norm"]):
        raise AnalizHatasi(f"İlçe bulunamadı: {ilce}", 404)
    try:
        r = hesapla(veri, kategori, olcu, ilce_norm)
    except ValueError as e:
        raise AnalizHatasi(str(e), 404) from e
    nufus_olcu = olcu == "nufus"
    features, rows = [], []
    for k, h in enumerate(r["h3"]):
        props = {"h3": h, "sinif": int(r["sinif"][k]), "sinif_ad": SINIF_AD[int(r["sinif"][k])],
                 "mahalle": r["mahalle"][k], "ilce": r["ilce"][k], "z": round(float(r["z"][k]), 3),
                 "p": float(f"{r['p'][k]:.4g}"), "p_fdr": float(f"{r['q'][k]:.4g}"), "sayi": int(r["sayi"][k]),
                 "nufus": int(round(r["nufus"][k])),
                 "oran_10b": round(float(r["x"][k]), 2) if nufus_olcu else None}
        features.append({"type": "Feature", "id": k, "geometry": {"type": "Polygon", "coordinates": [_halka(h)]},
                         "properties": props})
    onemli = sorted((f["properties"] for f in features if f["properties"]["sinif"]), key=lambda p: -abs(p["z"]))
    rows = onemli[:200]

    sayim = {str(s): int((r["sinif"] == s).sum()) for s in SINIF_AD}
    sicak, soguk = _en_guclu(r, 1), _en_guclu(r, -1)
    m = r["moran"]
    alan = f"{ilce}" if ilce_norm else "İstanbul"
    alan_ici = f"{bulunma_eki(ilce)}" if ilce_norm else "İstanbul genelinde"
    adlar = (lambda ls: ", ".join(_kisa(x["mahalle"]) if ilce_norm else f"{_kisa(x['mahalle'])} ({x['ilce']})"
                                  for x in ls))
    olcu_metni = " 10 bin kişiye düşen sayı bakımından" if nufus_olcu else ""
    ozet = f"{cogul[0].upper()}{cogul[1:]} {alan_ici}{olcu_metni} {moran_yorumu(m)}"
    if m["I"] is not None:
        ozet += f" (Moran's I = {_ondalik(m['I'])}, {p_metni(m['p'])})"
    ozet += "."
    ozet += f" En güçlü sıcak noktalar: {adlar(sicak)}." if sicak else " Anlamlı sıcak nokta yok."
    ozet += f" En güçlü soğuk noktalar: {adlar(soguk)}." if soguk else " Anlamlı soğuk nokta yok."
    bulgu = ozet   # yöntem cümlesi olmadan (arayüzde yöntem lejantta)
    km = komsuluk_metni(r["k"], r["k_km"], r["k_gerekce"])
    ozet += f" {km[0].upper()}{km[1:]}."
    baslik = f"Sıcak nokta analizi: {cogul} ({alan}{', 10 bin kişiye' if nufus_olcu else ''})"

    out = {
        "tur": "sicak_nokta", "kategori": kategori, "kategori_ad": tekil, "kategori_cogul": cogul,
        "ilce": ilce if ilce_norm else None, "olcu": olcu, "cozunurluk": r["res"], "k": r["k"],
        "k_km": round(r["k_km"], 2), "k_gerekce": r["k_gerekce"], "moran_egrisi": r["egri"],
        "permutasyon": r["permutasyon"], "tohum": TOHUM,
        "komsuluk": komsuluk_metni(r["k"], r["k_km"], r["k_gerekce"]),
        "guven": list(GUVEN), "fdr": True, "min_nufus": MIN_NUFUS,
        "yerlesik_disi_yer": r["yerlesik_disi_yer"],
        "eb_k": None if r["eb_k"] is None else round(r["eb_k"], 1),
        "hucre_sayisi": len(features), "haric_hucre": r["haric_hucre"], "alan_disi_yer": r["disarida"],
        "toplam_sayi": int(r["sayi"].sum()), "sinif_sayilari": sayim,
        "sicak_sayisi": int((r["sinif"] > 0).sum()), "soguk_sayisi": int((r["sinif"] < 0).sum()),
        "en_sicak": sicak, "en_soguk": soguk,
        "moran": {**{k: (None if v is None else round(v, 6)) for k, v in m.items()}, "yorum": moran_yorumu(m)},
        "ozet": ozet, "bulgu": bulgu, "baslik": baslik, "yontem": YONTEM_SICAK,
        "sade": sade_sicak(kategori, olcu, sicak, soguk, ilce if ilce_norm else None),
        "istek": {"tur": "sicak_nokta", "kategori": kategori, "ilce": ilce if ilce_norm else None, "olcu": olcu},
        "oneri": takip_onerisi(kategori, olcu, sicak, soguk, ilce if ilce_norm else None),
        "sure_ms": round((time.time() - t0) * 1000),
    }
    out["sonuc"] = {"columns": [c for c in TABLO_KOLONLARI if nufus_olcu or c != "oran_10b"], "rows": rows,
                    "row_count": len(features), "truncated": False,
                    "geojson": {"type": "FeatureCollection", "features": features}}
    return out


YONTEM_SICAK = ("Sıcak nokta, benzer yüksek değerlerin istatistiksel olarak anlamlı biçimde bir araya geldiği yerdir; "
                "yalnızca yoğun bir yer değildir. Soğuk nokta düşük değerlerin kümesidir.")
YONTEM_ACIK = ("Hizmet açığı, çevresinde çok kişi yaşayan ama nüfusa göre bu hizmetin istatistiksel olarak anlamlı "
               "biçimde az olduğu yerdir.")


def _sade_adlar(liste: list, ilce: str | None) -> str:
    from .sade import sirala
    return sirala([_kisa(x["mahalle"]) + ("" if ilce else f" ({x['ilce']})") for x in liste[:3]])


def sade_sicak(kategori: str, olcu: str, sicak: list, soguk: list, ilce: str | None) -> dict:
    """Normal moddaki cevap (yöntem ve sayı yok): {baslik, cevap: kalın ilk cümle, ek: devamı}."""
    tekil, cogul, _ = KATEGORILER[kategori]
    yer = bulunma_eki(ilce) if ilce else "İstanbul'da"
    gore = "nüfusa göre " if olcu == "nufus" else ""
    if sicak:
        cevap = f"{yer} {gore}{cogul} en çok {_sade_adlar(sicak, ilce)} çevresinde toplanmış."
    else:
        cevap = f"{yer} {gore}{cogul} belirgin biçimde bir yerde toplanmamış."
    return {"baslik": f"{yer} {gore}{tekil} yoğunluğu", "cevap": cevap,
            "ek": f"En seyrek olduğu yerler: {_sade_adlar(soguk, ilce)}." if soguk else None}


def sade_acik(kategori: str, bolgeler: list, acik_nufus: int, ilce: str | None) -> dict:
    """Hizmet açığının normal moddaki cevabı; biçimi sade_sicak ile aynı."""
    tekil = KATEGORILER[kategori][0]
    yer = bulunma_eki(ilce) if ilce else "İstanbul'da"
    baslik = f"{yer} {tekil} eksik olan yerler"
    if not bolgeler:
        return {"baslik": baslik, "cevap": f"{yer} {tekil} eksiği belirgin olan bir yer yok.", "ek": None}
    nufus = f"{round(acik_nufus, -3) if acik_nufus >= 1000 else acik_nufus:,}".replace(",", ".")
    return {"baslik": baslik, "cevap": f"{yer} {tekil} en çok {_sade_adlar(bolgeler, ilce)} çevresinde eksik.",
            "ek": f"{tekil[0].replace('i', 'İ').upper()}{tekil[1:]} eksik olan yerlerde yaklaşık {nufus} kişi yaşıyor."}


def takip_onerisi(kategori: str, olcu: str, sicak: list, soguk: list, ilce: str | None) -> str | None:
    """Sunucunun önerisi (modelin değil), analizdeki alan ve kategoriyle tutarlı:
    nüfusa göre bir soğuk nokta varsa (ve yer seçimi bu kategoriyi destekliyorsa) orada yeni yer seçimi;
    nüfusa göre ilçe analizinde soğuk nokta yoksa ilçede yer seçimi; değilse en güçlü sıcak (yoksa soğuk)
    noktanın mahallesinin karnesi."""
    kad = KATEGORILER[kategori][0]
    yer_secimi = kategori in YER_SECIMI_KATEGORILERI
    if olcu == "nufus" and yer_secimi:
        if soguk:
            s = soguk[0]
            return f"{s['ilce']} {s['mahalle']} çevresinde yeni {kad} nereye açılmalı?"
        if ilce:
            return f"{bulunma_eki(ilce)} yeni {kad} nereye açılmalı?"
    for ls in (sicak, soguk):
        if ls:
            return karne_sorusu(ls[0]["ilce"], ls[0]["mahalle"])
    return None


def eb_oran(sayi, nufus, onsel, K: float):
    """Ampirik Bayes düzeltmeli 10 bin kişiye düşen sayı: (sayı + K × önsel oran) / (nüfus + K) × 10 000.
    onsel: kişi başına oran (her hücrenin ilçesinin oranı)."""
    return (np.asarray(sayi, float) + K * np.asarray(onsel, float)) / (np.asarray(nufus, float) + K) * 10000


# ======================================================================================
# hizmet açığı: çift değişkenli yerel Moran (bivariate LISA; ArcGIS Cluster and Outlier Analysis'in karşılığı)
# ======================================================================================
# Talep: hücrenin k-halkasında (kendisi dahil) yaşayan nüfus. Arz: aynı halkadaki yer (POI) sayısı.
# I_i = (n − 1) · z(talep)_i · gecikme_i / Σ z(talep)², gecikme_i = z(arz)'ın halka ortalaması (esda
# Moran_Local_BV ile aynı tanım). Anlamlılık: koşullu permütasyon (talep ve hücrenin kendi arzı sabit, halkadaki
# diğer hücrelerin arzı karıştırılır), iki yönlü sözde p, Benjamini-Hochberg FDR (ACIK_FDR).
ACIK_FDR = 0.05
ACIK_SINIF = {   # kod → (ad, talep yüksek mi, arz yüksek mi)
    "acik": ("Hizmet açığı (yüksek talep – düşük arz)", True, False),
    "yuksek_yuksek": ("Yüksek talep – yüksek arz", True, True),
    "dusuk_dusuk": ("Düşük talep – düşük arz", False, False),
    "dusuk_yuksek": ("Düşük talep – yüksek arz", False, True),
    "anlamsiz": ("Anlamlı değil", None, None),
}


def bv_lisa(x, y, i, j, permutasyon: int = PERMUTASYON, kimlikler=None) -> dict:
    """Çift değişkenli yerel Moran: x (odak, burada talep) ile y'nin (arz) mekânsal gecikmesi. i, j: komşu
    çiftleri (satır standardize; (i, i) çifti varsa hücrenin kendi y'si gecikmeye girer ve permütasyonda sabit
    kalır). Dönüş: I, zx, gecikme, iki yönlü permütasyon p'si ve esda karşılaştırması için ≥ / ≤ sayıları."""
    x, y = np.asarray(x, float), np.asarray(y, float)
    n = len(x)
    zx = (x - x.mean()) / (x.std() or 1.0)
    zy = (y - y.mean()) / (y.std() or 1.0)
    derece = np.bincount(i, minlength=n).astype(float)
    gecikme = np.divide(np.bincount(i, weights=zy[j], minlength=n), derece, out=np.zeros(n), where=derece > 0)
    I = (n - 1) * zx * gecikme / ((zx * zx).sum() or 1.0)
    # S ve ortalama permütasyonda değişmez: gecikmeyi karşılaştırmak halka toplamını karşılaştırmakla aynı
    buyuk, kucuk, _ = kosullu_permutasyon(y, i, j, permutasyon, kimlikler=kimlikler)
    P = permutasyon if kimlikler is None else kimlikler.shape[0]
    return {"I": I, "zx": zx, "gecikme": gecikme, "buyuk": buyuk, "kucuk": kucuk,
            "p": p_permutasyon(buyuk, kucuk, P)}


def acik_siniflari(zx, gecikme, q, alfa: float = ACIK_FDR) -> np.ndarray:
    """Kadranlar (talep: zx, arz: gecikme); FDR düzeltmeli q > alfa ise "anlamsiz"."""
    out = np.full(len(zx), "anlamsiz", dtype=object)
    for kod, (_, talep_yuksek, arz_yuksek) in ACIK_SINIF.items():
        if talep_yuksek is None:
            continue
        m = ((zx > 0) == talep_yuksek) & ((gecikme > 0) == arz_yuksek) & (q <= alfa)
        out[m] = kod
    return out


ACIK_ARZ = ("oran", "sayi")


def acik_hesapla(veri: SicakVeri, kategori: str, ilce_norm: str | None = None, arz: str = "oran",
                 permutasyon: int = PERMUTASYON) -> dict:
    """Hizmet açığı analizi, yerleşik hücrelerde. arz = "oran" (varsayılan): hücrenin 10 bin kişiye düşen yer
    sayısı (ampirik Bayes, "nüfusa göre" ölçüsüyle aynı), k bu ölçünün artımsal Moran's I'sından. arz = "sayi":
    ham yer sayısı, k yoğunluk ölçüsünden. Ham sayıda talep ile arz birlikte artar (eczaneler nüfusu izler),
    anlamlı hücreler çoğunlukla yüksek–yüksek / düşük–düşük çıkar; açık için oran daha doğrudan bir ölçüdür."""
    if arz not in ACIK_ARZ:
        raise ValueError(f"arz: {', '.join(ACIK_ARZ)}")
    anahtar = ("acik", kategori, ilce_norm, arz, permutasyon)
    if anahtar in veri._sonuc:
        veri._sonuc.move_to_end(anahtar)
        return veri._sonuc[anahtar]
    temel = hesapla(veri, kategori, "nufus" if arz == "oran" else "yogunluk", ilce_norm)  # alan, k, gerekçe
    res, secim, k = temel["res"], temel["secim"], temel["k"]
    nufus, sayi = temel["nufus"], temel["sayi"]
    i, j = veri.komsular(res, secim, kendisi=True, k=k)
    talep = np.bincount(i, weights=nufus[j], minlength=len(secim))
    halka_sayi = np.bincount(i, weights=sayi[j], minlength=len(secim))
    bv = bv_lisa(talep, temel["x"], i, j, permutasyon)
    q = fdr_q(bv["p"])
    sonuc = {**{k_: temel[k_] for k_ in ("res", "secim", "h3", "k", "k_gerekce", "k_km", "egri", "mahalle", "ilce",
                                           "alan_hucre", "haric_hucre", "disarida", "yerlesik_disi_yer", "eb_k")},
             "arz_olcu": arz, "nufus": nufus, "sayi": sayi, "talep": talep, "arz": halka_sayi,
             "arz_oran": halka_sayi / np.maximum(talep, 1.0) * 10000, "I": bv["I"], "zx": bv["zx"],
             "gecikme": bv["gecikme"], "p": bv["p"], "q": q, "sinif": acik_siniflari(bv["zx"], bv["gecikme"], q),
             "permutasyon": permutasyon}
    veri._sonuc[anahtar] = sonuc
    while len(veri._sonuc) > SONUC_ONBELLEK:
        veri._sonuc.popitem(last=False)
    return sonuc


def acik_bolgeleri(r: dict, adet: int = 5) -> list[dict]:
    """Hizmet açığı hücreleri mahalleye göre: açık hücrelerinde yaşayan nüfusa göre azalan."""
    grup: dict = {}
    for n in np.flatnonzero(r["sinif"] == "acik"):
        g = grup.setdefault((r["mahalle"][n], r["ilce"][n]), {"mahalle": r["mahalle"][n], "ilce": r["ilce"][n],
                                                              "hucre": 0, "nufus": 0.0, "talep": 0.0, "arz": 0.0,
                                                              "h3": r["h3"][n], "_I": 0.0})
        g["hucre"] += 1
        g["nufus"] += float(r["nufus"][n])
        if abs(r["I"][n]) > g["_I"]:     # temsil: en güçlü hücre (halkasındaki talep ve arz)
            g.update(_I=abs(float(r["I"][n])), h3=r["h3"][n], talep=float(r["talep"][n]), arz=float(r["arz"][n]),
                     arz_oran=round(float(r["arz_oran"][n]), 2))
    out = sorted(grup.values(), key=lambda g: -g["nufus"])[:adet]
    return [{k: (round(v) if k in ("nufus", "talep", "arz") else v) for k, v in g.items() if k != "_I"}
            for g in out]


def hizmet_acigi(veri: SicakVeri, kategori: str, ilce: str | None = None, ilce_norm: str | None = None,
                 arz: str = "oran") -> dict:
    """Hizmet açığı cevabı (API; sohbet ve arayüz sonra): hücre sınıfları (GeoJSON), sınıf sayıları, en büyük
    açık bölgeleri (mahalle, açık hücrelerde yaşayan nüfus, halkadaki talep ve arz), k ve gerekçesi, özet, öneri."""
    t0 = time.time()
    if kategori not in KATEGORILER:
        raise AnalizHatasi(f"Bu kategori için hizmet açığı analizi yok: {kategori}. "
                           f"Kategoriler: {', '.join(KATEGORILER)}")
    if arz not in ACIK_ARZ:
        raise AnalizHatasi(f"arz oran ya da sayi olmalı: {arz}")
    if ilce_norm and ilce_norm not in set(veri.cozunurluk[COZUNURLUK["ilce"]]["ilce_norm"]):
        raise AnalizHatasi(f"İlçe bulunamadı: {ilce}", 404)
    tekil, cogul, _ = KATEGORILER[kategori]
    try:
        r = acik_hesapla(veri, kategori, ilce_norm, arz)
    except ValueError as e:
        raise AnalizHatasi(str(e), 404) from e
    features = []
    for n, h in enumerate(r["h3"]):
        s = r["sinif"][n]
        props = {"h3": h, "sinif": s, "sinif_ad": ACIK_SINIF[s][0], "mahalle": r["mahalle"][n], "ilce": r["ilce"][n],
                 "talep": int(round(r["talep"][n])), "arz": int(round(r["arz"][n])),
                 "arz_10b": round(float(r["arz_oran"][n]), 2), "nufus": int(round(r["nufus"][n])),
                 "sayi": int(r["sayi"][n]), "I": round(float(r["I"][n]), 3), "p": float(f"{r['p'][n]:.4g}"),
                 "p_fdr": float(f"{r['q'][n]:.4g}")}
        features.append({"type": "Feature", "id": n, "geometry": {"type": "Polygon", "coordinates": [_halka(h)]},
                         "properties": props})
    sayim = {kod: int((r["sinif"] == kod).sum()) for kod in ACIK_SINIF}
    bolgeler = acik_bolgeleri(r)
    acik_nufus = int(round(float(r["nufus"][r["sinif"] == "acik"].sum())))
    alan_ici = bulunma_eki(ilce) if ilce_norm else "İstanbul genelinde"
    km = komsuluk_metni(r["k"], r["k_km"], r["k_gerekce"])
    arz_metni = f"halkada 10 bin kişiye düşen {tekil} sayısı" if arz == "oran" else f"halkadaki {tekil} sayısı"
    if bolgeler:
        adlar = ", ".join(_kisa(b["mahalle"]) if ilce_norm else f"{_kisa(b['mahalle'])} ({b['ilce']})"
                          for b in bolgeler[:3])
        nufus_metni = f"{acik_nufus:,}".replace(",", ".")
        ozet = (f"{alan_ici} {tekil} hizmet açığı olan {sayim['acik']} hücre var; bu hücrelerde yaklaşık "
                f"{nufus_metni} kişi yaşıyor. En büyük açık: {adlar}.")
        ozet = ozet[0].upper() + ozet[1:]
    else:
        ozet = (f"{alan_ici[0].upper()}{alan_ici[1:]} {tekil} için istatistiksel olarak anlamlı bir hizmet açığı "
                f"bulunamadı (çevresine göre belirgin biçimde az {tekil} olan kalabalık bölge yok).")
    bulgu = ozet   # yöntem cümlesi olmadan (arayüzde yöntem lejantta)
    ozet += (f" Talep: halkadaki nüfus; arz: {arz_metni}. {km[0].upper()}{km[1:]}.")
    oneri = None
    if bolgeler:
        b = bolgeler[0]
        oneri = (f"{b['ilce']} {b['mahalle']} çevresinde yeni {tekil} nereye açılmalı?"
                 if kategori in YER_SECIMI_KATEGORILERI else karne_sorusu(b["ilce"], b["mahalle"]))
    kolonlar = ["sinif", "mahalle", "ilce", "talep", "arz", "arz_10b", "nufus", "sayi", "I", "p", "p_fdr", "h3"]
    onemli = sorted((f["properties"] for f in features if f["properties"]["sinif"] != "anlamsiz"),
                    key=lambda p: (p["sinif"] != "acik", -abs(p["I"])))
    return {
        "tur": "hizmet_acigi", "kategori": kategori, "kategori_ad": tekil, "kategori_cogul": cogul,
        "ilce": ilce if ilce_norm else None, "arz_olcu": arz, "cozunurluk": r["res"], "k": r["k"],
        "k_km": round(r["k_km"], 2), "k_gerekce": r["k_gerekce"], "komsuluk": km, "moran_egrisi": r["egri"],
        "permutasyon": r["permutasyon"], "tohum": TOHUM, "fdr": ACIK_FDR, "min_nufus": MIN_NUFUS,
        "hucre_sayisi": len(features), "haric_hucre": r["haric_hucre"], "yerlesik_disi_yer": r["yerlesik_disi_yer"],
        "sinif_sayilari": sayim, "acik_sayisi": sayim["acik"], "acik_nufus": acik_nufus, "acik_bolgeleri": bolgeler,
        "ozet": ozet, "bulgu": bulgu, "baslik": f"Hizmet açığı: {tekil} ({ilce if ilce_norm else 'İstanbul'})",
        "yontem": YONTEM_ACIK, "sade": sade_acik(kategori, bolgeler, acik_nufus, ilce if ilce_norm else None),
        "istek": {"tur": "hizmet_acigi", "kategori": kategori, "ilce": ilce if ilce_norm else None, "arz": arz},
        "oneri": oneri, "sure_ms": round((time.time() - t0) * 1000),
        "sonuc": {"columns": kolonlar, "rows": onemli[:200], "row_count": len(features), "truncated": False,
                  "geojson": {"type": "FeatureCollection", "features": features}},
    }
