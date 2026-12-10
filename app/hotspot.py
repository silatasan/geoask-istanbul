"""Sıcak nokta analizi: Getis-Ord Gi* (yerel) ve Moran's I (küresel), H3 hücreleri üzerinde.

Analiz birimi aday_hucreler'deki (yer seçimi altyapısı) H3 çözünürlük 9 hücreleridir; İstanbul geneli için
bunların çözünürlük 8 üst hücreleri (parent) kullanılır. Çalışma alanı, bir mahalle poligonuyla kesişen TÜM
hücrelerdir (kıyı hücreleri dahil: merkezi denizde kalan 1.448 hücrede sahil kafeleri, iskeleler var), sayısı 0
olanlar da (sıfırları atlamak ortalamayı ve varyansı bozar, her yer "sıcak" çıkar).

Ölçüler
  yogunluk: hücredeki yer (POI) sayısı.
  nufus:    10 bin kişiye düşen sayı, mahalle karnesindeki ampirik Bayes düzeltmesiyle:
            (sayı + K × ilçe oranı) / (nüfus + K); nüfusu MIN_NUFUS'tan az hücreler dışarıda kalır.

Komşuluk: H3 k-ring (K_KOMSU halka, hücrenin kendisi dahil: Gi* tanımı), ikili ağırlık. Komşular çalışma alanıyla
sınırlıdır (denizdeki / alan dışındaki hücreler komşu sayılmaz).

Gi* z-skoru (Getis & Ord 1995; ArcGIS Hot Spot Analysis ile aynı):
    z_i = (Σ_j w_ij x_j − x̄ W_i) / (S √((n W_i − W_i²) / (n − 1))),  W_i = Σ_j w_ij,  S² = Σ x²/n − x̄²
p-değerleri iki yönlü normal; çoklu test için Benjamini-Hochberg FDR (ArcGIS'teki FDR seçeneğinin karşılığı):
her güven düzeyi (%99/%95/%90) için BH eşiği bulunur, hücre geçtiği en yüksek düzeyin sınıfını alır.

Moran's I: aynı k-ring komşuluğu (kendisi hariç), satır standardize; p-değeri rastgeleleştirme varsayımıyla
(Cliff & Ord), iki yönlü. PySAL esda'nın G_Local (star=True) ve Moran sonuçlarıyla karşılaştırılır
(tests/test_hotspot.py).

h3 (Python) yalnızca hücre kimliği → üst hücre, k-ring ve sınır için kullanılır; hesap numpy'dir.
"""
import math

import numpy as np

COZUNURLUK = {"istanbul": 8, "ilce": 9}   # İstanbul geneli / ilçe
K_KOMSU = 1                                # H3 k-ring halkası (Gi* için hücrenin kendisi de dahil)
GUVEN = (0.99, 0.95, 0.90)                 # sınıflar: %99 / %95 / %90 güven (FDR düzeltmeli)
MIN_NUFUS = 200                            # "nüfusa göre" ölçüde bundan az kişi yaşayan hücreler dışarıda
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


def komsu_ciftleri(hucreler: list[str], k: int = K_KOMSU, kendisi: bool = True):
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

    def komsular(self, res: int, secim: np.ndarray, kendisi: bool):
        """secim (hücre indeksleri) içindeki k-ring çiftleri; (res, seçim, kendisi) için önbellekli."""
        anahtar = (res, secim.tobytes(), kendisi)
        if anahtar not in self._komsu:
            if len(self._komsu) > 64:
                self._komsu.clear()
            h = self.cozunurluk[res]["h3"]
            self._komsu[anahtar] = komsu_ciftleri([h[n] for n in secim], K_KOMSU, kendisi)
        return self._komsu[anahtar]


def hesapla(veri: SicakVeri, kategori: str, olcu: str = "yogunluk", ilce_norm: str | None = None) -> dict:
    """Çalışma alanını kurar ve Gi* / FDR / Moran'ı hesaplar. Dönüş: hücre dizileri (indeks, h3, x, z, p, q,
    sınıf, sayı, nüfus) ve özet sayılar. ilce_norm None ise İstanbul geneli (çözünürlük 8)."""
    if olcu not in OLCULER:
        raise ValueError(f"olcu: {', '.join(OLCULER)}")
    res = COZUNURLUK["ilce"] if ilce_norm else COZUNURLUK["istanbul"]
    d = veri.cozunurluk[res]
    alan = np.flatnonzero(d["ilce_norm"] == ilce_norm) if ilce_norm else np.arange(len(d["h3"]))
    sayi_tum, disarida = veri.sayilar(kategori, res)
    sayi, nufus = sayi_tum[alan], d["nufus"][alan]           # disarida: hiçbir kara hücresine düşmeyenler
    eb_k = None
    if olcu == "nufus":
        # önsel: hücrenin ilçesinin oranı (tüm hücreleri, karnedeki gibi); düşük nüfuslu hücreler dışarıda
        ilce_ad = d["ilce_norm"][alan]
        onsel = np.zeros(len(alan))
        for i in set(ilce_ad):
            m = ilce_ad == i
            onsel[m] = sayi[m].sum() / nufus[m].sum() if nufus[m].sum() > 0 else 0.0
        dahil = nufus >= MIN_NUFUS
        eb_k = EB_ORAN * float(np.median(nufus[dahil])) if dahil.any() else 0.0
        x = eb_oran(sayi[dahil], nufus[dahil], onsel[dahil], eb_k)
        secim = alan[dahil]
        sayi, nufus = sayi[dahil], nufus[dahil]
    else:
        secim = alan
        x = sayi
    if len(secim) < 4:
        raise ValueError("Çalışma alanında analiz için yeterli hücre yok.")
    i, j = veri.komsular(res, secim, kendisi=True)
    z, p = gi_star(x, i, j)
    sinif = siniflar(z, p)
    mi, mj = veri.komsular(res, secim, kendisi=False)
    return {"res": res, "secim": secim, "h3": [d["h3"][n] for n in secim], "x": x, "z": z, "p": p, "q": fdr_q(p),
            "sinif": sinif, "sayi": sayi, "nufus": nufus, "moran": moran(x, mi, mj),
            "alan_hucre": len(alan), "haric_hucre": len(alan) - len(secim), "disarida": disarida, "eb_k": eb_k,
            "mahalle": [d["mahalle"][n] for n in secim], "ilce": [d["ilce"][n] for n in secim]}


def eb_oran(sayi, nufus, onsel, K: float):
    """Ampirik Bayes düzeltmeli 10 bin kişiye düşen sayı: (sayı + K × önsel oran) / (nüfus + K) × 10 000.
    onsel: kişi başına oran (her hücrenin ilçesinin oranı)."""
    return (np.asarray(sayi, float) + K * np.asarray(onsel, float)) / (np.asarray(nufus, float) + K) * 10000
