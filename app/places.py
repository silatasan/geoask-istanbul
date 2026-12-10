"""Referans yer çözümlemesi (sunucu tarafı): bir yer adını ("Kadıköy İskelesi", "Taksim", "Moda") tek bir noktaya
çevirir. app/llm.py'deki PLACE LOOKUP kurallarının aynısıdır; yer seçimi analizinde model SQL yazmadığı için
sunucu kullanır.

Aşamalar:
  (a) yerler (neighbourhood, quarter, square, locality noktaları), ad_norm tam eşleşme
  (b) poi'deki adlı ulaşım durakları (iskele, metro, metrobüs, tren, tramvay, füniküler): ad, ulaşım sözcüğüyle
      ve sözcük olmadan tam eşleşme; bulunamazsa ad ile başlayanlar (ad bir ilçeyse o ilçede)
  (c) mahalleler (ad_norm, "mahallesi" eki olmadan)
Adda ulaşım sözcüğü varsa (iskele, vapur, metro, metrobüs, tramvay, tren, Marmaray, istasyon, durak) önce (b),
yoksa önce (a). Bulunamazsa veride en benzer gerçek adlar önerilir (Database.similar_places).
"""
import re
from typing import Callable

from .site_selection import AnalizHatasi, katla

ULASIM = {  # kategori → adda geçen sözcük (katla() edilmiş metinde)
    "iskele": r"iskele\w*|vapur\w*",
    "metrobus_duragi": r"metrobus\w*",
    "metro_istasyonu": r"metro(?!bus)\w*",
    "tramvay_duragi": r"tramvay\w*",
    "tren_istasyonu": r"tren\w*|marmaray\w*|gari?",
    "funikuler": r"funikuler\w*",
}
GENEL_ULASIM = r"istasyon\w*|durag\w*|durak\w*"
TUM_ULASIM = list(ULASIM)
TUR_AD = {"yer": "yer", "mahalle": "mahalle", "iskele": "iskele", "metro_istasyonu": "metro istasyonu",
          "metrobus_duragi": "metrobüs durağı", "tren_istasyonu": "tren istasyonu",
          "tramvay_duragi": "tramvay durağı", "funikuler": "füniküler"}
# Veride adı yalnızca "Kadıköy" olan iskele başlıkta "Kadıköy İskelesi" olur.
AD_EKI = {"iskele": "İskelesi", "metro_istasyonu": "Metro İstasyonu", "metrobus_duragi": "Metrobüs Durağı",
          "tren_istasyonu": "Tren İstasyonu", "tramvay_duragi": "Tramvay Durağı", "funikuler": "Füniküler İstasyonu"}
_ULASIM_ADDA = re.compile(r"iskele|istasyon|durag|metro|tramvay|marmaray|funikuler|\bgar", re.I)
# Soruda geçip geçmediğine bakarken sayılmayan genel sözcükler
_GENEL = {"iskele", "iskelesi", "meydan", "meydani", "istasyon", "istasyonu", "durak", "duragi", "metro",
          "metrobus", "tramvay", "tren", "mahalle", "mahallesi", "cadde", "caddesi", "sokak", "sokagi", "park",
          "parki", "carsi", "carsisi", "vapur", "marmaray", "gar", "gari"}
BELIRSIZ_M = 2000  # aynı ada sahip eşleşmeler bundan uzaksa ve farklı ilçelerdeyse kullanıcıya sorulur


class YerBulunamadi(AnalizHatasi):
    def __init__(self, ad: str, benzer: list[dict]):
        self.ad, self.benzer = ad, benzer
        if benzer:
            mesaj = f"'{ad}' bulunamadı. Bunlardan birini mi demek istediniz: {', '.join(map(etiket, benzer))}?"
        else:
            mesaj = f"'{ad}' veride bulunamadı."
        super().__init__(mesaj, 404)


class YerBelirsiz(AnalizHatasi):
    def __init__(self, ad: str, secenekler: list[dict]):
        self.ad, self.secenekler = ad, secenekler
        super().__init__(f"'{ad}' adında birden çok yer var: {', '.join(map(etiket, secenekler))}. "
                         "Hangisine bakayım? İlçesini de yaz.", 400)


def etiket(y: dict) -> str:
    """"Kadıköy (iskele, Kadıköy)", "Taksim (Beyoğlu)" """
    ic = [TUR_AD.get(y.get("tur"), y.get("tur"))] if y.get("tur") not in (None, "yer") else []
    ic += [y["ilce"]] if y.get("ilce") else []
    return f"{y['ad']} ({', '.join(ic)})" if ic else y["ad"]


def gorunen_ad(ad: str, tur: str) -> str:
    """Başlıkta kullanılan ad: ulaşım durağının adı türünü söylemiyorsa eklenir ("Kadıköy" → "Kadıköy İskelesi")."""
    if tur in AD_EKI and not _ULASIM_ADDA.search(katla(ad)):
        return f"{ad} {AD_EKI[tur]}"
    return ad


def soruda_geciyor(ad: str, metin: str) -> bool:
    """Yer adı kullanıcının yazdıklarında geçiyor mu (model uydurmasın)? Ekli biçimler de sayılır:
    "Kadıköy İskelesi" ↔ "kadıköy iskelede", "Taksim" ↔ "Taksim'e". Genel sözcükler (iskele, meydan...) sayılmaz."""
    m = katla(metin)
    kelimeler = [k for k in re.findall(r"[a-z0-9]+", katla(ad)) if len(k) >= 3]
    ozel = [k for k in kelimeler if k not in _GENEL] or kelimeler
    return bool(ozel) and any(k[:5] in m for k in ozel)


