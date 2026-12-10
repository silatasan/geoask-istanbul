class RecoverableError(Exception):
    """Hata mesajı LLM'e geri beslenip sorgu düzeltilebilir."""


class UnsafeSQL(RecoverableError):
    """Üretilen SQL güvenlik kurallarını ihlal ediyor."""


class QueryError(RecoverableError):
    """SQL çalışırken hata verdi veya zaman aşımına uğradı."""


class AnalysisError(RecoverableError):
    """Model bir analiz istedi (ör. yer seçimi) ama parametreleri geçersiz (bilinmeyen ilçe / kategori)."""


class AnalysisNeedsInput(AnalysisError):
    """Analiz için kullanıcıdan bilgi gerekiyor (ör. ilçe): yeniden denemek işe yaramaz, model bunu bilemez.
    SqlGenerator bunu hazır bir cevap (açıklama + tıklanabilir öneri) olarak döndürür."""

    def __init__(self, message: str, aciklama: str, oneri: str | None = None, baslik: str | None = None):
        super().__init__(message)
        self.aciklama, self.oneri, self.baslik = aciklama, oneri, baslik


class LocationError(RecoverableError):
    """SQL, kullanıcının göndermediği (uydurulmuş) bir konum kullanıyor."""
