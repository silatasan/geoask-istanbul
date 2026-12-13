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
         "ST_X(ST_PointOnSurface(geom_m)), ST_Y(ST_PointOnSurface(geom_m)), id"


def _asamalar(query, tam, taban, kategoriler, ulasim, ilce_norm):
    """Sırayla denenecek aşamalar: her biri eşleşen satırları ([ad, tur, ilce, lon, lat, x, y, id]) döndürür;
    tablo, tur'dan çıkar (yer → yerler, mahalle → mahalleler, diğerleri poi)."""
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
            benzer: Callable[[list[str]], list[dict]] | None = None, belirsiz_m: float = BELIRSIZ_M) -> dict:
    """Yer adını tek bir noktaya çevirir. query: Database.query; ilce_norm: kullanıcı ilçe de yazdıysa (aynı adlı
    yerleri ayırmak için; o ilçede bulunamazsa ilçesiz aranır). Dönüş: {ad (başlık için), ad_veri, tur, ilce,
    lon, lat, x, y (EPSG:32635), id, tablo, sorgu}. Aynı adlı eşleşmeler farklı ilçelerde ve birbirinden
    belirsiz_m'den uzaksa YerBelirsiz; hiç yoksa YerBulunamadi."""
    ad = (ad or "").strip()
    if not ad:
        raise AnalizHatasi("Yer adı boş.")
    tam, taban, kategoriler, ulasim = _cozumle(ad)
    for filtre in ([ilce_norm, None] if ilce_norm else [None]):
        for asama in _asamalar(query, tam, taban, kategoriler, ulasim, filtre):
            satirlar = asama()
            if satirlar:
                return _sec(ad, satirlar, belirsiz_m)
    oneriler = []
    if benzer:
        try:
            oneriler = list(benzer([ad] + ([taban] if taban != tam else [])))[:3]
        except Exception as e:  # noqa: BLE001 - öneri bulunamaması cevabı engellemez
            print(f"  ! benzer ad araması başarısız: {e}")
    raise YerBulunamadi(ad, oneriler)


def _sec(sorgu: str, satirlar: list, belirsiz_m: float = BELIRSIZ_M) -> dict:
    ilk = satirlar[0]
    # Yalnızca ilk satırla aynı ada sahip eşleşmeler yarışır ("Kadıköy" tam eşleşmesi "Kadıköy İskelesi"nden önce)
    ayni = [s for s in satirlar if katla(s[0]) == katla(ilk[0])]
    uzak = [s for s in ayni if (s[5] - ilk[5]) ** 2 + (s[6] - ilk[6]) ** 2 > belirsiz_m ** 2]
    if uzak and len({s[2] for s in ayni}) > 1:
        secenek = list(dict.fromkeys((s[0], s[1], s[2]) for s in ayni))[:5]
        raise YerBelirsiz(sorgu, [{"ad": a, "tur": t, "ilce": i} for a, t, i in secenek])
    ad, tur, ilce, lon, lat, x, y, kimlik = ilk
    tablo = {"yer": "yerler", "mahalle": "mahalleler"}.get(tur, "poi")
    return {"ad": gorunen_ad(ad, tur), "ad_veri": ad, "tur": tur, "ilce": ilce, "lon": round(float(lon), 6),
            "lat": round(float(lat), 6), "x": float(x), "y": float(y), "id": int(kimlik), "tablo": tablo,
            "sorgu": sorgu}


# ---------------- SQL sorularının referans yeri (submit_query.referans_yer) ----------------
# Aynı adlı kayıtlar farklı ilçelerde ve bundan uzaksa kullanıcıya sorulur. Küçük tutuldu: iki "Turyol İskelesi"
# Haliç'in iki yakasında (Fatih / Beyoğlu) yalnızca 402 m arayla duruyor; daha yakın olanlar aynı durağın ilçe
# sınırında bölünmüş kayıtlarıdır.
REFERANS_BELIRSIZ_M = 150


def sorudaki_ilceler(query: Callable, metin: str) -> list[str]:
    """Metinde kelime başında geçen ilçe adları ("Beyoğlu'ndaki", "kadikoyde")."""
    m = katla(metin)
    adlar = [r[0] for r in query("SELECT ad FROM ilceler ORDER BY ad")[1]]
    return [a for a in adlar if re.search(r"(?<![a-z0-9])" + re.escape(katla(a)), m)]


