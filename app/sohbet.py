"""Soru olmayan mesajlar ve konum ihtiyacı: ikisi de kullanıcının yazdığına bakılarak, LLM'siz belirlenir.

sohbet_yaniti: selamlaşma / teşekkür / "sen kimsin" mesajına hazır, kısa karşılık (LLM çağrısı yok).
konum_gerekli: arayüz konumu yalnızca bu alana (ve rota'ya) bakarak ister; cevap metninde sözcük aramaz."""
import re

from .site_selection import katla

ORNEK = "Kadıköy'de yeni eczane nereye açılmalı?"
_ORNEKLI = f"İstanbul hakkında bir soru sorabilirsin, örneğin: {ORNEK}"
SELAM = f"Merhaba! {_ORNEKLI}"
TESEKKUR = "Rica ederim! İstanbul hakkında başka bir soru sorabilirsin."
VEDA = "Görüşürüz! İstanbul hakkında sorun olursa buradayım."
KIMLIK = f"Ben GeoAsk, İstanbul hakkındaki soruları haritada cevaplıyorum. {_ORNEKLI}"

# katla() edilmiş, noktalaması atılmış metinde aranır; mesajın tamamı bu kalıplardan oluşmalı
# ("merhaba, kadıköydeki eczaneler" bir sorudur ve modele gider).
_KIMLIK = (r"(?:sen\s+)?(?:kimsin|nesin)(?:\s+sen)?|sen\s+kim(?:sin)?|adin\s+ne|ne\s+(?:is\s+)?yap(?:ar|abilir|abiliyor|iyor)sun|"
           r"neler\s+yap(?:ar|abilir|abiliyor|iyor)sun|(?:sana\s+)?ne(?:ler)?\s+sorabilirim|who\s+are\s+you|yardim(?:\s+et)?|help")
_TESEKKUR = (r"(?:cok\s+)?(?:tesekkur(?:ler)?(?:\s+eder(?:im|iz))?|sag\s*ol(?:un)?|saol(?:un)?|eyvallah|tsk(?:ler)?|"
             r"thanks?(?:\s+you)?|thx)|eline\s+saglik|harika|super|mukemmel")
_VEDA = r"gorusuruz|gorusmek\s+uzere|hosca\s*kal(?:in)?|bay\s*bay|bye(?:\s+bye)?|iyi\s+geceler"
_SELAM = (r"merhaba(?:lar)?|mrb|meraba|selam(?:lar)?|slm|(?:selamun\s*)?aleykum(?:\s*selam)?|selamun|sa|as|hi|hello|hey|"
          r"gunaydin|iyi\s+(?:gunler|aksamlar|calismalar)|kolay\s+gelsin|nasilsin(?:iz)?|naber|ne\s+haber|"
          r"nasil\s+gidiyor|hos\s*bulduk")
_DOLGU = r"geoask|sana|size|da|de|ya|canim|hocam|tekrar|yine|herkese|cok|abi|ve"
_TUMU = re.compile(rf"(?:(?:{_KIMLIK}|{_TESEKKUR}|{_VEDA}|{_SELAM}|{_DOLGU})(?:\s+|$))+")


def _duz(metin: str) -> str:
    m = re.sub(r"(.)\1{2,}", r"\1", katla(metin))           # "merhabaaa" → "merhaba"
    return " ".join(re.sub(r"[^a-z0-9]+", " ", m).split())


def sohbet_yaniti(metin: str) -> str | None:
    """Mesaj yalnızca selamlaşma / sohbetse hazır karşılık; değilse None (mesaj modele gider)."""
    m = _duz(metin)
    if len(m) < 3 and not re.fullmatch(_SELAM, m):
        return _ORNEKLI                                     # "ok", "??": soru olamayacak kadar kısa
    if not _TUMU.fullmatch(m):
        return None
    for kalip, yanit in ((_KIMLIK, KIMLIK), (_TESEKKUR, TESEKKUR), (_VEDA, VEDA), (_SELAM, SELAM)):
        if re.search(rf"(?<![a-z0-9])(?:{kalip})(?![a-z0-9])", m):
            return yanit
    return None                                             # yalnızca dolgu sözcüğü


# Kullanıcının kendi konumu (web/index.html KONUM_SORUSU ile aynı sözcükler; test ikisini karşılaştırır)
_KONUM = re.compile(r"(?<![a-z0-9])(?:yakinim|bana\s+(?:en\s+)?yakin|konumum|bulundugum|etrafim|cevrem|civarim|"
                    r"buradan|buraya)", re.I)
_YOL = re.compile(r"(?<![a-z0-9])(?:yol|rota|gid|gotur|tarif|ulas(?!im)|var(?:ir|abil))", re.I)


def konum_sorusu(soru: str) -> bool:
    """Soruda açıkça kullanıcının konumu geçiyor mu ("yakınımda", "bana en yakın", "bulunduğum yer", "buradan")?"""
    return bool(_KONUM.search(katla(soru)))


def yol_sorusu(soru: str) -> bool:
    """Soru yol tarifi istiyor mu ("nasıl giderim", "yol tarifi", "rota")?"""
    return bool(_YOL.search(katla(soru)))


def konum_gerekli(soru: str, konum: dict | None, sonuc_var: bool) -> bool:
    """Cevap kullanıcının konumu olmadığı için mi verilemedi? Yalnızca soruya bakılır, modelin metnine değil.
    Hedefi belli bir yol tarifinin sonucu vardır; başlangıç noktasını arayüz rota alanına göre ister."""
    if konum or sonuc_var:
        return False
    return konum_sorusu(soru) or (yol_sorusu(soru) and "en yakin" in katla(soru))
