"""İstek sınırları için ortak parçalar: istemci adresi ve tüm kullanıcılar için günlük LLM çağrısı sınırı."""
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, Request

# Türkiye 2016'dan beri yaz saati uygulamıyor: sabit UTC+3 (konteyner imajında tzdata gerekmez).
ISTANBUL = timezone(timedelta(hours=3))

GUNLUK_SINIR_MESAJI = ("Bugünlük soru limiti doldu, örnek soruları deneyebilir ya da yarın tekrar "
                       "gelebilirsiniz.")


def istemci_adresi(request: Request) -> str:
    """Hız sınırının anahtarı. Önde tek bir vekil sunucu (Azure Container Apps ingress) varsayılır: o, gördüğü
    bağlantı adresini X-Forwarded-For'un SONUNA ekler. Soldaki değerleri istemci kendisi yazabilir, bu yüzden
    yalnızca en sağdaki değer kullanılır. Başlık yoksa (yerel çalışma) doğrudan bağlantının adresi."""
    son = request.headers.get("x-forwarded-for", "").split(",")[-1].strip()
    if son:
        return son
    return request.client.host if request.client else "?"


class GunlukSinir:
    """Tüm kullanıcılar için toplam günlük LLM çağrısı sınırı (İstanbul saatiyle gün). Süreç içinde tutulur:
    konteyner yeniden başlarsa sayaç sıfırlanır; amaç kota / maliyet için bir güvenlik ağı."""

    def __init__(self, limit: int, message: str = GUNLUK_SINIR_MESAJI):
        self.limit = limit
        self.message = message
        self.gun = None
        self.sayi = 0

    def _bugun(self):
        gun = datetime.now(ISTANBUL).date()
        if gun != self.gun:
            self.gun, self.sayi = gun, 0
        return gun

    def check(self):
        """Sınır dolmuşsa 429. limit <= 0: sınır yok."""
        self._bugun()
        if self.limit > 0 and self.sayi >= self.limit:
            raise HTTPException(429, self.message)

    def add(self, n: int):
        self._bugun()
        self.sayi += n