def referans_bul(query: Callable, ad: str, tur: str | None = None, ilce: str | None = None, soru: str = "",
                 benzer: Callable[[list[str]], list[dict]] | None = None) -> dict:
    """Modelin bildirdiği referans yeri ({ad, tur, ilce}) tek bir kayda çözer: tam ad, ilçe süzgeciyle tam ad,
    ardından ad ile başlayan duraklar ve mahalleler (yer_bul). tur bir ulaşım türüyse ve adda ulaşım sözcüğü
    yoksa sözcük eklenir ("Beşiktaş" + iskele → "Beşiktaş İskelesi": ilçe noktası değil iskele aranır). Aynı adlı
    kayıtlar farklı ilçelerdeyse sorudaki ilçe ile ayrılır; ayrılmazsa YerBelirsiz, yoksa YerBulunamadi (benzer
    adlarla)."""
    ad = (ad or "").strip()
    ara = f"{ad} {AD_EKI[tur]}" if tur in AD_EKI and not _ULASIM_ADDA.search(katla(ad)) else ad
    norm = lambda s: query("SELECT norm(?)", [s])[1][0][0]  # noqa: E731
    ilce_norm = norm(ilce) if ilce and soruda_geciyor(ilce, soru or ilce) else None
    try:
        return yer_bul(query, ara, ilce_norm, belirsiz_m=REFERANS_BELIRSIZ_M)
    except YerBulunamadi:
        oneriler = []
        if benzer:
            try:
                oneriler = list(benzer([ad]))[:3]
            except Exception as e:  # noqa: BLE001
                print(f"  ! benzer ad araması başarısız: {e}")
        raise YerBulunamadi(ad, oneriler) from None
    except YerBelirsiz as e:
        secenek_ilceleri = {katla(s["ilce"]) for s in e.secenekler if s.get("ilce")}
        aday = [i for i in sorudaki_ilceler(query, soru) if katla(i) in secenek_ilceleri]
        if len(aday) == 1:
            return yer_bul(query, ara, norm(aday[0]), belirsiz_m=REFERANS_BELIRSIZ_M)
        raise YerBelirsiz(ad, e.secenekler) from None


# ---------------- soruda yer adı var mı (konum sorulsun mu: app/sohbet.py) ----------------
# Veride yer / mahalle / durak adı da olan gündelik sözcükler: tek başlarına yer adı sayılmaz ("en yakın hastane",
# "en yakın kültür merkezi"). "Barış Mahallesi" gibi mahalle sözcüğüyle yazılınca sayılır.
_GUNDELIK = _GENEL | {
    "cami", "hastane", "hastanesi", "postane", "kilise", "universite", "okul", "lise", "site", "siteler", "sanayi",
    "sahil", "merkez", "yeni", "orta", "yukari", "dogu", "bati", "kultur", "egitim", "tersane", "otogar", "teleferik",
    "kargo", "kalem", "maden", "yaka", "yazlik", "sifa", "guven", "baris", "emek", "ferah", "huzur", "huzurevi",
    "birlik", "ornek", "pasa", "adil", "ova", "yayla", "sehir", "devlet", "adliye", "toplu", "konutlar", "deniz",
    "terminal", "terminali", "liman", "limani", "hatlari", "hali", "cakil", "kemer", "cennet", "telsiz", "kurna",
}
_HAL_EKI = [h + k for h in ("de", "da", "te", "ta", "nde", "nda") for k in ("", "ki", "kiler", "kilerden", "kilerin")] \
    + ["den", "dan", "ten", "tan", "nden", "ndan", "e", "a", "ye", "ya", "ne", "na", "in", "un", "nin", "nun",
       "i", "u", "yi", "yu", "ni", "nu"]
# Kesme işaretinden sonra hâl eki: özel ad ("Cevahir'de", "Atlantis'in"); veride bulunmasa da yer adıdır. Yalnızca
# "yakın"dan önce aranır: "en yakın Migros'un yeri" aranan şeydir, dayanak değil.
_OZEL_AD = re.compile(r"(?<![a-z0-9])[a-z]{3,}'(?:n?[dt][ae](?:n|ki\w*)?|n?[iu]n)(?![a-z0-9])")


def _ek_at(kelime: str) -> list[str]:
    """Sözcüğün kendisi ve hâl eki atılmış biçimleri: "modadaki" → modadaki, moda."""
    return [kelime] + [kelime[:-len(e)] for e in _HAL_EKI if kelime.endswith(e) and len(kelime) - len(e) >= 4]


def soruda_yer_var(query: Callable, soru: str) -> bool:
    """Soruda bir yer adı geçiyor mu: ilçe, yerler / mahalleler kaydı ya da adlı ulaşım durağı (yer_bul ile aynı
    tablolar, yalnızca tam ad) veya kesme işaretli bir özel ad."""
    m = katla(soru).replace("’", "'").replace("‘", "'")
    if re.search(r"(?<![a-z0-9])istanbul", m) or _OZEL_AD.search(m.split("yakin")[0]) \
            or sorudaki_ilceler(query, soru):
        return True
    # Kesmeden sonraki ek atılır: "Taksim'e" → "taksim"
    kelimeler = re.findall(r"[a-z0-9.]*[a-z0-9]", re.sub(r"'[a-z]+", " ", m))
    adaylar = set()
    for i in range(len(kelimeler)):
        for n in range(1, 5):
            obek = kelimeler[i:i + n]
            if len(obek) < n:
                break
            if n > 1 and obek[-1].startswith("mahalle"):
                adaylar.update([" ".join(obek[:-1])])
            if all(_GUNDELIK.intersection(_ek_at(k)) for k in obek):
                continue
            adaylar.update(" ".join(obek[:-1] + [son]) for son in _ek_at(obek[-1]))
    adaylar = [a for a in adaylar if len(a) >= 4]
    if not adaylar:
        return False
    yer, durak = ", ".join("?" for _ in adaylar), ", ".join("?" for _ in TUM_ULASIM)
    return bool(query(f"""SELECT 1 FROM yerler WHERE ad_norm IN ({yer})
                          UNION ALL SELECT 1 FROM mahalleler WHERE ad_norm IN ({yer})
                          UNION ALL SELECT 1 FROM poi WHERE kategori IN ({durak}) AND ad_norm IN ({yer}) LIMIT 1""",
                      [*adaylar, *adaylar, *TUM_ULASIM, *adaylar])[1])
