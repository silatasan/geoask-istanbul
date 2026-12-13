"""Sade dil: normal modda (?gelistirici=1 olmadan) kullanıcıya gösterilmeyen teknik ifadeler.

Analizlerin sade metinlerini sunucu kendisi yazar (site_selection.sade_cevap, hotspot.sade_sicak / sade_acik).
Modelin yazdığı metinler (açıklama, başlık, değer etiketi, öneri) sistem talimatına ek olarak temizle()'den geçer:
karşılığı olan ifade değiştirilir, kalan teknik cümle atılır. Aynı liste testlerde arayüz metnini de denetler."""
import re

YASAKLI = {
    "Moran's I": r"moran",
    "p-değeri": r"\bp[\s-]?değer",
    "z skoru": r"\bz[\s-]?skor",
    "Gi*": r"\bgi\*|\bgetis",
    "% güven": r"%\s*\d+\s*güven|güven (?:düzey|aralı)",
    "H3": r"\bh3\b",
    "hücre": r"hücre",
    "istatistiksel olarak anlamlı": r"istatistiksel",
    "kuş uçuşu": r"kuş\s+uçuşu",
    "FDR": r"\bfdr\b",
    "permütasyon": r"permütasyon",
}
_YASAKLI = {ad: re.compile(rx, re.I) for ad, rx in YASAKLI.items()}

_DEGISTIR = [
    (re.compile(r"\s*\(\s*kuş\s+uçuşu[^)]*\)", re.I), ""),
    (re.compile(r"kuş\s+uçuşu(?:\s+olarak)?,?\s*", re.I), ""),
    (re.compile(r"istatistiksel(?:\s+olarak)?\s+anlamlı(?:\s+(?:biçimde|şekilde))?", re.I), "belirgin"),
]


def yasakli_ifadeler(metin: str | None) -> list[str]:
    """Metinde geçen teknik ifadeler (boşsa metin sade)."""
    return [ad for ad, rx in _YASAKLI.items() if rx.search(metin or "")]


def temizle(metin: str | None) -> str | None:
    """Modelin metninden teknik ifadeleri çıkarır. None / boş metin olduğu gibi döner."""
    if not metin or not yasakli_ifadeler(metin):
        return metin
    for rx, yeni in _DEGISTIR:
        metin = rx.sub(yeni, metin)
    cumleler = [c.strip() for c in re.split(r"(?<=[.!?])\s+", metin) if c.strip()]
    cumleler = [c for c in cumleler if not yasakli_ifadeler(c)]
    return " ".join(c[0].replace("i", "İ").upper() + c[1:] for c in cumleler)


def sirala(adlar: list[str]) -> str:
    """["A", "B", "C"] → "A, B ve C"."""
    return adlar[0] if len(adlar) == 1 else ", ".join(adlar[:-1]) + " ve " + adlar[-1] if adlar else ""
