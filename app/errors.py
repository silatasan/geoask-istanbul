class RecoverableError(Exception):
    """Hata mesajı LLM'e geri beslenip sorgu düzeltilebilir."""


class UnsafeSQL(RecoverableError):
    """Üretilen SQL güvenlik kurallarını ihlal ediyor."""


class QueryError(RecoverableError):
    """SQL çalışırken hata verdi veya zaman aşımına uğradı."""


class LocationError(RecoverableError):
    """SQL, kullanıcının göndermediği (uydurulmuş) bir konum kullanıyor."""