def _cozumle(ad: str) -> tuple[str, str, list[str], bool]:
    """(tam ad, ulaşım sözcükleri çıkarılmış ad, aranacak ulaşım kategorileri, adda ulaşım sözcüğü var mı)."""
    tam = re.sub(r"\s+", " ", katla(ad).replace("'", " ")).strip()
    kategoriler = [k for k, desen in ULASIM.items() if re.search(rf"\b(?:{desen})\b", tam)]
    genel = bool(re.search(rf"\b(?:{GENEL_ULASIM})\b", tam))
    taban = tam
    for desen in list(ULASIM.values()) + [GENEL_ULASIM]:
        taban = re.sub(rf"\b(?:{desen})\b", " ", taban)
    taban = re.sub(r"\s+", " ", taban).strip() or tam
    ulasim = bool(kategoriler) or genel
    return tam, taban, kategoriler or TUM_ULASIM, ulasim


_SECIM = "ST_X(ST_PointOnSurface(geom)), ST_Y(ST_PointOnSurface(geom)), " \
         "ST_X(ST_PointOnSurface(geom_m)), ST_Y(ST_PointOnSurface(geom_m))"


def _asamalar(query, tam, taban, kategoriler, ulasim, ilce_norm):
    """Sırayla denenecek aşamalar: her biri eşleşen satırları ([ad, tur, ilce, lon, lat, x, y]) döndürür."""
    filtre, fp = ("AND ilce_norm = ?", [ilce_norm]) if ilce_norm else ("", [])
    kq = ", ".join("?" for _ in kategoriler)

    def yerler():
        return query(f"SELECT ad, 'yer', ilce, {_SECIM} FROM yerler WHERE ad_norm IN (?, ?) {filtre} "
                     "ORDER BY ad_norm = ? DESC, id", [tam, taban, *fp, tam])[1]

    def duraklar():
        return query(f"SELECT ad, kategori, ilce, {_SECIM} FROM poi WHERE kategori IN ({kq}) "
                     f"AND ad_norm IN (?, ?) {filtre} ORDER BY ad_norm = ? DESC, "
                     f"list_position([{kq}], kategori), id",
                     [*kategoriler, tam, taban, *fp, tam, *kategoriler])[1]

    def duraklar_benzer():
        # "Kadıköy" ile başlayan iskeleler; ad bir ilçe ise yalnız o ilçede (iskele adları varış yerini de anar)
        f2, p2 = filtre, fp
        if not ilce_norm and query("SELECT count(*) FROM ilceler WHERE norm(ad) = ?", [taban])[1][0][0]:
            f2, p2 = "AND ilce_norm = ?", [taban]
        return query(f"SELECT ad, kategori, ilce, {_SECIM} FROM poi WHERE kategori IN ({kq}) "
                     f"AND ad_norm LIKE ? || '%' {f2} ORDER BY length(ad), id",
                     [*kategoriler, taban, *p2])[1]

    def mahalleler():
        ad = re.sub(r"\s+(mahallesi|mahalle|mah\.?)$", "", taban).strip()
        return query(f"SELECT ad, 'mahalle', ilce, {_SECIM} FROM mahalleler WHERE ad_norm = ? {filtre} "
                     "ORDER BY id", [ad, *fp])[1]

    if ulasim:
        return [duraklar, duraklar_benzer, yerler, mahalleler]
    return [yerler, duraklar, mahalleler, duraklar_benzer]


def yer_bul(query: Callable, ad: str, ilce_norm: str | None = None,
            benzer: Callable[[list[str]], list[dict]] | None = None) -> dict:
    """Yer adını tek bir noktaya çevirir. query: Database.query; ilce_norm: kullanıcı ilçe de yazdıysa (aynı adlı
    yerleri ayırmak için; o ilçede bulunamazsa ilçesiz aranır). Dönüş: {ad (başlık için), ad_veri, tur, ilce,
    lon, lat, x, y (EPSG:32635), sorgu}. YerBulunamadi / YerBelirsiz fırlatabilir."""
    ad = (ad or "").strip()
    if not ad:
        raise AnalizHatasi("Yer adı boş.")
    tam, taban, kategoriler, ulasim = _cozumle(ad)
    for filtre in ([ilce_norm, None] if ilce_norm else [None]):
        for asama in _asamalar(query, tam, taban, kategoriler, ulasim, filtre):
            satirlar = asama()
            if satirlar:
                return _sec(ad, satirlar)
    oneriler = []
    if benzer:
        try:
            oneriler = list(benzer([ad] + ([taban] if taban != tam else [])))[:3]
        except Exception as e:  # noqa: BLE001 - öneri bulunamaması cevabı engellemez
            print(f"  ! benzer ad araması başarısız: {e}")
    raise YerBulunamadi(ad, oneriler)


def _sec(sorgu: str, satirlar: list) -> dict:
    ilk = satirlar[0]
    uzak = [s for s in satirlar if (s[5] - ilk[5]) ** 2 + (s[6] - ilk[6]) ** 2 > BELIRSIZ_M ** 2]
    if uzak and len({s[2] for s in satirlar}) > 1:
        secenek = list(dict.fromkeys((s[0], s[1], s[2]) for s in satirlar))[:5]
        raise YerBelirsiz(sorgu, [{"ad": a, "tur": t, "ilce": i} for a, t, i in secenek])
    ad, tur, ilce, lon, lat, x, y = ilk
    return {"ad": gorunen_ad(ad, tur), "ad_veri": ad, "tur": tur, "ilce": ilce, "lon": round(float(lon), 6),
            "lat": round(float(lat), 6), "x": float(x), "y": float(y), "sorgu": sorgu}
